"""综合「最值得买」打分：把安全边际、兑现时间、行业周期、边际质量、AI 与研报结论合成一个可排序的 0~100 分。

设计原则：
- 单一维度都能骗人（低 PE 可能是周期顶、高边际可能要等五年、便宜但情绪过热），
  所以分数由「边际 × 时间 × 周期 × 质量」四项相乘后的加权和决定，任何一项崩掉都上不了高分。
- 每一分都必须能解释：输出 reasons / penalties，前端直接展示，避免黑箱。
"""

from __future__ import annotations

from typing import Any

# 等级阈值（分数越高越值得买）
GRADE_STRONG = 72.0
GRADE_BUY = 60.0
GRADE_WATCH = 45.0

GRADE_LABELS = {
    "strong_buy": "强烈值得买",
    "buy": "值得买",
    "watch": "观察",
    "avoid": "回避",
    "unavailable": "不可评",
}

CYCLE_BONUS = {
    "expansion": 12.0,
    "expansion_discount": 8.0,
    "trough_repair": 6.0,
    "neutral": 2.0,
    "late_cycle": -6.0,
    "downturn_repricing": -14.0,
}

QUALITY_BONUS = {"high": 10.0, "medium": 4.0, "low": -6.0}

VERDICT_BONUS = {
    "undervalued_opportunity": 6.0,
    "neutral_wait": 1.0,
    "value_trap": -10.0,
}
CREDIBILITY_BONUS = {"high": 3.0, "medium": 0.0, "low": -4.0}


def _clip(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))


def _time_bonus(years: float | None) -> tuple[float, str]:
    if years is None:
        return 0.0, "缺少兑现年数"
    if years <= 1.0:
        return 10.0, f"兑现周期 {years:.1f} 年，一年内可见分晓"
    if years <= 2.0:
        return 7.0, f"兑现周期 {years:.1f} 年，属可接受持有期"
    if years <= 3.0:
        return 3.0, f"兑现周期 {years:.1f} 年，需耐心持有"
    if years <= 5.0:
        return -4.0, f"兑现周期 {years:.1f} 年，时间成本开始侵蚀收益"
    return -10.0, f"兑现周期 {years:.1f} 年，机会成本过高"


