"""HTTPS 代理前置：stunnel TLS 终结 -> mihomo mixed-port。

面板负责 stunnel 的检测/一键安装（按发行版选 apt/dnf/yum/zypper/pacman/apk）、
自签证书生成、配置与 systemd 服务生命周期；证书与配置放在 /etc/clashaux/，
与系统包自带的 /etc/stunnel 隔离，互不干扰，也便于完全卸载时清理。

设计要点：
- 后端固定 127.0.0.1:<mixed-port>，端口值每次从 basic.json 读取；
- 证书为 CA + 服务端证书两级：ca.crt 供客户端下载导入，server.crt 由 CA 签发
  （含 serverAuth EKU，Windows schannel / Chrome 校验 HTTPS 代理证书所必需）；
- 换证书域名只重签 server.crt，CA 不变，客户端无需重新导入；
- stunnel 以 root 启动，配置内按 stunnel4 用户降权（用户不存在则不写）；
- apply 先写文件再 restart，探活失败自动还原上一版配置与证书。
"""
import ipaddress
import json
import logging
import os
import pwd
import re
import shutil
import socket
import ssl
import subprocess
import time
from datetime import datetime
from pathlib import Path

from core import basic as basicm
from core.paths import DATA_DIR
from core.service import require_root
from core.utils import atomic_write, local_ips, run_cmd

logger = logging.getLogger("clashaux")

STATE_FILE = DATA_DIR / "tls-proxy.json"
CONF_DIR = Path("/etc/clashaux")
CONF_FILE = CONF_DIR / "tls-proxy.conf"
CERT_DIR = CONF_DIR / "certs"
CA_CERT = CERT_DIR / "ca.crt"            # 自签 CA，供客户端导入信任（可下载）
CA_KEY = CERT_DIR / "ca.key"             # CA 私钥，600
CERT_FILE = CERT_DIR / "server.crt"      # 服务端证书（由 CA 签发）
KEY_FILE = CERT_DIR / "server.key"       # 服务端私钥，600
CHAIN_FILE = CERT_DIR / "fullchain.pem"  # server.crt + server.key，stunnel 读取
UNIT_NAME = "clashaux-tls-proxy"
UNIT_FILE = Path("/etc/systemd/system") / f"{UNIT_NAME}.service"
DEFAULT_PORT = 8443
CERT_DAYS = 3650

_SAN_RE = re.compile(r"^[A-Za-z0-9.\-:_]+$")
_ACTIONS = ("start", "stop", "restart")

# 各发行版包管理器：(键, 可执行文件, 包名, 安装参数, 索引刷新参数)
_PKG_MANAGERS = (
    ("apt", "apt-get", "stunnel4",
     ("apt-get", "install", "-y", "stunnel4"),
     ("apt-get", "update")),
    ("dnf", "dnf", "stunnel",
     ("dnf", "install", "-y", "stunnel"),
     ("dnf", "makecache")),
    ("yum", "yum", "stunnel",
     ("yum", "install", "-y", "stunnel"),
     ("yum", "makecache")),
    ("zypper", "zypper", "stunnel",
     ("zypper", "--non-interactive", "install", "stunnel"),
     ("zypper", "--non-interactive", "refresh")),
    ("pacman", "pacman", "stunnel",
     ("pacman", "-S", "--needed", "--noconfirm", "stunnel"),
     None),
    ("apk", "apk", "stunnel",
     ("apk", "add", "stunnel"),
     ("apk", "update")),
)

# 前端/详情弹窗展示的手动安装命令（按发行版给一条）
_MANUAL_CMDS = {
    "apt": "sudo apt install stunnel4",
    "dnf": "sudo dnf install stunnel",
    "yum": "sudo yum install stunnel",
    "zypper": "sudo zypper install stunnel",
    "pacman": "sudo pacman -S stunnel",
    "apk": "sudo apk add stunnel",
}

# 识别不出发行版时列出的全部命令
_GENERIC_MANUAL = (
    "Debian/Ubuntu/Kali:  sudo apt install stunnel4\n"
    "Fedora/RHEL/Rocky:   sudo dnf install stunnel\n"
    "openSUSE:            sudo zypper install stunnel\n"
    "Arch/Manjaro:        sudo pacman -S stunnel\n"
    "Alpine:              sudo apk add stunnel"
)


