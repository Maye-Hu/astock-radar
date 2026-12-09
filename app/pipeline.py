"""盘后批量抓取、增量 AI 分析、高安全边际全文精读与定量估值更新流水线。"""

from __future__ import annotations

import json
import time
from datetime import date
from typing import Any

from app.ai.analyzer import (
    analyze_high_margin_pdf,
    analyze_pending_events,
    decide_deep_read,
    summarize_stock_ai_signal,
)
from app.config import CONFIG
from app.db import (
    count_deep_reads_today,
    get_conn,
    get_llm_settings,
    list_sectors,
    now_iso,
    save_sector_cycles,
    save_valuation_daily,
)
from app.engine.anti_hype import check_entry_eligibility
from app.engine.cycle import SectorRegime, build_sector_regimes
from app.engine.valuation import compute_valuation
from app.fetchers.common import normalize_symbol
from app.fetchers.market_data import (
    fetch_baostock_bars,
    fetch_financial_snapshots,
    save_bars_and_financials,
)
from app.fetchers.public_info import (
    fetch_batch_research_events,
    sync_stock_public_events,
)
from app.fetchers.sources import rematch_news_pool, run_news_sources

HIGH_MARGIN_PDF_THRESHOLD = CONFIG.deep_read_margin_floor


def _load_bars(symbol: str, limit: int | None = None) -> list[dict[str, Any]]:
    with get_conn() as conn:
        if limit:
            rows = conn.execute(
                "SELECT * FROM daily_bars WHERE symbol = ? ORDER BY trade_date DESC LIMIT ?",
                (symbol, limit),
            ).fetchall()
            return [dict(r) for r in reversed(rows)]
        rows = conn.execute(
            "SELECT * FROM daily_bars WHERE symbol = ? ORDER BY trade_date ASC",
            (symbol,),
        ).fetchall()
    return [dict(r) for r in rows]


def _load_financials(symbol: str, limit: int | None = None) -> list[dict[str, Any]]:
    with get_conn() as conn:
        if limit:
            rows = conn.execute(
                "SELECT * FROM financial_snapshots WHERE symbol = ? ORDER BY report_date DESC LIMIT ?",
                (symbol, limit),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM financial_snapshots WHERE symbol = ? ORDER BY report_date DESC",
                (symbol,),
            ).fetchall()
    return [dict(r) for r in rows]


_LATEST_TRADE_DATE: dict[str, str] = {}


def _snapshot_date(bars: list[dict[str, Any]] | None = None) -> str:
    """快照归属交易日 = 全库最新行情日。

    必须用"全市场最近交易日"而不是每只票自己最后一根 K 线：否则数据滞后或
    新加入的票会被算成另一个日期，同一天被劈成两半，昨日对比就失效了。
    周末/非交易日自然复用上一个交易日，重复计算只覆盖当天那一行。
    """
    today = date.today().isoformat()
    if _LATEST_TRADE_DATE.get("day") == today:
        return _LATEST_TRADE_DATE["value"]
    try:
        with get_conn() as conn:
            row = conn.execute("SELECT MAX(trade_date) AS d FROM daily_bars").fetchone()
        value = str(row["d"])[:10] if row and row["d"] else today
    except Exception:  # noqa: BLE001
        value = today
    _LATEST_TRADE_DATE["day"] = today
    _LATEST_TRADE_DATE["value"] = value
    return value


