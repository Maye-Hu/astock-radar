"""把估值/周期/时间/风险/评分数据翻译成人话的「结论卡片」。

设计原则：
1. 纯规则、零依赖、零 token —— 打开页面就有，不依赖是否填了 AI Key；
2. 只回答小白最关心的四件事：便不便宜、多久能见到、质量稳不稳、行业顺不顺风；
3. 一定给可执行动作（先买多少 / 什么情况加 / 什么情况走），不写「建议关注」这种废话；
4. 每条结论都挂可验证的数字，避免变成算命。
"""

from __future__ import annotations

from typing import Any


def _num(v: Any) -> float | None:
    try:
        if v is None or v == "":
            return None
        f = float(v)
        if f != f:  # NaN
            return None
        return f
    except (TypeError, ValueError):
        return None


def _pct(v: float | None, digits: int = 1) -> str:
    if v is None:
        return "-"
    return f"{v:+.{digits}f}%"


def _money(v: float | None) -> str:
    if v is None:
        return "-"
    return f"{v:.2f} 元"


def _check(key: str, question: str, answer: str, detail: str, tone: str) -> dict[str, Any]:
    return {"key": key, "question": question, "answer": answer, "detail": detail, "tone": tone}


# ---------------------------------------------------------------- 四个判断题


def _check_cheap(ctx: dict[str, Any]) -> dict[str, Any]:
    price = _num(ctx.get("price"))
    neutral = _num(ctx.get("neutral_price"))
    margin = _num(ctx.get("margin_time_adjusted_pct"))
    raw = _num(ctx.get("margin_raw_pct"))
    quality = (ctx.get("margin_quality") or "").lower()
    peak = bool(ctx.get("peak_low_pe"))

    if margin is None:
        return _check("cheap", "便宜吗", "数据不足", "还没算出目标价，先点右上角「重算估值」", "unknown")

    gap = f"模型认为值 {_money(neutral)}，现在 {_money(price)}"
    if margin >= 30:
        tone, ans = "good", "明显便宜"
    elif margin >= 15:
        tone, ans = "good", "算便宜"
    elif margin >= 0:
        tone, ans = "warn", "略便宜但不多"
    elif margin >= -15:
        tone, ans = "warn", "基本合理"
    else:
        tone, ans = "bad", "偏贵"

    extra = ""
    if peak:
        extra = "（注意：它的低 PE 可能来自周期顶部的超高利润，已按正常化口径打折）"
    elif quality == "low":
        extra = "（安全边际质量偏低，别只看百分比）"
    detail = f"{gap}，扣掉等待成本后还有 {_pct(margin)} 的空间"
    if raw is not None and margin is not None and raw - margin >= 8:
        detail += f"；名义上有 {_pct(raw)}，但时间是成本，不能全算成你的"
    return _check("cheap", "便宜吗", ans, detail + extra, tone)


def _check_speed(ctx: dict[str, Any]) -> dict[str, Any]:
    years = _num(ctx.get("years_to_target"))
    label = ctx.get("time_label") or ""
    horizons = (ctx.get("time_plan") or {}).get("horizons") or []
    one_month = next((h for h in horizons if h.get("key") == "1m"), None)
    one_year = next((h for h in horizons if h.get("key") == "1y"), None)

    if years is None:
        return _check("speed", "多久能看到", "数据不足", "缺少波动率与目标价，无法估算兑现速度", "unknown")

    if years <= 1:
        tone, ans = "good", "一年内可能兑现"
    elif years <= 3:
        tone, ans = "warn", f"大概要 {years:.1f} 年"
    else:
        tone, ans = "bad", f"要等 {years:.1f} 年以上"

    bits = []
    if one_month:
        bits.append(f"一个月合理波动 {_money(one_month.get('low'))}~{_money(one_month.get('high'))}")
    if one_year:
        bits.append(f"一年 {_money(one_year.get('low'))}~{_money(one_year.get('high'))}")
    detail = "；".join(bits) if bits else "按当前盈利增速与历史波动推算"
    if label:
        detail += f"（{label}）"
    return _check("speed", "多久能看到", ans, detail, tone)


