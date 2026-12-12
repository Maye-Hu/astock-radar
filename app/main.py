"""FastAPI Web 服务与看板 API。"""

from __future__ import annotations

import base64
import json
import math
import os
import re
import secrets
import threading
from contextlib import asynccontextmanager
from datetime import date, datetime
from pathlib import Path
from typing import Any

from fastapi import BackgroundTasks, FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from app.ai.analyzer import (
    analyze_high_margin_pdf,
    decide_deep_read,
    summarize_stock_ai_signal,
    test_llm_connection,
)
from app.ai.explain import explain_stock
from app.ai.mda_analyzer import analyze_mda_text
from app.config import CONFIG
from app.db import (
    count_deep_reads_today,
    count_stale_stocks_for_date,
    delete_position,
    get_conn,
    get_portfolio_cash,
    list_positions,
    set_portfolio_cash,
    upsert_position,
    get_llm_settings,
    init_db,
    list_sector_cycles,
    list_sectors,
    list_source_stats,
    list_stocks,
    list_valuation_daily,
    recent_closes,
    seed_daily_from_latest,
    latest_trade_date,
    set_setting,
    upsert_sector,
    upsert_stock,
    valuation_daily_coverage,
    valuation_daily_dates,
    valuation_daily_reliable_dates,
    valuation_daily_series,
)
from app.engine.compare import build_sector_comparison
from app.engine.conclusion import build_conclusion_card, context_from_bundle
from app.engine.cycle import SectorRegime
from app.engine.dupont import compute_dupont
from app.engine.market_calendar import describe_market_status
from app.engine.methods import analyze_methods, compute_interactive_dcf
from app.engine.portfolio import build_portfolio
from app.engine.portfolio_metrics import compute_portfolio_diagnostics, normalize_weights
from app.engine.portfolio_optimizer import (
    estimate_covariance,
    optimize_risk_parity,
    run_portfolio_optimization,
)
from app.engine.rank import attach_rank
from app.engine.risk import assess_stock_risk
from app.engine.stress_testing import run_stress_tests
from app.engine.valuation import compute_valuation
from app.engine.valuation_bands import compute_valuation_bands
from app.fetchers.asset_data import fetch_aligned_prices
from app.fetchers.market_data import (
    fetch_baostock_bars,
    fetch_financial_snapshots,
    list_baostock_industries,
    save_bars_and_financials,
)
from app.fetchers.sources import rematch_news_pool, run_news_sources, source_health_report
from app.fetchers.common import normalize_symbol
from app.fetchers.screener import infer_template, make_sector_id, screen_by_keyword
from app.pipeline import (
    _load_bars,
    _load_financials,
    _save_valuation,
    recompute_sector_valuations,
    sync_all_active,
    sync_single_stock,
)
from app.universe import seed_presets_if_empty

STATIC_DIR = Path(__file__).resolve().parent / "static"
_SYNC_LOCK = threading.Lock()
_SYNC_RUNNING = False


@asynccontextmanager
async def lifespan(_: FastAPI):
    init_db()
    seed_presets_if_empty()
    # 业绩报表快照预热：只读磁盘，缺了才联网补，全程后台线程，不拖慢启动
    try:
        from app.fetchers import report_snapshot

        if not any(p.exists() for p in report_snapshot.candidate_paths()):
            report_snapshot.refresh_async()
    except Exception:
        pass
    yield


app = FastAPI(title="A股基本面与公开信息估值雷达", version="1.0.0", lifespan=lifespan)
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


# ── 对外访问保护：HTTP Basic 认证 + 只读模式 ──
_AUTH_USER = CONFIG.web_auth_user
_AUTH_PASS = CONFIG.web_auth_pass
_AUTH_ON = bool(_AUTH_USER and _AUTH_PASS)
_LOCAL_HOSTS = {"127.0.0.1", "::1", "localhost", ""}
# 只读模式下仍放行的 POST：纯计算/只写缓存的只读动作
# preview 只读快照、不落库，演示模式下也必须能用，否则"先看看能选出谁"会报 403
_READONLY_POST_ALLOW = (
    "/simulate",
    "/explain/",
    "/dcf",
    "/mda-insight",
    "/api/stocks/quick-analyze",
    "/api/portfolio-lab/",
    "/api/settings/llm/test",
    "/api/sectors/preview",
    "/api/sectors/auto",
)


@app.middleware("http")
async def guard_public_access(request: Request, call_next):
    client_host = request.client.host if request.client else ""
    # 经过隧道/反代转发过来的请求一定带 CF-Connecting-IP / X-Forwarded-For，
    # 即使 TCP 来源是 127.0.0.1 也必须登录，避免公网入口绕过鉴权。
    proxied = bool(
        request.headers.get("cf-connecting-ip") or request.headers.get("x-forwarded-for")
    )
    if _AUTH_ON and (CONFIG.web_auth_all or proxied or client_host not in _LOCAL_HOSTS):
        header = request.headers.get("authorization", "")
        ok = False
        if header[:6].lower() == "basic ":
            try:
                raw = base64.b64decode(header[6:]).decode("utf-8", "ignore")
                user, _, pwd = raw.partition(":")
                ok = secrets.compare_digest(user, _AUTH_USER) and secrets.compare_digest(
                    pwd, _AUTH_PASS
                )
            except Exception:
                ok = False
        if not ok:
            return Response(
                status_code=401,
                headers={"WWW-Authenticate": 'Basic realm="valuation-radar", charset="UTF-8"'},
                content="需要登录后访问",
                media_type="text/plain; charset=utf-8",
            )
    if CONFIG.readonly_mode and request.method not in ("GET", "HEAD", "OPTIONS"):
        path = request.url.path
        if not any(path.endswith(suffix) or suffix in path for suffix in _READONLY_POST_ALLOW):
            return JSONResponse(
                status_code=403,
                content={"detail": "演示模式（READONLY_MODE=true）：抓取、重算与配置修改已关闭"},
            )
    return await call_next(request)


class AddStocksRequest(BaseModel):
    sector_id: str
    symbols_text: str = Field(..., min_length=1)
    sync_immediately: bool = False


class CreateSectorRequest(BaseModel):
    # id 允许留空：小白用户不需要知道什么叫"赛道英文 ID"，留空自动生成
    id: str = Field(default="", max_length=40)
    name: str = Field(..., min_length=1, max_length=60)
    valuation_template: str = Field(default="manufacturing_pe_dcf", pattern="^(manufacturing_pe_dcf|cyclical_pb_roe|growth_peg_ps)$")
    keywords: list[str] = Field(default_factory=list)
    description: str = ""


class SectorPreviewRequest(BaseModel):
    keyword: str = Field(..., min_length=1, max_length=30)
    pick: int = Field(default=6, ge=1, le=20)


class SectorAutoRequest(BaseModel):
    keyword: str = Field(..., min_length=1, max_length=30)
    pick: int = Field(default=6, ge=1, le=20)
    name: str = ""
    template: str = ""  # 留空则按关键词自动推断
    symbols: list[str] = Field(default_factory=list)  # 留空则用自动筛选结果
    sync: bool = True


class SimulateRequest(BaseModel):
    growth_pct: float | None = None
    discount_rate_pct: float | None = None
    pe_mult: float | None = None


class DcfRequest(BaseModel):
    growth_pct: float | None = None
    wacc_pct: float | None = None
    terminal_g_pct: float = 2.5


class MdaInsightRequest(BaseModel):
    text: str = ""
    use_mock: bool = False


class QuickAnalyzeRequest(BaseModel):
    symbol: str = Field(..., min_length=1)


class LLMSettingsRequest(BaseModel):
    base_url: str = Field(..., min_length=5)
    model: str = Field(..., min_length=1)
    api_key: str | None = None


def _mask_key(k: str) -> str:
    if not k:
        return ""
    if len(k) <= 8:
        return "*" * len(k)
    return f"{k[:4]}...{k[-4:]}"


def _run_full_sync_bg() -> None:
    global _SYNC_RUNNING
    if not _SYNC_LOCK.acquire(blocking=False):
        return
    _SYNC_RUNNING = True
    try:
        sync_all_active(trigger_type="manual")
    finally:
        _SYNC_RUNNING = False
        _SYNC_LOCK.release()


@app.get("/")
def serve_index():
    return FileResponse(str(STATIC_DIR / "index.html"))


@app.head("/")
def head_index():
    return Response(status_code=200)


_PROCESS_START = datetime.now()


@app.get("/api/version")
def get_version() -> dict[str, Any]:
    """线上版本指纹：用来确认「新部署」真的生效，而不是旧实例还在应答。

    Render 会把提交 SHA 注入 RENDER_GIT_COMMIT；本地跑则回落到空串。
    """
    return {
        "commit": os.environ.get("RENDER_GIT_COMMIT", "") or os.environ.get("GIT_COMMIT", ""),
        "service": os.environ.get("RENDER_SERVICE_NAME", ""),
        "started_at": _PROCESS_START.isoformat(timespec="seconds"),
        "pid": os.getpid(),
    }


@app.get("/api/overview")
def get_overview() -> dict[str, Any]:
    sectors = list_sectors()
    stocks = list_stocks(include_filtered=True)
    active = [s for s in stocks if s["status"] == "active"]
    filtered = [s for s in stocks if s["status"] != "active"]
    undervalued = [s for s in active if s.get("valuation_status") == "undervalued"]
    long_dated = [s for s in active if s.get("valuation_status") == "long_dated"]
    hype_flagged = [s for s in active if s.get("hype_warning")]
    deep_read_today = count_deep_reads_today()
    try:
        health = source_health_report()
    except Exception:
        health = {"sources": [], "by_kind": {}, "telegraph_operable": False, "telegraph_note": ""}

    with get_conn() as conn:
        last_run = conn.execute("SELECT * FROM sync_runs ORDER BY id DESC LIMIT 1").fetchone()
        events_24h = conn.execute(
            "SELECT COUNT(*) FROM public_events WHERE created_at >= datetime('now', '-1 day', 'localtime')"
        ).fetchone()[0]

    llm = get_llm_settings()
    return {
        "sectors": sectors,
        "kpis": {
            "active_count": len(active),
            "filtered_count": len(filtered),
            "undervalued_count": len(undervalued),
            "long_dated_count": len(long_dated),
            "hype_warning_count": len(hype_flagged),
            "deep_read_today": deep_read_today,
            "deep_read_budget": CONFIG.deep_read_daily_budget,
            "telegraph_operable": health.get("telegraph_operable"),
            "telegraph_note": health.get("telegraph_note"),
            "sparse_source_count": len(health.get("sparse_sources") or []),
            "recent_events_count": events_24h,
            "ai_enabled": bool(llm["api_key"]),
            "ai_model": llm["model"],
            "sync_running": _SYNC_RUNNING,
        },
        "last_run": dict(last_run) if last_run else None,
        "sector_cycles": list_sector_cycles(),
        "sources": health.get("sources") or [],
    }


