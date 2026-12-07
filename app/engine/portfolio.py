"""投资组合管理：持仓损益、风险收益指标、行业集中度与前十大集中度。

组合层面只看盈亏是不够的——真正决定回撤的是集中度与相关性。这里用持仓市值权重，
结合每只股票的历史日收益重建组合净值曲线，算年化收益、波动、Sharpe、最大回撤，
并与「全池等权」基准对比给出超额。
"""

from __future__ import annotations

from statistics import pstdev
from typing import Any

RISK_FREE_PCT = 1.8
TRADING_DAYS = 250


def _num(v: Any) -> float | None:
    try:
        if v is None:
            return None
        return float(v)
    except (TypeError, ValueError):
        return None


def _align_returns(bars_map: dict[str, list[dict[str, Any]]], dates: list[str]) -> dict[str, dict[str, float]]:
    """把各标的日收益按日期对齐，缺数据时当日记 0（近似处理，避免丢行）。"""
    out: dict[str, dict[str, float]] = {}
    for sym, bars in bars_map.items():
        series: dict[str, float] = {}
        prev = None
        for b in bars:
            d = b.get("trade_date")
            c = _num(b.get("close"))
            if not d or not c:
                continue
            if prev and prev > 0:
                series[d] = c / prev - 1.0
            prev = c
        out[sym] = series
    return out


def _metrics(daily: list[float], label: str = "") -> dict[str, Any]:
    if len(daily) < 20:
        return {"label": label, "annual_return_pct": None, "annual_vol_pct": None, "sharpe": None, "max_drawdown_pct": None}
    nav = 1.0
    peak = 1.0
    mdd = 0.0
    for r in daily:
        nav *= 1 + r
        peak = max(peak, nav)
        mdd = min(mdd, nav / peak - 1)
    mean = sum(daily) / len(daily)
    sd = pstdev(daily)
    ann_ret = (nav ** (TRADING_DAYS / len(daily)) - 1) * 100
    ann_vol = sd * (TRADING_DAYS ** 0.5) * 100
    sharpe = ((mean * TRADING_DAYS * 100) - RISK_FREE_PCT) / ann_vol if ann_vol > 0 else None
    return {
        "label": label,
        "annual_return_pct": round(ann_ret, 2),
        "annual_vol_pct": round(ann_vol, 2),
        "sharpe": round(sharpe, 2) if sharpe is not None else None,
        "max_drawdown_pct": round(mdd * 100, 2),
        "total_return_pct": round((nav - 1) * 100, 2),
        "days": len(daily),
    }