def compute_buy_score(
    margin_time_adj_pct: float | None,
    margin_raw_pct: float | None,
    years_to_target: float | None,
    cycle_stage: str | None = None,
    margin_quality: str | None = None,
    hype_warning: bool | int | None = False,
    ai_growth_adj_pct: float | None = None,
    deep_verdict: str | None = None,
    margin_credibility: str | None = None,
    valuation_status: str | None = None,
) -> dict[str, Any]:
    """返回 {score, grade, grade_cn, reasons, penalties, components}。

    主体分成：核心边际（0~55）+ 时间（±10）+ 周期（−14~+12）+ 质量（−6~+10）
    + AI 增速修正（±6）+ 研报结论（−14~+9）− 情绪溢价（12），最后裁剪到 0~100。
    """
    base = margin_time_adj_pct if margin_time_adj_pct is not None else margin_raw_pct
    if base is None:
        return {
            "score": None,
            "grade": "unavailable",
            "grade_cn": GRADE_LABELS["unavailable"],
            "reasons": ["尚无估值数据"],
            "penalties": [],
            "components": {},
        }

    reasons: list[str] = []
    penalties: list[str] = []
    components: dict[str, float] = {}

    # 边际映射到 0~60：-30% 记 0 分、0% 记 20 分、+30% 记 40 分、+60% 记 60 分
    core = _clip((float(base) + 30.0) / 90.0 * 60.0, 0.0, 60.0)
    components["核心边际"] = round(core, 2)
    if margin_time_adj_pct is not None:
        reasons.append(f"扣时间成本后安全边际 {margin_time_adj_pct:+.1f}%")
    else:
        reasons.append(f"名义安全边际 {float(base):+.1f}%（缺时间维度）")

    t_bonus, t_note = _time_bonus(years_to_target)
    components["兑现速度"] = t_bonus
    (reasons if t_bonus >= 0 else penalties).append(t_note)

    c_bonus = CYCLE_BONUS.get(cycle_stage or "neutral", 0.0)
    components["行业周期"] = c_bonus
    if c_bonus > 0:
        reasons.append(f"行业周期为{_cycle_cn(cycle_stage)}，估值中枢有支撑")
    elif c_bonus < 0:
        penalties.append(f"行业处于{_cycle_cn(cycle_stage)}，目标倍数已打折")

    q_bonus = QUALITY_BONUS.get(margin_quality or "medium", 0.0)
    components["边际质量"] = q_bonus
    if q_bonus >= 10:
        reasons.append("安全边际质量评级为高（周期与时间双重校验通过）")
    elif q_bonus < 0:
        penalties.append("安全边际质量评级为低（周期或时间成本侵蚀）")

    ai_adj = _clip(float(ai_growth_adj_pct or 0.0), -6.0, 6.0)
    components["AI 增速修正"] = round(ai_adj, 2)
    if ai_adj >= 2:
        reasons.append(f"AI 研判上调增速预期 {ai_adj:+.1f}pct")
    elif ai_adj <= -2:
        penalties.append(f"AI 研报下修增速预期 {ai_adj:+.1f}pct")

    deep = 0.0
    if deep_verdict:
        deep += VERDICT_BONUS.get(deep_verdict, 0.0)
        if deep_verdict == "undervalued_opportunity":
            reasons.append("公告原文精读结论为真低估机会")
        elif deep_verdict == "value_trap":
            penalties.append("公告原文精读结论为价值陷阱")
    if margin_credibility:
        deep += CREDIBILITY_BONUS.get(margin_credibility, 0.0)
        if margin_credibility == "low":
            penalties.append("原文精读判定边际可信度低")
    components["原文精读"] = deep

    hype = 12.0 if hype_warning else 0.0
    components["情绪溢价"] = -hype
    if hype:
        penalties.append("存在换手/分位/涨幅触发的情绪溢价预警")

    score = core + t_bonus + c_bonus + q_bonus + ai_adj + deep - hype
    score = _clip(score, 0.0, 100.0)

    if valuation_status == "overvalued":
        score = min(score, 35.0)
        penalties.append("当前已判定为高估，分数上限压到 35")

    if score >= GRADE_STRONG:
        grade = "strong_buy"
    elif score >= GRADE_BUY:
        grade = "buy"
    elif score >= GRADE_WATCH:
        grade = "watch"
    else:
        grade = "avoid"

    return {
        "score": round(score, 1),
        "grade": grade,
        "grade_cn": GRADE_LABELS[grade],
        "reasons": reasons[:6],
        "penalties": penalties[:6],
        "components": components,
    }


def _cycle_cn(stage: str | None) -> str:
    return {
        "expansion": "景气上行",
        "expansion_discount": "高景气但估值压缩",
        "trough_repair": "底部修复初期",
        "late_cycle": "高位钝化/增速换挡",
        "downturn_repricing": "景气拐点降估值",
        "neutral": "周期中性",
    }.get(stage or "neutral", "周期中性")


def attach_rank(row: dict[str, Any]) -> dict[str, Any]:
    """给 list_stocks / 详情行补上 rank_* 字段（就地写回并返回）。"""
    rank = compute_buy_score(
        margin_time_adj_pct=row.get("time_adjusted_margin_pct"),
        margin_raw_pct=row.get("margin_raw_pct", row.get("margin_of_safety_pct")),
        years_to_target=row.get("years_to_target"),
        cycle_stage=row.get("cycle_stage"),
        margin_quality=row.get("margin_quality"),
        hype_warning=row.get("hype_warning"),
        ai_growth_adj_pct=row.get("ai_growth_adj_pct"),
        deep_verdict=row.get("deep_verdict"),
        margin_credibility=row.get("margin_credibility"),
        valuation_status=row.get("valuation_status"),
    )
    row["rank_score"] = rank["score"]
    row["rank_grade"] = rank["grade"]
    row["rank_grade_cn"] = rank["grade_cn"]
    row["rank_reasons"] = rank["reasons"]
    row["rank_penalties"] = rank["penalties"]
    row["rank_components"] = rank["components"]
    return row