STATUS_CN = {
    "undervalued": "低估·时间可兑现",
    "long_dated": "低估但兑现周期长",
    "fair": "合理",
    "overvalued": "高估",
}


@app.get("/api/stocks")
def api_list_stocks(sector_id: str | None = None, include_filtered: bool = False) -> list[dict[str, Any]]:
    rows = list_stocks(sector_id=sector_id or None, include_filtered=include_filtered)
    for row in rows:
        row["status_cn"] = STATUS_CN.get(row.get("valuation_status") or "fair", "")
        attach_rank(row)
    return rows


def _cycle_label_cn(stage: str | None) -> str:
    from app.engine.cycle import STAGE_LABELS

    return STAGE_LABELS.get(stage or "", "周期中性")


# --------------------------------------------------------------------------
# 今日速览：今日快照 + 与上一交易日的差异（前端 "今日" 视图）
# --------------------------------------------------------------------------
_PE_PCT_EPS = 0.5      # 估值分位变化 >= 0.5 个百分点才算"动了"
_MARGIN_EPS = 1.0      # 安全边际变化 >= 1 个百分点
_PRICE_EPS_PCT = 0.5   # 股价变化 >= 0.5%


def _fnum(v: Any) -> float | None:
    try:
        if v is None:
            return None
        return float(v)
    except (TypeError, ValueError):
        return None


def _delta(new: Any, old: Any) -> float | None:
    a, b = _fnum(new), _fnum(old)
    if a is None or b is None:
        return None
    return round(a - b, 2)


def _movement_label(d_pe: float | None, d_margin: float | None = None) -> str:
    """便宜 / 更贵：优先看估值分位变化；没有分位（合成对比）时退回看安全边际变化。
    安全边际变大 = 现价离目标价更远 = 更便宜。"""
    if d_pe is not None:
        if d_pe <= -_PE_PCT_EPS:
            return "更便宜"
        if d_pe >= _PE_PCT_EPS:
            return "更贵"
        return "持平"
    if d_margin is not None:
        if d_margin >= 0.5:
            return "更便宜"
        if d_margin <= -0.5:
            return "更贵"
        return "持平"
    return "无对比"


def _today_str() -> str:
    """今天的 ISO 日期（模块级，避免被 api_daily 的 date 参数遮蔽）。"""
    return date.today().isoformat()


_BACKFILL_LOCK = threading.Lock()
_BACKFILL_STATE: dict[str, Any] = {"done": False, "running": False, "days": 30}


def _ensure_daily_history(days: int = 30) -> None:
    """线上首次访问时补一段历史快照（后台线程，只跑一次）。

    Render 的库是独立的，新部署后 valuation_daily 只有当天一条，"近一月"就是空的。
    这里按日线回填最近 N 个交易日；已经有两日以上就直接跳过，不打扰正常刷新。
    """
    if _BACKFILL_STATE["done"] or _BACKFILL_STATE["running"]:
        return
    if not _BACKFILL_LOCK.acquire(blocking=False):
        return
    try:
        _BACKFILL_STATE["running"] = True
        if len(valuation_daily_dates(2)) >= 2:
            _BACKFILL_STATE["done"] = True
            return
        from app.backfill import backfill

        backfill(days)
        _BACKFILL_STATE["done"] = True
    except Exception:  # noqa: BLE001 - 回填失败不影响今日视图
        pass
    finally:
        _BACKFILL_STATE["running"] = False
        _BACKFILL_LOCK.release()


@app.get("/api/daily")
def api_daily(date: str | None = None, compare: str | None = None) -> dict[str, Any]:
    """今日估值快照 + 相对上一交易日的变化。

    - date：看哪一天，缺省最新；compare：跟哪天比，缺省上一个有快照的交易日。
    - 变化门槛：分位 0.5pp / 安全边际 1pp / 股价 0.5%，避免小数抖动刷屏。
    """
    dates = valuation_daily_reliable_dates(60)
    if not dates:
        # 新部署 / 首次访问：线上库没有历史快照，先用 valuations 的最新值兜一条当日快照，
        # 否则页面永远是空的，第二天起才能积累出真实对比。
        try:
            seed_daily_from_latest(latest_trade_date(_today_str()))
            dates = valuation_daily_reliable_dates(60)
        except Exception:  # noqa: BLE001 - 兜底失败就退回空态提示
            dates = []
    coverage = valuation_daily_coverage()
    # 只有一条快照 → 说明是新库，后台补最近 30 个交易日的历史（不阻塞本次请求）
    if len(valuation_daily_reliable_dates(2)) < 2:
        threading.Thread(target=_ensure_daily_history, daemon=True).start()
    if not dates:
        return {
            "today": None,
            "prev": None,
            "dates": [],
            "rows": [],
            "changes": [],
            "summary": {"total": 0},
            "coverage": coverage,
            "market_status": describe_market_status(None, None),
            "message": "还没有每日快照。先在「个股雷达」里同步一次或点重算，今天就会落第一条。",
        }

    today = date if date in dates else dates[0]
    prev = compare if (compare in dates and compare != today) else next(
        (d for d in dates if d < today), None
    )

    today_map = list_valuation_daily(today)
    prev_map = list_valuation_daily(prev) if prev else {}
    # 还没有历史快照时（第一次用），用"昨收价"合成一份对比：
    # 目标价与 EPS 假设不变，只把现价换成昨收价，口径与今天完全一致。
    closes = recent_closes() if not prev_map else {}
    synth_mode = not prev_map

    stock_meta = {s["symbol"]: s for s in list_stocks(include_filtered=True)}
    sector_meta = {s["id"]: s for s in list_sectors()}

    rows: list[dict[str, Any]] = []
    changes: list[dict[str, Any]] = []

    for sym, cur in today_map.items():
        meta = stock_meta.get(sym) or {}
        old = prev_map.get(sym) or {}
        prev_source = "snapshot" if old else ""

        if not old and synth_mode:
            cl = closes.get(sym) or {}
            p_last, p_prev = cl.get("last"), cl.get("prev")
            if p_last and p_prev and p_last > 0:
                ratio = p_prev / p_last
                neut = _fnum(cur.get("neut_price"))
                cur_pe = _fnum(cur.get("pe_ttm"))
                old = {
                    "price": p_prev,
                    "pe_ttm": round(cur_pe * ratio, 2) if cur_pe is not None else None,
                    "pe_pct": None,          # 分位不做合成，避免假精度
                    "margin_pct": (
                        round((neut - p_prev) / neut * 100, 2) if neut and neut > 0 else None
                    ),
                    "status": None,
                    "cons_price": cur.get("cons_price"),
                    "neut_price": cur.get("neut_price"),
                    "cycle_stage": cur.get("cycle_stage"),
                }
                prev_source = "synthetic"

        sector = sector_meta.get(meta.get("sector_id") or "") or {}

        d_pe = _delta(cur.get("pe_pct"), old.get("pe_pct"))
        d_margin = _delta(cur.get("margin_pct"), old.get("margin_pct"))
        d_price = _delta(cur.get("price"), old.get("price"))
        d_cons = _delta(cur.get("cons_price"), old.get("cons_price"))
        d_neut = _delta(cur.get("neut_price"), old.get("neut_price"))
        cur_price = _fnum(cur.get("price"))
        d_price_pct = (
            round(d_price / cur_price * 100, 2)
            if d_price is not None and cur_price
            else None
        )
        status_changed = (
            prev_source == "snapshot"
            and old.get("status") != cur.get("status")
        )

        row = {
            "symbol": sym,
            "name": meta.get("name") or sym,
            "sector_id": meta.get("sector_id") or "",
            "sector_name": sector.get("name") or "",
            "status": cur.get("status"),
            "status_cn": STATUS_CN.get(cur.get("status") or "fair", ""),
            "price": cur.get("price"),
            "pe_ttm": cur.get("pe_ttm"),
            "pb": cur.get("pb"),
            "pe_pct": cur.get("pe_pct"),
            "pb_pct": cur.get("pb_pct"),
            "margin_pct": cur.get("margin_pct"),
            "time_margin_pct": cur.get("time_margin_pct"),
            "cons_price": cur.get("cons_price"),
            "neut_price": cur.get("neut_price"),
            "opt_price": cur.get("opt_price"),
            "cycle_stage": cur.get("cycle_stage"),
            "cycle_label": _cycle_label_cn(cur.get("cycle_stage")),
            "has_prev": bool(prev_source),
            "prev_source": prev_source,
            "prev_price": old.get("price"),
            "prev_pe_ttm": old.get("pe_ttm"),
            "prev_pe_pct": old.get("pe_pct"),
            "prev_margin_pct": old.get("margin_pct"),
            "prev_status": old.get("status"),
            "d_pe_pct": d_pe,
            "d_margin_pct": d_margin,
            "d_price_pct": d_price_pct,
            "d_cons_pct": (
                round(d_cons / _fnum(old.get("cons_price")) * 100, 2)
                if d_cons is not None and _fnum(old.get("cons_price"))
                else None
            ),
            "d_neut_pct": (
                round(d_neut / _fnum(old.get("neut_price")) * 100, 2)
                if d_neut is not None and _fnum(old.get("neut_price"))
                else None
            ),
            "status_changed": status_changed,
            "movement": _movement_label(d_pe, d_margin),
        }
        rows.append(row)

        marks: list[dict[str, Any]] = []
        if d_pe is not None and abs(d_pe) >= _PE_PCT_EPS:
            marks.append({"field": "pe_pct", "label": "估值分位",
                          "from": old.get("pe_pct"), "to": cur.get("pe_pct"), "delta": d_pe})
        if d_margin is not None and abs(d_margin) >= _MARGIN_EPS:
            marks.append({"field": "margin_pct", "label": "安全边际",
                          "from": old.get("margin_pct"), "to": cur.get("margin_pct"), "delta": d_margin})
        if status_changed:
            marks.append({"field": "status", "label": "估值状态",
                          "from": STATUS_CN.get(old.get("status") or "fair", old.get("status")),
                          "to": STATUS_CN.get(cur.get("status") or "fair", cur.get("status")),
                          "delta": None})
        if d_price_pct is not None and abs(d_price_pct) >= _PRICE_EPS_PCT:
            marks.append({"field": "price", "label": "股价",
                          "from": old.get("price"), "to": cur.get("price"), "delta": d_price_pct})
        if d_cons is not None and _fnum(old.get("cons_price")):
            pct = d_cons / _fnum(old.get("cons_price")) * 100
            if abs(pct) >= 0.5:
                marks.append({"field": "cons_price", "label": "保守目标价",
                              "from": old.get("cons_price"), "to": cur.get("cons_price"),
                              "delta": round(pct, 2)})
        if marks:
            changes.append({
                "symbol": sym,
                "name": row["name"],
                "sector_name": row["sector_name"],
                "d_pe_pct": d_pe,
                "movement": row["movement"],
                "marks": marks,
            })

    # 便宜的前排；没有分位的排最后
    rows.sort(key=lambda r: (r["pe_pct"] is None, r["pe_pct"] if r["pe_pct"] is not None else 999))
    changes.sort(key=lambda c: -abs(c["d_pe_pct"]) if c["d_pe_pct"] is not None else 0)

    def _cnt(items: list[dict], key: str, val: str) -> int:
        return sum(1 for r in items if r.get(key) == val)

    today_vals = [r for r in rows if r["pe_pct"] is not None]
    prev_rows = [r for r in rows if r["has_prev"]]
    avg_today = (
        round(sum(r["pe_pct"] for r in today_vals) / len(today_vals), 1)
        if today_vals else None
    )
    prev_vals = [r["prev_pe_pct"] for r in prev_rows if r["prev_pe_pct"] is not None]
    avg_prev = round(sum(prev_vals) / len(prev_vals), 1) if prev_vals else None

    cheaper = [r for r in rows if r["movement"] == "更便宜"]
    pricier = [r for r in rows if r["movement"] == "更贵"]

    summary = {
        "total": len(rows),
        "undervalued": _cnt(rows, "status", "undervalued"),
        "long_dated": _cnt(rows, "status", "long_dated"),
        "fair": _cnt(rows, "status", "fair"),
        "overvalued": _cnt(rows, "status", "overvalued"),
        "avg_pe_pct": avg_today,
        "avg_pe_pct_prev": avg_prev,
        "avg_pe_pct_delta": (
            round(avg_today - avg_prev, 1)
            if avg_today is not None and avg_prev is not None else None
        ),
        "cheaper_count": len(cheaper),
        "pricier_count": len(pricier),
        "unchanged_count": len(rows) - len(cheaper) - len(pricier),
        "changed_count": len(changes),
        "has_prev": any(r["has_prev"] for r in rows),
        "prev_source": (
            "snapshot" if prev_map else ("synthetic" if synth_mode and changes else "")
        ),
    }

    stale_cnt = count_stale_stocks_for_date(today)
    market_status = describe_market_status(
        snapshot_date=today,
        prev_date=prev,
        stale_stock_count=stale_cnt,
        total_stock_count=len(rows),
    )

    return {
        "today": today,
        "prev": prev,
        "dates": dates,
        "rows": rows,
        "changes": changes[:40],
        "summary": summary,
        "coverage": coverage,
        "market_status": market_status,
        "message": (
            ""
            if prev
            else (
                "今天刚落下第一条快照，这里用「昨日收盘价」重算了一份对比（分位不做合成）；"
                "明天起会换成真实的历史快照，并显示分位变化。"
                if synth_mode
                else ""
            )
        ),
    }