def _save_valuation(val: dict[str, Any], bars: list[dict[str, Any]] | None = None) -> None:
    with get_conn() as conn:
        conn.execute(
            """
            INSERT INTO valuations (
                symbol, updated_at, template_used, current_price,
                conservative_price, neutral_price, optimistic_price, margin_of_safety_pct,
                valuation_status, confidence_level, pe_ttm, pb, ps_ttm,
                pe_percentile_5y, pb_percentile_5y, peer_median_pe, peer_median_pb,
                base_growth_pct, ai_growth_adj_pct, hype_warning, hype_reasons_json,
                breakdown_json, summary_text,
                margin_raw_pct, time_adjusted_margin_pct, time_label, years_to_target,
                margin_quality, cycle_stage, cycle_json, peak_low_pe
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(symbol) DO UPDATE SET
                updated_at = excluded.updated_at,
                template_used = excluded.template_used,
                current_price = excluded.current_price,
                conservative_price = excluded.conservative_price,
                neutral_price = excluded.neutral_price,
                optimistic_price = excluded.optimistic_price,
                margin_of_safety_pct = excluded.margin_of_safety_pct,
                valuation_status = excluded.valuation_status,
                confidence_level = excluded.confidence_level,
                pe_ttm = excluded.pe_ttm,
                pb = excluded.pb,
                ps_ttm = excluded.ps_ttm,
                pe_percentile_5y = excluded.pe_percentile_5y,
                pb_percentile_5y = excluded.pb_percentile_5y,
                peer_median_pe = excluded.peer_median_pe,
                peer_median_pb = excluded.peer_median_pb,
                base_growth_pct = excluded.base_growth_pct,
                ai_growth_adj_pct = excluded.ai_growth_adj_pct,
                hype_warning = excluded.hype_warning,
                hype_reasons_json = excluded.hype_reasons_json,
                breakdown_json = excluded.breakdown_json,
                summary_text = excluded.summary_text,
                margin_raw_pct = excluded.margin_raw_pct,
                time_adjusted_margin_pct = excluded.time_adjusted_margin_pct,
                time_label = excluded.time_label,
                years_to_target = excluded.years_to_target,
                margin_quality = excluded.margin_quality,
                cycle_stage = excluded.cycle_stage,
                cycle_json = excluded.cycle_json,
                peak_low_pe = excluded.peak_low_pe
            """,
            (
                val["symbol"],
                now_iso(),
                val["template_used"],
                val["current_price"],
                val["conservative_price"],
                val["neutral_price"],
                val["optimistic_price"],
                val["margin_of_safety_pct"],
                val["valuation_status"],
                val["confidence_level"],
                val["pe_ttm"],
                val["pb"],
                val["ps_ttm"],
                val["pe_percentile_5y"],
                val["pb_percentile_5y"],
                val["peer_median_pe"],
                val["peer_median_pb"],
                val["base_growth_pct"],
                val["ai_growth_adj_pct"],
                1 if val["hype_warning"] else 0,
                json.dumps(val["hype_reasons"], ensure_ascii=False),
                json.dumps(val["breakdown"], ensure_ascii=False),
                val["summary_text"],
                val.get("margin_raw_pct"),
                val.get("time_adjusted_margin_pct"),
                val.get("time_label"),
                val.get("years_to_target"),
                val.get("margin_quality"),
                val.get("cycle_stage"),
                json.dumps(val.get("cycle") or {}, ensure_ascii=False),
                1 if val.get("peak_earnings_low_pe") else 0,
            ),
        )
    # 每日留痕：valuations 只保留最新版，历史对比靠这张表
    try:
        save_valuation_daily(val, _snapshot_date(bars))
    except Exception:  # noqa: BLE001 - 快照失败不应打断估值主流程
        pass


