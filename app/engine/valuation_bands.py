"""相对估值分位带（PE-TTM / PB Bands）计算模块。

提取近 N 年历史日频 PE-TTM 与 PB 序列，计算当前所处历史百分位（<20% 低估、20%-80% 合理、>80% 高估），
并按每日隐含 EPS / BPS 映射出 20%、50%、80% 分位对应的估值通道价格曲线。
"""

from __future__ import annotations

from typing import Any


def _num(v: Any) -> float | None:
    try:
        if v is None:
            return None
        f = float(v)
        return None if f != f else f
    except (TypeError, ValueError):
        return None


def _quantile(sorted_vals: list[float], q: float) -> float:
    if not sorted_vals:
        return 0.0
    if len(sorted_vals) == 1:
        return sorted_vals[0]
    pos = (len(sorted_vals) - 1) * q
    lo = int(pos)
    hi = min(lo + 1, len(sorted_vals) - 1)
    frac = pos - lo
    return sorted_vals[lo] * (1.0 - frac) + sorted_vals[hi] * frac


def _percentile_rank(sorted_vals: list[float], val: float) -> float:
    if not sorted_vals:
        return 50.0
    less_eq = sum(1 for v in sorted_vals if v <= val)
    return round(less_eq / len(sorted_vals) * 100.0, 1)


def _status_from_pct(pct: float | None) -> tuple[str, str]:
    if pct is None:
        return "unavailable", "暂不可评"
    if pct < 20.0:
        return "undervalued", "低估"
    if pct > 80.0:
        return "overvalued", "高估"
    return "fair", "合理"


def _build_single_band(
    bars: list[dict[str, Any]],
    field: str,
    max_cap: float,
    label: str,
) -> dict[str, Any]:
    valid_rows: list[tuple[str, float, float]] = []
    for b in bars:
        d = str(b.get("trade_date", ""))[:10]
        close = _num(b.get("close"))
        mult = _num(b.get(field))
        if d and close and close > 0 and mult and 0 < mult <= max_cap:
            valid_rows.append((d, close, mult))

    if len(valid_rows) < 20:
        return {
            "available": False,
            "label": label,
            "reason": f"近窗口内有效的正向 {label} 数据不足（可能存在亏损或上市时间较短）",
        }

    mults = sorted(r[2] for r in valid_rows)
    q20 = round(_quantile(mults, 0.20), 2)
    q50 = round(_quantile(mults, 0.50), 2)
    q80 = round(_quantile(mults, 0.80), 2)

    curr_mult = round(valid_rows[-1][2], 2)
    curr_close = round(valid_rows[-1][1], 2)
    pct = _percentile_rank(mults, curr_mult)
    status_key, status_cn = _status_from_pct(pct)

    # 下采样保护：超过 900 个点均匀抽稀到 ~500 点并保留首尾，保证前端渲染流畅
    step = max(1, len(valid_rows) // 500)
    sampled = valid_rows[::step]
    if sampled[-1][0] != valid_rows[-1][0]:
        sampled.append(valid_rows[-1])

    dates: list[str] = []
    closes: list[float] = []
    band_20: list[float] = []
    band_50: list[float] = []
    band_80: list[float] = []
    mult_series: list[float] = []

    for d, c, m in sampled:
        base_per_share = c / m
        dates.append(d)
        closes.append(round(c, 2))
        band_20.append(round(base_per_share * q20, 2))
        band_50.append(round(base_per_share * q50, 2))
        band_80.append(round(base_per_share * q80, 2))
        mult_series.append(round(m, 2))

    return {
        "available": True,
        "label": label,
        "current_value": curr_mult,
        "current_price": curr_close,
        "percentile": pct,
        "status": status_key,
        "status_cn": status_cn,
        "q20": q20,
        "q50": q50,
        "q80": q80,
        "sample_days": len(valid_rows),
        "dates": dates,
        "closes": closes,
        "band_20": band_20,
        "band_50": band_50,
        "band_80": band_80,
        "mult_series": mult_series,
    }


def compute_valuation_bands(bars: list[dict[str, Any]], years: int = 5) -> dict[str, Any]:
    """计算近 N 年 PE-TTM 与 PB 历史分位及估值通道序列。"""
    years = 3 if int(years) <= 3 else 5
    if not bars:
        return {
            "available": False,
            "years": years,
            "message": "暂无历史行情与估值序列数据",
            "pe": {"available": False, "reason": "无历史数据"},
            "pb": {"available": False, "reason": "无历史数据"},
        }

    ordered = sorted(bars, key=lambda b: str(b.get("trade_date", "")))
    window_bars = ordered[-(years * 252) :]
    pe_band = _build_single_band(window_bars, "pe_ttm", 300.0, "PE-TTM")
    pb_band = _build_single_band(window_bars, "pb", 50.0, "PB")

    return {
        "available": bool(pe_band.get("available") or pb_band.get("available")),
        "years": years,
        "date_start": str(window_bars[0].get("trade_date", ""))[:10],
        "date_end": str(window_bars[-1].get("trade_date", ""))[:10],
        "pe": pe_band,
        "pb": pb_band,
    }
