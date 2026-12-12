"""多方法估值交叉验证 + 估值敏感性分析。

一个目标价通常来自单一模型，错在假设上就会整体跑偏。这里同时跑 DCF、PE 历史中枢、
PE 同业、PEG、PB-ROE、PS 六种方法，输出加权共识价与方法间分歧度；再给出两张敏感性
矩阵（PE×EPS、折现率×永续增速），让「假设错多少会崩」这件事可视化。
"""

from __future__ import annotations

from statistics import median, pstdev
from typing import Any

import re

METHOD_LABELS = {
    "dcf": "两阶段 DCF",
    "pe_hist": "PE 历史中枢",
    "pe_peer": "PE 同业对标",
    "peg": "PEG 成长锚",
    "pb_roe": "PB-ROE 股权回报",
    "ps_hist": "PS 收入锚",
}


def _clip(v: float, low: float, high: float) -> float:
    return max(low, min(high, v))


def _num(v: Any) -> float | None:
    try:
        if v is None:
            return None
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f


def _pe_hist(bars: list[dict[str, Any]]) -> list[float]:
    return sorted(b["pe_ttm"] for b in bars if b.get("pe_ttm") and 0 < b["pe_ttm"] <= 300)


def _median_hist(values: list[float], window: int | None = None) -> float | None:
    if window:
        values = values[-window:]
    return median(values) if values else None


def _dcf_price(cf_per_share: float, growth_pct: float, discount_pct: float, terminal_pct: float = 2.5) -> float | None:
    if cf_per_share <= 0:
        return None
    r = discount_pct / 100.0
    g_term = terminal_pct / 100.0
    if r <= g_term + 0.01:
        return None
    g = _clip(growth_pct / 100.0, -0.10, 0.35)
    pv = 0.0
    cf = cf_per_share
    for yr in range(1, 6):
        yr_g = g * (1.0 - (yr - 1) * 0.12) + g_term * ((yr - 1) * 0.12)
        cf *= 1.0 + yr_g
        pv += cf / ((1.0 + r) ** yr)
    tv = cf * (1.0 + g_term) / (r - g_term)
    return pv + tv / ((1.0 + r) ** 5)


def _weights(template: str, growth_pct: float, has_dcf: bool) -> dict[str, float]:
    """按模板与增速分配方法权重：周期股偏 PB-ROE，高增速偏 PEG/PE，现金牛偏 DCF。"""
    if template == "cyclical_pb_roe":
        w = {"dcf": 0.15, "pe_hist": 0.15, "pe_peer": 0.10, "peg": 0.05, "pb_roe": 0.45, "ps_hist": 0.10}
    elif template == "growth_peg_ps":
        w = {"dcf": 0.10, "pe_hist": 0.20, "pe_peer": 0.15, "peg": 0.35, "pb_roe": 0.05, "ps_hist": 0.15}
    else:
        w = {"dcf": 0.30, "pe_hist": 0.25, "pe_peer": 0.15, "peg": 0.10, "pb_roe": 0.10, "ps_hist": 0.10}
    if not has_dcf:
        w["dcf"] = 0.0
    if growth_pct >= 20:
        w["peg"] = w.get("peg", 0) + 0.08
        w["pe_hist"] = max(0.05, w["pe_hist"] - 0.05)
    elif growth_pct <= 3:
        w["peg"] = 0.0
        w["pe_hist"] += 0.05
    total = sum(w.values()) or 1.0
    return {k: v / total for k, v in w.items()}