@app.get("/api/daily/trend")
def api_daily_trend(days: int = 30) -> dict[str, Any]:
    """近 N 个交易日的全池分位走势 + 每只票的分位轨迹（供 sparkline 与折线）。"""
    span = max(2, min(int(days), 240))
    dates = sorted(valuation_daily_reliable_dates(span))
    if not dates:
        return {"dates": [], "avg_pe_pct": [], "cheap": [], "rich": [], "rows": []}
    first, last = dates[0], dates[-1]
    placeholders = ",".join("?" for _ in dates)
    with get_conn() as conn:
        day_rows = conn.execute(
            f"""
            SELECT trade_date,
                   AVG(pe_pct) AS avg_pct,
                   COUNT(*) AS n,
                   SUM(CASE WHEN status IN ('undervalued', 'long_dated') THEN 1 ELSE 0 END) AS cheap,
                   SUM(CASE WHEN status = 'overvalued' THEN 1 ELSE 0 END) AS rich
            FROM valuation_daily
            WHERE trade_date IN ({placeholders}) AND pe_pct IS NOT NULL
            GROUP BY trade_date
            ORDER BY trade_date ASC
            """,
            dates,
        ).fetchall()
        dates = [str(r["trade_date"])[:10] for r in day_rows]
        if not dates:
            return {"dates": [], "avg_pe_pct": [], "cheap": [], "rich": [], "rows": []}

        detail = conn.execute(
            f"""
            SELECT v.symbol, v.trade_date, v.pe_pct, st.name, st.sector_id
            FROM valuation_daily v
            LEFT JOIN stocks st ON st.symbol = v.symbol
            WHERE v.trade_date IN ({placeholders}) AND v.pe_pct IS NOT NULL
            ORDER BY v.symbol, v.trade_date
            """,
            dates,
        ).fetchall()
        sectors = {r["id"]: r["name"] for r in conn.execute("SELECT id, name FROM sectors")}

    by_day = {str(r["trade_date"])[:10]: r for r in day_rows}
    avg_series = [
        round(float(by_day[d]["avg_pct"]), 2) if d in by_day and by_day[d]["avg_pct"] is not None else None
        for d in dates
    ]
    cheap_series = [int(by_day[d]["cheap"] or 0) if d in by_day else 0 for d in dates]
    rich_series = [int(by_day[d]["rich"] or 0) if d in by_day else 0 for d in dates]

    tracks: dict[str, dict[str, Any]] = {}
    for r in detail:
        t = tracks.setdefault(
            r["symbol"],
            {"symbol": r["symbol"], "name": r["name"], "sector_name": sectors.get(r["sector_id"], ""), "pts": {}},
        )
        t["pts"][str(r["trade_date"])[:10]] = float(r["pe_pct"]) if r["pe_pct"] is not None else None

    rows = []
    for t in tracks.values():
        spark = [t["pts"].get(d) for d in dates]
        known = [(d, v) for d, v in zip(dates, spark, strict=False) if v is not None]
        if not known:
            continue
        d0, v0 = known[0]
        d1, v1 = known[-1]
        rows.append(
            {
                "symbol": t["symbol"],
                "name": t["name"],
                "sector_name": t["sector_name"],
                "spark": [round(v, 2) if v is not None else None for v in spark],
                "pe_pct_now": round(v1, 2),
                "pe_pct_then": round(v0, 2),
                "d_pe_pct": round(v1 - v0, 2),
                "from_date": d0,
                "to_date": d1,
                "points": len(known),
            }
        )
    rows.sort(key=lambda r: r["pe_pct_now"])
    return {
        "dates": dates,
        "avg_pe_pct": avg_series,
        "cheap": cheap_series,
        "rich": rich_series,
        "rows": rows,
        "summary": {
            "days": len(dates),
            "first": dates[0],
            "last": dates[-1],
            "avg_first": avg_series[0],
            "avg_last": avg_series[-1],
            "avg_delta": (
                round((avg_series[-1] or 0) - (avg_series[0] or 0), 2)
                if avg_series[0] is not None and avg_series[-1] is not None
                else None
            ),
            "cheaper": sum(1 for r in rows if (r["d_pe_pct"] or 0) <= -1.0),
            "pricier": sum(1 for r in rows if (r["d_pe_pct"] or 0) >= 1.0),
            "flat": sum(1 for r in rows if abs(r["d_pe_pct"] or 0) < 1.0),
        },
    }


