"""组合绩效诊断与尾部风险度量引擎。

计算年化收益率、年化波动率、Sharpe、Sortino、Max Drawdown、Calmar，
以及 95% / 99% 置信度下的历史模拟法 VaR/CVaR 与正态参数法 VaR/CVaR，
并输出净值曲线、水下回撤序列、日收益分布及资产相关性矩阵。
"""

from __future__ import annotations

from typing import Any

import numpy as np
import pandas as pd
from scipy.stats import norm

TRADING_DAYS = 252


def normalize_weights(weights: dict[str, float], symbols: list[str]) -> dict[str, float]:
    """按资产列表归一化非负权重（总和=1.0）；若全为 0 则回退等权。"""
    raw = {s: max(0.0, float(weights.get(s, 0.0))) for s in symbols}
    total = sum(raw.values())
    if total <= 1e-12:
        eq = 1.0 / len(symbols)
        return {s: eq for s in symbols}
    return {s: v / total for s, v in raw.items()}


def calc_return_metrics(
    daily_returns: pd.Series,
    risk_free_rate: float = 0.02,
    label: str = "组合",
) -> dict[str, Any]:
    """计算单条日收益序列的 6 项核心风险收益指标与净值/回撤序列。"""
    r = daily_returns.dropna().astype(float)
    n = len(r)
    if n < 2:
        raise ValueError(f"{label}有效交易日不足 2 天，无法计算绩效指标")

    nav = (1.0 + r).cumprod()
    peak = nav.cummax()
    dd = nav / peak - 1.0

    total_ret = float(nav.iloc[-1] - 1.0)
    ann_ret = float((nav.iloc[-1] ** (TRADING_DAYS / n)) - 1.0)
    ann_vol = float(r.std(ddof=1) * np.sqrt(TRADING_DAYS))
    mean_ann = float(r.mean() * TRADING_DAYS)
    sharpe = (mean_ann - risk_free_rate) / ann_vol if ann_vol > 1e-12 else 0.0

    daily_rf = risk_free_rate / TRADING_DAYS
    downside = np.minimum(0.0, r.values - daily_rf)
    downside_vol = float(np.sqrt(np.mean(downside**2)) * np.sqrt(TRADING_DAYS))
    sortino = (mean_ann - risk_free_rate) / downside_vol if downside_vol > 1e-12 else 0.0

    max_dd = float(dd.min())
    trough_dt = dd.idxmin()
    peak_dt = nav.loc[:trough_dt].idxmax()
    calmar = ann_ret / abs(max_dd) if abs(max_dd) > 1e-12 else 0.0

    return {
        "label": label,
        "days": int(n),
        "total_return_pct": round(total_ret * 100.0, 2),
        "annual_return_pct": round(ann_ret * 100.0, 2),
        "annual_vol_pct": round(ann_vol * 100.0, 2),
        "sharpe": round(sharpe, 3),
        "sortino": round(sortino, 3),
        "max_drawdown_pct": round(max_dd * 100.0, 2),
        "max_dd_peak_date": peak_dt.strftime("%Y-%m-%d") if hasattr(peak_dt, "strftime") else str(peak_dt),
        "max_dd_trough_date": trough_dt.strftime("%Y-%m-%d") if hasattr(trough_dt, "strftime") else str(trough_dt),
        "calmar": round(calmar, 3),
        "nav_series": [round(float(x), 4) for x in nav.values],
        "drawdown_pct_series": [round(float(x) * 100.0, 2) for x in dd.values],
    }


def calc_var_cvar(daily_returns: pd.Series, confidence: float = 0.95) -> dict[str, float]:
    """计算指定置信度下的历史模拟法与参数法 VaR / CVaR（以日损失正数%与日收益负数%双重表示）。"""
    r = daily_returns.dropna().values.astype(float)
    alpha = 1.0 - confidence

    # 历史模拟法
    q_ret = float(np.percentile(r, alpha * 100.0))
    hist_var_loss = max(0.0, -q_ret)
    tail = r[r <= q_ret]
    hist_cvar_ret = float(tail.mean()) if len(tail) > 0 else q_ret
    hist_cvar_loss = max(hist_var_loss, -hist_cvar_ret)

    # 参数法（正态分布）
    mu = float(np.mean(r))
    sigma = float(np.std(r, ddof=1)) if len(r) > 1 else 0.0
    z = float(norm.ppf(alpha))  # negative
    param_var_ret = mu + z * sigma
    param_var_loss = max(0.0, -param_var_ret)
    param_cvar_ret = mu - sigma * float(norm.pdf(z)) / alpha if sigma > 0 else mu
    param_cvar_loss = max(param_var_loss, -param_cvar_ret)

    return {
        "confidence_pct": round(confidence * 100.0, 1),
        "hist_var_pct": round(hist_var_loss * 100.0, 2),
        "hist_cvar_pct": round(hist_cvar_loss * 100.0, 2),
        "hist_var_ret_pct": round(q_ret * 100.0, 2),
        "hist_cvar_ret_pct": round(hist_cvar_ret * 100.0, 2),
        "param_var_pct": round(param_var_loss * 100.0, 2),
        "param_cvar_pct": round(param_cvar_loss * 100.0, 2),
        "param_var_ret_pct": round(param_var_ret * 100.0, 2),
        "param_cvar_ret_pct": round(param_cvar_ret * 100.0, 2),
    }


