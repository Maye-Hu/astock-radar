"""行业路由定量估值引擎：近2年/5年中枢修正、景气换挡折价与分时间窗口估值区间。"""

from __future__ import annotations

import math
from statistics import median
from typing import Any

from app.engine.anti_hype import assess_post_market_hype
from app.engine.cycle import SectorRegime, grade_margin_quality, normalize_earnings
from app.engine.horizon import DEFAULT_HURDLE_RATE_PCT, build_time_plan


def _clip(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))


def _quantile(sorted_vals: list[float], q: float) -> float:
    if not sorted_vals:
        raise ValueError("empty list")
    if len(sorted_vals) == 1:
        return sorted_vals[0]
    pos = (len(sorted_vals) - 1) * q
    lo = int(math.floor(pos))
    hi = int(math.ceil(pos))
    if lo == hi:
        return sorted_vals[lo]
    return sorted_vals[lo] + (sorted_vals[hi] - sorted_vals[lo]) * (pos - lo)


def _percentile_rank(values: list[float], current: float) -> float | None:
    if len(values) < 20:
        return None
    below_or_eq = sum(1 for v in values if v <= current)
    return round(below_or_eq / len(values) * 100.0, 1)


def _estimate_daily_volatility(bars: list[dict[str, Any]]) -> float:
    """基于近 250 个交易日收盘价计算日对数收益率波动率（兜底限制在 1.2%~4.5%/日）。"""
    closes = [float(b["close"]) for b in bars[-252:] if b.get("close") and b["close"] > 0]
    if len(closes) < 20:
        return 0.022
    rets = [math.log(closes[i] / closes[i - 1]) for i in range(1, len(closes)) if closes[i - 1] > 0]
    if len(rets) < 15:
        return 0.022
    mean_r = sum(rets) / len(rets)
    var = sum((r - mean_r) ** 2 for r in rets) / max(1, len(rets) - 1)
    return _clip(math.sqrt(var), 0.012, 0.045)


def compute_time_horizon_targets(
    current_price: float,
    cons_intrinsic: float,
    neut_intrinsic: float,
    opt_intrinsic: float,
    daily_vol: float,
    has_positive_catalyst: bool = False,
) -> dict[str, dict[str, Any]]:
    """
    分时间维度估值约束：结合均值回归速度与波动率物理带宽，给出 1周 / 1个月 / 1季度 / 长期内在锚。
    避免长期理论目标价偏离过大时误导短中期预期。
    """
    horizons = (
        ("1w", "1周参考 (5交易日)", 5, 1.30),
        ("1m", "1个月参考 (20交易日)", 20, 1.50),
        ("3m", "1季度参考 (60交易日)", 60, 1.65),
    )
    out: dict[str, dict[str, Any]] = {}
    half_life_scale = 140.0  # 均值回归半衰期 ~97 交易日（约 4.5 个月）

    for key, label, days, z_band in horizons:
        conv = 1.0 - math.exp(-days / half_life_scale)
        band_pct = z_band * daily_vol * math.sqrt(days)
        up_limit = band_pct * (1.18 if has_positive_catalyst else 1.0)
        dn_limit = band_pct

        def _cap_move(target_p: float) -> float:
            raw_move = (target_p / current_price) - 1.0
            adj_move = raw_move * conv
            # 短期内收敛叠加单向波动率边界封顶
            bounded_move = max(-dn_limit, min(up_limit, adj_move))
            return round(current_price * (1.0 + bounded_move), 2)

        raw_low = _cap_move(cons_intrinsic)
        raw_mid = _cap_move(neut_intrinsic)
        raw_high = _cap_move(opt_intrinsic)
        # 为短周期提供对称的现实波动区间下沿/上沿（当内在锚明显偏高或偏低时，仍反映市场正常波动带）
        low_p = round(min(raw_low, current_price * (1.0 - 0.55 * dn_limit)), 2)
        high_p = round(max(raw_high, current_price * (1.0 + 0.55 * up_limit)), 2)
        low_p, mid_p, high_p = sorted([low_p, raw_mid, high_p])
        chg_pct = round((mid_p / current_price - 1.0) * 100.0, 2)
        out[key] = {
            "label": label,
            "days": days,
            "low": low_p,
            "mid": mid_p,
            "high": high_p,
            "expected_chg_pct": chg_pct,
            "convergence_pct": round(conv * 100.0, 1),
            "vol_band_pct": round(band_pct * 100.0, 1),
        }

    out["1y_plus"] = {
        "label": "长期内在锚 (1~3年)",
        "days": 250,
        "low": cons_intrinsic,
        "mid": neut_intrinsic,
        "high": opt_intrinsic,
        "expected_chg_pct": round((neut_intrinsic / current_price - 1.0) * 100.0, 2),
        "convergence_pct": 100.0,
        "vol_band_pct": round(daily_vol * math.sqrt(250) * 100.0, 1),
    }
    return out