def build_method_matrix(
    current_price: float | None,
    eps: float | None,
    bps: float | None,
    sps: float | None,
    growth_pct: float,
    discount_rate_pct: float,
    pe_center: float | None,
    pe_peer: float | None,
    pb_center: float | None,
    roe_pct: float | None,
    ps_center: float | None,
    template: str = "manufacturing_pe_dcf",
    cf_per_share: float | None = None,
) -> dict[str, Any]:
    """六种方法各自出价 → 加权共识 + 分歧度。"""
    eps_v = _num(eps)
    cf = _num(cf_per_share)
    if cf is None and eps_v:
        cf = eps_v * 0.85  # 无现金流口径时的保守代理
    raw: dict[str, float | None] = {}

    raw["dcf"] = _dcf_price(cf or 0.0, growth_pct, discount_rate_pct)
    if eps_v and eps_v > 0:
        if pe_center and pe_center > 0:
            raw["pe_hist"] = eps_v * pe_center
        if pe_peer and pe_peer > 0:
            raw["pe_peer"] = eps_v * pe_peer
        peg_mult = _clip(growth_pct, 0.0, 40.0) * 1.0
        if growth_pct >= 6 and peg_mult > 0:
            raw["peg"] = eps_v * _clip(peg_mult, 8.0, 60.0)
    if bps and bps > 0 and roe_pct is not None:
        fair_pb = _clip(roe_pct / 8.0, 0.4, 8.0)
        raw["pb_roe"] = bps * fair_pb
    elif bps and bps > 0 and pb_center and pb_center > 0:
        raw["pb_roe"] = bps * pb_center
    if sps and sps > 0 and ps_center and ps_center > 0:
        raw["ps_hist"] = sps * ps_center

    weights = _weights(template, growth_pct, bool(raw.get("dcf")))
    methods = []
    for key, value in raw.items():
        if not value or value <= 0:
            continue
        price = round(value, 2)
        methods.append(
            {
                "key": key,
                "name": METHOD_LABELS.get(key, key),
                "value": price,
                "weight": round(weights.get(key, 0.0), 3),
                "upside_pct": round((price / current_price - 1) * 100, 2) if current_price else None,
                "note": _method_note(key, pe_center, pe_peer, growth_pct, roe_pct, discount_rate_pct),
            }
        )

    if not methods:
        return {
            "methods": [],
            "consensus": None,
            "low": None,
            "high": None,
            "dispersion_pct": None,
            "agreement": "unknown",
            "agreement_cn": "方法不足",
            "note": "缺少 EPS/BPS 等基础数据，无法交叉验证",
        }

    wsum = sum(m["weight"] for m in methods) or 1.0
    consensus = sum(m["value"] * m["weight"] for m in methods) / wsum
    values = [m["value"] for m in methods]
    dispersion = pstdev(values) / (sum(values) / len(values)) * 100 if len(values) >= 2 else 0.0
    if dispersion < 15:
        agreement, agreement_cn = "high", "方法一致"
    elif dispersion < 30:
        agreement, agreement_cn = "medium", "方法分歧中等"
    else:
        agreement, agreement_cn = "low", "方法分歧大"

    return {
        "methods": sorted(methods, key=lambda m: -m["weight"]),
        "consensus": round(consensus, 2),
        "low": round(min(values), 2),
        "high": round(max(values), 2),
        "dispersion_pct": round(dispersion, 2),
        "agreement": agreement,
        "agreement_cn": agreement_cn,
        "consensus_upside_pct": round((consensus / current_price - 1) * 100, 2) if current_price else None,
        "note": _consensus_note(agreement, dispersion),
    }


def _method_note(
    key: str,
    pe_center: float | None,
    pe_peer: float | None,
    growth_pct: float,
    roe_pct: float | None,
    discount_rate_pct: float,
) -> str:
    if key == "dcf":
        return f"5 年显性期 + 永续，折现率 {discount_rate_pct:.1f}%"
    if key == "pe_hist":
        return f"历史 PE 中枢 {pe_center:.1f}x" if pe_center else "历史 PE 中枢缺失"
    if key == "pe_peer":
        return f"同业中位 {pe_peer:.1f}x" if pe_peer else "同业样本不足"
    if key == "peg":
        return f"增速 {growth_pct:.1f}% × 1.0 PEG"
    if key == "pb_roe":
        return f"ROE {roe_pct:.1f}% 对应 8% 要求回报" if roe_pct is not None else "PB 中枢"
    if key == "ps_hist":
        return "历史 PS 中枢"
    return ""


def _consensus_note(agreement: str, dispersion: float) -> str:
    if agreement == "high":
        return f"各方法偏差仅 {dispersion:.0f}%，目标价可信度较高"
    if agreement == "medium":
        return f"方法偏差 {dispersion:.0f}%，建议以区间而非单点看待"
    return f"方法偏差 {dispersion:.0f}%，说明结论强依赖假设，需看敏感性"


