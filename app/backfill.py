"""按交易日回填估值快照（valuation_daily），用于「近一月」趋势。

口径对齐（重要）：
- K 线按日截断到目标交易日 → 价格、PE、5 年分位都随之回到那天；
- 财报按「报告期末 + 30 天」判定可见，近似还原当时能看到的最新报告，避免未来函数；
  用 45 天之类的宽口径会把 9 月底的三季报推到 11 月中，导致 10 月底那段还在用
  半年报 EPS，PE 突然跳一档，看上去像"一个月估值大幅变动"，其实是会计口径断点；
- 行业 PE 中位数每天重算（同一赛道内当日 PE 的中位数），不跨月混用；
- 行业周期与 AI 成长修正取当前值（30 天尺度内几乎不变），避免每天重跑周期模型；
- 只写 valuation_daily，绝不碰 valuations 主表。
"""

from __future__ import annotations

import time
from bisect import bisect_right
from datetime import date, timedelta
from typing import Any

from app.ai.analyzer import summarize_stock_ai_signal  # 只读库，不调模型
from app.config import CONFIG
from app.db import get_conn, save_valuation_daily
from app.engine.cycle import build_sector_regimes
from app.engine.valuation import compute_valuation

FIN_LAG_DAYS = 30
"""财报可见延迟：报告期末 + 30 天 ≈ A 股一季报/三季报的法定披露截止。"""


def _load_bars(symbol: str) -> list[dict[str, Any]]:
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT * FROM daily_bars WHERE symbol = ? ORDER BY trade_date ASC", (symbol,)
        ).fetchall()
    return [dict(r) for r in rows]


def _load_financials(symbol: str) -> list[dict[str, Any]]:
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT * FROM financial_snapshots WHERE symbol = ? ORDER BY report_date DESC",
            (symbol,),
        ).fetchall()
    return [dict(r) for r in rows]


def _trade_dates(limit: int, min_ratio: float = 0.5) -> list[str]:
    """返回覆盖率达标的历史交易日（过滤仅 1~2 只个股的稀疏尾日），按日期升序。"""
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT trade_date, COUNT(*) AS n FROM daily_bars "
            "GROUP BY trade_date ORDER BY trade_date DESC LIMIT ?",
            (max(int(limit) * 2, 120),),
        ).fetchall()
    if not rows:
        return []
    peak = max(int(r["n"]) for r in rows)
    threshold = max(3, int(peak * min_ratio)) if peak >= 4 else 1
    reliable = [str(r["trade_date"])[:10] for r in rows if int(r["n"]) >= threshold]
    picked = reliable[: int(limit)] if reliable else [str(r["trade_date"])[:10] for r in rows[: int(limit)]]
    return sorted(picked)


def _cut_bars(bars: list[dict[str, Any]], day: str) -> list[dict[str, Any]]:
    """截断到目标交易日（含）。bars 已按 trade_date 升序。"""
    dates = [str(b["trade_date"])[:10] for b in bars]
    return bars[: bisect_right(dates, day)]


def _cut_fins(fins: list[dict[str, Any]], day: str) -> list[dict[str, Any]]:
    """截断到「目标日 - 30 天」之前（含）结束的报告日期。"""
    cutoff = (date.fromisoformat(day) - timedelta(days=FIN_LAG_DAYS)).isoformat()
    return [f for f in fins if str(f.get("report_date") or "")[:10] <= cutoff]


def backfill(days: int = 30, verbose: bool = False) -> int:
    """回填最近 days 个交易日的快照；返回写入条数。"""
    days = max(1, min(int(days), 240))
    with get_conn() as conn:
        stocks = [
            dict(r)
            for r in conn.execute(
                """
                SELECT st.symbol, st.name, st.sector_id, sc.valuation_template
                FROM stocks st JOIN sectors sc ON sc.id = st.sector_id
                WHERE st.status IN ('active', 'filtered_out')
                """
            ).fetchall()
        ]
    if not stocks:
        return 0

    bars_map: dict[str, list[dict[str, Any]]] = {}
    fins_map: dict[str, list[dict[str, Any]]] = {}
    for st in stocks:
        bars_map[st["symbol"]] = _load_bars(st["symbol"])
        fins_map[st["symbol"]] = _load_financials(st["symbol"])

    regimes = build_sector_regimes(stocks, bars_map, fins_map)

    ai_map: dict[str, tuple[float, bool]] = {}
    for st in stocks:
        try:
            ai_map[st["symbol"]] = summarize_stock_ai_signal(st["symbol"], st["sector_id"])
        except Exception:  # noqa: BLE001
            ai_map[st["symbol"]] = (0.0, False)

    cal = _trade_dates(days)
    if not cal:
        return 0

    written = 0
    started = time.time()
    for day in cal:
        buckets: dict[str, dict[str, list[float]]] = {}
        day_bars: dict[str, list[dict[str, Any]]] = {}
        for st in stocks:
            sym = st["symbol"]
            bars = _cut_bars(bars_map[sym], day)
            # 严格校验：只有当天真实有日线才写入该日快照，禁止用旧价格前向填充伪造“持平”
            if not bars or str(bars[-1].get("trade_date") or "")[:10] != day:
                day_bars[sym] = []
                continue
            day_bars[sym] = bars
            last = bars[-1]
            b = buckets.setdefault(st["sector_id"], {"pe": [], "pb": [], "ps": []})
            for key, col in (("pe", "pe_ttm"), ("pb", "pb"), ("ps", "ps_ttm")):
                v = last.get(col)
                if v and v > 0:
                    b[key].append(float(v))

        for st in stocks:
            sym = st["symbol"]
            bars = day_bars.get(sym) or []
            if not bars:
                continue
            ai_adj, has_pos = ai_map.get(sym, (0.0, False))
            val = compute_valuation(
                symbol=sym,
                template_used=st["valuation_template"],
                bars=bars,
                financials=_cut_fins(fins_map[sym], day),
                peer_multiples=buckets.get(st["sector_id"], {"pe": [], "pb": [], "ps": []}),
                ai_growth_adj_pct=ai_adj,
                has_positive_earnings_catalyst=has_pos,
                sector_regime=regimes.get(st["sector_id"]),
                hurdle_rate_pct=CONFIG.hurdle_rate_pct,
            )
            save_valuation_daily(val, day)
            written += 1
        if verbose:
            print(f"  {day}: 累计 {written} 条")
    if verbose:
        print(f"回填完成：{len(cal)} 个交易日 / {written} 条快照，用时 {time.time() - started:.1f}s")
    return written