@app.get("/api/daily/attribution")
def api_daily_attribution(days: int = 30, limit: int = 12) -> dict[str, Any]:
    """把一段时间的 PE 分位变化拆成「股价 / 盈利 / 行业」三份贡献。

    口径（对数可加，无残差）：
        ln(PE1/PE0) = ln(P1/P0) - ln(EPS1/EPS0)
    其中 EPS 由 价格 ÷ PE 反推（快照里只存了 PE，没存 EPS）。
    「行业」项取同赛道当日 PE 中位数的变化，作为参照系：个股 PE 变化减去行业项，
    就是它相对同行的超额变化——行业整体杀估值 vs 个股被错杀，靠这一项区分。
    """
    span = max(2, min(int(days), 240))
    cap = max(1, min(int(limit), 40))
    dates = sorted(valuation_daily_reliable_dates(span))
    if len(dates) < 2:
        return {"rows": [], "dates": [], "message": "快照不足两日，无法做归因。"}
    d0, d1 = dates[0], dates[-1]

    with get_conn() as conn:
        rows = conn.execute(
            """
            SELECT v.symbol, v.trade_date, v.price, v.pe_ttm, v.pe_pct,
                   st.name, st.sector_id
            FROM valuation_daily v
            LEFT JOIN stocks st ON st.symbol = v.symbol
            WHERE v.trade_date IN (?, ?)
            """,
            (d0, d1),
        ).fetchall()
        sector_names = {r["id"]: r["name"] for r in conn.execute("SELECT id, name FROM sectors")}

    book: dict[str, dict[str, Any]] = {}
    for r in rows:
        item = book.setdefault(
            r["symbol"],
            {"symbol": r["symbol"], "name": r["name"], "sector_id": r["sector_id"], "pts": {}},
        )
        item["pts"][str(r["trade_date"])[:10]] = {
            "price": r["price"],
            "pe": r["pe_ttm"],
            "pct": r["pe_pct"],
        }

    # 行业当日 PE 中位数（用快照里的 pe，避免再查一次日线）
    med: dict[str, dict[str, float]] = {}
    for item in book.values():
        sid = item["sector_id"] or ""
        for day, pt in item["pts"].items():
            pe = pt.get("pe")
            if pe and pe > 0:
                med.setdefault(sid, {}).setdefault(day, []).append(pe)  # type: ignore[arg-type]
    medians: dict[str, dict[str, float]] = {}
    for sid, byday in med.items():
        for day, vals in byday.items():
            vals.sort()  # type: ignore[union-attr]
            n = len(vals)  # type: ignore[arg-type]
            medians.setdefault(sid, {})[day] = (
                vals[n // 2] if n % 2 else (vals[n // 2 - 1] + vals[n // 2]) / 2  # type: ignore[index]
            )

    def lg(a: float, b: float) -> float | None:
        if a is None or b is None or a <= 0 or b <= 0:
            return None
        return round(math.log(a / b) * 100, 2)

    out: list[dict[str, Any]] = []
    for item in book.values():
        p0, p1 = item["pts"].get(d0), item["pts"].get(d1)
        if not p0 or not p1:
            continue
        pe0, pe1 = p0.get("pe"), p1.get("pe")
        pr0, pr1 = p0.get("price"), p1.get("price")
        if not pe0 or not pe1 or pe0 <= 0 or pe1 <= 0 or not pr0 or not pr1:
            continue
        eps0, eps1 = pr0 / pe0, pr1 / pe1
        g_price = lg(pr1, pr0)
        g_eps = lg(eps1, eps0)
        if g_price is None or g_eps is None:
            continue
        g_pe = round(g_price - g_eps, 2)

        sid = item["sector_id"] or ""
        m0 = medians.get(sid, {}).get(d0)
        m1 = medians.get(sid, {}).get(d1)
        g_sector = lg(m1, m0) if (m0 and m1) else None
        g_idio = round(g_pe - g_sector, 2) if g_sector is not None else None

        # 一句话结论：谁把 PE 推得更狠，就报谁（股价跌幅 vs 盈利增幅，取绝对值大的）
        if g_pe <= -8:
            if g_price <= -12 and abs(g_price) >= abs(g_eps):
                verdict, tone = "股价下跌杀出来便宜", "buy"
            elif g_eps >= 10:
                verdict, tone = "盈利上修压低了估值", "good"
            elif g_sector is not None and g_sector <= -8 and (g_idio is None or abs(g_idio) <= abs(g_sector) + 4):
                verdict, tone = "行业整体在杀估值", "sector"
            else:
                verdict, tone = "缓慢变便宜", "flat"
        elif g_pe >= 8:
            if g_price >= 12 and abs(g_price) >= abs(g_eps):
                verdict, tone = "股价上涨抬高了估值", "rich"
            elif g_eps <= -10:
                verdict, tone = "盈利下修，估值被动抬高", "bad"
            elif g_sector is not None and g_sector >= 8 and (g_idio is None or abs(g_idio) <= abs(g_sector) + 4):
                verdict, tone = "行业整体抬估值", "rich"
            else:
                verdict, tone = "缓慢变贵", "flat"
        else:
            verdict, tone = "估值基本没动", "flat"

        out.append(
            {
                "symbol": item["symbol"],
                "name": item["name"],
                "sector_name": sector_names.get(sid, ""),
                "g_price": g_price,
                "g_eps": g_eps,
                "g_pe": g_pe,
                "g_sector": g_sector,
                "g_idio": g_idio,
                "pe_pct_then": p0.get("pct"),
                "pe_pct_now": p1.get("pct"),
                "d_pe_pct": (
                    round((p1.get("pct") or 0) - (p0.get("pct") or 0), 2)
                    if p0.get("pct") is not None and p1.get("pct") is not None
                    else None
                ),
                "verdict": verdict,
                "tone": tone,
            }
        )

    out.sort(key=lambda r: -(abs(r["g_pe"]) if r["g_pe"] is not None else 0))
    return {
        "dates": [d0, d1],
        "days": len(dates),
        "rows": out[:cap],
        "total": len(out),
        "message": "" if out else "没有可归因的样本（PE 缺失或亏损股）。",
    }


@app.get("/api/daily/series/{symbol}")
def api_daily_series(symbol: str, limit: int = 60) -> dict[str, Any]:
    """单只股票的历史快照序列，供前端画分位趋势小图。"""
    clean = normalize_symbol(symbol) or symbol
    series = valuation_daily_series(clean, limit=max(2, min(int(limit), 240)))
    return {"symbol": clean, "series": series, "count": len(series)}


@app.get("/api/rank/top")
def api_rank_top(limit: int = 10, include_watch: bool = True) -> dict[str, Any]:
    """按综合「最值得买」评分排序，返回可直接照着买的候选清单。"""
    rows = [attach_rank(dict(r)) for r in list_stocks(include_filtered=False)]
    rows = [r for r in rows if r.get("rank_score") is not None]
    if not include_watch:
        rows = [r for r in rows if r.get("rank_grade") in ("strong_buy", "buy")]
    rows.sort(key=lambda r: (-(r.get("rank_score") or 0.0), r.get("symbol") or ""))
    top = rows[: max(1, min(50, int(limit)))]
    return {
        "count": len(top),
        "items": [
            {
                "symbol": r.get("symbol"),
                "name": r.get("name"),
                "sector_name": r.get("sector_name"),
                "rank_score": r.get("rank_score"),
                "rank_grade": r.get("rank_grade"),
                "rank_grade_cn": r.get("rank_grade_cn"),
                "rank_reasons": r.get("rank_reasons"),
                "rank_penalties": r.get("rank_penalties"),
                "margin_of_safety_pct": r.get("margin_of_safety_pct"),
                "time_adjusted_margin_pct": r.get("time_adjusted_margin_pct"),
                "years_to_target": r.get("years_to_target"),
                "cycle_stage": r.get("cycle_stage"),
                "cycle_label": (r.get("cycle") or {}).get("label") or _cycle_label_cn(r.get("cycle_stage")),
                "time_label": r.get("time_label"),
                "margin_quality": r.get("margin_quality"),
                "valuation_status": r.get("valuation_status"),
                "current_price": r.get("current_price"),
                "neutral_price": r.get("neutral_price"),
            }
            for r in top
        ],
    }


@app.get("/api/stocks/{symbol}")
def api_stock_detail(symbol: str) -> dict[str, Any]:
    return _stock_bundle(symbol)


def _stock_bundle(symbol: str) -> dict[str, Any]:
    sym = normalize_symbol(symbol)
    with get_conn() as conn:
        st = conn.execute(
            """
            SELECT st.*, sc.name AS sector_name, sc.valuation_template
            FROM stocks st
            JOIN sectors sc ON sc.id = st.sector_id
            WHERE st.symbol = ?
            """,
            (sym,),
        ).fetchone()
        if not st:
            raise HTTPException(status_code=404, detail=f"未找到股票 {sym}")

        val_row = conn.execute("SELECT * FROM valuations WHERE symbol = ?", (sym,)).fetchone()
        deep_row = conn.execute("SELECT * FROM deep_reports WHERE symbol = ?", (sym,)).fetchone()
        fins = [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM financial_snapshots WHERE symbol = ? ORDER BY report_date DESC LIMIT 10",
                (sym,),
            ).fetchall()
        ]
        bars = [
            dict(r)
            for r in conn.execute(
                "SELECT trade_date, close, pct_chg, turnover_rate, pe_ttm, pb FROM daily_bars WHERE symbol = ? ORDER BY trade_date DESC LIMIT 90",
                (sym,),
            ).fetchall()
        ]
        bars.reverse()
        bars_long = [
            dict(r)
            for r in conn.execute(
                "SELECT trade_date, close, pct_chg, turnover_rate, pe_ttm, pb, ps_ttm FROM daily_bars WHERE symbol = ? ORDER BY trade_date DESC LIMIT 760",
                (sym,),
            ).fetchall()
        ]
        bars_long.reverse()
        events_rows = conn.execute(
            """
            SELECT * FROM public_events
            WHERE symbol = ? OR (symbol IS NULL AND sector_id = ?)
            ORDER BY published_at DESC, id DESC
            LIMIT 30
            """,
            (sym, st["sector_id"]),
        ).fetchall()

    valuation: dict[str, Any] | None = None
    rank: dict[str, Any] = {"score": None, "grade": "unavailable", "grade_cn": "不可评", "reasons": [], "penalties": [], "components": {}}
    if val_row:
        valuation = dict(val_row)
        valuation["hype_reasons"] = json.loads(valuation.pop("hype_reasons_json") or "[]")
        valuation["breakdown"] = json.loads(valuation.pop("breakdown_json") or "{}")
        valuation["status_cn"] = STATUS_CN.get(valuation.get("valuation_status") or "fair", "")
        valuation["time_plan"] = valuation["breakdown"].get("time_plan") or {}
        deep_row_flat = dict(deep_row) if deep_row else {}
        rank_input = {
            **valuation,
            "deep_verdict": deep_row_flat.get("verdict"),
            "margin_credibility": deep_row_flat.get("margin_credibility"),
        }
        attach_rank(rank_input)
        rank = {
            "score": rank_input.get("rank_score"),
            "grade": rank_input.get("rank_grade"),
            "grade_cn": rank_input.get("rank_grade_cn"),
            "reasons": rank_input.get("rank_reasons") or [],
            "penalties": rank_input.get("rank_penalties") or [],
            "components": rank_input.get("rank_components") or {},
        }

    events = []
    for r in events_rows:
        ev = dict(r)
        ev["catalysts"] = json.loads(ev.pop("ai_catalysts_json") or "[]")
        ev["risks"] = json.loads(ev.pop("ai_risks_json") or "[]")
        events.append(ev)

    deep_report: dict[str, Any] | None = None
    if deep_row:
        deep_report = dict(deep_row)
        deep_report["catalysts"] = json.loads(deep_report.pop("catalysts_json") or "[]")
        deep_report["risks"] = json.loads(deep_report.pop("risks_json") or "[]")

    cycle: dict[str, Any] | None = None
    with get_conn() as conn:
        cycle_row = conn.execute("SELECT * FROM sector_cycles WHERE sector_id = ?", (st["sector_id"],)).fetchone()
    if cycle_row:
        payload = json.loads(cycle_row["payload_json"] or "{}")
        cycle = payload if isinstance(payload, dict) else dict(cycle_row)
        cycle.setdefault("stage", cycle_row["stage"])
        cycle.setdefault("label", cycle_row["label"])

    gate: dict[str, Any] = {"allowed": False, "tier": "", "reason": "无估值数据", "reasons": []}
    if valuation:
        gate = decide_deep_read(
            margin_raw_pct=valuation.get("margin_raw_pct") or valuation.get("margin_of_safety_pct"),
            margin_time_adj_pct=valuation.get("time_adjusted_margin_pct") or valuation.get("margin_of_safety_pct"),
            years_to_target=valuation.get("years_to_target"),
            cycle_stage=valuation.get("cycle_stage") or (cycle or {}).get("stage"),
            peak_low_pe=bool(valuation.get("peak_low_pe")),
            margin_quality=valuation.get("margin_quality") or "medium",
            valuation_status=valuation.get("valuation_status") or "fair",
        )

    methods_bundle = analyze_methods(bars_long, fins, valuation, template=st["valuation_template"] or "manufacturing_pe_dcf")
    risk_bundle = assess_stock_risk(
        fins,
        bars_long,
        {**valuation, "methods": methods_bundle.get("methods")} if valuation else None,
        _benchmark_returns(),
    )

    bundle = {
        "stock": dict(st),
        "rank": rank,
        "methods": methods_bundle.get("methods"),
        "sensitivity": methods_bundle.get("sensitivity"),
        "scenarios": methods_bundle.get("scenarios"),
        "method_inputs": methods_bundle.get("inputs"),
        "risk": risk_bundle,
        "valuation": valuation,
        "deep_report": deep_report,
        "sector_cycle": cycle,
        "deep_read_gate": gate,
        "financials": fins,
        "bars": bars,
        # 近一年（最多 250 个交易日）的收盘序列：给走势图当「统一刻度」的尺子。
        # 只回 trade_date + close，约 5KB，不会把详情接口撑大。
        "bars_year": [
            {"trade_date": str(r["trade_date"])[:10], "close": r["close"]}
            for r in bars_long[-250:]
        ],
        "events": events,
    }
    bundle["conclusion"] = build_conclusion_card(context_from_bundle(bundle))
    return bundle


