"""采集公共工具：代码格式转换、直连上下文、安全数值解析与去重哈希。"""

from __future__ import annotations

import hashlib
import os
import re
from contextlib import contextmanager
from typing import Any, Iterator

from app.config import CONFIG

_PROXY_KEYS = ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy", "ALL_PROXY", "all_proxy")


def normalize_symbol(raw: str) -> str:
    """提取标准 6 位数字 A 股代码。"""
    digits = re.sub(r"\D", "", raw or "")
    if len(digits) == 6:
        return digits
    raise ValueError(f"无效的 A 股代码: {raw!r}")


def to_baostock_code(symbol: str) -> str:
    s = normalize_symbol(symbol)
    if s.startswith(("6", "9")):
        return f"sh.{s}"
    if s.startswith(("0", "3", "2")):
        return f"sz.{s}"
    return f"bj.{s}"


def to_em_symbol(symbol: str) -> str:
    s = normalize_symbol(symbol)
    if s.startswith(("6", "9")):
        return f"{s}.SH"
    if s.startswith(("0", "3", "2")):
        return f"{s}.SZ"
    return f"{s}.BJ"


def safe_float(val: Any, default: float | None = None) -> float | None:
    if val is None:
        return default
    if isinstance(val, (int, float)):
        if val != val:  # NaN check
            return default
        return float(val)
    text = str(val).strip().replace(",", "").replace("%", "")
    if text in ("", "-", "--", "nan", "NaN", "None", "null"):
        return default
    try:
        num = float(text)
        return default if num != num else num
    except ValueError:
        return default


def make_content_hash(*parts: str) -> str:
    raw = "|".join((p or "").strip() for p in parts)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]


@contextmanager
def direct_network_if_configured() -> Iterator[None]:
    """当 FETCH_DIRECT=true 时临时屏蔽代理环境变量，避免本机代理桥干扰国内数据源与 BaoStock socket。"""
    if not CONFIG.fetch_direct:
        yield
        return
    saved = {k: os.environ.pop(k) for k in _PROXY_KEYS if k in os.environ}
    try:
        yield
    finally:
        os.environ.update(saved)