def estimate_base_growth_pct(financials: list[dict[str, Any]]) -> tuple[float, float, str, float]:
    """
    基于历史扣非净利润与营收趋势计算稳健基准增速（%），并检测是否出现「增速换挡/景气回落」。
    返回: (base_growth_pct, regime_discount_mult, growth_note, raw_growth_pct)

    raw_growth_pct 是封顶前的原始混合增速，只用于展示（让 76% CAGR 与 105% CAGR
    在表格里不至于都显示成 32.0%），估值一律用封顶后的 base_growth_pct。
    """
    if not financials:
        return 8.0, 1.0, "缺少多期财报，采用保守名义增速 8.0%", 8.0

    annual = [f for f in financials if str(f.get("report_date", "")).endswith("12-31")]
    cagr = None
    note_parts = []

    if len(annual) >= 2:
        newest = annual[0]
        oldest = annual[min(3, len(annual) - 1)]
        years = max(1, int(newest["report_date"][:4]) - int(oldest["report_date"][:4]))
        p_new = newest.get("deducted_profit") or newest.get("net_profit")
        p_old = oldest.get("deducted_profit") or oldest.get("net_profit")
        if p_new and p_old and p_new > 0 and p_old > 0:
            cagr = ((p_new / p_old) ** (1.0 / years) - 1.0) * 100.0
            note_parts.append(f"{years}年扣非CAGR {cagr:.1f}%")
        else:
            r_new = newest.get("revenue")
            r_old = oldest.get("revenue")
            if r_new and r_old and r_new > 0 and r_old > 0:
                cagr = ((r_new / r_old) ** (1.0 / years) - 1.0) * 100.0 * 0.85
                note_parts.append(f"{years}年营收折算增速 {cagr:.1f}%")

    latest_yoy = financials[0].get("yoy_deducted_profit")
    if latest_yoy is None:
        latest_yoy = financials[0].get("yoy_rev")
    if latest_yoy is not None:
        note_parts.append(f"最新同比 {latest_yoy:.1f}%")

    regime_mult = 1.0
    if cagr is not None and latest_yoy is not None:
        # 增速换挡检测：历史复合高增长但近一期大幅回落至低速/负增
        if latest_yoy < cagr - 12.0 and latest_yoy < 8.0:
            blended = 0.35 * _clip(cagr, -20.0, 40.0) + 0.65 * _clip(latest_yoy, -25.0, 45.0)
            regime_mult = 0.88
            note_parts.append("增速换挡回落(目标倍数折价12%)")
        else:
            blended = 0.60 * _clip(cagr, -20.0, 45.0) + 0.40 * _clip(latest_yoy, -25.0, 50.0)
    elif cagr is not None:
        blended = cagr
    elif latest_yoy is not None:
        blended = latest_yoy
    else:
        blended = 8.0
        note_parts.append("同比缺口，回退默认 8.0%")

    raw_g = round(_clip(blended, -60.0, 200.0), 2)
    final_g = round(_clip(blended, -12.0, 32.0), 2)
    return final_g, regime_mult, "；".join(note_parts) if note_parts else "历史增速基准", raw_g


def _simple_dcf_price(
    base_cf_per_share: float,
    growth_pct: float,
    discount_rate_pct: float,
    terminal_growth_pct: float = 2.5,
) -> float | None:
    """简化两阶段折现模型（5年显性期 + 永续终值）。"""
    if base_cf_per_share <= 0:
        return None
    r = discount_rate_pct / 100.0
    g_term = terminal_growth_pct / 100.0
    if r <= g_term + 0.01:
        return None
    g = _clip(growth_pct / 100.0, -0.10, 0.35)
    pv = 0.0
    cf = base_cf_per_share
    for yr in range(1, 6):
        yr_g = g * (1.0 - (yr - 1) * 0.12) + g_term * ((yr - 1) * 0.12)
        cf *= 1.0 + yr_g
        pv += cf / ((1.0 + r) ** yr)
    tv = cf * (1.0 + g_term) / (r - g_term)
    pv += tv / ((1.0 + r) ** 5)
    return pv


def _downgrade_confidence(level: str, steps: int) -> str:
    order = ["high", "medium", "low"]
    idx = order.index(level) if level in order else 1
    return order[min(len(order) - 1, idx + steps)]