@app.get("/api/conclusion/{symbol}")
def api_conclusion(symbol: str) -> dict[str, Any]:
    """投资分析结论卡片：纯规则生成，不依赖 AI Key。"""
    return _stock_bundle(symbol)["conclusion"]


@app.post("/api/explain/{symbol}")
def api_explain(symbol: str, force: bool = False) -> dict[str, Any]:
    """AI 一键解读：把一只股票的全部数据翻译成大白话。"""
    bundle = _stock_bundle(symbol)
    ctx = context_from_bundle(bundle)
    card = bundle["conclusion"]
    return explain_stock(normalize_symbol(symbol), ctx, card, force=force)


def _load_stock_meta(sym: str) -> dict[str, Any]:
    with get_conn() as conn:
        row = conn.execute(
            """
            SELECT st.*, sc.name AS sector_name, sc.valuation_template
            FROM stocks st
            JOIN sectors sc ON sc.id = st.sector_id
            WHERE st.symbol = ?
            """,
            (sym,),
        ).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail=f"未找到股票 {sym}")
    return dict(row)


@app.get("/api/stocks/{symbol}/dupont")
def api_stock_dupont(symbol: str, years: int = Query(default=5, ge=3, le=10)) -> dict[str, Any]:
    sym = normalize_symbol(symbol)
    st = _load_stock_meta(sym)
    fins = _load_financials(sym, limit=24)
    out = compute_dupont(fins, years=years)
    out["symbol"] = sym
    out["name"] = st["name"]
    return out


@app.get("/api/stocks/{symbol}/bands")
def api_stock_bands(symbol: str, years: int = Query(default=5, ge=1, le=10)) -> dict[str, Any]:
    sym = normalize_symbol(symbol)
    st = _load_stock_meta(sym)
    bars = _load_bars(sym)
    out = compute_valuation_bands(bars, years=years)
    out["symbol"] = sym
    out["name"] = st["name"]
    return out


@app.post("/api/stocks/{symbol}/dcf")
def api_stock_dcf(symbol: str, req: DcfRequest) -> dict[str, Any]:
    sym = normalize_symbol(symbol)
    st = _load_stock_meta(sym)
    bars = _load_bars(sym, limit=260)
    fins = _load_financials(sym, limit=16)
    with get_conn() as conn:
        val_row = conn.execute("SELECT * FROM valuations WHERE symbol = ?", (sym,)).fetchone()
    valuation = dict(val_row) if val_row else None
    if valuation:
        valuation["breakdown"] = json.loads(valuation.pop("breakdown_json") or "{}")
    out = compute_interactive_dcf(
        bars=bars,
        financials=fins,
        valuation=valuation,
        stock_meta=st,
        growth_pct=req.growth_pct,
        wacc_pct=req.wacc_pct,
        terminal_g_pct=req.terminal_g_pct,
    )
    out["symbol"] = sym
    out["name"] = st["name"]
    return out


@app.post("/api/stocks/{symbol}/mda-insight")
def api_stock_mda_insight(symbol: str, req: MdaInsightRequest) -> dict[str, Any]:
    sym = normalize_symbol(symbol)
    st = _load_stock_meta(sym)
    fins = _load_financials(sym, limit=8)
    with get_conn() as conn:
        val_row = conn.execute("SELECT * FROM valuations WHERE symbol = ?", (sym,)).fetchone()
        ev_rows = conn.execute(
            """
            SELECT title, published_at, event_type, ai_sentiment, ai_summary
            FROM public_events
            WHERE symbol = ? OR (symbol IS NULL AND sector_id = ?)
            ORDER BY published_at DESC LIMIT 8
            """,
            (sym, st["sector_id"]),
        ).fetchall()
    valuation = dict(val_row) if val_row else None
    events = [dict(r) for r in ev_rows]
    return analyze_mda_text(
        symbol=sym,
        stock_name=st["name"],
        text=req.text,
        use_mock=req.use_mock,
        financials=fins,
        valuation=valuation,
        events=events,
    )


@app.post("/api/stocks/quick-analyze")
def api_stock_quick_analyze(req: QuickAnalyzeRequest) -> dict[str, Any]:
    """输入任意 6 位 A 股代码，若未在监控池内则即时拉取行情与财报并估值，实现秒级直查。"""
    try:
        sym = normalize_symbol(req.symbol)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="请输入有效的 6 位 A 股代码（如 000858、600519）") from exc

    with get_conn() as conn:
        st = conn.execute("SELECT symbol, name, sector_id FROM stocks WHERE symbol = ?", (sym,)).fetchone()
        bars_cnt = conn.execute("SELECT COUNT(*) FROM daily_bars WHERE symbol = ?", (sym,)).fetchone()[0]
        fins_cnt = conn.execute("SELECT COUNT(*) FROM financial_snapshots WHERE symbol = ?", (sym,)).fetchone()[0]

    if st and bars_cnt >= 60 and fins_cnt >= 2:
        return {"ok": True, "symbol": sym, "name": st["name"], "sector_id": st["sector_id"], "cached": True}

    try:
        bars, meta = fetch_baostock_bars(sym, years=5)
        if not bars:
            raise HTTPException(status_code=400, detail=f"未获取到股票 {sym} 的历史行情，请确认代码是否正确")
        fins = fetch_financial_snapshots(sym, limit=20)
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"拉取 {sym} 行情或财报超时，请稍后重试（{type(exc).__name__}）") from exc

    sector_id = st["sector_id"] if st else "ad_hoc"
    if not st:
        upsert_sector(
            sector_id="ad_hoc",
            name="自由直查池",
            valuation_template="manufacturing_pe_dcf",
            keywords=[],
            description="用户按代码临时直查加入的 A 股标的",
            is_preset=False,
        )
        upsert_stock(symbol=sym, name=meta.get("name") or sym, sector_id="ad_hoc", industry_sub="自由直查")

    save_bars_and_financials(sym, bars, fins, meta)
    val = compute_valuation(
        symbol=sym,
        template_used="manufacturing_pe_dcf",
        bars=bars,
        financials=fins,
        peer_multiples={"pe": [], "pb": [], "ps": []},
        hurdle_rate_pct=CONFIG.hurdle_rate_pct,
    )
    _save_valuation(val, bars)
    return {
        "ok": True,
        "symbol": sym,
        "name": meta.get("name") or sym,
        "sector_id": sector_id,
        "cached": False,
        "bars_count": len(bars),
        "financials_count": len(fins),
    }


@app.post("/api/stocks/{symbol}/simulate")
def api_simulate_valuation(symbol: str, req: SimulateRequest) -> dict[str, Any]:
    sym = normalize_symbol(symbol)
    with get_conn() as conn:
        st = conn.execute(
            """
            SELECT st.symbol, st.sector_id, sc.valuation_template
            FROM stocks st JOIN sectors sc ON sc.id = st.sector_id
            WHERE st.symbol = ?
            """,
            (sym,),
        ).fetchone()
        if not st:
            raise HTTPException(status_code=404, detail="股票不存在")

        peer_rows = conn.execute(
            """
            SELECT v.pe_ttm, v.pb, v.ps_ttm
            FROM valuations v
            JOIN stocks st ON st.symbol = v.symbol
            WHERE st.sector_id = ? AND st.status = 'active'
            """,
            (st["sector_id"],),
        ).fetchall()

    with get_conn() as conn:
        cycle_row = conn.execute("SELECT payload_json FROM sector_cycles WHERE sector_id = ?", (st["sector_id"],)).fetchone()
    regime = None
    if cycle_row:
        try:
            regime = SectorRegime.from_any(json.loads(cycle_row["payload_json"] or "{}"))
        except Exception:
            regime = None

    peers = {
        "pe": [r["pe_ttm"] for r in peer_rows if r["pe_ttm"] and r["pe_ttm"] > 0],
        "pb": [r["pb"] for r in peer_rows if r["pb"] and r["pb"] > 0],
        "ps": [r["ps_ttm"] for r in peer_rows if r["ps_ttm"] and r["ps_ttm"] > 0],
    }
    bars = _load_bars(sym)
    fins = _load_financials(sym)
    ai_adj, has_pos = summarize_stock_ai_signal(sym, st["sector_id"])
    overrides: dict[str, float] = {}
    if req.growth_pct is not None:
        overrides["growth_pct"] = req.growth_pct
    if req.discount_rate_pct is not None:
        overrides["discount_rate_pct"] = req.discount_rate_pct
    if req.pe_mult is not None:
        overrides["pe_mult"] = req.pe_mult

    return compute_valuation(
        symbol=sym,
        template_used=st["valuation_template"],
        bars=bars,
        financials=fins,
        peer_multiples=peers,
        ai_growth_adj_pct=ai_adj,
        has_positive_earnings_catalyst=has_pos,
        overrides=overrides,
        sector_regime=regime,
        hurdle_rate_pct=CONFIG.hurdle_rate_pct,
    )


def _sync_symbols_bg(symbols: list[str]) -> None:
    """后台逐只抓取，失败不影响其他标的。放在线程里跑，避免阻塞请求。"""
    for sym in symbols:
        try:
            sync_single_stock(sym)
        except Exception:
            continue


@app.post("/api/stocks")
def api_add_stocks(req: AddStocksRequest, background_tasks: BackgroundTasks) -> dict[str, Any]:
    tokens = [t.strip() for t in re.split(r"[\s,;，；]+", req.symbols_text) if t.strip()]
    added: list[str] = []
    invalid: list[str] = []
    for tok in tokens:
        try:
            sym = normalize_symbol(tok)
            upsert_stock(symbol=sym, name="", sector_id=req.sector_id)
            added.append(sym)
        except ValueError:
            invalid.append(tok)

    # 立即返回，抓取丢到后台队列：行情/财报/公告一次要好几秒，串行会让"保存"像卡死
    if req.sync_immediately and added:
        background_tasks.add_task(_sync_symbols_bg, added)
    return {
        "added": added,
        "invalid": invalid,
        "sync_started": bool(req.sync_immediately and added),
        "message": f"已添加 {len(added)} 只" + ("，正在后台抓取数据（可继续操作，稍后刷新即可）" if req.sync_immediately and added else ""),
    }