def recompute_sector_valuations(sector_id: str | None = None) -> int:
    """重算指定赛道或全池标的估值（含行业周期折价、峰值盈利正常化与时间维度目标）。"""
    with get_conn() as conn:
        sql = """
            SELECT st.symbol, st.name, st.sector_id, sc.valuation_template
            FROM stocks st
            JOIN sectors sc ON sc.id = st.sector_id
            WHERE st.status IN ('active', 'filtered_out')
        """
        params: list[Any] = []
        if sector_id:
            sql += " AND st.sector_id = ?"
            params.append(sector_id)
        all_stocks = [dict(r) for r in conn.execute(sql, params).fetchall()]

    cached_bars: dict[str, list[dict[str, Any]]] = {}
    cached_fins: dict[str, list[dict[str, Any]]] = {}
    sector_peers: dict[str, dict[str, list[float]]] = {}
    active_stocks: list[dict[str, Any]] = []

    for st in all_stocks:
        sym = st["symbol"]
        bars = _load_bars(sym)
        fins = _load_financials(sym)
        cached_bars[sym] = bars
        cached_fins[sym] = fins
        if not bars:
            continue

        last = bars[-1]
        bucket = sector_peers.setdefault(st["sector_id"], {"pe": [], "pb": [], "ps": []})
        if last.get("pe_ttm") and last["pe_ttm"] > 0:
            bucket["pe"].append(last["pe_ttm"])
        if last.get("pb") and last["pb"] > 0:
            bucket["pb"].append(last["pb"])
        if last.get("ps_ttm") and last["ps_ttm"] > 0:
            bucket["ps"].append(last["ps_ttm"])

    # 行业周期阶段：全池（含已过滤样本）参与统计，样本更完整
    regimes: dict[str, SectorRegime] = build_sector_regimes(all_stocks, cached_bars, cached_fins)
    if regimes:
        try:
            save_sector_cycles(regimes)
        except Exception:
            pass

    for st in all_stocks:
        sym = st["symbol"]
        eligible, reason = check_entry_eligibility(
            st["name"], cached_fins.get(sym, []), cached_bars.get(sym, [])
        )
        if eligible:
            active_stocks.append(st)
            with get_conn() as conn:
                conn.execute(
                    "UPDATE stocks SET status = 'active', filter_reason = '', updated_at = ? WHERE symbol = ?",
                    (now_iso(), sym),
                )
        else:
            with get_conn() as conn:
                conn.execute(
                    "UPDATE stocks SET status = 'filtered_out', filter_reason = ?, updated_at = ? WHERE symbol = ?",
                    (reason, now_iso(), sym),
                )

    computed = 0
    for st in active_stocks:
        sym = st["symbol"]
        bars = cached_bars.get(sym, [])
        fins = cached_fins.get(sym, [])
        ai_adj, has_pos_earnings = summarize_stock_ai_signal(sym, st["sector_id"])
        peers = sector_peers.get(st["sector_id"], {"pe": [], "pb": [], "ps": []})
        val = compute_valuation(
            symbol=sym,
            template_used=st["valuation_template"],
            bars=bars,
            financials=fins,
            peer_multiples=peers,
            ai_growth_adj_pct=ai_adj,
            has_positive_earnings_catalyst=has_pos_earnings,
            sector_regime=regimes.get(st["sector_id"]),
            hurdle_rate_pct=CONFIG.hurdle_rate_pct,
        )
        _save_valuation(val, bars)
        computed += 1
    return computed


def _deep_read_candidates(limit: int) -> list[dict[str, Any]]:
    with get_conn() as conn:
        rows = conn.execute(
            """
            SELECT v.symbol, st.name, v.current_price, v.neutral_price,
                   v.margin_of_safety_pct, v.margin_raw_pct, v.time_adjusted_margin_pct,
                   v.years_to_target, v.margin_quality, v.cycle_stage, v.cycle_json,
                   v.peak_low_pe, v.valuation_status, v.hype_warning,
                   v.breakdown_json, dr.updated_at AS deep_updated_at
            FROM valuations v
            JOIN stocks st ON st.symbol = v.symbol
            LEFT JOIN deep_reports dr ON dr.symbol = v.symbol
            WHERE st.status = 'active'
              AND v.hype_warning = 0
              AND COALESCE(v.margin_raw_pct, v.margin_of_safety_pct) >= ?
            ORDER BY COALESCE(v.time_adjusted_margin_pct, v.margin_of_safety_pct) DESC
            LIMIT ?
            """,
            (CONFIG.deep_read_margin_floor, limit),
        ).fetchall()
    return [dict(r) for r in rows]


def _breakdown_of(row: dict[str, Any]) -> dict[str, Any]:
    try:
        breakdown = json.loads(row.get("breakdown_json") or "{}")
    except (TypeError, ValueError):
        return {}
    return breakdown if isinstance(breakdown, dict) else {}


def _time_plan_of(row: dict[str, Any]) -> dict[str, Any]:
    plan = _breakdown_of(row).get("time_plan") or {}
    return plan if isinstance(plan, dict) else {}


