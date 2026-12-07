"""行业横向比较：同一赛道内比较估值、ROE、成长性、盈利能力，找出性价比最高的公司。

口径：所有指标先在同赛道内做 z-score，再按「便宜 35% / 质量 30% / 成长 25% / 兑现 10%」
合成 0~100 综合分，同时用中位数把成员切成四象限（便宜且优质 / 便宜但低质 / 贵但优质 / 贵且低质）。
"""

from __future__ import annotations

from statistics import median, pstdev
from typing import Any

QUADRANT_LABELS = {
    "cheap_good": "便宜且优质",
    "cheap_weak": "便宜但低质",
    "rich_good": "贵但优质",
    "rich_weak": "贵且低质",
}

WEIGHTS = {"value": 0.35, "quality": 0.30, "growth": 0.25, "timing": 0.10}


def _num(v: Any) -> float | None:
    try:
        if v is None:
            return None
        return float(v)
    except (TypeError, ValueError):
        return None


def _median(values: list[float]) -> float | None:
    return median(values) if values else None


def _zscore(value: float | None, values: list[float]) -> float:
    if value is None or len(values) < 2:
        return 0.0
    sd = pstdev(values)
    if sd <= 0:
        return 0.0
    return (value - sum(values) / len(values)) / sd


def _percentile_rank(value: float | None, values: list[float]) -> float | None:
    if value is None or not values:
        return None
    less = sum(1 for v in values if v < value)
    return round(less / len(values) * 100, 1)


def build_sector_comparison(sector: dict[str, Any], members: list[dict[str, Any]]) -> dict[str, Any]:
    """members 每项需含 symbol/name/pe/pb/ps/roe/yoy_deducted/yoy_rev/margin_time_adj/rank_score 等。"""
    rows = [dict(m) for m in members]
    # 统一口径：PB 只在同赛道有正值时才参与
    pes = [v for v in (_num(r.get("pe")) for r in rows) if v and 0 < v <= 200]
    pbs = [v for v in (_num(r.get("pb")) for r in rows) if v and 0 < v <= 30]
    roes = [v for v in (_num(r.get("roe")) for r in rows) if v is not None]
    yoys = [v for v in (_num(r.get("yoy_deducted")) for r in rows) if v is not None]
    margins = [v for v in (_num(r.get("margin_time_adj")) for r in rows) if v is not None]

    med = {
        "pe": _median(pes),
        "pb": _median(pbs),
        "roe": _median(roes),
        "yoy_deducted": _median(yoys),
        "margin_time_adj": _median(margins),
    }

    # 财务质量代理：OCF/净利 越高越好（缺数据按中性 1.0 处理）
    for r in rows:
        ocf = _num(r.get("ocf"))
        np_ = _num(r.get("net_profit"))
        if ocf is not None and np_ and np_ > 0:
            r["cash_quality"] = round(ocf / np_, 2)
        else:
            r["cash_quality"] = None

    cash_vals = [r["cash_quality"] for r in rows if r.get("cash_quality") is not None]

    for r in rows:
        pe = _num(r.get("pe"))
        roe = _num(r.get("roe"))
        yoy = _num(r.get("yoy_deducted"))
        margin = _num(r.get("margin_time_adj"))
        # 便宜：PE 越低越好（负 PE 视为最差）
        value_z = -_zscore(pe, pes) if pe and pe > 0 else -2.0
        quality_z = 0.6 * _zscore(roe, roes) + 0.4 * _zscore(r.get("cash_quality"), cash_vals)
        growth_z = _zscore(yoy, yoys)
        timing_z = _zscore(margin, margins)
        composite_z = (
            WEIGHTS["value"] * value_z
            + WEIGHTS["quality"] * quality_z
            + WEIGHTS["growth"] * growth_z
            + WEIGHTS["timing"] * timing_z
        )
        r["z"] = {
            "value": round(value_z, 2),
            "quality": round(quality_z, 2),
            "growth": round(growth_z, 2),
            "timing": round(timing_z, 2),
        }
        r["composite_z"] = round(composite_z, 3)
        r["pe_vs_median_pct"] = round((pe / med["pe"] - 1) * 100, 1) if (pe and med["pe"]) else None
        r["roe_vs_median"] = round(roe - med["roe"], 2) if (roe is not None and med["roe"] is not None) else None
        r["yoy_vs_median"] = round(yoy - med["yoy_deducted"], 2) if (yoy is not None and med["yoy_deducted"] is not None) else None
        r["pe_pct_in_sector"] = _percentile_rank(pe, pes)
        r["roe_pct_in_sector"] = _percentile_rank(roe, roes)

        cheap = pe is not None and med["pe"] is not None and pe <= med["pe"]
        good = roe is not None and med["roe"] is not None and roe >= med["roe"]
        if cheap and good:
            r["quadrant"] = "cheap_good"
        elif cheap and not good:
            r["quadrant"] = "cheap_weak"
        elif not cheap and good:
            r["quadrant"] = "rich_good"
        else:
            r["quadrant"] = "rich_weak"
        r["quadrant_cn"] = QUADRANT_LABELS[r["quadrant"]]

    # z 值映射到 0~100：用池内极值归一
    zs = [r["composite_z"] for r in rows]
    lo, hi = (min(zs), max(zs)) if zs else (0.0, 1.0)
    span = hi - lo or 1.0
    for r in rows:
        r["composite_score"] = round((r["composite_z"] - lo) / span * 100, 1)

    ranked = sorted(rows, key=lambda r: -r["composite_score"])
    for idx, r in enumerate(ranked, start=1):
        r["rank_in_sector"] = idx

    def pick(key: str, reverse: bool = True) -> dict[str, Any] | None:
        pool = [r for r in rows if _num(r.get(key)) is not None]
        if not pool:
            return None
        best = max(pool, key=lambda r: _num(r[key])) if reverse else min(pool, key=lambda r: _num(r[key]))
        return {"symbol": best["symbol"], "name": best.get("name"), "value": round(_num(best[key]), 2)}

    summary = {
        "best_composite": {"symbol": ranked[0]["symbol"], "name": ranked[0].get("name"), "score": ranked[0]["composite_score"]} if ranked else None,
        "best_value": pick("pe", reverse=False),
        "best_quality": pick("roe"),
        "best_growth": pick("yoy_deducted"),
        "most_expensive": pick("pe"),
        "count": len(rows),
    }

    return {
        "sector": sector,
        "medians": {k: (round(v, 2) if v is not None else None) for k, v in med.items()},
        "members": ranked,
        "summary": summary,
        "weights": WEIGHTS,
        "note": "综合分 = 便宜35% + 质量30%（ROE/现金流）+ 成长25% + 兑现10%，均已做赛道内标准化",
    }