@app.delete("/api/stocks/{symbol}")
def api_delete_stock(symbol: str) -> dict[str, Any]:
    sym = normalize_symbol(symbol)
    with get_conn() as conn:
        cur = conn.execute("DELETE FROM stocks WHERE symbol = ?", (sym,))
    if cur.rowcount == 0:
        raise HTTPException(status_code=404, detail="股票不存在")
    return {"deleted": sym}


@app.post("/api/sectors/preview")
def api_sector_preview(req: SectorPreviewRequest) -> dict[str, Any]:
    """输入关键词，先看看能选出哪几只，不落库。"""
    result = screen_by_keyword(req.keyword, pick=req.pick)
    return result


@app.get("/api/sectors/preview")
def api_sector_preview_get(
    keyword: str = Query(..., min_length=1, max_length=30),
    pick: int = Query(default=6, ge=1, le=20),
) -> dict[str, Any]:
    """GET 版：浏览器直接开链接、或前端版本不一致时也能用，避免 405。"""
    return screen_by_keyword(keyword, pick=pick)


def _auto_build_sector(
    keyword: str,
    pick: int,
    name: str,
    template: str,
    symbols: list[str],
    sync: bool,
    background_tasks: BackgroundTasks,
) -> dict[str, Any]:
    """关键词 -> 自动选股 -> 建赛道 -> 后台抓数据（POST / GET 两条入口共用）。"""
    if CONFIG.readonly_mode:
        sync = False  # 演示模式只建赛道不抓行情，避免免费容器被拖死
    preview = screen_by_keyword(keyword, pick=pick)
    if not preview.get("ok"):
        raise HTTPException(status_code=400, detail=preview.get("message") or "没有找到合适的标的")

    picked = preview["picked"]
    if symbols:
        wanted = {s.strip() for s in symbols if s.strip()}
        chosen = [p for p in preview["candidates"] if p["symbol"] in wanted] or [
            p for p in picked if p["symbol"] in wanted
        ]
    else:
        chosen = picked

    if not chosen:
        raise HTTPException(status_code=400, detail="没有可添加的标的，请重新筛选")

    name = (name or keyword).strip()
    sector_id = make_sector_id(name)
    template = template or preview.get("suggested_template") or infer_template(keyword)
    if template not in ("manufacturing_pe_dcf", "cyclical_pb_roe", "growth_peg_ps"):
        template = "manufacturing_pe_dcf"

    upsert_sector(
        sector_id=sector_id,
        name=name,
        valuation_template=template,
        keywords=[keyword] + [i for i in preview.get("industries", []) if i != keyword],
        description=f"由「{keyword}」自动筛选：{preview.get('message','')}",
        is_preset=False,
    )
    for item in chosen:
        upsert_stock(symbol=item["symbol"], name=item["name"], sector_id=sector_id, industry_sub=item.get("industry", ""))

    if sync:
        background_tasks.add_task(_sync_symbols_bg, [i["symbol"] for i in chosen])

    return {
        "sector_id": sector_id,
        "name": name,
        "template": template,
        "added": [{"symbol": i["symbol"], "name": i["name"], "score": i["score"], "roe": i["roe"], "profit_yoy": i["profit_yoy"]} for i in chosen],
        "sync_started": bool(sync),
        "message": f"已新建赛道「{name}」，纳入 {len(chosen)} 只" + ("，正在后台抓取数据" if sync else ""),
    }


@app.post("/api/sectors/auto")
def api_sector_auto(req: SectorAutoRequest, background_tasks: BackgroundTasks) -> dict[str, Any]:
    """一句话建赛道：关键词 -> 自动选股 -> 建赛道 -> 后台抓数据。"""
    return _auto_build_sector(
        keyword=req.keyword,
        pick=req.pick,
        name=req.name,
        template=req.template,
        symbols=list(req.symbols),
        sync=req.sync,
        background_tasks=background_tasks,
    )


@app.get("/api/sectors/auto")
def api_sector_auto_get(
    background_tasks: BackgroundTasks,
    keyword: str = Query(..., min_length=1, max_length=30),
    pick: int = Query(default=6, ge=1, le=20),
    sync: bool = Query(default=False),
) -> dict[str, Any]:
    """GET 版：直接开链接也能建赛道（默认不触发后台抓取）。"""
    return _auto_build_sector(
        keyword=keyword,
        pick=pick,
        name="",
        template="",
        symbols=[],
        sync=sync,
        background_tasks=background_tasks,
    )


@app.post("/api/sectors")
def api_create_sector(req: CreateSectorRequest) -> dict[str, Any]:
    raw_id = req.id.strip()
    clean_id = re.sub(r"[^a-zA-Z0-9_-]", "_", raw_id.lower()) if raw_id else make_sector_id(req.name)
    if len(clean_id) < 2:
        clean_id = make_sector_id(req.name)
    upsert_sector(
        sector_id=clean_id,
        name=req.name.strip(),
        valuation_template=req.valuation_template,
        keywords=[k.strip() for k in req.keywords if k.strip()],
        description=req.description.strip(),
        is_preset=False,
    )
    return {"id": clean_id, "name": req.name.strip(), "message": "赛道已创建，现在可以往里添加股票了"}


@app.get("/api/industries/baostock")
def api_list_industries(keyword: str = "") -> list[dict[str, Any]]:
    rows = list_baostock_industries()
    grouped: dict[str, list[dict[str, str]]] = {}
    for r in rows:
        ind = r["industry"]
        if keyword and keyword not in ind and keyword not in r["name"]:
            continue
        grouped.setdefault(ind, []).append({"symbol": r["symbol"], "name": r["name"]})
    return [
        {"industry": k, "count": len(v), "samples": v[:20]}
        for k, v in sorted(grouped.items(), key=lambda x: -len(x[1]))[:40]
    ]


@app.post("/api/stocks/{symbol}/deep-read")
def api_deep_read_stock(symbol: str, force: bool = True, override_gate: bool = False) -> dict[str, Any]:
    """手动精读。默认尊重闸门（低成本档位），override_gate=true 时忽略门槛强制全文精读。"""
    sym = normalize_symbol(symbol)
    with get_conn() as conn:
        st = conn.execute("SELECT symbol, name, sector_id FROM stocks WHERE symbol = ?", (sym,)).fetchone()
        val = conn.execute(
            """
            SELECT current_price, neutral_price, margin_of_safety_pct, margin_raw_pct,
                   time_adjusted_margin_pct, years_to_target, margin_quality,
                   cycle_stage, cycle_json, peak_low_pe, valuation_status, breakdown_json
            FROM valuations WHERE symbol = ?
            """,
            (sym,),
        ).fetchone()
    if not st:
        raise HTTPException(status_code=404, detail="股票不存在")
    if not get_llm_settings().get("api_key"):
        raise HTTPException(status_code=400, detail="未配置 AI API Key，无法做基本面精读")

    plan: dict[str, Any] = {}
    norm_eps: dict[str, Any] | None = None
    cycle: dict[str, Any] = {}
    if val:
        try:
            breakdown = json.loads(val["breakdown_json"] or "{}")
        except (TypeError, ValueError):
            breakdown = {}
        plan = (breakdown.get("time_plan") or {}) if isinstance(breakdown, dict) else {}
        norm_eps = (breakdown.get("normalized_eps") or None) if isinstance(breakdown, dict) else None
        try:
            cycle = json.loads(val["cycle_json"] or "{}")
        except (TypeError, ValueError):
            cycle = {}

    gate = decide_deep_read(
        margin_raw_pct=(val["margin_raw_pct"] or val["margin_of_safety_pct"]) if val else None,
        margin_time_adj_pct=(val["time_adjusted_margin_pct"] or val["margin_of_safety_pct"]) if val else None,
        years_to_target=val["years_to_target"] if val else None,
        cycle_stage=val["cycle_stage"] if val else None,
        peak_low_pe=bool(val["peak_low_pe"]) if val else False,
        margin_quality=(val["margin_quality"] or "medium") if val else "medium",
        valuation_status=(val["valuation_status"] or "fair") if val else "fair",
    )
    if not gate.get("allowed"):
        if not override_gate:
            return {"skipped": True, "gate": gate, "message": gate.get("reason")}
        gate = {"allowed": True, "tier": "full", "reason": "人工强制全文精读", "reasons": ["人工覆盖闸门"],
                "max_chars": CONFIG.deep_read_max_chars_full, "max_pages": CONFIG.deep_read_max_pages_full}

    res = analyze_high_margin_pdf(
        symbol=sym,
        stock_name=st["name"],
        current_price=val["current_price"] if val else None,
        neutral_price=val["neutral_price"] if val else None,
        margin_pct=(val["margin_raw_pct"] or val["margin_of_safety_pct"]) if val else None,
        force=force,
        gate=gate,
        time_plan=plan,
        cycle=cycle,
        normalized_eps=norm_eps,
    )
    if not res:
        raise HTTPException(status_code=400, detail="未找到可解析的公告/年报 PDF")
    recompute_sector_valuations(st["sector_id"])
    return {**res, "gate": gate}


@app.post("/api/sync/stock/{symbol}")
def api_sync_single(symbol: str) -> dict[str, Any]:
    try:
        return sync_single_stock(symbol)
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/sync/all")
def api_sync_all(background_tasks: BackgroundTasks) -> dict[str, Any]:
    if _SYNC_RUNNING:
        return {"started": False, "message": "已有同步任务正在后台运行"}
    background_tasks.add_task(_run_full_sync_bg)
    return {"started": True, "message": "已启动全池抓取与估值更新"}


@app.post("/api/recompute")
def api_recompute_all() -> dict[str, Any]:
    cnt = recompute_sector_valuations(None)
    return {"recomputed": cnt}


@app.get("/api/sources/health")
def api_sources_health() -> dict[str, Any]:
    return source_health_report()


@app.post("/api/sources/refresh")
def api_sources_refresh(include_slow: bool = True) -> dict[str, Any]:
    sectors = list_sectors()
    res = run_news_sources(sectors, include_slow=include_slow)
    res["rematched"] = rematch_news_pool(sectors)
    return res


@app.get("/api/sources/stats")
def api_sources_stats() -> list[dict[str, Any]]:
    return list_source_stats()


@app.get("/api/sectors/cycles")
def api_sector_cycles() -> list[dict[str, Any]]:
    return list_sector_cycles()