def run_high_margin_pdf_deep_reads(limit: int | None = None) -> int:
    """筛出安全边际达门槛且未触发情绪预警的标的，按闸门分级读取公告/年报 PDF 原文。

    闸门规则：安全边际越高、行业周期越差、盈利越接近峰值、兑现周期越长 → 读得越深；
    名义便宜但兑现周期 > 8 年、或扣除时间成本后不再便宜的标的直接跳过，不消耗 Token。
    """
    if not get_llm_settings().get("api_key"):
        return 0

    budget = max(0, CONFIG.deep_read_daily_budget - count_deep_reads_today())
    if budget <= 0:
        return 0
    batch = min(limit or CONFIG.deep_read_batch_limit, budget)

    candidates = _deep_read_candidates(max(batch * 3, batch))
    processed = 0
    for r in candidates:
        if processed >= batch:
            break
        if r.get("deep_updated_at") and not _deep_read_stale(r["deep_updated_at"]):
            continue
        try:
            bd = _breakdown_of(r)
            plan = bd.get("time_plan") or {}
            norm_eps = bd.get("normalized_eps") or None
            cycle = json.loads(r.get("cycle_json") or "{}")
        except (TypeError, ValueError):
            plan, norm_eps, cycle = {}, None, {}
        gate = decide_deep_read(
            margin_raw_pct=r.get("margin_raw_pct") or r.get("margin_of_safety_pct"),
            margin_time_adj_pct=r.get("time_adjusted_margin_pct") or r.get("margin_of_safety_pct"),
            years_to_target=r.get("years_to_target"),
            cycle_stage=r.get("cycle_stage"),
            peak_low_pe=bool(r.get("peak_low_pe")),
            margin_quality=r.get("margin_quality") or "medium",
            valuation_status=r.get("valuation_status") or "fair",
        )
        if not gate.get("allowed"):
            continue
        try:
            res = analyze_high_margin_pdf(
                symbol=r["symbol"],
                stock_name=r["name"],
                current_price=r["current_price"],
                neutral_price=r["neutral_price"],
                margin_pct=r.get("margin_raw_pct") or r.get("margin_of_safety_pct"),
                force=False,
                gate=gate,
                time_plan=plan,
                cycle=cycle,
                normalized_eps=norm_eps,
            )
            if res:
                processed += 1
        except Exception:
            continue
    return processed


def _deep_read_stale(updated_at: str) -> bool:
    """同一文档在冷却期内不重复精读（避免重复抓取 PDF 消耗带宽）。"""
    try:
        from datetime import datetime, timedelta

        ts = datetime.fromisoformat(str(updated_at).replace("Z", ""))
        return datetime.now() - ts > timedelta(days=CONFIG.deep_read_cooldown_days)
    except Exception:
        return True


def sync_single_stock(symbol: str) -> dict[str, Any]:
    """立即同步单只股票的行情、财报、公开信息（含上证e互动），达标时分级精读 PDF 原文。"""
    sym = normalize_symbol(symbol)
    with get_conn() as conn:
        row = conn.execute("SELECT symbol, name, sector_id FROM stocks WHERE symbol = ?", (sym,)).fetchone()
    if not row:
        raise ValueError(f"股票 {sym} 不在当前跟踪池中")

    bars, meta = fetch_baostock_bars(sym, years=5)
    fins = fetch_financial_snapshots(sym, limit=16)
    save_bars_and_financials(sym, bars, fins, meta)
    new_events = sync_stock_public_events(sym, meta.get("name") or row["name"], include_sse_slow=True)
    ai_calls = analyze_pending_events(limit_stocks=10)
    recompute_sector_valuations(row["sector_id"])

    deep_read_done = False
    gate_info: dict[str, Any] | None = None
    if get_llm_settings().get("api_key"):
        with get_conn() as conn:
            val_row = conn.execute(
                """
                SELECT current_price, neutral_price, margin_of_safety_pct, margin_raw_pct,
                       time_adjusted_margin_pct, years_to_target, margin_quality,
                       cycle_stage, cycle_json, peak_low_pe, valuation_status, hype_warning,
                       breakdown_json
                FROM valuations WHERE symbol = ?
                """,
                (sym,),
            ).fetchone()
        if val_row:
            try:
                bd = _breakdown_of(dict(val_row))
                plan = bd.get("time_plan") or {}
                norm_eps = bd.get("normalized_eps") or None
                cycle = json.loads(val_row["cycle_json"] or "{}")
            except (TypeError, ValueError):
                plan, norm_eps, cycle = {}, None, {}
            gate_info = decide_deep_read(
                margin_raw_pct=val_row["margin_raw_pct"] or val_row["margin_of_safety_pct"],
                margin_time_adj_pct=val_row["time_adjusted_margin_pct"] or val_row["margin_of_safety_pct"],
                years_to_target=val_row["years_to_target"],
                cycle_stage=val_row["cycle_stage"],
                peak_low_pe=bool(val_row["peak_low_pe"]),
                margin_quality=val_row["margin_quality"] or "medium",
                valuation_status=val_row["valuation_status"] or "fair",
            )
            if not val_row["hype_warning"] and gate_info.get("allowed"):
                try:
                    res = analyze_high_margin_pdf(
                        symbol=sym,
                        stock_name=meta.get("name") or row["name"],
                        current_price=val_row["current_price"],
                        neutral_price=val_row["neutral_price"],
                        margin_pct=val_row["margin_raw_pct"] or val_row["margin_of_safety_pct"],
                        force=False,
                        gate=gate_info,
                        time_plan=plan,
                        cycle=cycle,
                        normalized_eps=norm_eps,
                    )
                    if res:
                        deep_read_done = True
                        recompute_sector_valuations(row["sector_id"])
                except Exception:
                    pass

    return {
        "symbol": sym,
        "bars_count": len(bars),
        "financials_count": len(fins),
        "new_events": new_events,
        "ai_calls": ai_calls,
        "deep_read_done": deep_read_done,
        "deep_read_gate": gate_info,
    }


