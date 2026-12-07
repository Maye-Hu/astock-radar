"""时间维度估值：把「安全边际」折算成「兑现周期 + 时间成本」。

核心问题（用户提出）：有些公司估值高得离谱，理论上能到，但可能要几年——
因此必须区分「1 个月内可见」与「需要持有 3 年以上」的空间，并扣掉时间成本。

输出三层：
1. 各持有期（1 周 / 1 月 / 1 季 / 半年 / 1 年 / 3 年）的现实可达区间；
2. 到中性锚的隐含年化收益率、理论兑现所需年数，以及各窗口的波动带；
3. 时间调整后安全边际 = 中性锚按门槛收益率折现后的现值 vs 现价。
"""

from __future__ import annotations

import math
from typing import Any

# (key, 交易日数, 波动带 z 值, 标签)
HORIZONS: tuple[tuple[str, int, float, str], ...] = (
    ("3d", 3, 1.20, "3个交易日"),
    ("1w", 5, 1.30, "1周"),
    ("1m", 20, 1.50, "1个月"),
    ("3m", 60, 1.65, "1个季度"),
    ("6m", 120, 1.80, "半年"),
    ("1y", 250, 2.00, "1年"),
    ("3y", 750, 2.20, "3年"),
)

CONVERGENCE_HALF_LIFE_DAYS = 140.0
DEFAULT_HURDLE_RATE_PCT = 12.0

TIME_VERDICT_CN = {
    "margin_survives_time": "安全边际能覆盖时间成本，可给足仓位",
    "time_cost_eats_margin": "时间成本吞噬安全边际，重仓性价比不高",
}


def _growth_expectation_pct(growth_pct: float | None, dividend_proxy_pct: float = 2.0) -> float:
    """把盈利增速折算为「股东可实现年化」：增速打 0.85 折扣 + 股息/回购代理。"""
    g = float(growth_pct) if growth_pct is not None else 5.0
    return max(3.0, min(30.0, g * 0.85 + dividend_proxy_pct))


def _band_pct(daily_vol: float | None, days: int, z: float) -> float:
    vol = abs(float(daily_vol)) if daily_vol else 0.022
    return max(0.02, min(0.55, vol * math.sqrt(days) * z))


def _clip(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))


def build_time_plan(
    current_price: float,
    cons_price: float,
    neutral_price: float,
    opt_price: float,
    daily_vol: float | None,
    growth_pct: float | None,
    has_catalyst: bool = False,
    hurdle_rate_pct: float | None = None,
) -> dict[str, Any]:
    if not current_price or current_price <= 0:
        return {"horizons": [], "years_to_target": 0.0, "time_adjusted_margin_pct": 0.0, "time_label": "数据不足"}

    hurdle = float(hurdle_rate_pct) if hurdle_rate_pct is not None else DEFAULT_HURDLE_RATE_PCT
    exp_cagr = _growth_expectation_pct(growth_pct)
    cons = min(cons_price, neutral_price) if cons_price else neutral_price * 0.7
    opt = max(opt_price, neutral_price) if opt_price else neutral_price * 1.25

    # 理论兑现年数：以「股东可实现年化」复利把现价推到中性锚
    if neutral_price > current_price and exp_cagr > 0:
        years = math.log(neutral_price / current_price) / math.log(1.0 + exp_cagr / 100.0)
        years = max(0.0, min(30.0, years))
    else:
        years = 0.0

    time_cost_pct = (1.0 - (1.0 + hurdle / 100.0) ** (-years)) * 100.0
    discounted_anchor = neutral_price / ((1.0 + hurdle / 100.0) ** max(years, 0.0))
    # 折现锚口径下，长周期会把剩余空间放大到 -200% 量级，读数失真；
    # 统一裁剪到 [-100%, +100%]：-100% 表示「时间成本已吃光全部名义空间」
    time_adj_margin = (discounted_anchor - current_price) / discounted_anchor * 100.0 if discounted_anchor > 0 else 0.0
    time_adj_margin = max(-100.0, min(100.0, time_adj_margin))

    rows: list[dict[str, Any]] = []
    for key, days, z, label in HORIZONS:
        # 收敛进度：均值回归的半衰期约 140 个交易日，短窗口只能走完很小一段
        conv = 1.0 - 0.5 ** (days / CONVERGENCE_HALF_LIFE_DAYS)
        band = _band_pct(daily_vol, days, z)
        up_mult = 1.12 if has_catalyst else 1.0

        raw_move = (neutral_price / current_price - 1.0) * conv
        expected_move = _clip(raw_move, -0.60, 1.20 * up_mult)
        expected = current_price * (1.0 + expected_move)

        # 区间 = 预期收敛路径 ± 该窗口的统计波动带（而非把上下沿各自截断，避免中值贴边）
        # 下行按 0.55 倍带宽收紧（A 股下跌多为流动性驱动、幅度小于上行想象空间）
        low = expected * (1.0 - band * 0.55)
        high = expected * (1.0 + band * 0.9 * up_mult)
        if low > expected:
            low = expected
        if high < expected:
            high = expected

        required_move = neutral_price / current_price - 1.0
        reachable = low <= neutral_price <= high

        rows.append(
            {
                "key": key,
                "label": label,
                "days": days,
                "low": round(low, 2),
                "mid": round(expected, 2),
                "high": round(high, 2),
                "band_pct": round(band * 100.0, 2),
                "convergence_pct": round(conv * 100.0, 2),
                "expected_return_pct": round((expected / current_price - 1.0) * 100.0, 2),
                "required_cagr_pct": round(
                    ((neutral_price / current_price) ** (250.0 / days) - 1.0) * 100.0, 2
                )
                if days and required_move > 0
                else 0.0,
                "reachable": reachable,
            }
        )

    if years <= 0.5:
        label = "短期可兑现（≤6个月）"
    elif years <= 1.5:
        label = "中期可兑现（6-18个月）"
    elif years <= 3.0:
        label = "长周期持有（1-3年）"
    elif years <= 5.0:
        label = "超长周期（3-5年）"
    else:
        label = "5年以上，时间成本过高"

    nulling = discounted_anchor <= current_price * 0.92

    return {
        "hurdle_rate_pct": round(hurdle, 2),
        "expected_cagr_pct": round(exp_cagr, 2),
        "years_to_target": round(years, 2),
        "time_cost_pct": round(time_cost_pct, 2),
        "discounted_anchor": round(discounted_anchor, 2),
        "time_adjusted_margin_pct": round(time_adj_margin, 2),
        "time_label": label,
        "time_verdict": TIME_VERDICT_CN["time_cost_eats_margin" if nulling else "margin_survives_time"],
        "time_verdict_key": "time_cost_eats_margin" if nulling else "margin_survives_time",
        "horizons": rows,
    }