def _check_quality(ctx: dict[str, Any]) -> dict[str, Any]:
    risk = _num(ctx.get("risk_score"))
    grade = (ctx.get("risk_grade") or "").lower()
    fins = ctx.get("financials") or {}
    roe = _num(fins.get("roe"))
    debt = _num(fins.get("debt_ratio"))
    yoy = _num(fins.get("net_profit_deducted_yoy"))
    ocf = _num(fins.get("ocf"))
    npf = _num(fins.get("net_profit"))

    if risk is None:
        return _check("quality", "质量稳吗", "数据不足", "尚未体检", "unknown")

    if grade == "high":
        tone, ans = "bad", "有明显瑕疵"
    elif grade == "medium":
        tone, ans = "warn", "还行但要盯"
    else:
        tone, ans = "good", "比较扎实"

    bits = []
    if roe is not None:
        bits.append(f"ROE {roe:.1f}%")
    if debt is not None:
        bits.append(f"负债率 {debt:.0f}%")
    if yoy is not None:
        bits.append(f"扣非同比 {_pct(yoy)}")
    if ocf is not None and npf:
        bits.append(f"经营现金流/净利 {ocf / npf:.2f}")
    detail = " · ".join(bits) if bits else f"风险分 {risk:.0f}/100"
    detail += f"，风险分 {risk:.0f}/100"
    return _check("quality", "质量稳吗", ans, detail, tone)


def _check_cycle(ctx: dict[str, Any]) -> dict[str, Any]:
    stage = ctx.get("cycle_stage") or "neutral"
    label = ctx.get("cycle_label") or "周期中性"
    cycle = ctx.get("cycle") or {}
    derating = _num(cycle.get("derating_pct"))
    yoy = _num(cycle.get("earnings_yoy_median"))

    tone_map = {
        "expansion": "good",
        "expansion_discount": "warn",
        "trough_repair": "good",
        "neutral": "warn",
        "late_cycle": "bad",
        "downturn_repricing": "bad",
    }
    ans_map = {
        "expansion": "行业在上行",
        "expansion_discount": "行业好但估值被压",
        "trough_repair": "行业在见底回升",
        "neutral": "行业没什么风",
        "late_cycle": "行业增速在换挡",
        "downturn_repricing": "行业景气在往下走",
    }
    bits = []
    if derating is not None:
        bits.append(f"赛道 PE 中枢比 5 年前 {_pct(derating)}")
    if yoy is not None:
        bits.append(f"同行扣非增速中位 {_pct(yoy, 0)}")
    detail = "；".join(bits) or "按同业估值与盈利趋势判定"
    return _check("cycle", "行业顺风吗", ans_map.get(stage, "周期中性"), detail, tone_map.get(stage, "warn"))


# ---------------------------------------------------------------- 动作建议


def _action(ctx: dict[str, Any]) -> dict[str, str]:
    level = ctx.get("verdict_level") or "watch"
    years = _num(ctx.get("years_to_target")) or 99.0
    margin = _num(ctx.get("margin_time_adjusted_pct"))
    risk = _num(ctx.get("risk_score")) or 0.0
    price = _num(ctx.get("price"))
    one_month = None
    for h in (ctx.get("time_plan") or {}).get("horizons") or []:
        if h.get("key") == "1m":
            one_month = h
            break

    if level == "buy":
        first = "可以先建 1/3 计划仓位（例：打算买 3 万，先买 1 万）"
        add = "股价回到一个月区间下沿附近，或下一季扣非同比继续改善，再加 1/3"
        cut = "扣非同比转负、或跌破一个月区间下沿超过 8%，先减一半"
    elif level == "wait":
        first = "先建 1/4 观察仓就够了，别一次买满"
        add = f"等它自己走到 {_money(price * 1.05 if price else None)} 以上再确认趋势，或等到季度业绩兑现"
        cut = "连续两个季度扣非不及预期，或者行业出现降价/产能过剩消息，就撤"
    elif level == "avoid":
        first = "现在不建议买入，先放观察名单"
        add = "等扣时间成本后的边际回到 +15% 以上，且风险分降到 40 以下，再考虑"
        cut = "如果已经持有，反弹到一个月区间上沿附近可以减"
    else:  # watch
        first = "可以先放观察名单，用小额（计划仓位 1/5）试水"
        add = "等边际或业绩出现一个明确改善信号再加仓"
        cut = "逻辑被证伪（业绩下滑、行业转差）就退出，不要摊平"

    size_note = "单只不超过总资金 15%" if risk < 60 else "风险分偏高，单只不超过 8%"
    if years > 5:
        size_note += "；兑现周期长，只用三年内不用的钱"
    return {
        "first": first,
        "add": add,
        "cut": cut,
        "size": size_note,
        "entry_window": (
            f"一个月内更可能落在 {_money(_num(one_month.get('low')))}~{_money(_num(one_month.get('high')))}"
            if one_month
            else "暂无可参考的短期区间"
        ),
    }