def compute_portfolio_diagnostics(
    prices_df: pd.DataFrame,
    weights: dict[str, float],
    benchmark_series: pd.Series | None = None,
    risk_free_rate: float = 0.02,
    names: dict[str, str] | None = None,
    benchmark_name: str = "基准指数",
) -> dict[str, Any]:
    """执行完整的组合绩效对比、尾部风险 VaR/CVaR 与相关性诊断。"""
    symbols = list(prices_df.columns)
    norm_w = normalize_weights(weights, symbols)
    w_vec = np.array([norm_w[s] for s in symbols], dtype=float)

    returns_df = prices_df.pct_change().dropna(how="any")
    if len(returns_df) < 20:
        raise ValueError("区间内共同交易日少于 20 天，无法生成稳定的风控诊断")

    port_ret = pd.Series(returns_df.values @ w_vec, index=returns_df.index, name="portfolio")
    port_stats = calc_return_metrics(port_ret, risk_free_rate=risk_free_rate, label="当前组合")

    bench_stats: dict[str, Any] | None = None
    alpha_pct: float | None = None
    beta: float | None = None
    if benchmark_series is not None and not benchmark_series.empty:
        b_aligned = benchmark_series.reindex(prices_df.index).ffill().pct_change().reindex(returns_df.index).dropna()
        common_idx = returns_df.index.intersection(b_aligned.index)
        if len(common_idx) >= 20:
            b_ret = b_aligned.loc[common_idx]
            p_sub = port_ret.loc[common_idx]
            bench_stats = calc_return_metrics(b_ret, risk_free_rate=risk_free_rate, label=benchmark_name)
            alpha_pct = round(port_stats["annual_return_pct"] - bench_stats["annual_return_pct"], 2)
            var_b = float(np.var(b_ret.values, ddof=1))
            if var_b > 1e-12:
                cov_pb = float(np.cov(p_sub.values, b_ret.values, ddof=1)[0, 1])
                beta = round(cov_pb / var_b, 3)

    var_95 = calc_var_cvar(port_ret, 0.95)
    var_99 = calc_var_cvar(port_ret, 0.99)

    corr = returns_df.corr().fillna(0.0)
    asset_labels = [f"{(names or {}).get(s, s)} ({s})" for s in symbols]
    corr_matrix = [[round(float(corr.iloc[i, j]), 3) for j in range(len(symbols))] for i in range(len(symbols))]

    dates = [d.strftime("%Y-%m-%d") for d in returns_df.index]
    bench_nav = bench_stats["nav_series"] if bench_stats else None
    bench_dd = bench_stats["drawdown_pct_series"] if bench_stats else None
    # 若基准对齐后长度略有差异，按日期重新对齐净值
    if bench_nav is not None and len(bench_nav) != len(dates):
        bench_nav = None
        bench_dd = None

    return {
        "dates": dates,
        "symbols": symbols,
        "names": {s: (names or {}).get(s, s) for s in symbols},
        "weights": {s: round(norm_w[s] * 100.0, 2) for s in symbols},
        "risk_free_pct": round(risk_free_rate * 100.0, 2),
        "portfolio": {k: v for k, v in port_stats.items() if k not in ("nav_series", "drawdown_pct_series")},
        "benchmark": {k: v for k, v in bench_stats.items() if k not in ("nav_series", "drawdown_pct_series")}
        if bench_stats
        else None,
        "alpha_pct": alpha_pct,
        "beta": beta,
        "tail_risk": {"var_95": var_95, "var_99": var_99},
        "nav_chart": {
            "dates": dates,
            "portfolio_nav": port_stats["nav_series"],
            "benchmark_nav": bench_nav,
            "portfolio_dd_pct": port_stats["drawdown_pct_series"],
            "benchmark_dd_pct": bench_dd,
            "benchmark_name": benchmark_name,
        },
        "daily_returns_pct": [round(float(x) * 100.0, 3) for x in port_ret.values],
        "correlation": {
            "symbols": symbols,
            "labels": asset_labels,
            "matrix": corr_matrix,
        },
    }