@app.get("/api/sync/status")
def api_sync_status() -> dict[str, Any]:
    with get_conn() as conn:
        runs = [dict(r) for r in conn.execute("SELECT * FROM sync_runs ORDER BY id DESC LIMIT 10").fetchall()]
    return {"running": _SYNC_RUNNING, "runs": runs}


@app.get("/api/settings/llm")
def api_get_llm_settings() -> dict[str, Any]:
    cfg = get_llm_settings()
    return {
        "base_url": cfg["base_url"],
        "model": cfg["model"],
        "has_key": bool(cfg["api_key"]),
        "masked_key": _mask_key(cfg["api_key"]),
    }


@app.post("/api/settings/llm")
def api_update_llm_settings(req: LLMSettingsRequest) -> dict[str, Any]:
    set_setting("llm_base_url", req.base_url.strip().rstrip("/"))
    set_setting("llm_model", req.model.strip())
    if req.api_key is not None and req.api_key.strip():
        set_setting("llm_api_key", req.api_key.strip())
    cfg = get_llm_settings()
    return {
        "saved": True,
        "base_url": cfg["base_url"],
        "model": cfg["model"],
        "has_key": bool(cfg["api_key"]),
        "masked_key": _mask_key(cfg["api_key"]),
    }


@app.post("/api/settings/llm/test")
def api_test_llm_settings(req: LLMSettingsRequest) -> dict[str, Any]:
    cfg = get_llm_settings()
    key = (req.api_key or "").strip() or cfg["api_key"]
    ok, msg = test_llm_connection(req.base_url.strip(), key, req.model.strip())
    return {"ok": ok, "message": msg}


# ---------------- 行业比较 / 多方法估值 / 组合 / 风险 ----------------

_BENCH_CACHE: dict[str, Any] = {"ts": 0.0, "rets": None}


def _benchmark_returns() -> list[float] | None:
    """全池等权日收益，作为 Beta 与组合基准（10 分钟缓存）。"""
    import time as _time

    now = _time.time()
    if _BENCH_CACHE["rets"] is not None and now - float(_BENCH_CACHE["ts"]) < 600:
        return _BENCH_CACHE["rets"]  # type: ignore[return-value]
    with get_conn() as conn:
        rows = conn.execute(
            """
            SELECT symbol, trade_date, close FROM daily_bars
            WHERE date(trade_date) >= date((SELECT MAX(trade_date) FROM daily_bars), '-420 day')
            ORDER BY trade_date
            """
        ).fetchall()
    by_date: dict[str, dict[str, float]] = {}
    prev: dict[str, float] = {}
    for r in rows:
        sym, d, c = r["symbol"], r["trade_date"], r["close"]
        if not c:
            continue
        p0 = prev.get(sym)
        if p0 and p0 > 0:
            by_date.setdefault(d, {})[sym] = c / p0 - 1
        prev[sym] = c
    rets = []
    for d in sorted(by_date):
        vals = list(by_date[d].values())
        if vals:
            rets.append(sum(vals) / len(vals))
    _BENCH_CACHE["rets"] = rets or None
    _BENCH_CACHE["ts"] = now
    return _BENCH_CACHE["rets"]  # type: ignore[return-value]


def _sector_member_rows(sector_id: str) -> list[dict[str, Any]]:
    stocks = list_stocks(sector_id=sector_id, include_filtered=True)
    out = []
    for st in stocks:
        with get_conn() as conn:
            val = conn.execute("SELECT * FROM valuations WHERE symbol = ?", (st["symbol"],)).fetchone()
            fin = conn.execute(
                "SELECT * FROM financial_snapshots WHERE symbol = ? ORDER BY report_date DESC LIMIT 1",
                (st["symbol"],),
            ).fetchone()
        v = dict(val) if val else {}
        f = dict(fin) if fin else {}
        row = {
            "symbol": st["symbol"],
            "name": st["name"],
            "status": st.get("status"),
            "price": v.get("current_price"),
            "pe": v.get("pe_ttm"),
            "pb": v.get("pb"),
            "ps": v.get("ps_ttm"),
            "pe_pct": v.get("pe_percentile_5y"),
            "pb_pct": v.get("pb_percentile_5y"),
            "margin_raw": v.get("margin_raw_pct") if v.get("margin_raw_pct") is not None else v.get("margin_of_safety_pct"),
            "margin_time_adj": v.get("time_adjusted_margin_pct"),
            "years_to_target": v.get("years_to_target"),
            "margin_quality": v.get("margin_quality"),
            "cycle_stage": v.get("cycle_stage"),
            "valuation_status": v.get("valuation_status"),
            "rank_score": v.get("rank_score"),
            "roe": f.get("roe"),
            "yoy_deducted": f.get("yoy_deducted_profit"),
            "yoy_rev": f.get("yoy_rev"),
            "debt_ratio": f.get("debt_ratio"),
            "ocf": f.get("ocf"),
            "net_profit": f.get("net_profit"),
            "report_date": f.get("report_date"),
        }
        attach_rank({**v, "rank_score": None})
        ranked = {
            "margin_time_adj_pct": row["margin_time_adj"],
            "margin_raw_pct": row["margin_raw"],
            "years_to_target": row["years_to_target"],
            "cycle_stage": row["cycle_stage"],
            "margin_quality": row["margin_quality"],
            "hype_warning": v.get("hype_warning"),
            "valuation_status": row["valuation_status"],
        }
        attach_rank(ranked)
        row["rank_score"] = ranked.get("rank_score")
        out.append(row)
    return out


@app.get("/api/compare/{sector_id}")
def api_sector_compare(sector_id: str) -> dict[str, Any]:
    sectors = {s["id"]: s for s in list_sectors()}
    if sector_id not in sectors:
        raise HTTPException(status_code=404, detail=f"未找到赛道 {sector_id}")
    rows = _sector_member_rows(sector_id)
    return build_sector_comparison(sectors[sector_id], rows)


@app.get("/api/compare")
def api_compare_overview() -> list[dict[str, Any]]:
    """所有赛道各自的最优标的与赛道内估值中位，用于快速找行业里的性价比。"""
    out = []
    for sec in list_sectors():
        rows = _sector_member_rows(sec["id"])
        if not rows:
            continue
        comp = build_sector_comparison(sec, rows)
        out.append(
            {
                "sector_id": sec["id"],
                "sector_name": sec["name"],
                "medians": comp["medians"],
                "summary": comp["summary"],
                "count": comp["summary"]["count"],
            }
        )
    return out


@app.get("/api/methods/{symbol}")
def api_stock_methods(symbol: str) -> dict[str, Any]:
    sym = normalize_symbol(symbol)
    with get_conn() as conn:
        st = conn.execute(
            "SELECT st.*, sc.valuation_template FROM stocks st JOIN sectors sc ON sc.id = st.sector_id WHERE st.symbol = ?",
            (sym,),
        ).fetchone()
        if not st:
            raise HTTPException(status_code=404, detail=f"未找到股票 {sym}")
        val = conn.execute("SELECT * FROM valuations WHERE symbol = ?", (sym,)).fetchone()
    valuation = dict(val) if val else None
    if valuation:
        valuation["breakdown"] = json.loads(valuation.pop("breakdown_json") or "{}")
    bars = _load_bars(sym, limit=760)
    fins = _load_financials(sym, limit=10)
    return analyze_methods(bars, fins, valuation, template=st["valuation_template"] or "manufacturing_pe_dcf")


@app.get("/api/risk/overview")
def api_risk_overview(limit: int = 200) -> dict[str, Any]:
    stocks = list_stocks(include_filtered=True)
    bench = _benchmark_returns()
    items = []
    for st in stocks:
        with get_conn() as conn:
            val = conn.execute("SELECT * FROM valuations WHERE symbol = ?", (st["symbol"],)).fetchone()
        valuation = dict(val) if val else None
        if valuation:
            valuation["breakdown"] = json.loads(valuation.pop("breakdown_json") or "{}")
        bars = _load_bars(st["symbol"], limit=760)
        fins = _load_financials(st["symbol"], limit=10)
        r = assess_stock_risk(fins, bars, valuation, bench)
        items.append(
            {
                "symbol": st["symbol"],
                "name": st["name"],
                "sector_id": st["sector_id"],
                "risk_score": r["risk_score"],
                "risk_grade": r["risk_grade"],
                "risk_grade_cn": r["risk_grade_cn"],
                "dimension_scores": r["dimension_scores"],
                "top_flags": [f["text"] for f in r["flags"] if f["level"] != "low"][:3],
                "metrics": r["metrics"],
                "margin_time_adj_pct": (valuation or {}).get("time_adjusted_margin_pct"),
                "pe_percentile_5y": (valuation or {}).get("pe_percentile_5y"),
            }
        )
    items.sort(key=lambda x: -x["risk_score"])
    high = [i for i in items if i["risk_grade"] == "high"]
    grade_counts = {"high": 0, "medium": 0, "low": 0}
    for i in items:
        grade_counts[i["risk_grade"]] = grade_counts.get(i["risk_grade"], 0) + 1
    return {
        "count": len(items),
        "high_risk_count": len(high),
        "grade_counts": grade_counts,
        "items": items[:limit],
        "all_count": len(items),
    }


@app.get("/api/risk/{symbol}")
def api_stock_risk(symbol: str) -> dict[str, Any]:
    sym = normalize_symbol(symbol)
    with get_conn() as conn:
        st = conn.execute("SELECT * FROM stocks WHERE symbol = ?", (sym,)).fetchone()
        if not st:
            raise HTTPException(status_code=404, detail=f"未找到股票 {sym}")
        val = conn.execute("SELECT * FROM valuations WHERE symbol = ?", (sym,)).fetchone()
    valuation = dict(val) if val else None
    if valuation:
        valuation["breakdown"] = json.loads(valuation.pop("breakdown_json") or "{}")
    bars = _load_bars(sym, limit=760)
    fins = _load_financials(sym, limit=10)
    out = assess_stock_risk(fins, bars, valuation, _benchmark_returns())
    out["symbol"] = sym
    out["name"] = st["name"]
    out["sector_id"] = st["sector_id"]
    return out


class PositionRequest(BaseModel):
    symbol: str
    shares: float = Field(gt=0)
    cost_price: float = Field(ge=0)
    note: str = ""


class CashRequest(BaseModel):
    amount: float = 0.0