def _blended_hist_quantiles(
    hist_5y: list[float],
    hist_2y: list[float],
) -> tuple[float, float, float, str]:
    """结合近2年与近5年分位，自动识别估值中枢下移并提升近2年权重，避免早期泡沫期拉高目标价。"""
    q25_5, q50_5, q75_5 = _quantile(hist_5y, 0.25), _quantile(hist_5y, 0.50), _quantile(hist_5y, 0.75)
    if len(hist_2y) < 30:
        return q25_5, q50_5, q75_5, ""
    q25_2, q50_2, q75_2 = _quantile(hist_2y, 0.25), _quantile(hist_2y, 0.50), _quantile(hist_2y, 0.75)
    shift_note = ""
    if q50_2 < q50_5 * 0.78:
        w2 = 0.80
        shift_note = f"近2年中枢({q50_2:.1f})显著低于5年中枢({q50_5:.1f})，已按80%权重切向近2年锚"
    else:
        w2 = 0.60
    w5 = 1.0 - w2
    return (
        w2 * q25_2 + w5 * q25_5,
        w2 * q50_2 + w5 * q50_5,
        w2 * q75_2 + w5 * q75_5,
        shift_note,
    )


def compute_valuation(
    symbol: str,
    template_used: str,
    bars: list[dict[str, Any]],
    financials: list[dict[str, Any]],
    peer_multiples: dict[str, list[float]],
    ai_growth_adj_pct: float = 0.0,
    has_positive_earnings_catalyst: bool = False,
    overrides: dict[str, float] | None = None,
    sector_regime: SectorRegime | dict[str, Any] | None = None,
    hurdle_rate_pct: float | None = None,
) -> dict[str, Any]:
    """执行确定性定量估值 + 行业周期折价 + 分时间维度区间计算。"""
    overrides = overrides or {}
    regime = SectorRegime.from_any(sector_regime)
    if not bars:
        return {
            "symbol": symbol,
            "template_used": template_used,
            "current_price": None,
            "conservative_price": None,
            "neutral_price": None,
            "optimistic_price": None,
            "margin_of_safety_pct": None,
            "valuation_status": "unavailable",
            "confidence_level": "low",
            "pe_ttm": None,
            "pb": None,
            "ps_ttm": None,
            "pe_percentile_5y": None,
            "pb_percentile_5y": None,
            "peer_median_pe": None,
            "peer_median_pb": None,
            "base_growth_pct": 0.0,
            "ai_growth_adj_pct": 0.0,
            "hype_warning": False,
            "hype_reasons": [],
            "margin_raw_pct": None,
            "time_adjusted_margin_pct": None,
            "time_label": "数据不足",
            "years_to_target": 0.0,
            "margin_quality": "low",
            "cycle": regime.as_dict() if regime else None,
            "cycle_stage": regime.stage if regime else "neutral",
            "cycle_label": regime.label if regime else "周期中性",
            "peak_earnings_low_pe": False,
            "breakdown": {"reason": "暂无历史行情数据"},
            "summary_text": "暂无行情数据，等待抓取后生成估值。",
        }

    latest_bar = bars[-1]
    current_price = latest_bar.get("close")
    pe_ttm = latest_bar.get("pe_ttm")
    pb = latest_bar.get("pb")
    ps_ttm = latest_bar.get("ps_ttm")

    bars_2y = bars[-500:]
    pe_hist_5y = sorted(b["pe_ttm"] for b in bars if b.get("pe_ttm") and 0 < b["pe_ttm"] <= 300)
    pe_hist_2y = sorted(b["pe_ttm"] for b in bars_2y if b.get("pe_ttm") and 0 < b["pe_ttm"] <= 300)
    pb_hist_5y = sorted(b["pb"] for b in bars if b.get("pb") and 0 < b["pb"] <= 50)
    pb_hist_2y = sorted(b["pb"] for b in bars_2y if b.get("pb") and 0 < b["pb"] <= 50)
    ps_hist_5y = sorted(b["ps_ttm"] for b in bars if b.get("ps_ttm") and 0 < b["ps_ttm"] <= 100)

    pe_pct = _percentile_rank(pe_hist_5y, pe_ttm) if (pe_ttm and pe_ttm > 0) else None
    pb_pct = _percentile_rank(pb_hist_5y, pb) if (pb and pb > 0) else None
    pe_pct_2y = _percentile_rank(pe_hist_2y, pe_ttm) if (pe_ttm and pe_ttm > 0) else None

    peer_pes = [v for v in peer_multiples.get("pe", []) if 0 < v <= 200]
    peer_pbs = [v for v in peer_multiples.get("pb", []) if 0 < v <= 30]
    peer_pss = [v for v in peer_multiples.get("ps", []) if 0 < v <= 60]
    peer_med_pe = round(median(peer_pes), 2) if len(peer_pes) >= 3 else None
    peer_med_pb = round(median(peer_pbs), 2) if len(peer_pbs) >= 3 else None
    peer_med_ps = round(median(peer_pss), 2) if len(peer_pss) >= 3 else None

    base_growth_pct, regime_mult, growth_note, raw_growth_pct = estimate_base_growth_pct(financials)
    clipped_ai_adj = _clip(ai_growth_adj_pct, -8.0, 10.0)

    # 行业景气周期：确定性折价（降估值阶段不享受历史均值回归溢价）
    regime_haircut = regime.growth_haircut_pct if regime else 0.0
    regime_discount = regime.multiple_discount if regime else 1.0
    if regime:
        if regime_haircut:
            notes_regime_growth = f"行业{regime.label}，增速假设确定性下调 {regime_haircut:.1f}pct"
        else:
            notes_regime_growth = f"行业{regime.label}，增速假设不做周期折价"
    else:
        notes_regime_growth = "缺少行业周期样本，按中性阶段处理"

    if "growth_pct" in overrides:
        neutral_g = _clip(float(overrides["growth_pct"]), -15.0, 40.0)
    else:
        neutral_g = _clip(base_growth_pct + clipped_ai_adj + regime_haircut, -12.0, 35.0)

    cons_g = round(neutral_g - 4.0 if neutral_g > 0 else neutral_g * 1.25, 2)
    opt_g = round(min(neutral_g + 4.0, 38.0), 2)

    discount_rate = _clip(float(overrides.get("discount_rate_pct", 9.0)), 6.5, 14.0)

    latest_fin = financials[0] if financials else {}
    annual_fins = [f for f in financials if str(f.get("report_date", "")).endswith("12-31")]
    eps_ttm = (current_price / pe_ttm) if (current_price and pe_ttm and pe_ttm > 0) else latest_fin.get("eps")
    bps_cur = (current_price / pb) if (current_price and pb and pb > 0) else latest_fin.get("bps")
    sps_ttm = (current_price / ps_ttm) if (current_price and ps_ttm and ps_ttm > 0) else None

    # 峰值盈利修正：周期股当期 E 可能处于周期峰值，低 PE 里有相当一部分是「假便宜」
    earn_norm = normalize_earnings(financials, current_price, pe_ttm)
    eps_model = eps_ttm
    peak_low_pe = False
    peak_note = ""
    PEAK_HAIRCUT_CAP = 1.60
    if earn_norm["mid_cycle_eps"] and earn_norm["mid_cycle_eps"] > 0 and earn_norm["peak_ratio"]:
        stage_hit = regime is not None and regime.stage in ("downturn_repricing", "late_cycle")
        threshold = 1.20 if template_used == "cyclical_pb_roe" else 1.25
        peak_ratio = float(earn_norm["peak_ratio"])
        if peak_ratio >= threshold and (stage_hit or template_used == "cyclical_pb_roe"):
            eps_model = min(eps_ttm or earn_norm["mid_cycle_eps"], earn_norm["mid_cycle_eps"])
            peak_low_pe = True
            peak_note = (
                f"当期盈利为近 {earn_norm['years_used']} 年中位数的 {peak_ratio:.2f} 倍，"
                f"PE 类模型改用正常化 EPS {eps_model:.2f} 元（TTM EPS {eps_ttm:.2f} 元）复核低 PE 真实性"
            )
        elif peak_ratio >= PEAK_HAIRCUT_CAP and eps_ttm and eps_ttm > 0:
            # 非典型周期股但盈利处于历史极高位：只做有上限的折价，避免把真成长与周期峰值一锅端
            capped_eps = eps_ttm / PEAK_HAIRCUT_CAP
            eps_model = max(float(earn_norm["mid_cycle_eps"]), capped_eps)
            eps_model = min(eps_model, eps_ttm)
            peak_low_pe = True
            peak_note = (
                f"当期盈利为近 {earn_norm['years_used']} 年中位数的 {peak_ratio:.2f} 倍（盈利处于历史高位），"
                f"按最高 {PEAK_HAIRCUT_CAP:.2f} 倍折价，估值 EPS 由 {eps_ttm:.2f} 元降至 {eps_model:.2f} 元"
            )


    if eps_ttm and bps_cur and eps_ttm > 0 and bps_cur > 0:
        roe_pct = round((eps_model / bps_cur) * 100.0, 2)
    elif annual_fins and annual_fins[0].get("roe") is not None:
        roe_pct = annual_fins[0].get("roe")
    else:
        roe_pct = latest_fin.get("roe")

    ocf_per_share = None
    for cand in ([annual_fins[0]] if annual_fins else []) + ([latest_fin] if latest_fin else []):
        if cand.get("ocf") and cand["ocf"] > 0 and cand.get("total_shares") and cand["total_shares"] > 0:
            ocf_per_share = cand["ocf"] / cand["total_shares"]
            break
    if ocf_per_share is not None and eps_ttm and eps_ttm > 0:
        fcf_per_share = min(ocf_per_share * 0.65, eps_model * 1.05)
    elif ocf_per_share is not None:
        fcf_per_share = ocf_per_share * 0.65
    elif eps_ttm and eps_ttm > 0:
        fcf_per_share = eps_model * 0.80
    else:
        fcf_per_share = None

    sub_models: list[dict[str, Any]] = []
    confidence = "high" if (len(pe_hist_5y) >= 240 or len(pb_hist_5y) >= 240) and financials else "medium"
    notes: list[str] = []
    regime_shift_note = ""

    def add_model(name: str, weight: float, c_p: float | None, n_p: float | None, o_p: float | None, detail: str) -> None:
        if c_p and n_p and o_p and min(c_p, n_p, o_p) > 0:
            sub_models.append(
                {
                    "name": name,
                    "weight": weight,
                    "conservative": round(c_p, 2),
                    "neutral": round(n_p, 2),
                    "optimistic": round(o_p, 2),
                    "detail": detail,
                }
            )

    if "pe_mult" in overrides and eps_ttm and eps_ttm > 0:
        m = _clip(float(overrides["pe_mult"]), 4.0, 120.0)
        add_model("自定义目标PE", 1.0, eps_model * m * 0.85, eps_model * m, eps_model * m * 1.15, f"手动设定 PE={m:.1f}x")
    else:
        if template_used == "cyclical_pb_roe":
            if bps_cur and bps_cur > 0:
                if roe_pct is not None:
                    fair_pb = _clip(max(roe_pct, 4.0) / 7.5 * regime_mult, 0.70, 3.8)
                    add_model(
                        "PB-ROE 锚定",
                        0.30,
                        bps_cur * fair_pb * 0.85,
                        bps_cur * fair_pb,
                        bps_cur * fair_pb * 1.15,
                        f"TTM ROE {roe_pct:.1f}%（7.5%权益成本折算），中性 PB {fair_pb:.2f}x",
                    )
                if len(pb_hist_5y) >= 30:
                    b25, b50, b75, sh_note = _blended_hist_quantiles(pb_hist_5y, pb_hist_2y)
                    if sh_note:
                        regime_shift_note = sh_note
                    add_model(
                        "PB 近2年/5年混合分位",
                        0.45,
                        bps_cur * b25,
                        bps_cur * b50,
                        bps_cur * b75,
                        f"加权PB分位 25%/50%/75% = {b25:.2f}/{b50:.2f}/{b75:.2f}x",
                    )
                if peer_med_pb:
                    add_model(
                        "同业 PB 中位数",
                        0.25,
                        bps_cur * peer_med_pb * 0.85 * regime_mult,
                        bps_cur * peer_med_pb * regime_mult,
                        bps_cur * peer_med_pb * 1.15 * regime_mult,
                        f"同赛道中位 PB={peer_med_pb:.2f}x",
                    )
        elif template_used == "growth_peg_ps":
            if eps_ttm and eps_ttm > 0 and pe_ttm and pe_ttm > 0:
                peg_c = _clip(max(cons_g, 10.0) * 1.15 * regime_mult, 14.0, 50.0)
                peg_n = _clip(max(neutral_g, 12.0) * 1.20 * regime_mult, 16.0, 56.0)
                peg_o = _clip(max(opt_g, 14.0) * 1.25 * regime_mult, 20.0, 62.0)
                add_model(
                    "PEG 成长锚定",
                    0.30,
                    eps_model * peg_c,
                    eps_model * peg_n,
                    eps_model * peg_o,
                    f"增速假设 {cons_g:.1f}%/{neutral_g:.1f}%/{opt_g:.1f}%，目标PE {peg_c:.1f}/{peg_n:.1f}/{peg_o:.1f}x",
                )
                if len(pe_hist_5y) >= 30:
                    p25, p50, p75, sh_note = _blended_hist_quantiles(pe_hist_5y, pe_hist_2y)
                    if sh_note:
                        regime_shift_note = sh_note
                    add_model(
                        "PE 近2年/5年混合分位",
                        0.35,
                        eps_model * p25,
                        eps_model * p50,
                        eps_model * p75,
                        f"加权PE中位数 {p50:.1f}x（25%/75%: {p25:.1f}/{p75:.1f}x）",
                    )
                if peer_med_pe:
                    add_model(
                        "同业 PE 中位数",
                        0.35,
                        eps_model * peer_med_pe * 0.85 * regime_mult,
                        eps_model * peer_med_pe * regime_mult,
                        eps_model * peer_med_pe * 1.15 * regime_mult,
                        f"同赛道中位 PE={peer_med_pe:.1f}x",
                    )
            else:
                confidence = _downgrade_confidence(confidence, 1)
                notes.append("盈利为负或极微，已自动降级为市销率(PS)估值")
                if sps_ttm and sps_ttm > 0 and len(ps_hist_5y) >= 30:
                    add_model(
                        "PS 历史分位(降级)",
                        0.55,
                        sps_ttm * _quantile(ps_hist_5y, 0.25),
                        sps_ttm * _quantile(ps_hist_5y, 0.50),
                        sps_ttm * _quantile(ps_hist_5y, 0.75),
                        f"5年PS中位数 {_quantile(ps_hist_5y,0.50):.2f}x",
                    )
                if sps_ttm and sps_ttm > 0 and peer_med_ps:
                    add_model(
                        "同业 PS 中位数(降级)",
                        0.45,
                        sps_ttm * peer_med_ps * 0.85,
                        sps_ttm * peer_med_ps,
                        sps_ttm * peer_med_ps * 1.15,
                        f"同赛道中位 PS={peer_med_ps:.2f}x",
                    )
        else:
            if eps_ttm and eps_ttm > 0 and pe_ttm and pe_ttm > 0:
                if len(pe_hist_5y) >= 30:
                    p25, p50, p75, sh_note = _blended_hist_quantiles(pe_hist_5y, pe_hist_2y)
                    if sh_note:
                        regime_shift_note = sh_note
                    add_model(
                        "PE 近2年/5年混合分位",
                        0.35,
                        eps_model * p25,
                        eps_model * p50,
                        eps_model * p75,
                        f"加权PE 25%/50%/75%分位 = {p25:.1f}/{p50:.1f}/{p75:.1f}x",
                    )
                if peer_med_pe:
                    add_model(
                        "同业 PE 中位数",
                        0.35,
                        eps_model * peer_med_pe * 0.85 * regime_mult,
                        eps_model * peer_med_pe * regime_mult,
                        eps_model * peer_med_pe * 1.15 * regime_mult,
                        f"同赛道中位 PE={peer_med_pe:.1f}x",
                    )
                if fcf_per_share and fcf_per_share > 0:
                    dcf_g_c = min(cons_g, 18.0)
                    dcf_g_n = min(neutral_g, 22.0)
                    dcf_g_o = min(opt_g, 25.0)
                    dcf_c = _simple_dcf_price(fcf_per_share, dcf_g_c, discount_rate + 1.0)
                    dcf_n = _simple_dcf_price(fcf_per_share, dcf_g_n, discount_rate)
                    dcf_o = _simple_dcf_price(fcf_per_share, dcf_g_o, max(6.5, discount_rate - 1.0))
                    if dcf_c and dcf_n and dcf_o:
                        add_model(
                            "简化两阶段 DCF",
                            0.30,
                            dcf_c,
                            dcf_n,
                            dcf_o,
                            f"折现率 WACC={discount_rate:.1f}%，FCF折算={fcf_per_share:.2f}元，DCF增速={dcf_g_n:.1f}%",
                        )
            else:
                confidence = _downgrade_confidence(confidence, 1)
                notes.append("当期盈利为负，自动降级为 PB 资产估值")
                if bps_cur and bps_cur > 0 and len(pb_hist_5y) >= 30:
                    add_model(
                        "PB 历史分位(降级)",
                        0.6,
                        bps_cur * _quantile(pb_hist_5y, 0.25),
                        bps_cur * _quantile(pb_hist_5y, 0.50),
                        bps_cur * _quantile(pb_hist_5y, 0.75),
                        f"5年PB中位数 {_quantile(pb_hist_5y,0.50):.2f}x",
                    )

    if not sub_models and bps_cur and bps_cur > 0 and pb_hist_5y:
        confidence = "low"
        notes.append("触发兜底 PB 估值")
        add_model(
            "PB 历史兜底",
            1.0,
            bps_cur * _quantile(pb_hist_5y, 0.25),
            bps_cur * _quantile(pb_hist_5y, 0.50),
            bps_cur * _quantile(pb_hist_5y, 0.75),
            "可用盈利模型不足，按5年PB中位数兜底",
        )

    if regime_shift_note:
        notes.append(regime_shift_note)
    if regime_mult < 1.0:
        confidence = _downgrade_confidence(confidence, 1)

    hype = assess_post_market_hype(
        bars=bars,
        pe_percentile_5y=pe_pct,
        pb_percentile_5y=pb_pct,
        template_used=template_used,
        has_positive_earnings_catalyst=has_positive_earnings_catalyst,
    )
    if hype.confidence_penalty:
        confidence = _downgrade_confidence(confidence, hype.confidence_penalty)

    if not sub_models or not current_price:
        return {
            "symbol": symbol,
            "template_used": template_used,
            "current_price": current_price,
            "conservative_price": None,
            "neutral_price": None,
            "optimistic_price": None,
            "margin_of_safety_pct": None,
            "valuation_status": "unavailable",
            "confidence_level": "low",
            "pe_ttm": round(pe_ttm, 2) if pe_ttm else None,
            "pb": round(pb, 2) if pb else None,
            "ps_ttm": round(ps_ttm, 2) if ps_ttm else None,
            "pe_percentile_5y": pe_pct,
            "pb_percentile_5y": pb_pct,
            "peer_median_pe": peer_med_pe,
            "peer_median_pb": peer_med_pb,
            "base_growth_pct": base_growth_pct,
            "raw_growth_pct": 0.0,
            "ai_growth_adj_pct": clipped_ai_adj,
            "hype_warning": hype.hype_warning,
            "hype_reasons": hype.reasons,
            "margin_raw_pct": None,
            "time_adjusted_margin_pct": None,
            "time_label": "数据不足",
            "years_to_target": 0.0,
            "margin_quality": "low",
            "cycle": regime.as_dict() if regime else None,
            "cycle_stage": regime.stage if regime else "neutral",
            "cycle_label": regime.label if regime else "周期中性",
            "peak_earnings_low_pe": False,
            "breakdown": {"sub_models": [], "notes": notes + [growth_note]},
            "summary_text": "财务或历史序列不足，暂无法合成有效目标价区间。",
        }

    total_w = sum(m["weight"] for m in sub_models)
    cons_price = round(sum(m["conservative"] * m["weight"] for m in sub_models) / total_w, 2)
    neut_price = round(sum(m["neutral"] * m["weight"] for m in sub_models) / total_w, 2)
    opt_price = round(sum(m["optimistic"] * m["weight"] for m in sub_models) / total_w, 2)
    cons_price, neut_price, opt_price = sorted([cons_price, neut_price, opt_price])

    # ── 行业周期确定性折价：只压价，不给溢价 ──
    cycle_adjusted = False
    if regime_discount < 1.0:
        cons_price = round(cons_price * regime_discount, 2)
        neut_price = round(neut_price * regime_discount, 2)
        opt_price = round(opt_price * regime_discount, 2)
        cycle_adjusted = True
        notes.append(
            f"行业{regime.label if regime else '周期中性'}：目标倍数乘以确定性折价系数 {regime_discount:.2f}"
            f"（下调 {(1 - regime_discount) * 100:.0f}%），避免把行业降估值误判为个股低估"
        )
    if peak_low_pe and peak_note:
        notes.append(peak_note)

    margin_raw = round((neut_price - current_price) / neut_price * 100.0, 2) if neut_price > 0 else None

    daily_vol = _estimate_daily_volatility(bars)
    annual_vol_pct = round(daily_vol * math.sqrt(250) * 100.0, 1)

    # ── 时间维度：把安全边际折算成兑现周期与时间成本 ──
    time_plan = build_time_plan(
        current_price=current_price,
        cons_price=cons_price,
        neutral_price=neut_price,
        opt_price=opt_price,
        daily_vol=daily_vol,
        growth_pct=neutral_g,
        has_catalyst=has_positive_earnings_catalyst,
        hurdle_rate_pct=hurdle_rate_pct if hurdle_rate_pct is not None else DEFAULT_HURDLE_RATE_PCT,
    )
    time_adj_margin = time_plan["time_adjusted_margin_pct"]
    years_to_target = time_plan["years_to_target"]
    time_label = time_plan["time_label"]
    if cycle_adjusted:
        time_label = f"{time_label}·行业折价后"

    if margin_raw is None:
        status = "unavailable"
    elif margin_raw >= 15.0:
        # 名义低估但需要 3 年以上才兑现 → 单列为「长周期低估」，不再等同立即低估
        if time_adj_margin >= 12.0 and years_to_target <= 3.0:
            status = "undervalued"
        else:
            status = "long_dated"
    elif margin_raw <= -15.0:
        status = "overvalued"
    else:
        status = "fair"

    margin_quality, quality_notes = grade_margin_quality(
        margin_raw_pct=margin_raw,
        margin_time_adj_pct=time_adj_margin,
        regime=regime,
        peak_ratio=earn_norm["peak_ratio"],
        confidence=confidence,
    )
    notes.extend(quality_notes)

    time_horizons = compute_time_horizon_targets(
        current_price=current_price,
        cons_intrinsic=cons_price,
        neut_intrinsic=neut_price,
        opt_intrinsic=opt_price,
        daily_vol=daily_vol,
        has_positive_catalyst=has_positive_earnings_catalyst,
    )
    h1m = time_horizons["1m"]

    status_cn = {
        "undervalued": "具备安全边际（偏低估）",
        "long_dated": "低估但兑现周期长（时间成本侵蚀）",
        "fair": "处于合理估值区间",
        "overvalued": "估值偏高（注意回撤）",
    }.get(status, "暂不可评")

    summary = (
        f"现价 {current_price:.2f} 元；1个月现实参考 {h1m['low']:.2f}~{h1m['high']:.2f} 元（中值 {h1m['mid']:.2f}，{h1m['expected_chg_pct']:+.1f}%），"
        f"周期调整后中性锚 {neut_price:.2f} 元（名义安全边际 {margin_raw:+.1f}%，{status_cn}）；"
        f"按可实现年化 {time_plan['expected_cagr_pct']:.1f}% 推算需约 {years_to_target:.1f} 年兑现，"
        f"扣时间成本后安全边际 {time_adj_margin:+.1f}%（{time_label}）。"
    )
    if regime and regime.stage in ("downturn_repricing", "late_cycle"):
        summary += f" ⚠ 行业{regime.label}，历史低 PE 存在价值陷阱风险。"
    if peak_low_pe:
        summary += " ⚠ 当期盈利处周期高位，PE 已按正常化盈利复核。"
    if hype.hype_warning:
        summary += " ⚠ 触发情绪溢价预警，置信度已下调。"

    return {
        "symbol": symbol,
        "template_used": template_used,
        "current_price": round(current_price, 2),
        "conservative_price": cons_price,
        "neutral_price": neut_price,
        "optimistic_price": opt_price,
        "margin_of_safety_pct": margin_raw,
        "margin_raw_pct": margin_raw,
        "time_adjusted_margin_pct": time_adj_margin,
        "time_label": time_label,
        "years_to_target": years_to_target,
        "margin_quality": margin_quality,
        "valuation_status": status,
        "status_cn": status_cn,
        "confidence_level": confidence,
        "pe_ttm": round(pe_ttm, 2) if pe_ttm else None,
        "pb": round(pb, 2) if pb else None,
        "ps_ttm": round(ps_ttm, 2) if ps_ttm else None,
        "pe_percentile_5y": pe_pct,
        "pb_percentile_5y": pb_pct,
        "peer_median_pe": peer_med_pe,
        "peer_median_pb": peer_med_pb,
        "base_growth_pct": base_growth_pct,
        "raw_growth_pct": raw_growth_pct,
        "ai_growth_adj_pct": clipped_ai_adj,
        "hype_warning": hype.hype_warning,
        "hype_reasons": hype.reasons,
        "cycle": regime.as_dict() if regime else None,
        "cycle_stage": regime.stage if regime else "neutral",
        "cycle_label": regime.label if regime else "周期中性",
        "cycle_adjusted": cycle_adjusted,
        "peak_earnings_low_pe": peak_low_pe,
        "normalized_eps": earn_norm,
        "breakdown": {
            "sub_models": sub_models,
            "growth_note": growth_note,
            "raw_growth_pct": raw_growth_pct,
            "growth_regime_note": notes_regime_growth,
            "effective_growth_pct": neutral_g,
            "discount_rate_pct": discount_rate,
            "pe_percentile_2y": pe_pct_2y,
            "regime_shift_note": regime_shift_note,
            "annual_vol_pct": annual_vol_pct,
            "time_horizons": time_horizons,
            "time_plan": time_plan,
            "cycle": regime.as_dict() if regime else None,
            "margin_quality_notes": quality_notes,
            "notes": notes,
        },
        "summary_text": summary,
    }

