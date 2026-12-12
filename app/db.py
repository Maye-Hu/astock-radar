"""SQLite 数据库初始化与持久化访问层。"""

from __future__ import annotations

import json
import shutil
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Iterator

from app.config import CONFIG

BASE_DIR = Path(__file__).resolve().parent.parent


def now_iso() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


@contextmanager
def get_conn() -> Iterator[sqlite3.Connection]:
    conn = sqlite3.connect(str(CONFIG.db_path), timeout=30.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA foreign_keys=ON;")
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


_COLUMN_MIGRATIONS: dict[str, dict[str, str]] = {
    "valuations": {
        "margin_raw_pct": "REAL",
        "time_adjusted_margin_pct": "REAL",
        "time_label": "TEXT NOT NULL DEFAULT ''",
        "years_to_target": "REAL NOT NULL DEFAULT 0.0",
        "margin_quality": "TEXT NOT NULL DEFAULT 'low'",
        "cycle_stage": "TEXT NOT NULL DEFAULT 'neutral'",
        "cycle_json": "TEXT NOT NULL DEFAULT '{}'",
        "peak_low_pe": "INTEGER NOT NULL DEFAULT 0",
    },
    "deep_reports": {
        "margin_credibility": "TEXT NOT NULL DEFAULT ''",
        "time_to_thesis_months": "REAL NOT NULL DEFAULT 0.0",
        "time_risk": "TEXT NOT NULL DEFAULT ''",
        "gate_tier": "TEXT NOT NULL DEFAULT ''",
        "excerpt_chars": "INTEGER NOT NULL DEFAULT 0",
    },
    "financial_snapshots": {
        "net_margin": "REAL",
        "asset_turnover": "REAL",
        "equity_multiplier": "REAL",
        "capex": "REAL",
        "fcf": "REAL",
    },
}


def _ensure_columns(conn: sqlite3.Connection) -> None:
    """轻量迁移：老库缺少新列时自动补齐，避免删库重建。"""
    for table, columns in _COLUMN_MIGRATIONS.items():
        existing = {row["name"] for row in conn.execute(f"PRAGMA table_info({table})")}
        if not existing:
            continue
        for name, decl in columns.items():
            if name not in existing:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {decl}")


def ensure_seed_database() -> bool:
    """容器首次启动时，把随包分发的种子库复制到可写位置。

    云端平台（Hugging Face / Render / Koyeb / Vercel）的磁盘多为一次性，
    数据库会在每次重启后消失；这里用包内的 seed/radar.db 兜底，
    让访问者一打开就能看到完整数据，而不必现场抓取。
    """
    target = CONFIG.db_path
    if target.exists() and target.stat().st_size > 0:
        return False
    seed = BASE_DIR / "seed" / "radar.db"
    if not seed.exists() or seed.stat().st_size == 0:
        return False
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(seed, target)
        return True
    except OSError:
        return False


def init_db() -> None:
    ensure_seed_database()

    with get_conn() as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS sectors (
                id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                valuation_template TEXT NOT NULL,
                keywords_json TEXT NOT NULL DEFAULT '[]',
                description TEXT NOT NULL DEFAULT '',
                is_preset INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS stocks (
                symbol TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                sector_id TEXT NOT NULL,
                market TEXT NOT NULL,
                is_st INTEGER NOT NULL DEFAULT 0,
                status TEXT NOT NULL DEFAULT 'active',
                filter_reason TEXT NOT NULL DEFAULT '',
                industry_sub TEXT NOT NULL DEFAULT '',
                added_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                FOREIGN KEY (sector_id) REFERENCES sectors(id)
            );

            CREATE TABLE IF NOT EXISTS daily_bars (
                symbol TEXT NOT NULL,
                trade_date TEXT NOT NULL,
                close REAL,
                pct_chg REAL,
                turnover_rate REAL,
                amount REAL,
                pe_ttm REAL,
                pb REAL,
                ps_ttm REAL,
                total_mv REAL,
                PRIMARY KEY (symbol, trade_date),
                FOREIGN KEY (symbol) REFERENCES stocks(symbol) ON DELETE CASCADE
            );

            CREATE TABLE IF NOT EXISTS financial_snapshots (
                symbol TEXT NOT NULL,
                report_date TEXT NOT NULL,
                eps REAL,
                bps REAL,
                roe REAL,
                revenue REAL,
                net_profit REAL,
                deducted_profit REAL,
                ocf REAL,
                total_shares REAL,
                debt_ratio REAL,
                yoy_rev REAL,
                yoy_deducted_profit REAL,
                net_margin REAL,
                asset_turnover REAL,
                equity_multiplier REAL,
                capex REAL,
                fcf REAL,
                source TEXT NOT NULL DEFAULT '',
                updated_at TEXT NOT NULL,
                PRIMARY KEY (symbol, report_date),
                FOREIGN KEY (symbol) REFERENCES stocks(symbol) ON DELETE CASCADE
            );

            CREATE TABLE IF NOT EXISTS public_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                symbol TEXT,
                sector_id TEXT,
                event_type TEXT NOT NULL,
                title TEXT NOT NULL,
                published_at TEXT NOT NULL,
                source TEXT NOT NULL,
                url TEXT NOT NULL DEFAULT '',
                content_snippet TEXT NOT NULL DEFAULT '',
                content_hash TEXT NOT NULL UNIQUE,
                ai_analyzed INTEGER NOT NULL DEFAULT 0,
                ai_sentiment TEXT NOT NULL DEFAULT 'neutral',
                ai_impact_level TEXT NOT NULL DEFAULT 'low',
                ai_summary TEXT NOT NULL DEFAULT '',
                ai_growth_delta_pct REAL NOT NULL DEFAULT 0.0,
                ai_catalysts_json TEXT NOT NULL DEFAULT '[]',
                ai_risks_json TEXT NOT NULL DEFAULT '[]',
                created_at TEXT NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_events_symbol_time
                ON public_events(symbol, published_at DESC);

            CREATE TABLE IF NOT EXISTS valuations (
                symbol TEXT PRIMARY KEY,
                updated_at TEXT NOT NULL,
                template_used TEXT NOT NULL,
                current_price REAL,
                conservative_price REAL,
                neutral_price REAL,
                optimistic_price REAL,
                margin_of_safety_pct REAL,
                valuation_status TEXT NOT NULL,
                confidence_level TEXT NOT NULL,
                pe_ttm REAL,
                pb REAL,
                ps_ttm REAL,
                pe_percentile_5y REAL,
                pb_percentile_5y REAL,
                peer_median_pe REAL,
                peer_median_pb REAL,
                base_growth_pct REAL,
                ai_growth_adj_pct REAL NOT NULL DEFAULT 0.0,
                hype_warning INTEGER NOT NULL DEFAULT 0,
                hype_reasons_json TEXT NOT NULL DEFAULT '[]',
                breakdown_json TEXT NOT NULL DEFAULT '{}',
                summary_text TEXT NOT NULL DEFAULT '',
                margin_raw_pct REAL,
                time_adjusted_margin_pct REAL,
                time_label TEXT NOT NULL DEFAULT '',
                years_to_target REAL NOT NULL DEFAULT 0.0,
                margin_quality TEXT NOT NULL DEFAULT 'low',
                cycle_stage TEXT NOT NULL DEFAULT 'neutral',
                cycle_json TEXT NOT NULL DEFAULT '{}',
                peak_low_pe INTEGER NOT NULL DEFAULT 0,
                FOREIGN KEY (symbol) REFERENCES stocks(symbol) ON DELETE CASCADE
            );

            -- 每日估值快照：valuations 只有"最新一版"，本表按交易日留痕，
            -- 用于「今天 vs 昨天」的变化对比与分位趋势线（同一交易日重复计算只覆盖，不新增）
            CREATE TABLE IF NOT EXISTS valuation_daily (
                symbol TEXT NOT NULL,
                trade_date TEXT NOT NULL,
                created_at TEXT NOT NULL,
                price REAL,
                pe_ttm REAL,
                pb REAL,
                pe_pct REAL,
                pb_pct REAL,
                margin_pct REAL,
                time_margin_pct REAL,
                status TEXT NOT NULL DEFAULT 'fair',
                confidence REAL NOT NULL DEFAULT 0,
                cons_price REAL,
                neut_price REAL,
                opt_price REAL,
                cycle_stage TEXT NOT NULL DEFAULT 'neutral',
                rank_score REAL,
                PRIMARY KEY (symbol, trade_date)
            );

            CREATE INDEX IF NOT EXISTS idx_valuation_daily_date
                ON valuation_daily(trade_date DESC);

            CREATE TABLE IF NOT EXISTS sync_runs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                started_at TEXT NOT NULL,
                finished_at TEXT,
                trigger_type TEXT NOT NULL,
                total_stocks INTEGER NOT NULL DEFAULT 0,
                success_count INTEGER NOT NULL DEFAULT 0,
                failed_count INTEGER NOT NULL DEFAULT 0,
                new_events_count INTEGER NOT NULL DEFAULT 0,
                ai_calls_count INTEGER NOT NULL DEFAULT 0,
                status TEXT NOT NULL,
                error_log TEXT NOT NULL DEFAULT ''
            );

            CREATE TABLE IF NOT EXISTS deep_reports (
                symbol TEXT PRIMARY KEY,
                doc_title TEXT NOT NULL,
                doc_date TEXT NOT NULL,
                doc_url TEXT NOT NULL,
                margin_at_trigger REAL,
                verdict TEXT NOT NULL,
                core_thesis TEXT NOT NULL,
                catalysts_json TEXT NOT NULL DEFAULT '[]',
                risks_json TEXT NOT NULL DEFAULT '[]',
                growth_adj_suggestion_pct REAL NOT NULL DEFAULT 0.0,
                model_used TEXT NOT NULL DEFAULT '',
                margin_credibility TEXT NOT NULL DEFAULT '',
                time_to_thesis_months REAL NOT NULL DEFAULT 0.0,
                time_risk TEXT NOT NULL DEFAULT '',
                gate_tier TEXT NOT NULL DEFAULT '',
                excerpt_chars INTEGER NOT NULL DEFAULT 0,
                updated_at TEXT NOT NULL,
                FOREIGN KEY (symbol) REFERENCES stocks(symbol) ON DELETE CASCADE
            );

            CREATE TABLE IF NOT EXISTS settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS source_stats (
                key TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                kind TEXT NOT NULL DEFAULT 'news',
                window_hours INTEGER NOT NULL DEFAULT 24,
                last_run_at TEXT,
                last_success_at TEXT,
                last_count INTEGER NOT NULL DEFAULT 0,
                last_matched INTEGER NOT NULL DEFAULT 0,
                ok_runs INTEGER NOT NULL DEFAULT 0,
                fail_runs INTEGER NOT NULL DEFAULT 0,
                empty_runs INTEGER NOT NULL DEFAULT 0,
                last_error TEXT NOT NULL DEFAULT '',
                avg_fetched REAL NOT NULL DEFAULT 0.0
            );

            CREATE TABLE IF NOT EXISTS sector_cycles (
                sector_id TEXT PRIMARY KEY,
                stage TEXT NOT NULL,
                label TEXT NOT NULL,
                payload_json TEXT NOT NULL DEFAULT '{}',
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS positions (
                symbol TEXT PRIMARY KEY,
                shares REAL NOT NULL,
                cost_price REAL NOT NULL,
                note TEXT NOT NULL DEFAULT '',
                opened_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS ai_explain (
                symbol TEXT PRIMARY KEY,
                payload_hash TEXT NOT NULL,
                model TEXT NOT NULL DEFAULT '',
                content_json TEXT NOT NULL,
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS asset_bars_cache (
                asset_key TEXT NOT NULL,
                trade_date TEXT NOT NULL,
                close REAL NOT NULL,
                updated_at TEXT NOT NULL,
                PRIMARY KEY (asset_key, trade_date)
            );

            CREATE INDEX IF NOT EXISTS idx_asset_bars_key_date
                ON asset_bars_cache(asset_key, trade_date);
            """
        )
        _ensure_columns(conn)


def get_setting(key: str, default: str = "") -> str:
    with get_conn() as conn:
        row = conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
        return str(row["value"]) if row else default


def set_setting(key: str, value: str) -> None:
    with get_conn() as conn:
        conn.execute(
            """
            INSERT INTO settings (key, value, updated_at)
            VALUES (?, ?, ?)
            ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at
            """,
            (key, value, now_iso()),
        )


def get_llm_settings() -> dict[str, str]:
    base_url = get_setting("llm_base_url", CONFIG.default_llm_base_url).strip() or CONFIG.default_llm_base_url
    api_key = get_setting("llm_api_key", CONFIG.default_llm_api_key).strip() or CONFIG.default_llm_api_key
    model = get_setting("llm_model", CONFIG.default_llm_model).strip() or CONFIG.default_llm_model
    return {"base_url": base_url.rstrip("/"), "api_key": api_key, "model": model}


def upsert_sector(
    sector_id: str,
    name: str,
    valuation_template: str,
    keywords: list[str],
    description: str = "",
    is_preset: bool = False,
) -> None:
    with get_conn() as conn:
        conn.execute(
            """
            INSERT INTO sectors (id, name, valuation_template, keywords_json, description, is_preset, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                name = excluded.name,
                valuation_template = excluded.valuation_template,
                keywords_json = excluded.keywords_json,
                description = excluded.description
            """,
            (
                sector_id,
                name,
                valuation_template,
                json.dumps(keywords, ensure_ascii=False),
                description,
                1 if is_preset else 0,
                now_iso(),
            ),
        )


def detect_market(symbol: str) -> str:
    s = symbol.strip()
    if s.startswith(("6", "9")):
        return "SH"
    if s.startswith(("0", "3", "2")):
        return "SZ"
    return "BJ"


def upsert_stock(
    symbol: str,
    name: str,
    sector_id: str,
    industry_sub: str = "",
    is_st: bool = False,
    status: str = "active",
    filter_reason: str = "",
) -> None:
    sym = symbol.strip()
    ts = now_iso()
    with get_conn() as conn:
        conn.execute(
            """
            INSERT INTO stocks (symbol, name, sector_id, market, is_st, status, filter_reason, industry_sub, added_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(symbol) DO UPDATE SET
                name = CASE WHEN excluded.name != '' THEN excluded.name ELSE stocks.name END,
                sector_id = excluded.sector_id,
                industry_sub = CASE WHEN excluded.industry_sub != '' THEN excluded.industry_sub ELSE stocks.industry_sub END,
                is_st = excluded.is_st,
                status = excluded.status,
                filter_reason = excluded.filter_reason,
                updated_at = excluded.updated_at
            """,
            (sym, name, sector_id, detect_market(sym), 1 if is_st else 0, status, filter_reason, industry_sub, ts, ts),
        )


def list_sectors() -> list[dict[str, Any]]:
    with get_conn() as conn:
        rows = conn.execute(
            """
            SELECT s.*, COUNT(CASE WHEN st.status = 'active' THEN 1 END) AS active_count
            FROM sectors s
            LEFT JOIN stocks st ON st.sector_id = s.id
            GROUP BY s.id
            ORDER BY s.is_preset DESC, s.created_at ASC
            """
        ).fetchall()
    result = []
    for r in rows:
        item = dict(r)
        item["keywords"] = json.loads(item.pop("keywords_json") or "[]")
        result.append(item)
    return result


def list_stocks(sector_id: str | None = None, include_filtered: bool = False) -> list[dict[str, Any]]:
    sql = """
        SELECT st.*, sc.name AS sector_name, sc.valuation_template,
               v.current_price, v.conservative_price, v.neutral_price, v.optimistic_price,
               v.margin_of_safety_pct, v.valuation_status, v.confidence_level,
               v.pe_ttm, v.pb, v.ps_ttm, v.pe_percentile_5y, v.pb_percentile_5y,
               v.base_growth_pct, v.ai_growth_adj_pct, v.hype_warning, v.hype_reasons_json,
               v.breakdown_json, v.updated_at AS valuation_updated_at,
               v.margin_raw_pct, v.time_adjusted_margin_pct, v.time_label, v.years_to_target,
               v.margin_quality, v.cycle_stage, v.cycle_json, v.peak_low_pe,
               dr.verdict AS deep_verdict, dr.doc_title AS deep_doc_title,
               dr.margin_credibility, dr.time_to_thesis_months, dr.time_risk, dr.gate_tier,
               dr.updated_at AS deep_updated_at
        FROM stocks st
        JOIN sectors sc ON sc.id = st.sector_id
        LEFT JOIN valuations v ON v.symbol = st.symbol
        LEFT JOIN deep_reports dr ON dr.symbol = st.symbol
        WHERE 1=1
    """
    params: list[Any] = []
    if sector_id:
        sql += " AND st.sector_id = ?"
        params.append(sector_id)
    if not include_filtered:
        sql += " AND st.status = 'active'"
    sql += " ORDER BY COALESCE(v.time_adjusted_margin_pct, v.margin_of_safety_pct, -999) DESC, st.symbol ASC"
    with get_conn() as conn:
        rows = conn.execute(sql, params).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        d["hype_reasons"] = json.loads(d.pop("hype_reasons_json") or "[]")
        bd = json.loads(d.pop("breakdown_json") or "{}")
        d["time_horizons"] = bd.get("time_horizons") or {}
        d["time_plan"] = bd.get("time_plan") or {}
        d["regime_shift_note"] = bd.get("regime_shift_note", "")
        d["raw_growth_pct"] = bd.get("raw_growth_pct")
        d["growth_note"] = bd.get("growth_note", "")
        d["cycle"] = json.loads(d.pop("cycle_json") or "{}") or (bd.get("cycle") or {})
        out.append(d)
    return out


def upsert_source_stat(
    key: str,
    name: str,
    kind: str,
    window_hours: int,
    fetched: int,
    matched: int,
    ok: bool,
    error: str = "",
) -> None:
    """记录每个数据源最近一次抓取的健康度，用于前端展示「哪些源在空转」。"""
    ts = now_iso()
    with get_conn() as conn:
        conn.execute(
            """
            INSERT INTO source_stats (key, name, kind, window_hours, last_run_at, last_success_at,
                                      last_count, last_matched, ok_runs, fail_runs, empty_runs,
                                      last_error, avg_fetched)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(key) DO UPDATE SET
                name = excluded.name,
                kind = excluded.kind,
                window_hours = excluded.window_hours,
                last_run_at = excluded.last_run_at,
                last_success_at = CASE WHEN excluded.last_count > 0 THEN excluded.last_run_at
                                       ELSE source_stats.last_success_at END,
                last_count = excluded.last_count,
                last_matched = excluded.last_matched,
                ok_runs = source_stats.ok_runs + excluded.ok_runs,
                fail_runs = source_stats.fail_runs + excluded.fail_runs,
                empty_runs = source_stats.empty_runs + excluded.empty_runs,
                last_error = excluded.last_error,
                avg_fetched = ROUND((source_stats.avg_fetched * 4 + excluded.avg_fetched) / 5.0, 2)
            """,
            (
                key,
                name,
                kind,
                window_hours,
                ts,
                ts if fetched > 0 else None,
                fetched,
                matched,
                1 if ok else 0,
                0 if ok else 1,
                1 if (ok and fetched == 0) else 0,
                error[:400],
                float(fetched),
            ),
        )


def list_source_stats() -> list[dict[str, Any]]:
    with get_conn() as conn:
        rows = conn.execute("SELECT * FROM source_stats ORDER BY kind ASC, key ASC").fetchall()
    out = []
    for r in rows:
        d = dict(r)
        total = (d.get("ok_runs") or 0) + (d.get("fail_runs") or 0)
        d["success_rate_pct"] = round((d.get("ok_runs") or 0) / total * 100.0, 1) if total else 0.0
        d["empty_rate_pct"] = round((d.get("empty_runs") or 0) / total * 100.0, 1) if total else 0.0
        if d.get("last_error"):
            d["status"] = "error"
        elif (d.get("empty_rate_pct") or 0) >= 60.0:
            d["status"] = "sparse"
        elif (d.get("ok_runs") or 0) == 0:
            d["status"] = "unknown"
        else:
            d["status"] = "ok"
        out.append(d)
    return out


def save_sector_cycles(regimes: dict[str, Any]) -> None:
    """持久化行业周期判定结果，兼容 SectorRegime 对象与 dict 两种入参。"""
    ts = now_iso()
    with get_conn() as conn:
        for sector_id, raw in regimes.items():
            if hasattr(raw, "as_dict"):
                payload = raw.as_dict()
            elif isinstance(raw, dict):
                payload = raw
            else:
                continue
            conn.execute(
                """
                INSERT INTO sector_cycles (sector_id, stage, label, payload_json, updated_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(sector_id) DO UPDATE SET
                    stage = excluded.stage, label = excluded.label,
                    payload_json = excluded.payload_json, updated_at = excluded.updated_at
                """,
                (
                    sector_id,
                    str(payload.get("stage", "neutral")),
                    str(payload.get("label", "周期中性")),
                    json.dumps(payload, ensure_ascii=False),
                    ts,
                ),
            )


def list_sector_cycles() -> dict[str, dict[str, Any]]:
    with get_conn() as conn:
        rows = conn.execute("SELECT * FROM sector_cycles").fetchall()
    return {r["sector_id"]: json.loads(r["payload_json"] or "{}") for r in rows}


def count_deep_reads_today() -> int:
    today = datetime.now().strftime("%Y-%m-%d")
    with get_conn() as conn:
        row = conn.execute(
            "SELECT COUNT(*) AS n FROM deep_reports WHERE substr(updated_at, 1, 10) = ?", (today,)
        ).fetchone()
    return int(row["n"]) if row else 0


def count_events_since(hours: int, symbol: str | None = None) -> int:
    cutoff = (datetime.now() - timedelta(hours=int(hours))).strftime("%Y-%m-%d %H:%M:%S")
    sql = "SELECT COUNT(*) AS n FROM public_events WHERE published_at >= ?"
    params: list[Any] = [cutoff]
    if symbol:
        sql += " AND symbol = ?"
        params.append(symbol)
    with get_conn() as conn:
        row = conn.execute(sql, params).fetchone()
    return int(row["n"]) if row else 0


def list_unmatched_events(days: int = 30, limit: int = 300) -> list[dict[str, Any]]:
    """新闻池中尚未归属任何行业的条目（可被新赛道关键词二次匹配）。"""
    cutoff = (datetime.now() - timedelta(days=int(days))).strftime("%Y-%m-%d %H:%M:%S")
    with get_conn() as conn:
        rows = conn.execute(
            """
            SELECT id, symbol, event_type, title, content_snippet, published_at, source
            FROM public_events
            WHERE published_at >= ? AND (sector_id IS NULL OR sector_id = '')
            ORDER BY published_at DESC LIMIT ?
            """,
            (cutoff, limit),
        ).fetchall()
    return [dict(r) for r in rows]


def update_event_sector(event_id: int, sector_id: str) -> None:
    with get_conn() as conn:
        conn.execute("UPDATE public_events SET sector_id = ? WHERE id = ?", (sector_id, event_id))


def list_positions() -> list[dict[str, Any]]:
    with get_conn() as conn:
        rows = conn.execute("SELECT * FROM positions ORDER BY updated_at DESC").fetchall()
    return [dict(r) for r in rows]


def upsert_position(symbol: str, shares: float, cost_price: float, note: str = "") -> None:
    ts = now_iso()
    with get_conn() as conn:
        conn.execute(
            """
            INSERT INTO positions (symbol, shares, cost_price, note, opened_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(symbol) DO UPDATE SET
                shares = excluded.shares,
                cost_price = excluded.cost_price,
                note = excluded.note,
                updated_at = excluded.updated_at
            """,
            (symbol, float(shares), float(cost_price), note, ts, ts),
        )


def delete_position(symbol: str) -> None:
    with get_conn() as conn:
        conn.execute("DELETE FROM positions WHERE symbol = ?", (symbol,))


def get_portfolio_cash() -> float:
    try:
        return float(get_setting("portfolio_cash", "0") or 0)
    except ValueError:
        return 0.0


def set_portfolio_cash(amount: float) -> None:
    set_setting("portfolio_cash", f"{float(amount):.2f}")


# --------------------------------------------------------------------------
# 每日估值快照（今日 / 昨日对比、分位趋势）
# --------------------------------------------------------------------------
def save_valuation_daily(val: dict[str, Any], trade_date: str, rank_score: float | None = None) -> None:
    """把一次估值结果按交易日落一条；同一交易日重复计算则覆盖当天值。"""
    with get_conn() as conn:
        conn.execute(
            """
            INSERT INTO valuation_daily (
                symbol, trade_date, created_at, price, pe_ttm, pb,
                pe_pct, pb_pct, margin_pct, time_margin_pct, status, confidence,
                cons_price, neut_price, opt_price, cycle_stage, rank_score
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(symbol, trade_date) DO UPDATE SET
                created_at = excluded.created_at,
                price = excluded.price,
                pe_ttm = excluded.pe_ttm,
                pb = excluded.pb,
                pe_pct = excluded.pe_pct,
                pb_pct = excluded.pb_pct,
                margin_pct = excluded.margin_pct,
                time_margin_pct = excluded.time_margin_pct,
                status = excluded.status,
                confidence = excluded.confidence,
                cons_price = excluded.cons_price,
                neut_price = excluded.neut_price,
                opt_price = excluded.opt_price,
                cycle_stage = excluded.cycle_stage,
                rank_score = excluded.rank_score
            """,
            (
                val.get("symbol"),
                trade_date,
                now_iso(),
                val.get("current_price"),
                val.get("pe_ttm"),
                val.get("pb"),
                val.get("pe_percentile_5y"),
                val.get("pb_percentile_5y"),
                val.get("margin_of_safety_pct"),
                val.get("time_adjusted_margin_pct"),
                val.get("valuation_status") or "fair",
                float(val.get("confidence_level") or 0.0)
                if isinstance(val.get("confidence_level"), (int, float))
                else 0.0,
                val.get("conservative_price"),
                val.get("neutral_price"),
                val.get("optimistic_price"),
                val.get("cycle_stage") or "neutral",
                rank_score,
            ),
        )


def list_valuation_daily(trade_date: str) -> dict[str, dict[str, Any]]:
    """某交易日全部个股快照，按 symbol 索引。"""
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT * FROM valuation_daily WHERE trade_date = ?",
            (trade_date,),
        ).fetchall()
    return {r["symbol"]: dict(r) for r in rows}


def valuation_daily_dates(limit: int = 30) -> list[str]:
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT DISTINCT trade_date FROM valuation_daily ORDER BY trade_date DESC LIMIT ?",
            (int(limit),),
        ).fetchall()
    return [r["trade_date"] for r in rows]


def valuation_daily_reliable_dates(limit: int = 30, min_ratio: float = 0.5) -> list[str]:
    """返回全池覆盖率达标的快照日期（过滤因单只股直查产生的稀疏尾日，避免今日速览与归因退化成孤立几只股）。"""
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT trade_date, COUNT(*) AS n FROM valuation_daily "
            "GROUP BY trade_date ORDER BY trade_date DESC LIMIT ?",
            (max(int(limit) * 2, 60),),
        ).fetchall()
    if not rows:
        return []
    peak = max(int(r["n"]) for r in rows)
    threshold = max(3, int(peak * min_ratio)) if peak >= 4 else 1
    reliable = [str(r["trade_date"])[:10] for r in rows if int(r["n"]) >= threshold]
    if not reliable:
        return [str(r["trade_date"])[:10] for r in rows[: int(limit)]]
    return reliable[: int(limit)]


def valuation_daily_series(symbol: str, limit: int = 60) -> list[dict[str, Any]]:
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT trade_date, price, pe_ttm, pe_pct, margin_pct, status "
            "FROM valuation_daily WHERE symbol = ? ORDER BY trade_date DESC LIMIT ?",
            (symbol, int(limit)),
        ).fetchall()
    return [dict(r) for r in reversed(rows)]


def recent_closes() -> dict[str, dict[str, float]]:
    """每只票最近两根 K 线的收盘价：{symbol: {"last": x, "prev": y}}。

    用于在还没有历史快照时，用"昨收价"合成一份对比（口径与今日完全一致，
    只是把价格换成昨天收盘价，目标价与 EPS 假设保持不变）。
    """
    sql = """
        WITH ranked AS (
            SELECT symbol, trade_date, close,
                   ROW_NUMBER() OVER (PARTITION BY symbol ORDER BY trade_date DESC) AS rn
            FROM daily_bars
        )
        SELECT symbol,
               MAX(CASE WHEN rn = 1 THEN close END) AS last_close,
               MAX(CASE WHEN rn = 2 THEN close END) AS prev_close
        FROM ranked
        WHERE rn <= 2
        GROUP BY symbol
    """
    with get_conn() as conn:
        rows = conn.execute(sql).fetchall()
    out: dict[str, dict[str, float]] = {}
    for r in rows:
        out[r["symbol"]] = {
            "last": float(r["last_close"]) if r["last_close"] is not None else None,
            "prev": float(r["prev_close"]) if r["prev_close"] is not None else None,
        }
    return out


def seed_daily_from_latest(trade_date: str) -> int:
    """把 valuations 里的最新一版落成某交易日的快照（首次使用 / 新部署时用）。

    只复制、不重算：目标是让「今日速览」一打开就有内容，第二天起自然积累出
    真实的昨日对比。
    """
    sql = """
        INSERT INTO valuation_daily (
            symbol, trade_date, created_at, price, pe_ttm, pb,
            pe_pct, pb_pct, margin_pct, time_margin_pct, status, confidence,
            cons_price, neut_price, opt_price, cycle_stage, rank_score
        )
        SELECT symbol, ?, ?,
               current_price, pe_ttm, pb,
               pe_percentile_5y, pb_percentile_5y, margin_of_safety_pct, time_adjusted_margin_pct,
               COALESCE(NULLIF(valuation_status, ''), 'fair'), 0,
               conservative_price, neutral_price, optimistic_price,
               COALESCE(NULLIF(cycle_stage, ''), 'neutral'), NULL
        FROM valuations
        WHERE symbol IS NOT NULL
        ON CONFLICT(symbol, trade_date) DO NOTHING
    """
    with get_conn() as conn:
        cur = conn.execute(sql, (trade_date, now_iso()))
        return cur.rowcount or 0


def latest_trade_date(fallback: str = "", min_ratio: float = 0.5) -> str:
    """全库覆盖率达标的最新行情日（过滤仅少数几只股直查拉出的稀疏尾日）。"""
    try:
        with get_conn() as conn:
            rows = conn.execute(
                "SELECT trade_date, COUNT(*) AS n FROM daily_bars "
                "GROUP BY trade_date ORDER BY trade_date DESC LIMIT 30"
            ).fetchall()
        if rows:
            peak = max(int(r["n"]) for r in rows)
            threshold = max(3, int(peak * min_ratio)) if peak >= 4 else 1
            for r in rows:
                if int(r["n"]) >= threshold:
                    return str(r["trade_date"])[:10]
            return str(rows[0]["trade_date"])[:10]
    except Exception:  # noqa: BLE001
        pass
    return fallback


def count_stale_stocks_for_date(trade_date: str) -> int:
    """统计跟踪池内最新日线早于 trade_date（或无日线）的标的数量。"""
    if not trade_date:
        return 0
    try:
        with get_conn() as conn:
            row = conn.execute(
                """
                SELECT COUNT(*) AS cnt
                FROM stocks st
                LEFT JOIN (
                    SELECT symbol, MAX(trade_date) AS max_dt
                    FROM daily_bars
                    GROUP BY symbol
                ) b ON b.symbol = st.symbol
                WHERE st.status IN ('active', 'filtered_out')
                  AND (b.max_dt IS NULL OR substr(b.max_dt, 1, 10) < ?)
                """,
                (str(trade_date)[:10],),
            ).fetchone()
        return int(row["cnt"] or 0) if row else 0
    except Exception:  # noqa: BLE001
        return 0


def valuation_daily_coverage() -> dict[str, Any]:
    """快照覆盖情况：多少天、最早/最新日期、每个交易日的股票数。"""
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT trade_date, COUNT(*) AS n FROM valuation_daily GROUP BY trade_date "
            "ORDER BY trade_date DESC LIMIT 60"
        ).fetchall()
    days = [dict(r) for r in rows]
    return {
        "day_count": len(days),
        "latest": days[0]["trade_date"] if days else "",
        "earliest": days[-1]["trade_date"] if days else "",
        "days": days,
    }


def get_cached_asset_bars_with_meta(
    asset_key: str,
    max_age_sec: int = 3600,
) -> tuple[list[dict[str, Any]], bool]:
    """读取缓存的资产日线收盘价序列及是否过期标记 `(rows, is_stale)`。"""
    with get_conn() as conn:
        meta = conn.execute(
            "SELECT MAX(updated_at) AS ts FROM asset_bars_cache WHERE asset_key = ?",
            (asset_key,),
        ).fetchone()
        if not meta or not meta["ts"]:
            return [], False
        is_stale = True
        if max_age_sec > 0:
            try:
                updated_dt = datetime.strptime(str(meta["ts"])[:19], "%Y-%m-%d %H:%M:%S")
                is_stale = (datetime.now() - updated_dt).total_seconds() > max_age_sec
            except ValueError:
                is_stale = True
        else:
            is_stale = False
        rows = conn.execute(
            "SELECT trade_date, close FROM asset_bars_cache WHERE asset_key = ? ORDER BY trade_date",
            (asset_key,),
        ).fetchall()
    return [{"trade_date": str(r["trade_date"])[:10], "close": float(r["close"])} for r in rows], is_stale


def get_cached_asset_bars(
    asset_key: str,
    max_age_sec: int = 3600,
    stale_ok: bool = False,
) -> list[dict[str, Any]]:
    """读取缓存的资产日线收盘价序列；未过期直接返回，网络异常时可用 stale_ok=True 兜底。"""
    rows, is_stale = get_cached_asset_bars_with_meta(asset_key, max_age_sec=max_age_sec)
    if not rows:
        return []
    if is_stale and not stale_ok:
        return []
    return rows


def save_cached_asset_bars(asset_key: str, rows: list[dict[str, Any]]) -> None:
    """将资产日线收盘价序列写入缓存表。"""
    if not rows:
        return
    ts = now_iso()
    payload = [
        (asset_key, str(r["trade_date"])[:10], float(r["close"]), ts)
        for r in rows
        if r.get("trade_date") and r.get("close") is not None and float(r["close"]) > 0
    ]
    if not payload:
        return
    with get_conn() as conn:
        conn.execute("DELETE FROM asset_bars_cache WHERE asset_key = ?", (asset_key,))
        conn.executemany(
            """
            INSERT INTO asset_bars_cache (asset_key, trade_date, close, updated_at)
            VALUES (?, ?, ?, ?)
            """,
            payload,
        )
