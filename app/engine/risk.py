"""风险监测：财务风险、估值风险、市场风险三维打分 + 压力测试。

目的不是给「风险分」一个漂亮数字，而是回答两个问题：
1) 便宜是因为市场犯错，还是因为它有真实缺陷（低估值陷阱）。
2) 如果估值倍数或盈利被打掉一截，我会亏多少（压力测试）。
"""

from __future__ import annotations

from statistics import median, pstdev
from typing import Any

GRADE_CN = {"low": "低风险", "medium": "中风险", "high": "高风险"}
DIMENSION_CN = {"financial": "财务风险", "valuation": "估值风险", "market": "市场风险"}


def _num(v: Any) -> float | None:
    try:
        if v is None:
            return None
        return float(v)
    except (TypeError, ValueError):
        return None


def _returns(bars: list[dict[str, Any]]) -> list[float]:
    out = []
    for i in range(1, len(bars)):
        prev = _num(bars[i - 1].get("close"))
        cur = _num(bars[i].get("close"))
        if prev and cur and prev > 0:
            out.append(cur / prev - 1.0)
    return out


def _annual_vol(bars: list[dict[str, Any]], window: int = 250) -> float | None:
    rets = _returns(bars[-window:])
    if len(rets) < 20:
        return None
    return round(pstdev(rets) * (250 ** 0.5) * 100, 2)


def _max_drawdown(bars: list[dict[str, Any]]) -> float:
    peak = 0.0
    mdd = 0.0
    for b in bars:
        c = _num(b.get("close"))
        if not c:
            continue
        peak = max(peak, c)
        if peak > 0:
            mdd = min(mdd, c / peak - 1.0)
    return round(mdd * 100, 2)


def _beta(bars: list[dict[str, Any]], bench_rets: list[float] | None) -> float | None:
    if not bench_rets:
        return None
    rets = _returns(bars[-len(bench_rets) - 1 :])
    n = min(len(rets), len(bench_rets))
    if n < 30:
        return None
    r, b = rets[-n:], bench_rets[-n:]
    mb = sum(b) / n
    mr = sum(r) / n
    cov = sum((r[i] - mr) * (b[i] - mb) for i in range(n)) / n
    var = sum((x - mb) ** 2 for x in b) / n
    if var <= 0:
        return None
    return round(cov / var, 2)


def stress_test(
    current_price: float | None,
    eps: float | None,
    pe: float | None,
    pe_q10: float | None = None,
    pe_q25: float | None = None,
    pe_med: float | None = None,
) -> list[dict[str, Any]]:
    """压力测试：把「倍数回落」和「盈利下修」分开算，再算叠加。

    用 PE 分位而不是固定百分比，才能回答「如果市场按历史上最差的时候给它定价，我要亏多少」。
    """
    price = _num(current_price)
    if not price:
        return []
    eps_v = _num(eps)
    pe_v = _num(pe)
    cases: list[dict[str, Any]] = []

    def add(name: str, target: float, note: str) -> None:
        cases.append(
            {
                "name": name,
                "target": round(target, 2),
                "drawdown_pct": round((target / price - 1) * 100, 1),
                "direction": "upside" if target >= price else "downside",
                "note": note,
            }
        )

    if eps_v and eps_v > 0 and pe_q25:
        add("估值回到 5 年 25% 分位", eps_v * pe_q25, f"EPS 不变，PE {pe_v:.1f}x → {pe_q25:.1f}x" if pe_v else "PE 回到低估区间")
    if eps_v and eps_v > 0 and pe_q10:
        add("估值回到 5 年 10% 分位", eps_v * pe_q10, f"极端悲观定价，PE → {pe_q10:.1f}x")
    if eps_v and eps_v > 0 and pe_med:
        add("估值回到 5 年中枢", eps_v * pe_med, f"均值回归，PE → {pe_med:.1f}x")
    if eps_v and eps_v > 0 and pe_v:
        add("盈利下修 15%（倍数不变）", eps_v * 0.85 * pe_v, "订单/价格不及预期，杀业绩")
        if pe_q25:
            add("双杀：盈利-15% + PE 到 25% 分位", eps_v * 0.85 * pe_q25, "最坏组合，检验承受力")
    if not cases:
        add("估值压缩 20%", price * 0.8, "缺财务数据时的粗略情形")
        add("估值压缩 35%", price * 0.65, "缺财务数据时的粗略情形")
    return cases


