"""多模型资产配置优化引擎。

实现 4 大机构级组合优化模型（全部支持非负权重 w_i >= 0、sum(w)=1 与单资产权重上限约束）：
1. 最大夏普比率（MVO）：支持开关 Ledoit-Wolf 协方差矩阵收缩，并对比传统样本协方差权重稳定性；
2. 最小方差组合（Min Variance）；
3. 风险平价模型（Risk Parity）：SLSQP 求解使各资产边际风险贡献 MRC 与总风险贡献 TRC 均等；
4. Black-Litterman 模型：结合先验均衡收益与用户主观观点（绝对收益 / 相对收益 + 置信度）计算后验最优权重。

同时输出 2000 个蒙特卡洛随机组合 + 解析有效前沿曲线 + 样本内回测对比。
"""

from __future__ import annotations

from typing import Any

import numpy as np
import pandas as pd
from scipy.optimize import minimize
from sklearn.covariance import LedoitWolf

from app.engine.portfolio_metrics import TRADING_DAYS, calc_return_metrics, normalize_weights


def estimate_covariance(
    returns_df: pd.DataFrame,
    use_ledoit_wolf: bool = True,
) -> tuple[np.ndarray, float | None]:
    """年化协方差矩阵估计（可选 Ledoit-Wolf 收缩以提升样本外权重稳定性）。"""
    if use_ledoit_wolf:
        lw = LedoitWolf().fit(returns_df.values)
        cov = np.asarray(lw.covariance_, dtype=float) * TRADING_DAYS
        shrinkage = float(lw.shrinkage_)
    else:
        cov = returns_df.cov().values.astype(float) * TRADING_DAYS
        shrinkage = None
    # 数值对称 + 微小正则确保正定
    cov = 0.5 * (cov + cov.T)
    min_eig = float(np.min(np.linalg.eigvalsh(cov)))
    if min_eig < 1e-8:
        cov = cov + np.eye(cov.shape[0]) * (1e-8 - min_eig)
    return cov, shrinkage


def _feasible_bounds(n: int, max_weight: float) -> tuple[list[tuple[float, float]], float, bool]:
    min_req = 1.0 / n
    clamped = False
    eff_max = float(max_weight)
    if eff_max < min_req + 1e-4:
        eff_max = min(1.0, min_req + 1e-3)
        clamped = True
    eff_max = min(1.0, eff_max)
    return [(0.0, eff_max) for _ in range(n)], eff_max, clamped


def _clean_weights(w: np.ndarray, eff_max: float) -> np.ndarray:
    """将权重投影到单纯形 {0 <= w_i <= eff_max, sum(w) = 1}，保证不突破单资产上限。"""
    w = np.maximum(0.0, np.asarray(w, dtype=float))
    s = float(np.sum(w))
    if s <= 1e-12:
        return np.ones_like(w) / len(w)
    w = w / s
    # 迭代裁剪超限分量并将多余权重按比例分配给未达上限的资产
    for _ in range(20):
        over = w > eff_max + 1e-9
        if not np.any(over):
            break
        excess = float(np.sum(w[over] - eff_max))
        w[over] = eff_max
        under = w < eff_max - 1e-9
        if not np.any(under):
            break
        under_sum = float(np.sum(w[under]))
        if under_sum <= 1e-12:
            w[under] = excess / int(np.sum(under))
        else:
            w[under] += excess * (w[under] / under_sum)
    w = np.clip(w, 0.0, eff_max)
    return w / float(np.sum(w))


def _portfolio_stats(w: np.ndarray, mu: np.ndarray, cov: np.ndarray, rf: float) -> tuple[float, float, float]:
    ret = float(w @ mu)
    vol = float(np.sqrt(max(1e-12, float(w @ cov @ w))))
    sharpe = (ret - rf) / vol if vol > 1e-9 else 0.0
    return ret, vol, sharpe


def optimize_min_variance(
    cov: np.ndarray,
    max_weight: float = 0.40,
) -> np.ndarray:
    n = cov.shape[0]
    bounds, eff_max, _ = _feasible_bounds(n, max_weight)
    w0 = np.ones(n) / n
    cons = ({"type": "eq", "fun": lambda w: np.sum(w) - 1.0},)

    res = minimize(
        lambda w: float(w @ cov @ w),
        w0,
        method="SLSQP",
        bounds=bounds,
        constraints=cons,
        options={"ftol": 1e-10, "maxiter": 500},
    )
    return _clean_weights(res.x if res.success else w0, eff_max)