def sensitivity_grid(
    eps: float | None,
    pe_base: float | None,
    current_price: float | None,
    growth_pct: float,
    discount_rate_pct: float,
    cf_per_share: float | None = None,
    eps_steps: tuple[float, ...] = (-0.10, -0.05, 0.0, 0.05, 0.10),
    pe_steps: tuple[float, ...] = (-0.20, -0.10, 0.0, 0.10, 0.20),
    rate_steps: tuple[float, ...] = (-2.0, -1.0, 0.0, 1.0, 2.0),
    terminal_steps: tuple[float, ...] = (1.5, 2.0, 2.5, 3.0, 3.5),
) -> dict[str, Any]:
    """两张矩阵：①目标 PE × EPS 情景 ②折现率 × 永续增速（DCF）。"""
    pe_grid: dict[str, Any] = {"available": False}
    eps_v = _num(eps)
    pe_v = _num(pe_base)
    if eps_v and eps_v > 0 and pe_v and pe_v > 0:
        pe_axis = [round(pe_v * (1 + s), 1) for s in pe_steps]
        eps_axis = [round(s * 100) for s in eps_steps]
        prices, margins = [], []
        for ei, es in enumerate(eps_steps):
            row_p, row_m = [], []
            for pi, pe in enumerate(pe_axis):
                target = round(eps_v * (1 + es) * pe, 2)
                row_p.append(target)
                row_m.append(round((target / current_price - 1) * 100, 1) if current_price else None)
            prices.append(row_p)
            margins.append(row_m)
        pe_grid = {
            "available": True,
            "pe_axis": pe_axis,
            "eps_axis_pct": eps_axis,
            "prices": prices,
            "margins": margins,
            "base_index": [2, 2],
            "row_label": "EPS 情景",
            "col_label": "目标 PE",
        }

    cf = _num(cf_per_share)
    if cf is None and eps_v:
        cf = eps_v * 0.85
    dcf_grid: dict[str, Any] = {"available": False}
    if cf and cf > 0:
        rates = [round(discount_rate_pct + s, 1) for s in rate_steps]
        prices, margins = [], []
        for r in rates:
            row_p, row_m = [], []
            for t in terminal_steps:
                v = _dcf_price(cf, growth_pct, r, terminal_pct=t)
                price = round(v, 2) if v else None
                row_p.append(price)
                row_m.append(round((price / current_price - 1) * 100, 1) if (price and current_price) else None)
            prices.append(row_p)
            margins.append(row_m)
        dcf_grid = {
            "available": True,
            "rate_axis": rates,
            "terminal_axis": list(terminal_steps),
            "prices": prices,
            "margins": margins,
            "base_index": [2, 2],
            "row_label": "折现率",
            "col_label": "永续增速",
        }

    return {
        "pe_grid": pe_grid,
        "dcf_grid": dcf_grid,
        "assumptions": {
            "eps": round(eps_v, 3) if eps_v else None,
            "pe_base": round(pe_v, 2) if pe_v else None,
            "growth_pct": round(growth_pct, 2),
            "discount_rate_pct": round(discount_rate_pct, 2),
            "cf_per_share": round(cf, 3) if cf else None,
        },
    }


def build_scenarios(
    eps: float | None,
    pe_base: float | None,
    growth_pct: float,
    discount_rate_pct: float,
    current_price: float | None,
    cf_per_share: float | None = None,
) -> list[dict[str, Any]]:
    """悲观/中性/乐观三情景：对 EPS、PE、增速同时做一致性调整。"""
    eps_v = _num(eps)
    pe_v = _num(pe_base)
    if not eps_v or not pe_v:
        return []
    cases = [
        ("悲观", 0.85, -0.20, -6.0, "需求不及预期，倍数与盈利双杀"),
        ("中性", 1.00, 0.00, 0.0, "维持当前一致预期"),
        ("乐观", 1.12, 0.15, 4.0, "订单超预期，增速与倍数同步上修"),
    ]
    out = []
    for name, eps_mult, pe_mult, g_adj, note in cases:
        target = round(eps_v * eps_mult * pe_v * (1 + pe_mult), 2)
        out.append(
            {
                "name": name,
                "eps_mult": eps_mult,
                "pe_mult": round(1 + pe_mult, 2),
                "growth_adj_pct": g_adj,
                "target": target,
                "upside_pct": round((target / current_price - 1) * 100, 1) if current_price else None,
                "note": note,
            }
        )
    return out