def _now() -> str:
    return datetime.now().strftime("%Y-%m-%dT%H:%M:%S")


def _defaults() -> dict:
    return {
        "enabled": False,
        "port": DEFAULT_PORT,
        "bind": "0.0.0.0",
        "extra_sans": [],
        "cert_created_at": "",
        "cert_fingerprint": "",
        "updated_at": "",
    }


def load() -> dict:
    """读取状态文件，缺失/损坏时回退默认值。"""
    data = _defaults()
    if STATE_FILE.exists():
        try:
            raw = json.loads(STATE_FILE.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                data.update({k: raw[k] for k in data if k in raw})
        except (json.JSONDecodeError, OSError):
            pass
    return data


def save(cfg: dict) -> None:
    atomic_write(STATE_FILE, json.dumps(cfg, ensure_ascii=False, indent=2) + "\n")


def backend_target() -> str:
    """stunnel 转发目标：mihomo 的 mixed-port（basic.json 为唯一来源）。"""
    try:
        port = int(basicm.load().get("mixed-port", 7890))
    except (TypeError, ValueError):
        port = 7890
    return f"127.0.0.1:{port}"


def _os_release() -> dict:
    """解析 /etc/os-release，用于在卡片上标明本机发行版。"""
    data: dict[str, str] = {}
    try:
        text = Path("/etc/os-release").read_text(encoding="utf-8")
    except OSError:
        return data
    for line in text.splitlines():
        k, _, v = line.partition("=")
        if v:
            data[k.strip()] = v.strip().strip('"')
    return data


def _pm() -> tuple | None:
    """返回本机第一个可用的包管理器定义，识别不到返回 None。"""
    for item in _PKG_MANAGERS:
        if shutil.which(item[1]):
            return item
    return None


def manual_install(pm_key: str = "") -> str:
    """本机对应的手动安装命令；识别不到包管理器时给出各发行版命令。"""
    return _MANUAL_CMDS.get(pm_key) or _GENERIC_MANUAL


def pkg_info() -> dict:
    """检测 stunnel 是否可用（只看二进制与版本，不依赖 systemd）。

    不同发行版二进制名不同：Debian 系为 stunnel4，其余多为 stunnel。
    """
    bin_path = shutil.which("stunnel4") or shutil.which("stunnel") or ""
    version = ""
    if bin_path:
        _, out = run_cmd([bin_path, "-version"], timeout=10, silent=True)
        m = re.search(r"stunnel\s+(\d+(?:\.\d+)+)", out, re.I)
        version = m.group(1) if m else "unknown"
    pm = _pm()
    key = pm[0] if pm else ""
    return {
        "installed": bool(bin_path),
        "version": version,
        "bin": bin_path,
        "manager": key,                     # apt/dnf/yum/zypper/pacman/apk，空表示无法自动安装
        "package": pm[2] if pm else "stunnel",
        "distro": _os_release().get("PRETTY_NAME", ""),
        "manual": manual_install(key),      # 本机手动安装命令（多行文本）
    }


def install_pkg() -> dict:
    """一键安装 stunnel：自动识别发行版包管理器，失败时给出手动安装命令。"""
    if err := require_root():
        return {"ok": False, "error": err}
    info = pkg_info()
    if info["installed"]:
        return {"ok": True, "message": f"stunnel 已安装（v{info['version']}）"}

    pm = _pm()
    if not pm:
        return {"ok": False, "manual": True,
                "error": "未识别到可用的包管理器，请手动安装 stunnel",
                "detail": "装好 stunnel 后点卡片上的「重新检测」刷新状态。\n\n"
                          + _GENERIC_MANUAL}

    key, _, pkg, install_args, refresh_args = pm
    env = {**os.environ, "DEBIAN_FRONTEND": "noninteractive"}

    def _run(args: tuple[str, ...] | list[str]) -> tuple[int, str]:
        try:
            p = subprocess.run(list(args), capture_output=True, text=True,
                               timeout=600, env=env)
        except (OSError, subprocess.TimeoutExpired) as e:
            return 1, str(e)
        return p.returncode, ((p.stdout or "") + (p.stderr or "")).strip()

    rc, out = _run(install_args)
    if rc != 0 and refresh_args:
        # 包索引过期是最常见原因：刷新后重试一次
        _, fresh = _run(refresh_args)
        rc, out3 = _run(install_args)
        out = f"{out}\n{fresh}\n{out3}"
    info = pkg_info()
    if info["installed"]:
        return {"ok": True, "message": f"stunnel 已安装（v{info['version']}）",
                "pkg": info}
    return {"ok": False, "manual": True,
            "error": f"{key} 安装失败（检查网络或软件源）",
            "detail": "装好 stunnel 后点卡片上的「重新检测」刷新状态。\n\n"
                      "无法自动安装时手动执行：\n" + manual_install(key)
                      + "\n\n" + out[-2000:]}


def _stunnel_user() -> str:
    """stunnel 降权用户：Debian 系为 stunnel4，其余发行版多为 stunnel。"""
    for name in ("stunnel4", "stunnel"):
        try:
            pwd.getpwnam(name)
            return name
        except KeyError:
            continue
    return ""


def _san_list(extra_sans: list[str] | None) -> list[str]:
    """证书 SAN：本机回环 + 全部本机 IP + 用户追加的域名/IP。"""
    items = ["IP:127.0.0.1", "DNS:localhost"]
    for ip in local_ips():
        items.append(f"IP:{ip}")
    for raw in extra_sans or []:
        s = str(raw).strip()
        if not s:
            continue
        try:
            ipaddress.ip_address(s)
            items.append(f"IP:{s}")
        except ValueError:
            items.append(f"DNS:{s}")
    seen: set[str] = set()
    out: list[str] = []
    for it in items:
        if it not in seen:
            seen.add(it)
            out.append(it)
    return out


def _validate(payload: dict) -> tuple[bool, str, dict]:
    """校验端口 / 监听地址 / 额外证书域名。"""
    try:
        port = int(payload.get("port", 0))
    except (TypeError, ValueError):
        return False, "端口必须是数字", {}
    if not 1 <= port <= 65535:
        return False, "端口需在 1-65535 之间", {}
    bind = str(payload.get("bind") or "0.0.0.0").strip() or "0.0.0.0"
    if bind != "0.0.0.0":
        try:
            ipaddress.ip_address(bind)
        except ValueError:
            return False, "监听地址需为 0.0.0.0 或本机 IP", {}
        if bind not in local_ips():
            return False, f"监听地址 {bind} 不是本机 IP", {}
    sans: list[str] = []
    for raw in payload.get("extra_sans") or []:
        s = str(raw).strip().rstrip(".")
        if not s:
            continue
        if len(s) > 253 or not _SAN_RE.match(s):
            return False, f"证书域名不合法：{s}", {}
        if s not in sans:
            sans.append(s)
    return True, "", {"port": port, "bind": bind, "extra_sans": sans}


def _ensure_ca() -> tuple[bool, str]:
    """生成自签 CA（只生成一次）。

    续签逻辑：换证书域名时只重签 server.crt，CA 不变，
    客户端已导入的根证书继续有效，不需要重新导入。
    """
    if CA_CERT.exists() and CA_KEY.exists():
        return True, ""
    rc, out = run_cmd([
        "openssl", "req", "-new", "-x509", "-days", str(CERT_DAYS), "-nodes",
        "-newkey", "rsa:2048",
        "-keyout", str(CA_KEY), "-out", str(CA_CERT),
        "-subj", "/C=CN/ST=Local/L=Local/O=Clashaux/CN=clashaux-proxy CA",
        "-addext", "basicConstraints=critical,CA:TRUE",
        "-addext", "keyUsage=critical,keyCertSign,cRLSign",
    ], timeout=120)
    if rc != 0 or not CA_CERT.exists() or not CA_KEY.exists():
        return False, out[-2000:]
    try:
        os.chmod(CA_KEY, 0o600)
    except OSError:
        pass
    return True, ""


def generate_cert(extra_sans: list[str] | None = None) -> dict:
    """生成 CA 签发的服务端证书（server.crt/key 分离 + fullchain 合并）。"""
    if err := require_root():
        return {"ok": False, "error": err}
    if not shutil.which("openssl"):
        return {"ok": False, "error": "未找到 openssl，请先用系统包管理器安装 openssl"}
    try:
        CERT_DIR.mkdir(parents=True, exist_ok=True)
        os.chmod(CERT_DIR, 0o700)
    except OSError as e:
        return {"ok": False, "error": f"创建证书目录失败: {e}"}
    ok, ca_out = _ensure_ca()
    if not ok:
        return {"ok": False, "error": "openssl 生成 CA 失败", "detail": ca_out}
    sans = _san_list(extra_sans)
    csr = CERT_DIR / "server.csr"
    ext = CERT_DIR / "server.ext"
    # CA:FALSE + serverAuth EKU：Windows schannel / Chrome 校验 HTTPS 代理证书时必需
    ext.write_text(
        "basicConstraints=critical,CA:FALSE\n"
        "keyUsage=critical,digitalSignature,keyEncipherment\n"
        "extendedKeyUsage=serverAuth\n"
        "subjectAltName=" + ",".join(sans) + "\n",
        encoding="utf-8",
    )
    rc, out = run_cmd([
        "openssl", "req", "-new", "-nodes", "-newkey", "rsa:2048",
        "-keyout", str(KEY_FILE), "-out", str(csr),
        "-subj", "/C=CN/ST=Local/L=Local/O=Clashaux/CN=clashaux-proxy",
    ], timeout=120)
    if rc == 0:
        rc, out = run_cmd([
            "openssl", "x509", "-req", "-in", str(csr),
            "-CA", str(CA_CERT), "-CAkey", str(CA_KEY), "-CAcreateserial",
            "-days", str(CERT_DAYS), "-sha256",
            "-extfile", str(ext), "-out", str(CERT_FILE),
        ], timeout=120)
    for p in (csr, ext):
        try:
            p.unlink()
        except OSError:
            pass
    if rc != 0 or not CERT_FILE.exists() or not KEY_FILE.exists():
        return {"ok": False, "error": "openssl 生成证书失败", "detail": out[-2000:]}
    try:
        CHAIN_FILE.write_text(
            CERT_FILE.read_text(encoding="utf-8") + KEY_FILE.read_text(encoding="utf-8"),
            encoding="utf-8",
        )
        for p in (KEY_FILE, CHAIN_FILE):
            os.chmod(p, 0o600)
    except OSError as e:
        return {"ok": False, "error": f"写入证书失败: {e}"}
    # 清理旧版单证书文件（cert.pem/key.pem），避免与 CA+服务端证书混淆
    for legacy in (CERT_DIR / "cert.pem", CERT_DIR / "key.pem"):
        try:
            legacy.unlink()
        except OSError:
            pass
    info = cert_info()
    cfg = load()
    cfg.update(cert_created_at=_now(),
               cert_fingerprint=info.get("fingerprint", ""),
               updated_at=_now())
    save(cfg)
    return {"ok": True, "message": "证书已生成", "cert": info}


def cert_info() -> dict:
    """读取证书信息（subject / 到期 / 指纹 / SAN）。"""
    if not CERT_FILE.exists():
        return {"exists": False}
    _, subj = run_cmd(["openssl", "x509", "-in", str(CERT_FILE), "-noout",
                       "-subject"], timeout=10, silent=True)
    _, end = run_cmd(["openssl", "x509", "-in", str(CERT_FILE), "-noout",
                      "-enddate"], timeout=10, silent=True)
    _, fp = run_cmd(["openssl", "x509", "-in", str(CERT_FILE), "-noout",
                     "-fingerprint", "-sha256"], timeout=10, silent=True)
    _, ext = run_cmd(["openssl", "x509", "-in", str(CERT_FILE), "-noout",
                      "-ext", "subjectAltName"], timeout=10, silent=True)

    not_after, days = "", 0
    m = re.search(r"notAfter=(.+)", end)
    if m:
        raw = m.group(1).strip()
        try:
            dt = datetime.strptime(raw, "%b %d %H:%M:%S %Y %Z")
            not_after = dt.strftime("%Y-%m-%d")
            days = max(0, (dt - datetime.utcnow()).days)
        except ValueError:
            not_after = raw
    fingerprint = ""
    m = re.search(r"Fingerprint=([0-9A-Fa-f:]+)", fp)
    if m:
        fingerprint = m.group(1).upper()
    short = ":".join(fingerprint.split(":")[:8]) if fingerprint else ""

    sans: list[str] = []
    for line in ext.splitlines():
        line = line.strip()
        if line.lower().startswith(("dns:", "ip address:", "ip:")):
            sans.extend(x.strip() for x in line.split(",") if x.strip())
    return {
        "exists": True,
        "subject": subj.replace("subject=", "").strip(),
        "not_after": not_after,
        "days_left": days,
        "fingerprint": fingerprint,
        "fingerprint_short": short,
        "sans": sans,
    }


def render_conf(cfg: dict, backend: str) -> str:
    """渲染 stunnel 配置（服务端模式，不加 client = yes）。"""
    lines = [
        "; clashaux 生成，请勿手工修改（面板「保存并应用」会覆盖）",
        "; foreground = yes 与 systemd Type=simple 配套，否则 stunnel 会自行转入后台",
        "foreground = yes",
        f"pid = /run/{UNIT_NAME}.pid",
        "debug = 4",
        "",
        "[https-proxy]",
        f"accept  = {cfg['bind']}:{cfg['port']}",
        f"connect = {backend}",
        f"cert    = {CHAIN_FILE}",
        "TIMEOUTclose = 0",
    ]
    user = _stunnel_user()
    if user:
        lines += [f"setuid  = {user}", f"setgid  = {user}"]
    return "\n".join(lines) + "\n"


def render_unit(bin_path: str) -> str:
    return f"""[Unit]
Description=clashaux HTTPS proxy frontend (stunnel -> mihomo mixed-port)
After=network.target mihomo.service
Wants=mihomo.service

[Service]
Type=simple
ExecStart={bin_path} {CONF_FILE}
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
"""


def service_status() -> dict:
    """读取系统单元状态（只读，无需 root）。"""
    args = ["systemctl", "show", UNIT_NAME, "--no-pager"]
    args += ["--property=ActiveState", "--property=UnitFileState",
             "--property=ActiveEnterTimestamp"]
    _, out = run_cmd(args, silent=True)
    data: dict[str, str] = {}
    for line in out.splitlines():
        k, _, v = line.partition("=")
        data[k] = v
    since = data.get("ActiveEnterTimestamp", "")
    m = re.search(r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}", since)
    return {
        "active": data.get("ActiveState", "unknown"),
        "enabled": data.get("UnitFileState", ""),
        "since": m.group(0) if m else since,
    }


def listening(port: int) -> dict:
    """检查端口是否处于监听状态（ss 优先，失败回落 socket 连接探测）。"""
    _, out = run_cmd(["ss", "-tlnH"], silent=True)
    for line in out.splitlines():
        parts = line.split()
        if len(parts) >= 4 and parts[3].endswith(f":{port}"):
            return {"listening": True, "raw": parts[3]}
    try:
        with socket.create_connection(("127.0.0.1", port), 0.5):
            return {"listening": True, "raw": f"127.0.0.1:{port}"}
    except OSError:
        return {"listening": False, "raw": ""}


def probe(port: int, timeout: float = 5.0) -> tuple[bool, str]:
    """TLS 握手 + 经代理 CONNECT 自检，不依赖外网。"""
    if not CERT_FILE.exists():
        return False, "证书不存在"
    # 优先用 CA 校验证书链；旧版单证书（无 CA）时回退服务端证书
    trust = CA_CERT if CA_CERT.exists() else CERT_FILE
    ctx = ssl.create_default_context(cafile=str(trust))
    ctx.check_hostname = False
    try:
        with socket.create_connection(("127.0.0.1", port), timeout) as raw:
            with ctx.wrap_socket(raw) as tls:
                tls.sendall(b"CONNECT example.com:443 HTTP/1.1\r\n"
                            b"Host: example.com:443\r\n\r\n")
                line = tls.recv(256).decode("latin-1", "replace").splitlines()[0]
        return ("200" in line), line
    except (OSError, ssl.SSLError) as e:
        return False, f"{type(e).__name__}: {e}"


def _conf_backend() -> str:
    try:
        text = CONF_FILE.read_text(encoding="utf-8")
    except OSError:
        return ""
    m = re.search(r"^connect\s*=\s*(\S+)", text, re.M)
    return m.group(1) if m else ""


def _journal_tail(n: int = 20) -> str:
    _, out = run_cmd(["journalctl", "-u", UNIT_NAME, "-n", str(n),
                      "--no-pager", "-o", "cat"], timeout=10, silent=True)
    return out


def _restore(conf_backup: dict, cert_backup: dict, existed: dict) -> None:
    """还原到 apply 前的配置与证书。"""
    for path, text in {**conf_backup, **cert_backup}.items():
        try:
            atomic_write(path, text)
            if path in (KEY_FILE, CHAIN_FILE):
                os.chmod(path, 0o600)
        except OSError:
            logger.warning("回滚文件失败: %s", path, exc_info=True)
    for path, existed_before in existed.items():
        if not existed_before:
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass


def apply(payload: dict) -> dict:
    """保存并应用：证书补齐 -> 写文件 -> 启用/重启 -> 探活（失败回滚）。"""
    if err := require_root():
        return {"ok": False, "error": err}
    info = pkg_info()
    if not info["installed"]:
        return {"ok": False, "need_pkg": True,
                "error": "未安装 stunnel，请先点击「安装」"}
    ok, msg, v = _validate(payload)
    if not ok:
        return {"ok": False, "error": msg}
    cfg = load()
    port = v["port"]
    if port != int(cfg.get("port") or 0):
        s = socket.socket()
        try:
            s.bind((v["bind"], port))
        except OSError:
            return {"ok": False, "error": f"端口 {port} 已被占用"}
        finally:
            s.close()

    need_cert = (not CERT_FILE.exists() or not KEY_FILE.exists()
                 or not CHAIN_FILE.exists()
                 or not CA_CERT.exists() or not CA_KEY.exists()
                 or sorted(v["extra_sans"]) != sorted(cfg.get("extra_sans") or []))
    if need_cert:
        r = generate_cert(v["extra_sans"])
        if not r.get("ok"):
            return r

    conf_backup = {p: p.read_text(encoding="utf-8")
                   for p in (CONF_FILE, UNIT_FILE) if p.exists()}
    cert_backup = {p: p.read_text(encoding="utf-8")
                   for p in (CERT_FILE, KEY_FILE, CHAIN_FILE,
                             CA_CERT, CA_KEY) if p.exists()}
    existed = {p: p.exists() for p in (CONF_FILE, UNIT_FILE,
                                       CERT_FILE, KEY_FILE, CHAIN_FILE,
                                       CA_CERT, CA_KEY)}
    try:
        CONF_DIR.mkdir(parents=True, exist_ok=True)
        atomic_write(CONF_FILE, render_conf(v, backend_target()))
        unit_text = render_unit(info["bin"])
        if not UNIT_FILE.exists() or UNIT_FILE.read_text(encoding="utf-8") != unit_text:
            atomic_write(UNIT_FILE, unit_text)
    except OSError as e:
        return {"ok": False, "error": f"写入配置失败: {e}"}

    run_cmd(["systemctl", "daemon-reload"], silent=True)
    _, out_enable = run_cmd(["systemctl", "enable", UNIT_NAME], timeout=60, silent=True)
    _, out_start = run_cmd(["systemctl", "restart", UNIT_NAME], timeout=60, silent=True)
    time.sleep(1.0)
    ok_probe, probe_msg = probe(port)
    if not ok_probe:
        _restore(conf_backup, cert_backup, existed)
        run_cmd(["systemctl", "daemon-reload"], silent=True)
        run_cmd(["systemctl", "restart", UNIT_NAME], timeout=60, silent=True)
        detail = "\n".join(x for x in (out_enable, out_start, probe_msg,
                                       _journal_tail()) if x)
        return {"ok": False, "error": "HTTPS 代理启动失败，已回滚到上一版配置",
                "detail": detail[-3000:]}

    cfg.update(v)
    cfg["enabled"] = True
    cfg["updated_at"] = _now()
    save(cfg)
    return {"ok": True, "message": f"HTTPS 代理已启用（https://本机:{port}）",
            "status": status()}


def set_enabled(enabled: bool) -> dict:
    """停用：保留配置与证书，仅 disable --now。"""
    if err := require_root():
        return {"ok": False, "error": err}
    if enabled:
        return apply({**load(), "enabled": True})
    run_cmd(["systemctl", "disable", "--now", UNIT_NAME], timeout=60, silent=True)
    cfg = load()
    cfg["enabled"] = False
    cfg["updated_at"] = _now()
    save(cfg)
    return {"ok": True, "message": "HTTPS 代理已停用（配置与证书保留）",
            "status": status()}


def action(name: str) -> dict:
    if name not in _ACTIONS:
        return {"ok": False, "error": f"不支持的操作: {name}"}
    if err := require_root():
        return {"ok": False, "error": err}
    rc, out = run_cmd(["systemctl", name, UNIT_NAME], timeout=60)
    return {"ok": rc == 0, "message": out or "成功", "status": status()}


def regenerate_cert(extra_sans: list[str] | None = None) -> dict:
    """重新生成证书；服务在运行时重启使其生效。"""
    if err := require_root():
        return {"ok": False, "error": err}
    cfg = load()
    ok, msg, v = _validate({
        "port": cfg.get("port") or DEFAULT_PORT,
        "bind": cfg.get("bind") or "0.0.0.0",
        "extra_sans": extra_sans if extra_sans is not None
                      else (cfg.get("extra_sans") or []),
    })
    if not ok:
        return {"ok": False, "error": msg}
    r = generate_cert(v["extra_sans"])
    if not r.get("ok"):
        return r
    cfg.update(extra_sans=v["extra_sans"], updated_at=_now())
    save(cfg)
    if cfg.get("enabled") and UNIT_FILE.exists():
        run_cmd(["systemctl", "restart", UNIT_NAME], timeout=60, silent=True)
        time.sleep(1.0)
        ok_probe, probe_msg = probe(int(v["port"]))
        if not ok_probe:
            return {"ok": False, "error": "证书已重新生成，但服务探活失败",
                    "detail": probe_msg}
    short = (r.get("cert") or {}).get("fingerprint_short", "")
    return {"ok": True, "message": f"证书已重新生成（{short}）",
            "cert": r.get("cert", {}), "status": status()}


def remove() -> dict:
    """完全移除：停服务、删单元/配置/证书。"""
    if err := require_root():
        return {"ok": False, "error": err}
    run_cmd(["systemctl", "disable", "--now", UNIT_NAME], timeout=60, silent=True)
    try:
        UNIT_FILE.unlink(missing_ok=True)
    except OSError as e:
        return {"ok": False, "error": f"删除单元失败: {e}"}
    shutil.rmtree(CONF_DIR, ignore_errors=True)
    run_cmd(["systemctl", "daemon-reload"], silent=True)
    cfg = _defaults()
    cfg["updated_at"] = _now()
    save(cfg)
    return {"ok": True, "message": "HTTPS 代理已完全移除（stunnel4 包未卸载）"}


def sync_backend() -> dict:
    """mixed-port 变化后同步 stunnel 的 connect 目标。"""
    cfg = load()
    if not cfg.get("enabled"):
        return {"ok": True, "skipped": True}
    target = backend_target()
    if _conf_backend() == target:
        return {"ok": True, "skipped": True}
    return apply({**cfg, "enabled": True})


def boot_check() -> dict:
    """启动自检：单元缺失只告警；后端端口变化时自动同步。"""
    cfg = load()
    if not cfg.get("enabled"):
        return {"ok": True, "warning": ""}
    if not pkg_info()["installed"]:
        return {"ok": False, "warning": "已启用但 stunnel 未安装，功能不可用"}
    if not UNIT_FILE.exists():
        return {"ok": False,
                "warning": f"已启用但 systemd 单元缺失（{UNIT_FILE}）"}
    try:
        r = sync_backend()
    except OSError as e:
        return {"ok": False, "warning": f"后端端口同步失败: {e}"}
    if not r.get("ok"):
        return {"ok": False, "warning": r.get("error", "启动自检失败")}
    return {"ok": True, "warning": ""}


def cert_file() -> Path | None:
    """下载给客户端导入的是 CA 证书（根），不是服务端证书。"""
    if CA_CERT.exists():
        return CA_CERT
    return CERT_FILE if CERT_FILE.exists() else None


def flclash_template() -> str:
    """生成 FlClash（mihomo）客户端配置，默认值随面板参数变化。

    server=本机首个 IP、port=当前监听端口、家里网段=本机 IP 所在 /24；
    其余本机 IP（如蒲公英虚拟地址）生成 /32 规则。
    用户通常只需把 server 改成实际入口（远程时为映射地址）即可导入使用。
    """
    cfg = load()
    port = int(cfg.get("port") or DEFAULT_PORT)
    ips = local_ips()
    host = ips[0] if ips else "127.0.0.1"
    try:
        home_net = str(ipaddress.ip_network(f"{host}/24", strict=False))
    except ValueError:
        home_net = "192.168.1.0/24"
    extra = "".join(f"  - IP-CIDR,{ip}/32,家里HTTPS,no-resolve\n" for ip in ips[1:])
    return f"""# FlClash（mihomo 内核）配置：远程访问家里网络
# 由 clashaux 面板按当前参数生成，可直接导入；
# 远程使用时把 server 改为实际入口地址（与电脑 Zero Omega 相同的映射地址/域名）。
# DNS 使用 DoH（加密），远端路由器看不到具体查询的域名。
mixed-port: 7890
allow-lan: false
mode: rule
log-level: warning
ipv6: false

dns:
  enable: true
  ipv6: false
  # 仅用于引导解析 DoH 服务器自身的域名
  default-nameserver:
    - 223.5.5.5
  nameserver:
    - https://doh.pub/dns-query
    - https://dns.alidns.com/dns-query

proxies:
  - name: 家里HTTPS
    type: http
    server: {host}   # 入口地址：同局域网用本机 IP；远程改为映射地址
    port: {port}
    tls: true                 # HTTP over TLS，对应 stunnel 那一层
    skip-cert-verify: true    # 自签证书跳过校验，流量仍加密，免装 CA

proxy-groups:
  - name: 出口
    type: select
    proxies:
      - 家里HTTPS
      - DIRECT

rules:
  # 家里内网走代理（面板地址也包含在内）
  - IP-CIDR,{home_net},家里HTTPS,no-resolve
{extra}  # 其余私网直连（手机当前所在局域网不受影响）
  - IP-CIDR,192.168.0.0/16,DIRECT,no-resolve
  - IP-CIDR,10.0.0.0/8,DIRECT,no-resolve
  - IP-CIDR,127.0.0.0/8,DIRECT,no-resolve
  # 默认其他流量也走家里出口；只想访问内网、上网仍直连的话改为 MATCH,DIRECT
  - MATCH,家里HTTPS
"""


def status() -> dict:
    """汇总状态给前端：依赖 / 服务 / 配置 / 证书 / 监听 / 代理地址。"""
    cfg = load()
    port = int(cfg.get("port") or DEFAULT_PORT)
    ips = local_ips()
    host = ips[0] if ips else "127.0.0.1"
    return {
        "ok": True,
        "pkg": pkg_info(),
        "service": service_status(),
        "config": {**cfg, "backend": backend_target()},
        "cert": cert_info(),
        "listen": listening(port),
        "lan_ips": ips,
        "proxy_url": f"https://{host}:{port}" if cfg.get("enabled") else "",
        "error": "",
    }