def _watch_list(ctx: dict[str, Any]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    pe_pct = _num(ctx.get("pe_percentile_5y"))
    out.append(
        {
            "metric": "PE 历史分位",
            "now": f"{pe_pct:.0f}%" if pe_pct is not None else "-",
            "rule": "低于 25% 说明更便宜、可以加；高于 70% 说明变贵、该收手",
            "why": "它告诉你现在的价格在这只股票自己的历史上算贵还是便宜",
        }
    )
    margin = _num(ctx.get("margin_time_adjusted_pct"))
    out.append(
        {
            "metric": "扣时间成本后安全边际",
            "now": _pct(margin),
            "rule": "掉到 0 以下说明等待成本已经把便宜吃光，减仓",
            "why": "把「要等几年」这件事折算成钱之后，还剩多少便宜可占",
        }
    )
    yoy = _num((ctx.get("financials") or {}).get("net_profit_deducted_yoy"))
    out.append(
        {
            "metric": "单季扣非净利同比",
            "now": _pct(yoy, 0) if yoy is not None else "-",
            "rule": "连续两个季度转负，不管多便宜都先走",
            "why": "估值再便宜也扛不住盈利下滑，这是最硬的证伪指标",
        }
    )
    months = _num(ctx.get("thesis_months"))
    if months:
        out.append(
            {
                "metric": "原文精读的逻辑兑现期",
                "now": f"{months:.0f} 个月",
                "rule": "超过这个时间还没兑现，说明逻辑需要重估",
                "why": "研报里说的产能/订单兑现，市场通常按这个节奏给估值",
            }
        )
    return out[:4]


def _change_mind(ctx: dict[str, Any]) -> list[str]:
    out = []
    stage = ctx.get("cycle_stage")
    if stage in ("downturn_repricing", "late_cycle"):
        out.append("如果行业继续降价、同行毛利率一起下滑，说明不是错杀而是真的变差，便宜会变得更便宜")
    else:
        out.append("如果行业出现产能过剩或价格战，现在的估值中枢就要下修，安全边际会瞬间消失")
    if bool(ctx.get("peak_low_pe")):
        out.append("如果下一季利润从高位回落，低 PE 会立刻变成高 PE，这是最典型的低估值陷阱")
    out.append("如果公司单季扣非连续两个季度下滑，先把这只票从买入名单里删掉")
    if (_num(ctx.get("risk_score")) or 0) >= 60:
        out.append("如果负债率继续上升、经营现金流转负，风险分会进一步恶化，仓位要提前降")
    out.append("如果股价在没有任何新消息的情况下一个月内涨超过 30%，说明是资金推动，别追")
    return out[:4]


def _verdict(ctx: dict[str, Any]) -> tuple[str, str, str]:
    """返回 (level, 中文等级, 一句话结论)。"""
    margin = _num(ctx.get("margin_time_adjusted_pct"))
    years = _num(ctx.get("years_to_target"))
    risk = _num(ctx.get("risk_score"))
    status = (ctx.get("valuation_status") or "").lower()
    grade = (ctx.get("rank_grade") or "").lower()
    stage = ctx.get("cycle_stage") or "neutral"

    if margin is None:
        return "watch", "数据不足", "还没有算出估值，先点「重算估值」，再回来看结论"

    if status == "overvalued" or margin <= -15:
        return (
            "avoid",
            "偏贵，先别买",
            f"现价比模型算出来的合理价还贵 {abs(margin):.0f}%，同样的钱在别处更容易赚到",
        )
    if (risk or 0) >= 60:
        return (
            "avoid",
            "便宜但有硬伤",
            "数字看着便宜，但财务或估值上有明显瑕疵，属于典型的「便宜有便宜的原因」",
        )
    if margin >= 15 and (years or 99) <= 3 and stage not in ("downturn_repricing", "late_cycle"):
        return (
            "buy",
            "值得买，分批建仓",
            f"扣掉等待成本后仍然便宜 {margin:.0f}%，大约 {(years or 0):.1f} 年能走到合理价，行业也没有逆风",
        )
    if margin >= 15:
        return (
            "wait",
            "便宜，但要等",
            f"确实便宜 {margin:.0f}%，可是要靠 {(years or 0):.1f} 年才走得到，只适合能拿得住的长期资金",
        )
    if grade in ("strong_buy", "buy"):
        return "buy", "可以考虑", "综合评分排在前面，但安全边际不算厚，适合小仓位分批买"
    return "watch", "先观察", "没有明显便宜，也没有明显危险，等更好的价格或更明确的业绩信号"


def context_from_bundle(bundle: dict[str, Any]) -> dict[str, Any]:
    """把 /api/stocks/{symbol} 的返回体映射成本模块需要的扁平 ctx。"""
    stock = bundle.get("stock") or {}
    val = bundle.get("valuation") or {}
    breakdown = val.get("breakdown") or {}
    rank = bundle.get("rank") or {}
    risk = bundle.get("risk") or {}
    deep = bundle.get("deep_report") or {}
    fins_list = bundle.get("financials") or []
    fins = fins_list[0] if fins_list and isinstance(fins_list[0], dict) else {}
    cycle = bundle.get("sector_cycle") or {}

    return {
        "symbol": stock.get("symbol") or val.get("symbol"),
        "name": stock.get("name") or val.get("name"),
        "price": val.get("current_price") or stock.get("price"),
        "neutral_price": val.get("neutral_price"),
        "cons_price": val.get("cons_price"),
        "opt_price": val.get("opt_price"),
        "margin_raw_pct": val.get("margin_raw_pct") if val.get("margin_raw_pct") is not None else val.get("margin_of_safety_pct"),
        "margin_time_adjusted_pct": val.get("time_adjusted_margin_pct")
        if val.get("time_adjusted_margin_pct") is not None
        else val.get("margin_of_safety_pct"),
        "years_to_target": val.get("years_to_target"),
        "time_label": val.get("time_label"),
        "time_plan": val.get("time_plan") or breakdown.get("time_plan") or {},
        "margin_quality": val.get("margin_quality"),
        "peak_low_pe": bool(val.get("peak_low_pe") or val.get("peak_earnings_low_pe")),
        "valuation_status": val.get("valuation_status"),
        "status_cn": val.get("status_cn"),
        "pe_percentile_5y": val.get("pe_percentile_5y"),
        "pb_percentile_5y": val.get("pb_percentile_5y"),
        "pe": val.get("pe_ttm"),
        "annual_vol_pct": breakdown.get("annual_vol_pct"),
        "cycle_stage": val.get("cycle_stage") or cycle.get("stage"),
        "cycle_label": val.get("cycle_label") or cycle.get("label"),
        "cycle": cycle,
        "rank_score": rank.get("score"),
        "rank_grade": rank.get("grade"),
        "rank_grade_cn": rank.get("grade_cn"),
        "risk_score": risk.get("risk_score"),
        "risk_grade": risk.get("risk_grade"),
        "risk_grade_cn": risk.get("risk_grade_cn"),
        "risk_flags": [f.get("text") for f in (risk.get("flags") or []) if f.get("level") != "low"][:4],
        "financials": {
            "roe": fins.get("roe"),
            "debt_ratio": fins.get("debt_ratio"),
            "net_profit_deducted_yoy": fins.get("net_profit_deducted_yoy"),
            "ocf": fins.get("ocf"),
            "net_profit": fins.get("net_profit"),
        },
        "deep_report": deep,
        "thesis_months": deep.get("time_to_thesis_months"),
        "deep_verdict": deep.get("verdict"),
        "margin_credibility": deep.get("margin_credibility"),
        "methods": bundle.get("methods"),
        "events": bundle.get("events") or [],
    }


def build_conclusion_card(ctx: dict[str, Any]) -> dict[str, Any]:
    """ctx 见 context_from_bundle：估值行 + breakdown + 风险 + 评分 + 财报快照。"""
    level, level_cn, headline = _verdict(ctx)
    ctx = {**ctx, "verdict_level": level}
    checks = [_check_cheap(ctx), _check_speed(ctx), _check_quality(ctx), _check_cycle(ctx)]
    action = _action(ctx)
    watch = _watch_list(ctx)
    change = _change_mind(ctx)

    years = _num(ctx.get("years_to_target"))
    suitable = []
    if level in ("buy", "wait"):
        suitable.append("能接受 1 年以上不动的钱")
    if (years or 0) <= 2:
        suitable.append("想赚业绩兑现的钱，不追短线差价")
    else:
        suitable.append("做长线配置、能忍受中途回撤 20% 以上的人")
    not_suitable = ["想一个月内赚一笔就走的人"]
    if (_num(ctx.get("risk_score")) or 0) >= 60:
        not_suitable.append("受不了财报暴雷风险的人")
    if (_num(ctx.get("annual_vol_pct")) or 0) >= 50:
        not_suitable.append("看见账户一天跌 5% 就睡不着的人")

    return {
        "symbol": ctx.get("symbol"),
        "name": ctx.get("name"),
        "level": level,
        "level_cn": level_cn,
        "headline": headline,
        "price": _num(ctx.get("price")),
        "neutral_price": _num(ctx.get("neutral_price")),
        "checks": checks,
        "action": action,
        "watch": watch,
        "change_mind": change,
        "suitable_for": suitable,
        "not_suitable_for": not_suitable,
        "tone_counts": {
            "good": sum(1 for c in checks if c["tone"] == "good"),
            "warn": sum(1 for c in checks if c["tone"] == "warn"),
            "bad": sum(1 for c in checks if c["tone"] == "bad"),
        },
    }