def analyze_methods(
    bars: list[dict[str, Any]],
    fins: list[dict[str, Any]],
    valuation: dict[str, Any] | None,
    template: str = "manufacturing_pe_dcf",
) -> dict[str, Any]:
    """从行情/财务/既有估值结果推导出多方法交叉验证 + 敏感性矩阵。"""
    if not bars:
        return {"methods": None, "sensitivity": None, "scenarios": [], "inputs": {}}
    latest = bars[-1]
    close = _num(latest.get("close"))
    pe_ttm = _num(latest.get("pe_ttm"))
    pb = _num(latest.get("pb"))
    ps = _num(latest.get("ps_ttm"))
    eps = round(close / pe_ttm, 4) if (close and pe_ttm and pe_ttm > 0) else None
    bps = round(close / pb, 3) if (close and pb and pb > 0) else None
    sps = round(close / ps, 3) if (close and ps and ps > 0) else None

    fin = fins[0] if fins else {}
    roe = _num(fin.get("roe"))
    bps_fin = _num(fin.get("bps"))
    if bps_fin:
        bps = bps_fin
    if bps and roe and eps is None:
        eps = round(bps * roe / 100.0, 4)

    growth = 0.0
    discount = 10.0
    pe_center = _median_hist(_pe_hist(bars[-500:])) or None
    if valuation:
        bd = valuation.get("breakdown") or {}
        growth = _num(bd.get("effective_growth_pct")) or _num(valuation.get("base_growth_pct")) or 0.0
        discount = _num(bd.get("discount_rate_pct")) or 10.0
        if valuation.get("peak_low_pe") and valuation.get("normalized_eps"):
            ne = _num(valuation["normalized_eps"])
            if ne:
                eps = round(min(eps, ne), 4) if eps else ne
    if not pe_center:
        pe_center = _median_hist(_pe_hist(bars)) or None

    # 现金流口径：以「净利×0.85」为基准，若经营现金流为正且量级合理，再掺入 30% 平滑掉
    # 单期营运资本扰动（工业富联这类 OCF/share 极低的公司会把 DCF 打到失真）
    ocf_ps = None
    if fins:
        f0 = fins[0]
        ocf = _num(f0.get("ocf"))
        shares = _num(f0.get("total_shares"))
        if ocf and shares and shares > 0:
            ocf_ps = ocf / shares
    cf = None
    if eps:
        base_cf = eps * 0.85
        if ocf_ps and ocf_ps > 0:
            cf = round(0.7 * base_cf + 0.3 * min(ocf_ps, eps * 2.5), 4)
        else:
            cf = round(base_cf, 4)
    elif ocf_ps and ocf_ps > 0:
        cf = round(ocf_ps, 4)

    pe_peer = _num((valuation or {}).get("peer_median_pe"))
    pb_center = _median_hist(sorted(b["pb"] for b in bars[-500:] if b.get("pb") and 0 < b["pb"] <= 50))
    ps_center = _median_hist(sorted(b["ps_ttm"] for b in bars if b.get("ps_ttm") and 0 < b["ps_ttm"] <= 100))

    matrix = build_method_matrix(
        current_price=close,
        eps=eps,
        bps=bps,
        sps=sps,
        growth_pct=growth,
        discount_rate_pct=discount,
        pe_center=pe_center,
        pe_peer=pe_peer,
        pb_center=pb_center,
        roe_pct=roe,
        ps_center=ps_center,
        template=template,
        cf_per_share=cf,
    )
    grid = sensitivity_grid(
        eps=eps,
        pe_base=pe_center,
        current_price=close,
        growth_pct=growth,
        discount_rate_pct=discount,
        cf_per_share=cf,
    )
    scenarios = build_scenarios(eps, pe_center, growth, discount, close, cf)
    return {
        "methods": matrix,
        "sensitivity": grid,
        "scenarios": scenarios,
        "inputs": {
            "close": close,
            "eps": eps,
            "bps": bps,
            "sps": sps,
            "roe": roe,
            "growth_pct": growth,
            "discount_rate_pct": discount,
            "pe_center": round(pe_center, 2) if pe_center else None,
            "pe_peer": pe_peer,
            "pb_center": round(pb_center, 2) if pb_center else None,
            "ps_center": round(ps_center, 2) if ps_center else None,
        },
    }