def build_portfolio(
    positions: list[dict[str, Any]],
    bars_map: dict[str, list[dict[str, Any]]],
    stock_meta: dict[str, dict[str, Any]],
    sector_names: dict[str, str],
    cash: float = 0.0,
) -> dict[str, Any]:
    """positions: [{symbol, shares, cost_price, note}]"""
    rows = []
    total_value = 0.0
    total_cost = 0.0
    for p in positions:
        sym = p["symbol"]
        shares = _num(p.get("shares")) or 0.0
        cost_price = _num(p.get("cost_price")) or 0.0
        bars = bars_map.get(sym) or []
        last = _num(bars[-1].get("close")) if bars else None
        meta = stock_meta.get(sym, {})
        price = last or 0.0
        value = price * shares
        cost = cost_price * shares
        total_value += value
        total_cost += cost
        rows.append(
            {
                "symbol": sym,
                "name": meta.get("name") or p.get("name") or sym,
                "sector_id": meta.get("sector_id") or p.get("sector_id"),
                "sector_name": sector_names.get(meta.get("sector_id") or "", meta.get("sector_id") or ""),
                "shares": shares,
                "cost_price": cost_price,
                "price": price,
                "market_value": round(value, 2),
                "cost": round(cost, 2),
                "pnl": round(value - cost, 2),
                "pnl_pct": round((value / cost - 1) * 100, 2) if cost > 0 else None,
                "note": p.get("note") or "",
            }
        )

    denom = total_value or 1.0
    for r in rows:
        r["weight_pct"] = round(r["market_value"] / denom * 100, 2) if total_value else 0.0

    rows.sort(key=lambda r: -r["market_value"])

    # 行业集中度
    sector_value: dict[str, float] = {}
    for r in rows:
        key = r["sector_name"] or "未分类"
        sector_value[key] = sector_value.get(key, 0.0) + r["market_value"]
    sector_weights = [
        {"sector": k, "value": round(v, 2), "weight_pct": round(v / denom * 100, 2)}
        for k, v in sorted(sector_value.items(), key=lambda kv: -kv[1])
    ]
    hhi = round(sum((w["weight_pct"] / 100) ** 2 for w in sector_weights) * 10000, 0) if sector_weights else 0.0
    top1 = rows[0]["weight_pct"] if rows else 0.0
    top5 = round(sum(r["weight_pct"] for r in rows[:5]), 2)

    # 组合净值曲线（按当前权重重放历史）
    usable = [r for r in rows if bars_map.get(r["symbol"])]
    weights = {r["symbol"]: r["weight_pct"] / 100.0 for r in usable}
    wsum = sum(weights.values()) or 1.0
    weights = {k: v / wsum for k, v in weights.items()}

    date_sets = [set(b["trade_date"] for b in bars_map[s] if b.get("trade_date")) for s in weights]
    common_dates = sorted(set.intersection(*date_sets))[-TRADING_DAYS:] if date_sets else []
    ret_map = _align_returns({s: bars_map[s] for s in weights}, common_dates)
    daily: list[float] = []
    for d in common_dates:
        r = 0.0
        for s, w in weights.items():
            r += w * ret_map.get(s, {}).get(d, 0.0)
        daily.append(r)

    # 全池等权基准
    all_syms = [s for s, b in bars_map.items() if len(b) > 60]
    bench_daily: list[float] = []
    if all_syms:
        bench_ret = _align_returns({s: bars_map[s] for s in all_syms}, common_dates)
        for d in common_dates:
            vals = [bench_ret[s].get(d) for s in all_syms if d in bench_ret.get(s, {})]
            bench_daily.append(sum(vals) / len(vals) if vals else 0.0)

    port_metrics = _metrics(daily, "组合")
    bench_metrics = _metrics(bench_daily, "全池等权基准")
    alpha = None
    if port_metrics.get("annual_return_pct") is not None and bench_metrics.get("annual_return_pct") is not None:
        alpha = round(port_metrics["annual_return_pct"] - bench_metrics["annual_return_pct"], 2)

    warnings = []
    if top1 > 30:
        warnings.append(f"第一大持仓占比 {top1:.1f}%，单一标的风险偏高")
    if top5 > 80:
        warnings.append(f"前五大持仓合计 {top5:.1f}%，集中度过高")
    if sector_weights and sector_weights[0]["weight_pct"] > 45:
        warnings.append(f"{sector_weights[0]['sector']} 占 {sector_weights[0]['weight_pct']:.1f}%，行业集中度高")
    if hhi > 3000:
        warnings.append("行业 HHI 偏高，分散不足")

    nav_curve = []
    nav = 1.0
    for r in daily[-60:]:
        nav *= 1 + r
        nav_curve.append(round(nav, 4))

    total_pnl = total_value - total_cost
    return {
        "positions": rows,
        "totals": {
            "market_value": round(total_value, 2),
            "cost": round(total_cost, 2),
            "pnl": round(total_pnl, 2),
            "pnl_pct": round((total_value / total_cost - 1) * 100, 2) if total_cost > 0 else None,
            "cash": round(cash, 2),
            "position_count": len(rows),
        },
        "concentration": {
            "top1_pct": top1,
            "top5_pct": top5,
            "sector_hhi": hhi,
            "sector_weights": sector_weights,
        },
        "performance": {
            "portfolio": port_metrics,
            "benchmark": bench_metrics,
            "alpha_pct": alpha,
            "risk_free_pct": RISK_FREE_PCT,
            "nav_series": nav_curve,
        },
        "warnings": warnings,
    }
