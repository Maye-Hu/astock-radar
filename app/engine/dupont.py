"""杜邦分析与财务健康拆解模块。

核心恒等式：ROE = 销售净利率 × 总资产周转率 × 权益乘数。
顶部提供 4 个核心财务健康指标（最新 ROE、销售净利率、资产负债率、经营性现金流/净利润），
并按近 3 年 / 近 5 年拆解驱动力归因（盈利能力 vs 运营效率 vs 杠杆变化）。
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


def _pick_periods(financials: list[dict[str, Any]], years: int) -> tuple[list[dict[str, Any]], dict[str, Any] | None]:
    """优先选取年报期（12-31），不足时退化为每年最新一期；同时保留最新一期用于 KPI。"""
    if not financials:
        return [], None
    ordered = sorted(financials, key=lambda r: str(r.get("report_date", "")), reverse=True)
    latest = ordered[0]

    annual = [r for r in ordered if str(r.get("report_date", "")).endswith("-12-31")]
    if len(annual) >= 2:
        selected = sorted(annual[:years], key=lambda r: str(r.get("report_date", "")))
        return selected, latest

    by_year: dict[str, dict[str, Any]] = {}
    for r in ordered:
        yr = str(r.get("report_date", ""))[:4]
        if yr and yr not in by_year:
            by_year[yr] = r
    selected = sorted(list(by_year.values())[:years], key=lambda r: str(r.get("report_date", "")))
    return selected, latest


def _calc_row(r: dict[str, Any]) -> dict[str, Any]:
    report_date = str(r.get("report_date", ""))[:10]
    roe = _num(r.get("roe"))
    rev = _num(r.get("revenue"))
    np_ = _num(r.get("net_profit"))
    ocf = _num(r.get("ocf"))
    fcf = _num(r.get("fcf"))
    capex = _num(r.get("capex"))
    debt = _num(r.get("debt_ratio"))
    bps = _num(r.get("bps"))
    shares = _num(r.get("total_shares"))

    raw_nm = _num(r.get("net_margin"))
    raw_at = _num(r.get("asset_turnover"))
    raw_em = _num(r.get("equity_multiplier"))
    used_raw = raw_nm is not None and raw_at is not None and raw_em is not None

    if raw_nm is not None:
        net_margin_pct: float | None = round(raw_nm, 2)
    elif rev and rev > 0 and np_ is not None:
        net_margin_pct = round(np_ / rev * 100.0, 2)
    else:
        net_margin_pct = None

    if raw_em is not None:
        eq_mult: float | None = round(raw_em, 3)
    elif debt is not None:
        denom = max(2.0, 100.0 - min(98.0, max(0.0, debt)))
        eq_mult = round(100.0 / denom, 3)
    else:
        eq_mult = None

    if raw_at is not None:
        asset_turnover: float | None = round(raw_at, 3)
    elif (
        roe is not None
        and net_margin_pct is not None
        and net_margin_pct > 0
        and eq_mult is not None
        and eq_mult > 0
    ):
        asset_turnover = round((roe / 100.0) / ((net_margin_pct / 100.0) * eq_mult), 3)
    elif rev and rev > 0 and bps and bps > 0 and shares and shares > 0 and eq_mult and eq_mult > 0:
        equity = bps * shares
        total_assets = equity * eq_mult
        asset_turnover = round(rev / total_assets, 3) if total_assets > 0 else None
    else:
        asset_turnover = None

    ocf_to_profit: float | None = None
    if ocf is not None and np_ is not None and abs(np_) > 1e-6:
        ocf_to_profit = round(ocf / np_, 2) if np_ > 0 else round(ocf / abs(np_), 2)

    return {
        "report_date": report_date,
        "year": report_date[:4],
        "roe_pct": round(roe, 2) if roe is not None else None,
        "net_margin_pct": net_margin_pct,
        "asset_turnover": asset_turnover,
        "equity_multiplier": eq_mult,
        "debt_ratio_pct": round(debt, 2) if debt is not None else None,
        "ocf_to_profit": ocf_to_profit,
        "capex_yi": round(capex / 1e8, 2) if capex is not None else None,
        "fcf_yi": round(fcf / 1e8, 2) if fcf is not None else None,
        "revenue_yi": round(rev / 1e8, 2) if rev is not None else None,
        "net_profit_yi": round(np_ / 1e8, 2) if np_ is not None else None,
        "used_raw": used_raw,
    }


def _attribution_note(series: list[dict[str, Any]]) -> str:
    valid = [
        s
        for s in series
        if s.get("roe_pct") is not None
        and s.get("net_margin_pct") is not None
        and s.get("asset_turnover") is not None
        and s.get("equity_multiplier") is not None
    ]
    if len(valid) < 2:
        return "年报样本不足 2 期，暂无法归因 ROE 长期演变驱动力。"
    first, last = valid[0], valid[-1]
    roe_diff = (last["roe_pct"] or 0.0) - (first["roe_pct"] or 0.0)
    if first["net_margin_pct"] <= 0 or last["net_margin_pct"] <= 0:
        return f"{first['year']}→{last['year']} 年期间存在微利或亏损，净利率波动主导了 ROE 变化（{first['roe_pct']:.1f}% → {last['roe_pct']:.1f}%）。"

    m_chg = (last["net_margin_pct"] / first["net_margin_pct"] - 1.0) * 100.0
    t_chg = (last["asset_turnover"] / max(1e-6, first["asset_turnover"]) - 1.0) * 100.0
    l_chg = (last["equity_multiplier"] / max(1e-6, first["equity_multiplier"]) - 1.0) * 100.0
    drivers = [
        ("盈利能力(销售净利率)", m_chg, f"{first['net_margin_pct']:.1f}%→{last['net_margin_pct']:.1f}%"),
        ("运营效率(资产周转率)", t_chg, f"{first['asset_turnover']:.2f}→{last['asset_turnover']:.2f}次"),
        ("财务杠杆(权益乘数)", l_chg, f"{first['equity_multiplier']:.2f}→{last['equity_multiplier']:.2f}倍"),
    ]
    main_name, main_pct, main_span = max(drivers, key=lambda x: abs(x[1]))
    direction = "提升" if roe_diff >= 0 else "回落"
    return (
        f"{first['year']}→{last['year']} 年 ROE {direction} {abs(roe_diff):.1f} 个百分点"
        f"（{first['roe_pct']:.1f}% → {last['roe_pct']:.1f}%），核心驱动力来自「{main_name}」（{main_span}，相对变化 {main_pct:+.1f}%）。"
    )


def compute_dupont(financials: list[dict[str, Any]], years: int = 5) -> dict[str, Any]:
    """计算财务健康 4 大 KPI 与近 N 年杜邦三因子拆解序列。"""
    years = 3 if int(years) <= 3 else 5
    selected, latest = _pick_periods(financials, years)
    if not latest:
        return {
            "available": False,
            "years": years,
            "message": "暂无财务报告数据，请先同步该标的行情与财报。",
            "kpis": {},
            "series": [],
            "driver_note": "",
        }

    latest_calc = _calc_row(latest)
    series = [_calc_row(r) for r in selected]

    # 如果最新一期是中报/三季报且年份不在年报末端，附带作为参考说明
    latest_date = latest_calc["report_date"]
    ocf_q = latest_calc.get("ocf_to_profit")
    roe_v = latest_calc.get("roe_pct")
    debt_v = latest_calc.get("debt_ratio_pct")
    if (latest_calc.get("net_profit_yi") or 0) <= 0:
        quality_label = "盈利承压"
    elif ocf_q is not None and ocf_q >= 0.9 and (roe_v or 0) >= 12:
        quality_label = "现金流充沛 · 盈利优质"
    elif ocf_q is not None and ocf_q < 0.5:
        quality_label = "现金流偏弱 · 关注应收/存货"
    elif debt_v is not None and debt_v >= 75:
        quality_label = "杠杆偏高 · 留意偿债压力"
    else:
        quality_label = "财务结构稳健"

    has_raw = bool(series) and all(s.get("used_raw") for s in series)
    caliber = "财报原始口径（东财三表：含销售净利率与真实总资产周转率）" if has_raw else "财务恒等式推演口径"

    return {
        "available": True,
        "years": years,
        "latest_report_date": latest_date,
        "quality_label": quality_label,
        "data_caliber": caliber,
        "kpis": {
            "roe_pct": latest_calc["roe_pct"],
            "net_margin_pct": latest_calc["net_margin_pct"],
            "debt_ratio_pct": latest_calc["debt_ratio_pct"],
            "ocf_to_profit": latest_calc["ocf_to_profit"],
        },
        "series": series,
        "driver_note": _attribution_note(series),
    }