def optimize_max_sharpe(
    mu: np.ndarray,
    cov: np.ndarray,
    rf: float = 0.02,
    max_weight: float = 0.40,
) -> np.ndarray:
    n = len(mu)
    bounds, eff_max, _ = _feasible_bounds(n, max_weight)
    cons = ({"type": "eq", "fun": lambda w: np.sum(w) - 1.0},)

    def neg_sharpe(w: np.ndarray) -> float:
        ret, vol, sharpe = _portfolio_stats(w, mu, cov, rf)
        return -sharpe

    # 多起点求解防止局部最优（等权 + 最小方差 + 单资产倾斜）
    starts = [np.ones(n) / n, optimize_min_variance(cov, eff_max)]
    best_idx = int(np.argmax(mu))
    w_tilt = np.full(n, (1.0 - eff_max) / max(1, n - 1))
    w_tilt[best_idx] = eff_max
    starts.append(_clean_weights(w_tilt, eff_max))

    best_w = starts[0]
    best_val = neg_sharpe(best_w)
    for w0 in starts:
        res = minimize(
            neg_sharpe,
            w0,
            method="SLSQP",
            bounds=bounds,
            constraints=cons,
            options={"ftol": 1e-10, "maxiter": 500},
        )
        if res.success:
            cand = _clean_weights(res.x, eff_max)
            val = neg_sharpe(cand)
            if val < best_val:
                best_val = val
                best_w = cand
    return best_w