_FINANCIAL_NAME_RE = re.compile(
    r"(银行|保险|证券|期货|信托|多元金融|平安|人寿|太保|新华|招行|工行|建行|农行|中行|交行|邮储|中信|华泰|国泰|海通|广发|兴业)"
)


def check_dcf_applicability(
    stock_meta: dict[str, Any] | None,
    financials: list[dict[str, Any]],
) -> dict[str, Any]:
    """检测 DCF 估值适用性边界：金融股（银行/保险/券商）或近 3 年平均经营现金流为负时弹出警示。"""
    meta = stock_meta or {}
    text = " ".join(
        str(meta.get(k) or "")
        for k in ("name", "industry_sub", "sector_name", "sector_id")
    )
    warnings: list[str] = []

    is_financial = bool(_FINANCIAL_NAME_RE.search(text))
    if not is_financial and financials:
        debt = _num(financials[0].get("debt_ratio"))
        if debt is not None and debt >= 88.0 and any(w in text for w in ("金融", "保", "银")):
            is_financial = True

    if is_financial:
        warnings.append("标的属于金融行业（银行/保险/券商），资本结构与现金流口径特殊")

    # 取最近 3 个年报或最近 3 期自由现金流/经营现金流均值
    annual = [f for f in financials if str(f.get("report_date", "")).endswith("-12-31")]
    sample_fins = annual[:3] if len(annual) >= 2 else financials[:3]
    fcf_vals = [_num(f.get("fcf")) for f in sample_fins]
    fcf_valid = [v for v in fcf_vals if v is not None]
    if fcf_valid:
        avg_ocf_negative = (sum(fcf_valid) / len(fcf_valid)) <= 0
    else:
        ocf_vals = [_num(f.get("ocf")) for f in sample_fins]
        ocf_valid = [v for v in ocf_vals if v is not None]
        avg_ocf_negative = bool(ocf_valid and (sum(ocf_valid) / len(ocf_valid)) <= 0)
    if avg_ocf_negative:
        warnings.append("近 3 期平均自由现金流/经营现金流为负或非正")

    applicable = not warnings
    reason = (
        "DCF 模型对该类标的适用性受限，建议参考 PB-ROE 或相对估值模型"
        if not applicable
        else "适用自由现金流折现模型"
    )
    return {
        "applicable": applicable,
        "is_financial": is_financial,
        "negative_fcf": avg_ocf_negative,
        "warnings": warnings,
        "reason": reason,
        "recommendation": "建议参考 PB-ROE 或相对估值",
    }


def _annualize_multiplier(report_date: str) -> float:
    """将中报/三季报累计流量现金流折算为年化口径（年报=1.0）。"""
    if report_date.endswith("-03-31"):
        return 4.0
    if report_date.endswith("-06-30"):
        return 2.0
    if report_date.endswith("-09-30"):
        return 4.0 / 3.0
    return 1.0