@app.get("/api/portfolio")
def api_portfolio() -> dict[str, Any]:
    positions = list_positions()
    if not positions:
        return {"positions": [], "totals": {"market_value": 0, "cost": 0, "pnl": 0, "pnl_pct": None, "cash": get_portfolio_cash(), "position_count": 0},
                "concentration": {"top1_pct": 0, "top5_pct": 0, "sector_hhi": 0, "sector_weights": []},
                "performance": {"portfolio": {}, "benchmark": {}, "alpha_pct": None, "nav_series": []},
                "warnings": ["暂无持仓，添加持仓后生成组合曲线与集中度分析"]}
    stocks = {s["symbol"]: s for s in list_stocks(include_filtered=True)}
    sector_names = {s["id"]: s["name"] for s in list_sectors()}
    bars_map: dict[str, list[dict[str, Any]]] = {}
    with get_conn() as conn:
        for p in positions:
            rows = conn.execute(
                "SELECT trade_date, close FROM daily_bars WHERE symbol = ? ORDER BY trade_date DESC LIMIT 260",
                (p["symbol"],),
            ).fetchall()
            bars_map[p["symbol"]] = [dict(r) for r in reversed(rows)]
        # 基准需要全池
        all_rows = conn.execute(
            """
            SELECT symbol, trade_date, close FROM daily_bars
            WHERE date(trade_date) >= date((SELECT MAX(trade_date) FROM daily_bars), '-320 day')
            ORDER BY trade_date
            """
        ).fetchall()
    pool: dict[str, list[dict[str, Any]]] = {}
    for r in all_rows:
        pool.setdefault(r["symbol"], []).append(dict(r))
    merged = {**pool, **bars_map}
    result = build_portfolio(positions, merged, stocks, sector_names, get_portfolio_cash())
    return result


@app.post("/api/portfolio")
def api_portfolio_add(req: PositionRequest) -> dict[str, Any]:
    sym = normalize_symbol(req.symbol)
    upsert_position(sym, req.shares, req.cost_price, req.note)
    return {"ok": True, "symbol": sym}


@app.delete("/api/portfolio/{symbol}")
def api_portfolio_delete(symbol: str) -> dict[str, Any]:
    delete_position(normalize_symbol(symbol))
    return {"ok": True}


@app.post("/api/portfolio/cash")
def api_portfolio_cash(req: CashRequest) -> dict[str, Any]:
    set_portfolio_cash(req.amount)
    return {"ok": True, "cash": req.amount}


# ── 智能资产配置与组合风控诊断实验室 (Portfolio Risk Lab) ───────────────

class LabAssetItem(BaseModel):
    symbol: str = Field(..., min_length=1)
    weight: float = Field(ge=0.0)


class BlViewItem(BaseModel):
    type: str = Field(default="absolute", pattern="^(absolute|relative)$")
    asset: str = ""
    asset_a: str = ""
    asset_b: str = ""
    expected_return_pct: float = 0.0
    confidence_pct: float = Field(default=65.0, ge=5.0, le=99.0)


class PortfolioLabAnalyzeRequest(BaseModel):
    assets: list[LabAssetItem] = Field(..., min_length=1)
    start_date: str = "2020-01-01"
    end_date: str = Field(default_factory=lambda: date.today().isoformat())
    benchmark: str = "000300"
    risk_free_pct: float = Field(default=2.0, ge=0.0, le=15.0)


class PortfolioLabOptimizeRequest(PortfolioLabAnalyzeRequest):
    max_weight_pct: float = Field(default=40.0, ge=10.0, le=100.0)
    use_ledoit_wolf: bool = True
    bl_views: list[BlViewItem] = Field(default_factory=list)


class PortfolioLabStressRequest(BaseModel):
    assets: list[LabAssetItem] = Field(..., min_length=1)
    start_date: str = "2020-01-01"
    end_date: str = Field(default_factory=lambda: date.today().isoformat())
    benchmark: str = "000300"
    risk_free_pct: float = Field(default=2.0, ge=0.0, le=15.0)
    max_weight_pct: float = Field(default=40.0, ge=10.0, le=100.0)
    use_ledoit_wolf: bool = True


PORTFOLIO_TEMPLATES: dict[str, dict[str, Any]] = {
    "all_weather": {
        "id": "all_weather",
        "name": "模板A：全天候股债黄金配置",
        "description": "跨大类资产低相关性均衡组合：A股核心宽基 + 十年期国债 + 黄金 + 纳指科技",
        "benchmark": "000300",
        "assets": [
            {"symbol": "510300", "name": "沪深300ETF", "weight": 30.0},
            {"symbol": "511010", "name": "国债ETF", "weight": 40.0},
            {"symbol": "518880", "name": "黄金ETF", "weight": 15.0},
            {"symbol": "513100", "name": "纳指ETF", "weight": 15.0},
        ],
    },
    "tech_growth": {
        "id": "tech_growth",
        "name": "模板B：高弹性科技成长组合",
        "description": "聚焦新能源电池、AI 算力光模块与半导体设备的高贝塔成长赛道",
        "benchmark": "399006",
        "assets": [
            {"symbol": "300750", "name": "宁德时代", "weight": 30.0},
            {"symbol": "601138", "name": "工业富联", "weight": 25.0},
            {"symbol": "300308", "name": "中际旭创", "weight": 25.0},
            {"symbol": "002371", "name": "北方华创", "weight": 20.0},
        ],
    },
    "fund_mix": {
        "id": "fund_mix",
        "name": "模板C：股债基金混搭（含场外基金）",
        "description": "主动权益场外基金 + 国债ETF + 黄金ETF + 纳指ETF，跨场内外资产联合回测",
        "benchmark": "000300",
        "assets": [
            {"symbol": "110011", "name": "易方达优质精选混合", "weight": 35.0},
            {"symbol": "511010", "name": "国债ETF", "weight": 35.0},
            {"symbol": "518880", "name": "黄金ETF", "weight": 15.0},
            {"symbol": "513100", "name": "纳指ETF", "weight": 15.0},
        ],
    },
}


def _dedup_and_weight(assets: list[LabAssetItem]) -> tuple[list[str], dict[str, float]]:
    merged: dict[str, float] = {}
    order: list[str] = []
    for item in assets:
        digits = re.sub(r"\D", "", item.symbol or "")
        key = digits if len(digits) == 6 else item.symbol.strip()
        if key not in merged:
            merged[key] = 0.0
            order.append(key)
        merged[key] += max(0.0, float(item.weight))
    if not order:
        raise ValueError("请至少添加一个有效的资产代码")
    return order, merged


@app.get("/api/portfolio-lab/templates")
def api_portfolio_lab_templates() -> dict[str, Any]:
    return {
        "templates": list(PORTFOLIO_TEMPLATES.values()),
        "benchmarks": [
            {"code": "000300", "name": "沪深300指数"},
            {"code": "000905", "name": "中证500指数"},
            {"code": "399006", "name": "创业板指"},
            {"code": "000001", "name": "上证指数"},
        ],
    }


@app.post("/api/portfolio-lab/analyze")
def api_portfolio_lab_analyze(req: PortfolioLabAnalyzeRequest) -> dict[str, Any]:
    try:
        raw_syms, raw_w = _dedup_and_weight(req.assets)
        aligned = fetch_aligned_prices(raw_syms, req.start_date, req.end_date, benchmark=req.benchmark)
        norm_w = normalize_weights(raw_w, list(aligned["prices_df"].columns))
        diag = compute_portfolio_diagnostics(
            prices_df=aligned["prices_df"],
            weights=norm_w,
            benchmark_series=aligned["benchmark_series"],
            risk_free_rate=req.risk_free_pct / 100.0,
            names=aligned["names"],
            benchmark_name=aligned["benchmark_name"] or req.benchmark,
        )
        diag["coverage"] = aligned["coverage"]
        diag["aligned_start"] = aligned["aligned_start"]
        diag["aligned_end"] = aligned["aligned_end"]
        diag["aligned_days"] = aligned["aligned_days"]
        return diag
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"组合分析计算异常：{exc}") from exc


@app.post("/api/portfolio-lab/optimize")
def api_portfolio_lab_optimize(req: PortfolioLabOptimizeRequest) -> dict[str, Any]:
    try:
        raw_syms, raw_w = _dedup_and_weight(req.assets)
        aligned = fetch_aligned_prices(raw_syms, req.start_date, req.end_date, benchmark=req.benchmark)
        norm_w = normalize_weights(raw_w, list(aligned["prices_df"].columns))
        views_payload = [
            {
                "type": v.type,
                "asset": re.sub(r"\D", "", v.asset) or v.asset,
                "asset_a": re.sub(r"\D", "", v.asset_a) or v.asset_a,
                "asset_b": re.sub(r"\D", "", v.asset_b) or v.asset_b,
                "expected_return": v.expected_return_pct / 100.0,
                "confidence": v.confidence_pct / 100.0,
            }
            for v in req.bl_views
        ]
        opt = run_portfolio_optimization(
            prices_df=aligned["prices_df"],
            current_weights=norm_w,
            risk_free_rate=req.risk_free_pct / 100.0,
            max_weight=req.max_weight_pct / 100.0,
            use_ledoit_wolf=req.use_ledoit_wolf,
            bl_views=views_payload,
            names=aligned["names"],
        )
        opt["aligned_start"] = aligned["aligned_start"]
        opt["aligned_end"] = aligned["aligned_end"]
        opt["aligned_days"] = aligned["aligned_days"]
        return opt
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"组合优化求解异常：{exc}") from exc


@app.post("/api/portfolio-lab/stress-test")
def api_portfolio_lab_stress(req: PortfolioLabStressRequest) -> dict[str, Any]:
    try:
        raw_syms, raw_w = _dedup_and_weight(req.assets)
        aligned = fetch_aligned_prices(raw_syms, req.start_date, req.end_date, benchmark=req.benchmark)
        norm_w = normalize_weights(raw_w, list(aligned["prices_df"].columns))
        # 先在用户回测窗口上直接求解 Risk Parity 最优权重（跳过无关的蒙特卡洛模拟以提速）
        returns_df = aligned["prices_df"].pct_change().dropna(how="any")
        if len(returns_df) < 20:
            raise ValueError("区间内有效交易日少于 20 天，无法计算风险平价权重")
        cov, _ = estimate_covariance(returns_df, use_ledoit_wolf=req.use_ledoit_wolf)
        w_rp_arr, _, _ = optimize_risk_parity(cov, max_weight=req.max_weight_pct / 100.0)
        syms = list(aligned["prices_df"].columns)
        rp_w = {syms[i]: float(w_rp_arr[i]) for i in range(len(syms))}
        stress = run_stress_tests(
            full_prices_map=aligned["full_series_map"],
            current_weights=norm_w,
            rp_weights=rp_w,
            benchmark_series=aligned["benchmark_full"],
            asset_names=aligned["names"],
            benchmark_name=aligned["benchmark_name"] or req.benchmark,
        )
        return stress
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"压力测试计算异常：{exc}") from exc
