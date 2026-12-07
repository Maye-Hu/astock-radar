"""行业景气周期识别与盈利正常化。

解决的问题：
1. 历史 PE 分位低 ≠ 便宜。若行业整体正在「降估值」（景气拐点 / 价格战 / 产能过剩），
   历史均值回归逻辑会系统性高估安全边际，形成低 PE 价值陷阱。
2. 周期股当期盈利可能处于峰值，PE(TTM) 会被峰值 E 压低，需要用中周期正常化 EPS 复核。

本模块只做确定性统计判断，不依赖大模型；AI 只在其上做情景修正。
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from statistics import median
from typing import Any

STAGE_LABELS = {
    "expansion": "景气上行",
    "expansion_discount": "高景气但估值压缩",
    "late_cycle": "高位钝化/增速换挡",
    "downturn_repricing": "景气拐点降估值",
    "trough_repair": "底部修复初期",
    "neutral": "周期中性",
}

# 各阶段对目标倍数与增速假设的确定性折价（不交给模型自由发挥）
STAGE_POLICY: dict[str, dict[str, float]] = {
    "expansion": {"discount": 1.00, "growth_haircut": 0.0, "confidence_step": 0},
    "expansion_discount": {"discount": 1.00, "growth_haircut": 0.0, "confidence_step": 0},
    "late_cycle": {"discount": 0.90, "growth_haircut": -3.0, "confidence_step": 1},
    "downturn_repricing": {"discount": 0.82, "growth_haircut": -6.0, "confidence_step": 1},
    "trough_repair": {"discount": 0.97, "growth_haircut": 0.0, "confidence_step": 0},
    "neutral": {"discount": 1.00, "growth_haircut": 0.0, "confidence_step": 0},
}


def _pct(a: float | None, b: float | None) -> float | None:
    if a is None or b is None or b == 0:
        return None
    return round((a / b - 1.0) * 100.0, 2)


def _median(values: list[float]) -> float | None:
    vals = [v for v in values if v is not None and math.isfinite(v)]
    return round(median(vals), 4) if vals else None


@dataclass(frozen=True)
class SectorRegime:
    sector_id: str
    stage: str
    label: str
    members: int
    pe_median_5y: float | None = None
    pe_median_2y: float | None = None
    pe_median_latest: float | None = None
    derating_pct: float | None = None
    earnings_yoy_median: float | None = None
    earnings_accel: float | None = None
    price_trend_60d_pct: float | None = None
    multiple_discount: float = 1.0
    growth_haircut_pct: float = 0.0
    confidence_step: int = 0
    reasons: tuple[str, ...] = field(default_factory=tuple)

    def as_dict(self) -> dict[str, Any]:
        return {
            "sector_id": self.sector_id,
            "stage": self.stage,
            "label": self.label,
            "members": self.members,
            "pe_median_5y": self.pe_median_5y,
            "pe_median_2y": self.pe_median_2y,
            "pe_median_latest": self.pe_median_latest,
            "derating_pct": self.derating_pct,
            "earnings_yoy_median": self.earnings_yoy_median,
            "earnings_accel": self.earnings_accel,
            "price_trend_60d_pct": self.price_trend_60d_pct,
            "multiple_discount": self.multiple_discount,
            "growth_haircut_pct": self.growth_haircut_pct,
            "confidence_step": self.confidence_step,
            "reasons": list(self.reasons),
        }

    @classmethod
    def from_any(cls, raw: "SectorRegime | dict[str, Any] | None") -> "SectorRegime | None":
        if raw is None:
            return None
        if isinstance(raw, cls):
            return raw
        if isinstance(raw, dict):
            allowed = {f for f in cls.__dataclass_fields__}
            payload = {k: v for k, v in raw.items() if k in allowed}
            payload.setdefault("sector_id", str(raw.get("sector_id", "")))
            payload.setdefault("stage", "neutral")
            payload.setdefault("label", STAGE_LABELS.get(str(payload["stage"]), "周期中性"))
            payload.setdefault("members", int(raw.get("members") or 0))
            reasons = payload.get("reasons")
            if isinstance(reasons, list):
                payload["reasons"] = tuple(str(x) for x in reasons)
            return cls(**payload)
        return None


def _member_stats(bars: list[dict[str, Any]], financials: list[dict[str, Any]]) -> dict[str, Any] | None:
    closes = [float(b["close"]) for b in bars if b.get("close") and b["close"] > 0]
    pes = [float(b["pe_ttm"]) for b in bars if b.get("pe_ttm") and 0 < b["pe_ttm"] <= 300]
    if len(closes) < 30 or len(pes) < 60:
        return None

    yoy = None
    prev_yoy = None
    if financials:
        yoy = financials[0].get("yoy_deducted_profit")
        if yoy is None:
            yoy = financials[0].get("yoy_rev")
        if len(financials) > 1:
            prev_yoy = financials[1].get("yoy_deducted_profit")
            if prev_yoy is None:
                prev_yoy = financials[1].get("yoy_rev")

    ret60 = None
    if len(closes) >= 61 and closes[-61] > 0:
        ret60 = (closes[-1] / closes[-61] - 1.0) * 100.0

    return {
        "pe_5y": median(pes),
        "pe_2y": median(pes[-500:]),
        "pe_latest": pes[-1],
        "yoy": float(yoy) if yoy is not None else None,
        "prev_yoy": float(prev_yoy) if prev_yoy is not None else None,
        "ret60": ret60,
    }


def classify_sector(sector_id: str, stats: list[dict[str, Any]]) -> SectorRegime:
    """基于同业中位数判断行业当前处于景气周期的哪个阶段。"""
    members = len(stats)
    pe5 = _median([s["pe_5y"] for s in stats])
    pe2 = _median([s["pe_2y"] for s in stats])
    pe_now = _median([s["pe_latest"] for s in stats])
    derating = _pct(pe2, pe5)
    yoy = _median([s["yoy"] for s in stats])
    prev = _median([s["prev_yoy"] for s in stats])
    accel = round(yoy - prev, 2) if (yoy is not None and prev is not None) else None
    ret60 = _median([s["ret60"] for s in stats])

    policy = STAGE_POLICY["neutral"]
    stage = "neutral"
    reasons: list[str] = []

    if members < 3 or derating is None:
        reasons.append(f"同业样本仅 {members} 只或历史序列不足，暂按周期中性处理")
        return SectorRegime(
            sector_id=sector_id,
            stage="neutral",
            label=STAGE_LABELS["neutral"],
            members=members,
            pe_median_5y=pe5,
            pe_median_2y=pe2,
            pe_median_latest=pe_now,
            derating_pct=derating,
            earnings_yoy_median=yoy,
            earnings_accel=accel,
            price_trend_60d_pct=ret60,
            multiple_discount=policy["discount"],
            growth_haircut_pct=policy["growth_haircut"],
            confidence_step=int(policy["confidence_step"]),
            reasons=tuple(reasons),
        )

    if derating <= -30 and (yoy is None or yoy < 8) and (accel is None or accel < 0):
        stage = "downturn_repricing"
        reasons.append(
            f"行业 PE 中枢较 5 年下移 {abs(derating):.1f}%，同时盈利同比中位数仅 {yoy if yoy is not None else 0:.1f}%，"
            "属于「降估值 + 盈利走弱」共振，历史分位低不再等同于便宜"
        )
    elif derating <= -20 and yoy is not None and yoy >= 15 and (accel is None or accel >= 0):
        stage = "expansion_discount"
        reasons.append(
            f"行业盈利同比仍有 {yoy:.1f}%，但 PE 中枢较 5 年压缩 {abs(derating):.1f}%，属于景气延续下的估值压缩"
        )
    elif derating <= -25 and yoy is not None and 0 <= yoy < 15 and (accel is None or accel > 3):
        stage = "trough_repair"
        reasons.append(
            f"PE 中枢较 5 年下移 {abs(derating):.1f}%，盈利同比 {yoy:.1f}% 且边际改善 {accel:.1f}pct，或处底部修复"
        )
    elif accel is not None and accel <= -15 and yoy is not None and yoy < 12:
        stage = "late_cycle"
        reasons.append(
            f"盈利增速由 {prev:.1f}% 快速回落至 {yoy:.1f}%（-{abs(accel):.1f}pct），高位景气钝化，目标倍数需折价"
        )
    elif derating <= -12 and yoy is not None and yoy < 5:
        stage = "late_cycle"
        reasons.append(
            f"PE 中枢下移 {abs(derating):.1f}% 且盈利同比仅 {yoy:.1f}%，市场已在提前定价景气回落"
        )
    elif yoy is not None and yoy >= 12 and (accel is None or accel >= -5) and derating > -12:
        stage = "expansion"
        reasons.append(f"盈利同比中位数 {yoy:.1f}%，PE 中枢仅变动 {derating:+.1f}%，景气与估值尚未背离")
    else:
        reasons.append(
            f"PE 中枢变动 {derating:+.1f}%，盈利同比 {yoy if yoy is not None else '缺失'}，未触发明确的周期拐点阈值"
        )

    policy = STAGE_POLICY[stage]
    return SectorRegime(
        sector_id=sector_id,
        stage=stage,
        label=STAGE_LABELS[stage],
        members=members,
        pe_median_5y=pe5,
        pe_median_2y=pe2,
        pe_median_latest=pe_now,
        derating_pct=derating,
        earnings_yoy_median=yoy,
        earnings_accel=accel,
        price_trend_60d_pct=ret60,
        multiple_discount=policy["discount"],
        growth_haircut_pct=policy["growth_haircut"],
        confidence_step=int(policy["confidence_step"]),
        reasons=tuple(reasons),
    )


def build_sector_regimes(
    stocks: list[dict[str, Any]],
    bars_by_symbol: dict[str, list[dict[str, Any]]],
    fins_by_symbol: dict[str, list[dict[str, Any]]],
) -> dict[str, SectorRegime]:
    """按赛道聚合成员统计并输出周期阶段；样本不足的赛道自动降级为中性。"""
    grouped: dict[str, list[dict[str, Any]]] = {}
    for st in stocks:
        sym = st["symbol"]
        stats = _member_stats(bars_by_symbol.get(sym, []), fins_by_symbol.get(sym, []))
        if stats is None:
            continue
        grouped.setdefault(st["sector_id"], []).append(stats)
    return {sec_id: classify_sector(sec_id, stats) for sec_id, stats in grouped.items()}


def normalize_earnings(
    financials: list[dict[str, Any]],
    current_price: float | None,
    pe_ttm: float | None,
) -> dict[str, Any]:
    """
    计算中周期正常化 EPS（近 5 个年报扣非每股收益中位数），用于识别峰值盈利造成的低 PE。
    """
    annual = [f for f in financials if str(f.get("report_date", "")).endswith("12-31")][:5]
    eps_series: list[float] = []
    for f in annual:
        shares = f.get("total_shares")
        profit = f.get("deducted_profit")
        if profit is None:
            profit = f.get("net_profit")
        if shares and profit is not None and shares > 0:
            eps_series.append(float(profit) / float(shares))

    ttm_eps = None
    if current_price and pe_ttm and pe_ttm > 0:
        ttm_eps = current_price / pe_ttm

    mid_cycle_eps = median(eps_series) if eps_series else None
    latest_annual_eps = eps_series[0] if eps_series else None
    peak_ratio = None
    if latest_annual_eps is not None and mid_cycle_eps and mid_cycle_eps > 0:
        peak_ratio = round(latest_annual_eps / mid_cycle_eps, 3)

    return {
        "mid_cycle_eps": round(mid_cycle_eps, 4) if mid_cycle_eps is not None else None,
        "latest_annual_eps": round(latest_annual_eps, 4) if latest_annual_eps is not None else None,
        "ttm_eps": round(ttm_eps, 4) if ttm_eps is not None else None,
        "peak_ratio": peak_ratio,
        "years_used": len(eps_series),
        "basis": "mid_cycle" if eps_series else "ttm",
    }


def grade_margin_quality(
    margin_raw_pct: float | None,
    margin_time_adj_pct: float | None,
    regime: SectorRegime | None,
    peak_ratio: float | None,
    confidence: str,
) -> tuple[str, list[str]]:
    """给「高安全边际」定级：高质量 / 中等 / 低质量（周期或时间成本侵蚀）。"""
    notes: list[str] = []
    if margin_time_adj_pct is None:
        return "low", ["缺少时间维度估值，安全边际不可定级"]

    score = margin_time_adj_pct
    if regime and regime.stage in ("downturn_repricing", "late_cycle"):
        score -= 6.0
        notes.append(f"行业处于{regime.label}，安全边际已按周期折价")
    if peak_ratio is not None and peak_ratio >= 1.3:
        score -= 5.0
        notes.append(f"当期盈利为 5 年中位数的 {peak_ratio:.2f} 倍，低 PE 部分来自峰值盈利")
    if confidence == "low":
        score -= 3.0
    if margin_raw_pct is not None and margin_raw_pct >= 30 and margin_time_adj_pct < 10:
        score -= 5.0
        notes.append("名义安全边际很高但兑现周期长，时间成本吞掉大部分空间")

    if score >= 18:
        grade = "high"
    elif score >= 8:
        grade = "medium"
    else:
        grade = "low"
    return grade, notes