def compute_interactive_dcf(
    bars: list[dict[str, Any]],
    financials: list[dict[str, Any]],
    valuation: dict[str, Any] | None,
    stock_meta: dict[str, Any] | None = None,
    growth_pct: float | None = None,
    wacc_pct: float | None = None,
    terminal_g_pct: float = 2.5,
) -> dict[str, Any]:
    """交互式两阶段 DCF 模型 + WACC × 永续增长率(g) 二维敏感性热力图 + PB-ROE 替代锚。"""
    applicability = check_dcf_applicability(stock_meta, financials)

    latest_bar = bars[-1] if bars else {}
    current_price = _num(latest_bar.get("close")) or _num((valuation or {}).get("current_price"))
    pe_ttm = _num(latest_bar.get("pe_ttm")) or _num((valuation or {}).get("pe_ttm"))
    pb_now = _num(latest_bar.get("pb")) or _num((valuation or {}).get("pb"))

    eps = round(current_price / pe_ttm, 4) if (current_price and pe_ttm and pe_ttm > 0) else None
    if eps is None and financials:
        eps = _num(financials[0].get("eps"))

    # 优先选取最新年报（或最近3年年报中位）的真实 FCF = OCF - CapEx
    annual_fins = [f for f in financials if str(f.get("report_date", "")).endswith("-12-31")]
    real_fcf_ps_list: list[float] = []
    for f in (annual_fins[:3] if annual_fins else financials[:2]):
        fcf_raw = _num(f.get("fcf"))
        shares = _num(f.get("total_shares"))
        if fcf_raw is not None and shares and shares > 0:
            mult = 1.0 if annual_fins else _annualize_multiplier(str(f.get("report_date", "")))
            real_fcf_ps_list.append((fcf_raw * mult) / shares)

    ocf_ps = None
    if financials:
        f0 = financials[0]
        ocf = _num(f0.get("ocf"))
        shares = _num(f0.get("total_shares"))
        if ocf is not None and shares and shares > 0:
            ocf_ps = (ocf * _annualize_multiplier(str(f0.get("report_date", "")))) / shares

    fcf_ps = None
    fcf_source = "盈利近似代理 (EPS × 0.85)"
    if real_fcf_ps_list and median(real_fcf_ps_list) > 0:
        fcf_ps = round(float(median(real_fcf_ps_list)), 4)
        fcf_source = "真实自由现金流 (OCF - CapEx 年报均值/中位)"
    elif eps and eps > 0:
        base_cf = eps * 0.85
        if ocf_ps and ocf_ps > 0:
            fcf_ps = round(0.7 * base_cf + 0.3 * min(ocf_ps, eps * 2.2), 4)
            fcf_source = "经营现金流与盈利平滑估算（缺少 CapEx 字段）"
        else:
            fcf_ps = round(base_cf, 4)
    elif ocf_ps and ocf_ps > 0:
        fcf_ps = round(ocf_ps, 4)
        fcf_source = "年化经营现金流估算"

    # PB-ROE 替代估值参考（针对金融股 / 负现金流标的）
    bps_now = round(current_price / pb_now, 3) if (current_price and pb_now and pb_now > 0) else (_num(financials[0].get("bps")) if financials else None)
    roe_annual = _num(annual_fins[0].get("roe")) if annual_fins else (_num(financials[0].get("roe")) if financials else None)
    pb_hist = sorted(b["pb"] for b in bars if b.get("pb") and 0 < b["pb"] <= 50)
    pb_med = round(float(median(pb_hist)), 2) if pb_hist else None
    pb_roe_fair = None
    if bps_now and bps_now > 0 and roe_annual is not None:
        fair_pb = _clip(roe_annual / 9.0, 0.45, 6.0)
        pb_roe_fair = round(bps_now * fair_pb, 2)
    elif bps_now and bps_now > 0 and pb_med:
        pb_roe_fair = round(bps_now * pb_med, 2)

    pb_roe_reference = {
        "pb_now": round(pb_now, 2) if pb_now else None,
        "pb_median": pb_med,
        "bps": bps_now,
        "roe_pct": round(roe_annual, 2) if roe_annual is not None else None,
        "implied_price": pb_roe_fair,
        "upside_pct": round((pb_roe_fair / current_price - 1.0) * 100.0, 2) if (pb_roe_fair and current_price) else None,
    }

    bd = (valuation or {}).get("breakdown") or {}
    default_g = _num(bd.get("effective_growth_pct")) or _num((valuation or {}).get("base_growth_pct")) or 10.0
    default_wacc = _num(bd.get("discount_rate_pct")) or 9.5

    raw_g = growth_pct if growth_pct is not None else default_g
    raw_wacc = wacc_pct if wacc_pct is not None else default_wacc
    raw_tg = terminal_g_pct

    # 先按原始输入校验 WACC > g + 0.5%，避免先截断导致非法输入被静默放行
    if raw_wacc <= raw_tg + 0.5:
        return {
            "available": False,
            "applicability": applicability,
            "pb_roe_reference": pb_roe_reference,
            "fcf_source": fcf_source,
            "current_price": round(current_price, 2) if current_price else None,
            "params": {
                "growth_pct": round(_clip(raw_g, -10.0, 35.0), 2),
                "wacc_pct": round(raw_wacc, 2),
                "terminal_g_pct": round(raw_tg, 2),
                "fcf_per_share": round(fcf_ps, 3) if fcf_ps else None,
            },
            "reason": f"折现率 WACC（{raw_wacc:.1f}%）必须大于永续增长率 g（{raw_tg:.1f}%）至少 0.5 个百分点，否则终值公式发散无意义",
        }

    g_use = round(_clip(raw_g, -10.0, 35.0), 2)
    wacc_use = round(_clip(raw_wacc, 5.0, 18.0), 2)
    tg_use = round(_clip(raw_tg, 0.5, 6.0), 2)

    if not fcf_ps or fcf_ps <= 0:
        return {
            "available": False,
            "applicability": applicability,
            "pb_roe_reference": pb_roe_reference,
            "fcf_source": fcf_source,
            "current_price": round(current_price, 2) if current_price else None,
            "params": {"growth_pct": g_use, "wacc_pct": wacc_use, "terminal_g_pct": tg_use, "fcf_per_share": None},
            "reason": "当前缺少正向自由现金流/盈利基准，无法进行有意义的 DCF 贴现计算",
        }

    # 显性 5 年现金流路径与终值计算
    r = wacc_use / 100.0
    gt = tg_use / 100.0
    g = g_use / 100.0
    cf = fcf_ps
    pv_5y = 0.0
    projections = []
    for yr in range(1, 6):
        yr_g = g * (1.0 - (yr - 1) * 0.12) + gt * ((yr - 1) * 0.12)
        cf *= 1.0 + yr_g
        pv = cf / ((1.0 + r) ** yr)
        pv_5y += pv
        projections.append(
            {
                "year": f"Y+{yr}",
                "growth_pct": round(yr_g * 100.0, 2),
                "fcf_per_share": round(cf, 3),
                "pv_per_share": round(pv, 3),
            }
        )
    tv = cf * (1.0 + gt) / (r - gt)
    pv_tv = tv / ((1.0 + r) ** 5)
    intrinsic_value = round(pv_5y + pv_tv, 2)
    margin_pct = round((intrinsic_value / current_price - 1.0) * 100.0, 2) if current_price and current_price > 0 else None

    # 二维敏感性矩阵：纵轴 WACC（步长 0.5%），横轴永续增长率 g（步长 0.5%）
    wacc_axis = sorted({round(max(4.5, wacc_use + d), 1) for d in (-1.0, -0.5, 0.0, 0.5, 1.0)})
    tg_axis = sorted({round(max(0.5, tg_use + d), 1) for d in (-1.0, -0.5, 0.0, 0.5, 1.0)})
    price_matrix: list[list[float | None]] = []
    margin_matrix: list[list[float | None]] = []
    for w_i in wacc_axis:
        p_row: list[float | None] = []
        m_row: list[float | None] = []
        for g_j in tg_axis:
            val = _dcf_price(fcf_ps, g_use, w_i, terminal_pct=g_j)
            p_v = round(val, 2) if val is not None else None
            m_v = round((p_v / current_price - 1.0) * 100.0, 1) if (p_v and current_price and current_price > 0) else None
            p_row.append(p_v)
            m_row.append(m_v)
        price_matrix.append(p_row)
        margin_matrix.append(m_row)

    return {
        "available": True,
        "applicability": applicability,
        "pb_roe_reference": pb_roe_reference,
        "fcf_source": fcf_source,
        "current_price": round(current_price, 2) if current_price else None,
        "intrinsic_value": intrinsic_value,
        "margin_pct": margin_pct,
        "pv_5y": round(pv_5y, 2),
        "pv_terminal": round(pv_tv, 2),
        "terminal_share_pct": round(pv_tv / intrinsic_value * 100.0, 1) if intrinsic_value > 0 else None,
        "params": {
            "growth_pct": g_use,
            "wacc_pct": wacc_use,
            "terminal_g_pct": tg_use,
            "fcf_per_share": round(fcf_ps, 3),
        },
        "projections": projections,
        "heatmap": {
            "wacc_axis": wacc_axis,
            "tg_axis": tg_axis,
            "prices": price_matrix,
            "margins": margin_matrix,
        },
    }
