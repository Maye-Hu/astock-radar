"""应用配置管理：读取 .env 并支持从 SQLite 运行时覆盖 AI 配置。"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent.parent
ENV_PATH = BASE_DIR / ".env"

if ENV_PATH.exists():
    load_dotenv(dotenv_path=ENV_PATH, override=False)
else:
    example_path = BASE_DIR / ".env.example"
    if example_path.exists():
        load_dotenv(dotenv_path=example_path, override=False)

DATA_DIR = BASE_DIR / "data"
LOG_DIR = BASE_DIR / "logs"
DATA_DIR.mkdir(parents=True, exist_ok=True)
LOG_DIR.mkdir(parents=True, exist_ok=True)


def _resolve_db_path() -> Path:
    raw = os.getenv("DB_PATH", "data/radar.db")
    p = Path(raw)
    if not p.is_absolute():
        p = BASE_DIR / p
    p.parent.mkdir(parents=True, exist_ok=True)
    return p


@dataclass(frozen=True)
class AppConfig:
    host: str = os.getenv("APP_HOST", "127.0.0.1")
    port: int = int(os.getenv("APP_PORT", "8765"))
    db_path: Path = _resolve_db_path()
    fetch_direct: bool = os.getenv("FETCH_DIRECT", "true").lower() in ("1", "true", "yes")
    request_timeout_sec: float = float(os.getenv("REQUEST_TIMEOUT_SEC", "15"))
    default_llm_base_url: str = os.getenv("LLM_BASE_URL", "https://ark.cn-beijing.volces.com/api/v3").rstrip("/")
    default_llm_api_key: str = os.getenv("LLM_API_KEY", "").strip()
    default_llm_model: str = os.getenv("LLM_MODEL", "deepseek-v4-1-flash").strip()

    # ── 时间维度估值 ──
    # 机会成本门槛：中性锚按该年化收益折现后才算「时间调整后安全边际」
    hurdle_rate_pct: float = float(os.getenv("HURDLE_RATE_PCT", "12"))

    # ── PDF 全文精读分级门槛（安全边际越高 → 读得越深） ──
    deep_read_margin_floor: float = float(os.getenv("DEEP_READ_MARGIN_FLOOR", "20"))
    deep_read_margin_standard: float = float(os.getenv("DEEP_READ_MARGIN_STANDARD", "30"))
    deep_read_margin_full: float = float(os.getenv("DEEP_READ_MARGIN_FULL", "40"))
    deep_read_max_chars_light: int = int(os.getenv("DEEP_READ_MAX_CHARS_LIGHT", "6000"))
    deep_read_max_chars_standard: int = int(os.getenv("DEEP_READ_MAX_CHARS_STANDARD", "14000"))
    deep_read_max_chars_full: int = int(os.getenv("DEEP_READ_MAX_CHARS_FULL", "30000"))
    deep_read_max_pages_light: int = int(os.getenv("DEEP_READ_MAX_PAGES_LIGHT", "18"))
    deep_read_max_pages_standard: int = int(os.getenv("DEEP_READ_MAX_PAGES_STANDARD", "45"))
    deep_read_max_pages_full: int = int(os.getenv("DEEP_READ_MAX_PAGES_FULL", "120"))
    # 兑现周期超过该年数时，必须读全文核实（估值再便宜也可能几年都到不了）
    deep_read_force_years: float = float(os.getenv("DEEP_READ_FORCE_YEARS", "3"))
    # 单轮/单日精读预算，控制 Token 与带宽
    deep_read_batch_limit: int = int(os.getenv("DEEP_READ_BATCH_LIMIT", "8"))
    deep_read_daily_budget: int = int(os.getenv("DEEP_READ_DAILY_BUDGET", "20"))
    # 强制读全文所需的最短冷却期（天），避免同一标的反复抓 PDF
    deep_read_cooldown_days: int = int(os.getenv("DEEP_READ_COOLDOWN_DAYS", "5"))

    # ── 新闻/研报多源抓取 ──
    news_window_hours: int = int(os.getenv("NEWS_WINDOW_HOURS", "72"))
    news_backfill_days: int = int(os.getenv("NEWS_BACKFILL_DAYS", "7"))
    enable_slow_sources: bool = os.getenv("ENABLE_SLOW_SOURCES", "true").lower() in ("1", "true", "yes")
    research_lookback_days: int = int(os.getenv("RESEARCH_LOOKBACK_DAYS", "14"))
    notice_keyword_filters: str = os.getenv(
        "NOTICE_KEYWORD_FILTERS",
        "中标,中选,成交,合同,订单,采购,框架协议,战略合作,募投,扩产,产能,涨价,提价,减持,增持,回购,业绩预告,业绩快报",
    )

    # ── 对外访问（局域网 / 公网共享） ──
    # 填了用户名+密码就启用 HTTP Basic 认证，整站（含 API）都要先登录
    web_auth_user: str = os.getenv("WEB_AUTH_USER", "").strip()
    web_auth_pass: str = os.getenv("WEB_AUTH_PASS", "").strip()
    # true = 本机访问也要登录（走公网隧道时必须开）；false = 本机免登录，仅外部 IP 需要
    web_auth_all: bool = os.getenv("WEB_AUTH_ALL", "false").lower() in ("1", "true", "yes")
    # 是否允许跨域（把前端嵌到别的站点时才需要）
    allow_cors: bool = os.getenv("ALLOW_CORS", "false").lower() in ("1", "true", "yes")
    # 只读模式：禁止任何会触发抓取/写库的 POST（分享给别人看时建议开启）
    readonly_mode: bool = os.getenv("READONLY_MODE", "false").lower() in ("1", "true", "yes")


CONFIG = AppConfig()