def sync_all_active(trigger_type: str = "manual") -> dict[str, Any]:
    """全池增量同步流水线（支持手动与盘后计划任务调用）。"""
    started = now_iso()
    with get_conn() as conn:
        stocks = [dict(r) for r in conn.execute("SELECT symbol, name, sector_id FROM stocks WHERE status = 'active'").fetchall()]
        cur = conn.execute(
            """
            INSERT INTO sync_runs (started_at, trigger_type, total_stocks, status)
            VALUES (?, ?, ?, 'running')
            """,
            (started, trigger_type, len(stocks)),
        )
        run_id = cur.lastrowid

    success = 0
    failed = 0
    new_events = 0
    ai_calls = 0
    errors: list[str] = []
    source_summary: dict[str, Any] = {}

    try:
        active_syms = {s["symbol"] for s in stocks}
        try:
            new_events += fetch_batch_research_events(active_syms, days=21)
        except Exception as e:
            errors.append(f"机构调研批量抓取失败: {e}")

        try:
            sectors = list_sectors()
            source_summary = run_news_sources(sectors)
            new_events += int(source_summary.get("inserted") or 0)
            # 新关键词回补：把此前未命中赛道的新闻池条目再匹配一遍
            new_events += rematch_news_pool(sectors)
        except Exception as e:
            errors.append(f"多源行业资讯抓取失败: {e}")

        for st in stocks:
            sym = st["symbol"]
            try:
                bars, meta = fetch_baostock_bars(sym, years=5)
                fins = fetch_financial_snapshots(sym, limit=16)
                save_bars_and_financials(sym, bars, fins, meta)
                new_events += sync_stock_public_events(sym, meta.get("name") or st["name"], include_sse_slow=False)
                success += 1
            except Exception as e:
                failed += 1
                errors.append(f"{sym}: {type(e).__name__}: {str(e)[:120]}")
            time.sleep(0.15)

        ai_calls = analyze_pending_events(limit_stocks=max(160, len(stocks) + 10))
        recompute_sector_valuations(None)
        deep_cnt = run_high_margin_pdf_deep_reads()
        if deep_cnt:
            ai_calls += deep_cnt
            recompute_sector_valuations(None)
        status = "success" if failed == 0 else ("partial" if success > 0 else "failed")
    except Exception as fatal:
        status = "failed"
        errors.append(f"流水线异常: {fatal}")

    finished = now_iso()
    with get_conn() as conn:
        conn.execute(
            """
            UPDATE sync_runs
            SET finished_at = ?, success_count = ?, failed_count = ?,
                new_events_count = ?, ai_calls_count = ?, status = ?, error_log = ?
            WHERE id = ?
            """,
            (finished, success, failed, new_events, ai_calls, status, "\n".join(errors[:25]), run_id),
        )

    return {
        "run_id": run_id,
        "status": status,
        "total_stocks": len(stocks),
        "success_count": success,
        "failed_count": failed,
        "new_events_count": new_events,
        "ai_calls_count": ai_calls,
        "sources": source_summary,
        "errors": errors[:10],
    }