def risk_contributions(w: np.ndarray, cov: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """返回各资产边际风险贡献 MRC 与总风险贡献占比 RC_pct（总和=1.0）。"""
    port_var = float(w @ cov @ w)
    sigma_p = float(np.sqrt(max(1e-12, port_var)))
    mrc = (cov @ w) / sigma_p
    trc = w * mrc
    rc_pct = trc / max(1e-12, float(np.sum(trc)))
    return mrc, rc_pct


def optimize_risk_parity(
    cov: np.ndarray,
    max_weight: float = 0.40,
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """风险平价模型：使各资产的风险贡献占比尽可能接近 1/N。"""
    n = cov.shape[0]
    bounds, eff_max, _ = _feasible_bounds(n, max_weight)
    vols = np.sqrt(np.maximum(1e-12, np.diag(cov)))
    inv_vol = (1.0 / vols) / np.sum(1.0 / vols)
    starts = [_clean_weights(inv_vol, eff_max), np.ones(n) / n]

    target = np.ones(n) / n
    cons = ({"type": "eq", "fun": lambda w: np.sum(w) - 1.0},)

    def obj(w: np.ndarray) -> float:
        _, rc_pct = risk_contributions(w, cov)
        return float(np.sum((rc_pct - target) ** 2) * 1e4)

    best_w = starts[1]
    best_obj = obj(best_w)
    for w0 in starts:
        val0 = obj(w0)
        if val0 < best_obj:
            best_obj = val0
            best_w = w0
        res = minimize(
            obj,
            w0,
            method="SLSQP",
            bounds=bounds,
            constraints=cons,
            options={"ftol": 1e-12, "maxiter": 800},
        )
        if res.x is not None and np.sum(res.x) > 0.99:
            cand = _clean_weights(res.x, eff_max)
            val = obj(cand)
            if val < best_obj:
                best_obj = val
                best_w = cand

    mrc, rc_pct = risk_contributions(best_w, cov)
    return best_w, mrc, rc_pct


def optimize_black_litterman(
    cov: np.ndarray,
    symbols: list[str],
    market_weights: np.ndarray,
    views: list[dict[str, Any]] | None = None,
    rf: float = 0.02,
    max_weight: float = 0.40,
    delta: float = 2.5,
    tau: float = 0.05,
) -> dict[str, Any]:
    """Black-Litterman 贝叶斯观点融合模型。"""
    n = len(symbols)
    sym_idx = {s: i for i, s in enumerate(symbols)}
    w_mkt = _clean_weights(np.asarray(market_weights, dtype=float), 1.0)

    # 先验隐含超额收益 Pi = delta * Sigma * w_mkt
    pi_excess = delta * (cov @ w_mkt)
    prior_total = pi_excess + rf

    P_rows: list[np.ndarray] = []
    Q_vals: list[float] = []
    conf_vals: list[float] = []
    applied: list[dict[str, Any]] = []

    for v in views or []:
        v_type = str(v.get("type", "absolute")).lower()
        conf = float(np.clip(float(v.get("confidence", 0.65)), 0.05, 0.99))
        exp_ret = float(v.get("expected_return", 0.0))
        if v_type == "absolute":
            asset = str(v.get("asset", "")).strip()
            if asset not in sym_idx:
                continue
            row = np.zeros(n)
            row[sym_idx[asset]] = 1.0
            P_rows.append(row)
            Q_vals.append(exp_ret - rf)  # 超额收益视角
            conf_vals.append(conf)
            applied.append({"type": "absolute", "asset": asset, "expected_return_pct": round(exp_ret * 100, 2), "confidence_pct": round(conf * 100, 1)})
        elif v_type == "relative":
            a = str(v.get("asset_a", "")).strip()
            b = str(v.get("asset_b", "")).strip()
            if a not in sym_idx or b not in sym_idx or a == b:
                continue
            row = np.zeros(n)
            row[sym_idx[a]] = 1.0
            row[sym_idx[b]] = -1.0
            P_rows.append(row)
            Q_vals.append(exp_ret)  # 相对超额收益不受 rf 影响
            conf_vals.append(conf)
            applied.append({"type": "relative", "asset_a": a, "asset_b": b, "expected_return_pct": round(exp_ret * 100, 2), "confidence_pct": round(conf * 100, 1)})

    if not P_rows:
        mu_post = prior_total
        cov_post = cov
    else:
        P = np.vstack(P_rows)
        Q = np.array(Q_vals, dtype=float)
        tau_cov = tau * cov
        tau_cov_inv = np.linalg.pinv(tau_cov)

        # Idzorek / He-Litterman 置信度映射：c -> Omega_kk = ((1 - c)/c) * (P_k (tau Sigma) P_k^T)
        omega_diag = []
        for k, c in enumerate(conf_vals):
            p_k = P[k : k + 1, :]
            view_var = float((p_k @ tau_cov @ p_k.T)[0, 0])
            omega_diag.append(max(1e-7, ((1.0 - c) / c) * max(1e-6, view_var)))
        omega_inv = np.diag(1.0 / np.array(omega_diag))

        mid = tau_cov_inv + P.T @ omega_inv @ P
        mid_inv = np.linalg.pinv(mid)
        post_excess = mid_inv @ (tau_cov_inv @ pi_excess + P.T @ omega_inv @ Q)
        mu_post = post_excess + rf
        cov_post = cov + mid_inv
        cov_post = 0.5 * (cov_post + cov_post.T)

    w_bl = optimize_max_sharpe(mu_post, cov_post, rf=rf, max_weight=max_weight)
    return {
        "weights": w_bl,
        "prior_returns_pct": [round(float(x) * 100.0, 2) for x in prior_total],
        "posterior_returns_pct": [round(float(x) * 100.0, 2) for x in mu_post],
        "views_applied": applied,
        "cov_post": cov_post,
        "mu_post": mu_post,
    }


def _compute_efficient_frontier(
    mu: np.ndarray,
    cov: np.ndarray,
    max_weight: float,
    n_points: int = 22,
) -> list[dict[str, float]]:
    n = len(mu)
    bounds, eff_max, _ = _feasible_bounds(n, max_weight)
    w_minv = optimize_min_variance(cov, eff_max)
    ret_min = float(w_minv @ mu)

    # 最大可行收益
    res_max = minimize(
        lambda w: -float(w @ mu),
        np.ones(n) / n,
        method="SLSQP",
        bounds=bounds,
        constraints=({"type": "eq", "fun": lambda w: np.sum(w) - 1.0},),
    )
    ret_max = float((_clean_weights(res_max.x, eff_max) if res_max.success else w_minv) @ mu)
    if ret_max <= ret_min + 1e-5:
        return []

    targets = np.linspace(ret_min, ret_max, n_points)
    curve: list[dict[str, float]] = []
    prev_w = w_minv
    for t in targets:
        cons = (
            {"type": "eq", "fun": lambda w: np.sum(w) - 1.0},
            {"type": "eq", "fun": lambda w, target=t: float(w @ mu) - target},
        )
        res = minimize(
            lambda w: float(w @ cov @ w),
            prev_w,
            method="SLSQP",
            bounds=bounds,
            constraints=cons,
            options={"ftol": 1e-9, "maxiter": 300},
        )
        if res.success:
            w = _clean_weights(res.x, eff_max)
            prev_w = w
            r_v, v_v, _ = _portfolio_stats(w, mu, cov, 0.0)
            curve.append({"vol_pct": round(v_v * 100.0, 2), "ret_pct": round(r_v * 100.0, 2)})
    return curve


def run_portfolio_optimization(
    prices_df: pd.DataFrame,
    current_weights: dict[str, float],
    risk_free_rate: float = 0.02,
    max_weight: float = 0.40,
    use_ledoit_wolf: bool = True,
    bl_views: list[dict[str, Any]] | None = None,
    names: dict[str, str] | None = None,
    n_sim: int = 2000,
) -> dict[str, Any]:
    """运行四模型组合优化、Ledoit-Wolf 对比、2000 次蒙特卡洛前沿及样本内回测。"""
    symbols = list(prices_df.columns)
    n = len(symbols)
    if n < 2:
        raise ValueError("组合优化至少需要 2 个不同资产")

    returns_df = prices_df.pct_change().dropna(how="any")
    if len(returns_df) < 20:
        raise ValueError("区间内有效交易日少于 20 天，无法估计协方差矩阵")

    _, eff_max, was_clamped = _feasible_bounds(n, max_weight)
    norm_curr = normalize_weights(current_weights, symbols)
    w_curr = np.array([norm_curr[s] for s in symbols], dtype=float)

    mu = returns_df.mean().values.astype(float) * TRADING_DAYS
    cov_lw, shrinkage = estimate_covariance(returns_df, use_ledoit_wolf=use_ledoit_wolf)
    cov_sample, _ = estimate_covariance(returns_df, use_ledoit_wolf=False)

    w_max_sharpe = optimize_max_sharpe(mu, cov_lw, rf=risk_free_rate, max_weight=eff_max)
    w_max_sharpe_sample = optimize_max_sharpe(mu, cov_sample, rf=risk_free_rate, max_weight=eff_max)
    w_min_var = optimize_min_variance(cov_lw, max_weight=eff_max)
    w_rp, mrc_rp, rc_pct_rp = optimize_risk_parity(cov_lw, max_weight=eff_max)
    bl_out = optimize_black_litterman(
        cov_lw,
        symbols=symbols,
        market_weights=w_curr,
        views=bl_views,
        rf=risk_free_rate,
        max_weight=eff_max,
    )
    w_bl = bl_out["weights"]

    # 蒙特卡洛随机组合模拟（固定随机种子，复现一致）
    rng = np.random.default_rng(42)
    sim_vols: list[float] = []
    sim_rets: list[float] = []
    sim_sharpes: list[float] = []
    raw_w = rng.dirichlet(np.ones(n), size=n_sim)
    for row in raw_w:
        # 迭代投影到上限约束（或保留全空间可行样本）
        w_s = row.copy()
        for _ in range(5):
            excess = np.maximum(0.0, w_s - eff_max).sum()
            if excess <= 1e-6:
                break
            w_s = np.minimum(w_s, eff_max)
            free = w_s < eff_max - 1e-6
            if free.any():
                w_s[free] += excess * (w_s[free] / max(1e-12, w_s[free].sum()))
        w_s = _clean_weights(w_s, eff_max)
        r_s, v_s, sh_s = _portfolio_stats(w_s, mu, cov_lw, risk_free_rate)
        sim_rets.append(round(r_s * 100.0, 2))
        sim_vols.append(round(v_s * 100.0, 2))
        sim_sharpes.append(round(sh_s, 3))

    frontier = _compute_efficient_frontier(mu, cov_lw, eff_max)

    def _point(label: str, w: np.ndarray) -> dict[str, Any]:
        r_p, v_p, sh_p = _portfolio_stats(w, mu, cov_lw, risk_free_rate)
        return {
            "label": label,
            "ret_pct": round(r_p * 100.0, 2),
            "vol_pct": round(v_p * 100.0, 2),
            "sharpe": round(sh_p, 3),
        }

    models_map = {
        "current": ("当前组合", w_curr),
        "max_sharpe": ("最大夏普 (MVO)", w_max_sharpe),
        "min_var": ("最小方差", w_min_var),
        "risk_parity": ("风险平价 (RP)", w_rp),
        "black_litterman": ("Black-Litterman", w_bl),
    }

    markers = {k: _point(lbl, w) for k, (lbl, w) in models_map.items()}

    # 调仓建议对比表
    rebalance_rows = []
    for i, sym in enumerate(symbols):
        rebalance_rows.append(
            {
                "symbol": sym,
                "name": (names or {}).get(sym, sym),
                "current_pct": round(float(w_curr[i]) * 100.0, 2),
                "max_sharpe_pct": round(float(w_max_sharpe[i]) * 100.0, 2),
                "max_sharpe_sample_pct": round(float(w_max_sharpe_sample[i]) * 100.0, 2),
                "min_var_pct": round(float(w_min_var[i]) * 100.0, 2),
                "risk_parity_pct": round(float(w_rp[i]) * 100.0, 2),
                "black_litterman_pct": round(float(w_bl[i]) * 100.0, 2),
                "delta_rp_pct": round(float(w_rp[i] - w_curr[i]) * 100.0, 2),
                "delta_mvo_pct": round(float(w_max_sharpe[i] - w_curr[i]) * 100.0, 2),
                "delta_bl_pct": round(float(w_bl[i] - w_curr[i]) * 100.0, 2),
                "rp_trc_pct": round(float(rc_pct_rp[i]) * 100.0, 2),
                "rp_mrc_pct": round(float(mrc_rp[i]) * 100.0, 2),
                "bl_prior_ret_pct": bl_out["prior_returns_pct"][i],
                "bl_post_ret_pct": bl_out["posterior_returns_pct"][i],
            }
        )

    # 样本内回测对比（净值曲线 + 绩效汇总）
    dates = [d.strftime("%Y-%m-%d") for d in returns_df.index]
    backtest_curves: dict[str, list[float]] = {}
    backtest_metrics: list[dict[str, Any]] = []
    for key, (lbl, w) in models_map.items():
        p_r = pd.Series(returns_df.values @ w, index=returns_df.index)
        m = calc_return_metrics(p_r, risk_free_rate=risk_free_rate, label=lbl)
        backtest_curves[key] = m["nav_series"]
        backtest_metrics.append(
            {
                "key": key,
                "label": lbl,
                "annual_return_pct": m["annual_return_pct"],
                "annual_vol_pct": m["annual_vol_pct"],
                "sharpe": m["sharpe"],
                "sortino": m["sortino"],
                "max_drawdown_pct": m["max_drawdown_pct"],
                "calmar": m["calmar"],
            }
        )

    # 权重稳定性对比：LW 与样本协方差的最大权重差异（L1/2 换手）
    lw_turnover_diff_pct = round(float(np.sum(np.abs(w_max_sharpe - w_max_sharpe_sample)) * 50.0), 2)

    return {
        "symbols": symbols,
        "names": {s: (names or {}).get(s, s) for s in symbols},
        "constraints": {
            "requested_max_weight_pct": round(max_weight * 100.0, 1),
            "effective_max_weight_pct": round(eff_max * 100.0, 1),
            "was_clamped": was_clamped,
            "clamp_note": (
                f"当前组合共 {n} 个资产，单资产上限已自动放宽至 {eff_max*100:.1f}% 以保证权重之和为 100%"
                if was_clamped
                else ""
            ),
        },
        "covariance_info": {
            "use_ledoit_wolf": use_ledoit_wolf,
            "shrinkage_alpha": round(shrinkage, 4) if shrinkage is not None else None,
            "lw_vs_sample_mvo_diff_pct": lw_turnover_diff_pct,
        },
        "weights_pct": {
            key: {symbols[i]: round(float(w[i]) * 100.0, 2) for i in range(n)}
            for key, (_, w) in models_map.items()
        },
        "weights_raw": {
            key: {symbols[i]: float(w[i]) for i in range(n)}
            for key, (_, w) in models_map.items()
        },
        "efficient_frontier": {
            "sim_vol_pct": sim_vols,
            "sim_ret_pct": sim_rets,
            "sim_sharpe": sim_sharpes,
            "frontier_curve": frontier,
            "markers": markers,
        },
        "rebalance_table": rebalance_rows,
        "black_litterman": {
            "views_applied": bl_out["views_applied"],
            "prior_returns_pct": {symbols[i]: bl_out["prior_returns_pct"][i] for i in range(n)},
            "posterior_returns_pct": {symbols[i]: bl_out["posterior_returns_pct"][i] for i in range(n)},
        },
        "backtest": {
            "dates": dates,
            "curves": backtest_curves,
            "metrics": backtest_metrics,
        },
    }
