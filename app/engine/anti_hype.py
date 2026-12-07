"""防情绪泡沫与过热预警逻辑。"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass
class HypeAssessment:
    hype_warning: bool
    reasons: list[str]
    confidence_penalty: int  # 0 or 1 level down


def check_entry_eligibility(
    name: str,
    financials: list[dict[str, Any]],
    recent_bars: list[dict[str, Any]],
) -> tuple[bool, str]:
    """入池硬门槛检查：剔除 ST/退市风险及连续亏损高换手纯概念标的。"""
    upper_name = (name or "").upper()
    if "ST" in upper_name or "退" in upper_name:
        return False, "ST或退市风险警示标的，自动过滤"

    if len(financials) >= 2 and recent_bars:
        latest_two = financials[:2]
        both_loss = all(
            (f.get("deducted_profit") is not None and f["deducted_profit"] < 0)
            and (f.get("net_profit") is not None and f["net_profit"] < 0)
            for f in latest_two
        )
        turns = [b["turnover_rate"] for b in recent_bars[-20:] if b.get("turnover_rate") is not None]
        avg_turn = sum(turns) / len(turns) if turns else 0.0
        if both_loss and avg_turn >= 8.0:
            return False, f"连续两期亏损且近20日日均换手率达 {avg_turn:.1f}%，疑似高换手题材炒作"

    return True, ""


def assess_post_market_hype(
    bars: list[dict[str, Any]],
    pe_percentile_5y: float | None,
    pb_percentile_5y: float | None,
    template_used: str,
    has_positive_earnings_catalyst: bool = False,
) -> HypeAssessment:
    """盘后情绪溢价检测：识别换手飙升、高历史分位与短期急涨脱离基本面。"""
    if not bars:
        return HypeAssessment(hype_warning=False, reasons=[], confidence_penalty=0)

    reasons: list[str] = []
    signals = 0

    # 1. 换手率异常放大（最新交易日 vs 近60日均值）
    turns = [b["turnover_rate"] for b in bars[-60:] if b.get("turnover_rate") is not None]
    if len(turns) >= 10:
        latest_turn = turns[-1]
        base_avg = sum(turns[:-1]) / len(turns[:-1])
        if base_avg > 0 and latest_turn >= base_avg * 2.2 and latest_turn >= 3.5:
            signals += 1
            reasons.append(f"换手率异动（最新 {latest_turn:.2f}%，为60日均值的 {latest_turn / base_avg:.1f} 倍）")

    # 2. 估值处于近5年高位（>85% 分位）
    val_pct = pb_percentile_5y if template_used == "cyclical_pb_roe" else pe_percentile_5y
    if val_pct is not None and val_pct >= 85.0:
        signals += 1
        metric_name = "PB" if template_used == "cyclical_pb_roe" else "PE(TTM)"
        reasons.append(f"{metric_name} 处于近5年 {val_pct:.0f}% 高分位区间")

    # 3. 短期价格急涨且缺乏新业绩催化
    closes = [b["close"] for b in bars if b.get("close") and b["close"] > 0]
    if len(closes) >= 21:
        ret_20d = (closes[-1] / closes[-21] - 1.0) * 100.0
        ret_5d = (closes[-1] / closes[-6] - 1.0) * 100.0 if len(closes) >= 6 else 0.0
        if (ret_20d >= 30.0 or ret_5d >= 15.0) and not has_positive_earnings_catalyst:
            signals += 1
            reasons.append(f"短期急涨无新业绩支撑（20日 {ret_20d:+.1f}% / 5日 {ret_5d:+.1f}%）")

    high_val_plus_momentum = (val_pct is not None and val_pct >= 85.0) and signals >= 2
    multi_signal = signals >= 2
    warn = high_val_plus_momentum or multi_signal

    return HypeAssessment(
        hype_warning=warn,
        reasons=reasons,
        confidence_penalty=1 if warn else 0,
    )
