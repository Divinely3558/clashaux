"""age 加密配置导入：用 mihomo 自带的 age 子命令解密上传文件。

私钥只用于本次解密，不落盘、不写日志、不保存；解密后的明文交给
core.config 的常规「校验 → 备份 → 写入」流程，由调用方负责重载。
"""
import tempfile
from pathlib import Path

from core import mihomo
from core.utils import run_cmd


class AgeDecryptError(Exception):
    """解密失败（密钥格式、mihomo 缺失、文件损坏等）。"""


def decrypt(secret_key: str, raw: bytes, filename: str = "") -> str:
    """解密 age 密文，返回明文字符串。"""
    key = (secret_key or "").strip()
    if not key:
        raise AgeDecryptError("请填写 age 私钥")
    if not key.startswith("AGE-SECRET-KEY-"):
        raise AgeDecryptError("age 私钥需以 AGE-SECRET-KEY- 开头")
    mihomo_bin = mihomo.detect_bin()
    if not mihomo_bin:
        raise AgeDecryptError("未检测到 mihomo，无法解密（依赖 mihomo age decrypt）")
    if not raw:
        raise AgeDecryptError("文件为空")
    with tempfile.TemporaryDirectory(prefix="clashaux-age-") as tmp:
        src = Path(tmp) / (Path(filename).name or "config.age")
        dst = Path(tmp) / "config.yaml"
        src.write_bytes(raw)
        rc, out = run_cmd(
            [mihomo_bin, "age", "decrypt", key, str(src), str(dst)],
            timeout=30, silent=True,
        )
        if rc != 0 or not dst.exists():
            # mihomo age 子命令失败时会 panic，去掉前缀只留原因
            tail = (out or "").strip().splitlines()[0].removeprefix("panic: ").strip()
            raise AgeDecryptError(f"解密失败：{tail or '私钥不匹配或文件已损坏'}")
        try:
            return dst.read_text(encoding="utf-8")
        except UnicodeDecodeError as e:
            raise AgeDecryptError("解密结果不是 UTF-8 文本，可能不是配置文件") from e