def assess_stock_risk(
    financials: list[dict[str, Any]],
    bars: list[dict[str, Any]],
    valuation: dict[str, Any] | None = None,
    bench_rets: list[float] | None = None,
) -> dict[str, Any]:
    fin = financials[0] if financials else {}
    flags: list[dict[str, Any]] = []
    dims: dict[str, list[dict[str, Any]]] = {"financial": [], "valuation": [], "market": []}

    def add(dim: str, level: str, text: str, weight: float) -> None:
        item = {"level": level, "text": text, "weight": weight}
        dims[dim].append(item)
        flags.append({**item, "dimension": dim, "dimension_cn": DIMENSION_CN[dim]})

    # ---------- 财务风险 ----------
    debt = _num(fin.get("debt_ratio"))
    if debt is not None:
        if debt >= 70:
            add("financial", "high", f"资产负债率 {debt:.1f}%，杠杆偏高", 14)
        elif debt >= 55:
            add("financial", "medium", f"资产负债率 {debt:.1f}%，需关注偿债压力", 7)
        else:
            add("financial", "low", f"资产负债率 {debt:.1f}%，杠杆可控", 0)

    ocf = _num(fin.get("ocf"))
    npf = _num(fin.get("net_profit"))
    if ocf is not None and npf:
        ratio = ocf / npf if npf else None
        if ocf < 0:
            add("financial", "high", f"经营现金流为负（{ocf / 1e8:.1f} 亿），利润含金量存疑", 16)
        elif ratio is not None and ratio < 0.5:
            add("financial", "medium", f"经营现金流/净利仅 {ratio:.2f}，回款偏弱", 9)
        else:
            add("financial", "low", f"经营现金流/净利 {ratio:.2f}，盈利有现金支撑", 0)

    yoy = _num(fin.get("yoy_deducted_profit"))
    if yoy is not None:
        if yoy <= -30:
            add("financial", "high", f"扣非净利同比 {yoy:.1f}%，业绩明显下滑", 15)
        elif yoy <= -10:
            add("financial", "medium", f"扣非净利同比 {yoy:.1f}%，增长承压", 7)
        else:
            add("financial", "low", f"扣非净利同比 {yoy:.1f}%", 0)

    roe = _num(fin.get("roe"))
    if roe is not None:
        if roe < 5:
            add("financial", "high", f"ROE 仅 {roe:.1f}%，股东回报偏低", 10)
        elif roe < 9:
            add("financial", "medium", f"ROE {roe:.1f}%，低于资金成本附近", 4)
        else:
            add("financial", "low", f"ROE {roe:.1f}%，回报健康", 0)

    # ---------- 估值风险 ----------
    v = valuation or {}
    margin_time = _num(v.get("time_adjusted_margin_pct"))
    margin_raw = _num(v.get("margin_raw_pct")) if v.get("margin_raw_pct") is not None else _num(v.get("margin_of_safety_pct"))
    if margin_time is not None:
        if margin_time <= -15:
            add("valuation", "high", f"扣时间成本后高估 {margin_time:.1f}%", 14)
        elif margin_time < 0:
            add("valuation", "medium", f"名义便宜但扣时间成本后为 {margin_time:.1f}%", 6)
        else:
            add("valuation", "low", f"扣时间成本后仍有 {margin_time:.1f}% 边际", 0)

    pe_pct = _num(v.get("pe_percentile_5y"))
    if pe_pct is not None:
        if pe_pct >= 85:
            add("valuation", "high", f"PE 处于 5 年 {pe_pct:.0f}% 分位，历史高位", 12)
        elif pe_pct >= 65:
            add("valuation", "medium", f"PE 处于 5 年 {pe_pct:.0f}% 分位，偏上沿", 5)
        else:
            add("valuation", "low", f"PE 处于 5 年 {pe_pct:.0f}% 分位", 0)

    if v.get("peak_low_pe"):
        add("valuation", "high", "低 PE 来自峰值盈利，正常化后并不便宜（典型低估值陷阱）", 14)
    if v.get("margin_quality") == "low":
        add("valuation", "medium", "安全边际质量评级为低（周期或时间成本侵蚀）", 6)
    years = _num(v.get("years_to_target"))
    if years and years > 5:
        add("valuation", "medium", f"理论兑现需 {years:.1f} 年，时间成本高", 6)
    if v.get("hype_warning"):
        add("valuation", "medium", "存在换手/分位/涨幅触发的情绪溢价预警", 8)

    # ---------- 市场风险 ----------
    bars_1y = bars[-250:] if bars else []
    vol = _annual_vol(bars_1y)
    if vol is not None:
        if vol >= 55:
            add("market", "high", f"年化波动 {vol:.1f}%，价格波动剧烈", 12)
        elif vol >= 38:
            add("market", "medium", f"年化波动 {vol:.1f}%，波动偏大", 6)
        else:
            add("market", "low", f"年化波动 {vol:.1f}%", 0)

    mdd = _max_drawdown(bars_1y)
    if bars_1y:
        if mdd <= -45:
            add("market", "high", f"近一年最大回撤 {mdd:.1f}%，趋势破坏严重", 10)
        elif mdd <= -28:
            add("market", "medium", f"近一年最大回撤 {mdd:.1f}%", 4)
        else:
            add("market", "low", f"近一年最大回撤 {mdd:.1f}%", 0)

    beta = _beta(bars, bench_rets)
    if beta is not None and abs(beta) >= 1.4:
        add("market", "medium", f"Beta {beta:.2f}，系统性风险暴露偏高", 5)

    score = min(100.0, sum(f["weight"] for f in flags))
    if score >= 60:
        grade = "high"
    elif score >= 30:
        grade = "medium"
    else:
        grade = "low"

    latest = bars[-1] if bars else {}
    pe = _num(latest.get("pe_ttm"))
    close = _num(latest.get("close"))
    eps = round(close / pe, 4) if (close and pe and pe > 0) else None
    pe_series = sorted(b["pe_ttm"] for b in (bars if bars else []) if b.get("pe_ttm") and 0 < b["pe_ttm"] <= 300)

    def _quant(q: float) -> float | None:
        if not pe_series:
            return None
        idx = min(len(pe_series) - 1, max(0, int(q * (len(pe_series) - 1))))
        return round(pe_series[idx], 2)

    pe_q10, pe_q25, pe_center = _quant(0.10), _quant(0.25), _quant(0.50)
    stress = stress_test(close, eps, pe, pe_q10, pe_q25, pe_center)

    return {
        "risk_score": round(score, 1),
        "risk_grade": grade,
        "risk_grade_cn": GRADE_CN[grade],
        "dimensions": dims,
        "dimension_scores": {
            k: round(min(100.0, sum(i["weight"] for i in items)), 1) for k, items in dims.items()
        },
        "flags": flags,
        "stress": stress,
        "metrics": {
            "annual_vol_pct": vol,
            "max_drawdown_1y_pct": mdd if bars_1y else None,
            "beta": beta,
            "debt_ratio": debt,
            "ocf_to_profit": round(ocf / npf, 2) if (ocf is not None and npf) else None,
            "roe": roe,
            "pe": pe,
            "margin_raw_pct": margin_raw,
            "margin_time_adj_pct": margin_time,
        },
    }
