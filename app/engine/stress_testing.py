"""历史极端情景压力测试引擎。

内置 4 个经典历史极端行情时间窗口：
1. 2015 年 A 股去杠杆股灾（2015-06-15 至 2015-08-26）
2. 2018 年中美贸易摩擦（2018-01-29 至 2018-12-28）
3. 2020 年新冠疫情爆发冲击（2020-01-20 至 2020-03-23）
4. 2022 年美联储激进加息周期（2022-01-04 至 2022-10-31）

自动处理次新上市资产（上市时间晚于情景窗口时自动剔除，按剩余资产权重归一化重算并在界面标注说明）。
"""

from __future__ import annotations

from typing import Any

import numpy as np
import pandas as pd

STRESS_SCENARIOS: list[dict[str, str]] = [
    {
        "id": "2015_crash",
        "name": "2015年A股去杠杆股灾",
        "start_date": "2015-06-15",
        "end_date": "2015-08-26",
        "description": "场外配资清理与流动性踩踏引发的快速暴跌阶段",
    },
    {
        "id": "2018_trade_war",
        "name": "2018年中美贸易摩擦",
        "start_date": "2018-01-29",
        "end_date": "2018-12-28",
        "description": "全年单边震荡下行，风险偏好与盈利预期双重承压",
    },
    {
        "id": "2020_covid",
        "name": "2020年新冠疫情爆发冲击",
        "start_date": "2020-01-20",
        "end_date": "2020-03-23",
        "description": "全球突发公共卫生事件导致的跨资产流动性冲击",
    },
    {
        "id": "2022_fed_hike",
        "name": "2022年美联储激进加息周期",
        "start_date": "2022-01-04",
        "end_date": "2022-10-31",
        "description": "高通胀与美债利率快速上行引发全球成长股杀估值",
    },
]


def _window_cum_and_mdd(daily_returns: pd.Series) -> tuple[float, float]:
    nav = (1.0 + daily_returns).cumprod()
    cum_ret = float(nav.iloc[-1] - 1.0)
    peak = pd.concat([pd.Series([1.0]), nav]).cummax().iloc[1:]
    # 含初始净值 1.0 作为起点峰值的回撤计算
    nav_with_base = np.concatenate(([1.0], nav.values))
    peaks = np.maximum.accumulate(nav_with_base)
    dds = nav_with_base / peaks - 1.0
    mdd = float(np.min(dds))
    return round(cum_ret * 100.0, 2), round(mdd * 100.0, 2)


def _renormalize_subset(weights: dict[str, float], active_syms: list[str]) -> dict[str, float]:
    sub = {s: max(0.0, float(weights.get(s, 0.0))) for s in active_syms}
    total = sum(sub.values())
    if total <= 1e-12:
        eq = 1.0 / len(active_syms)
        return {s: eq for s in active_syms}
    return {s: v / total for s, v in sub.items()}


def run_stress_tests(
    full_prices_map: dict[str, pd.Series],
    current_weights: dict[str, float],
    rp_weights: dict[str, float],
    benchmark_series: pd.Series | None = None,
    asset_names: dict[str, str] | None = None,
    benchmark_name: str = "基准指数",
) -> dict[str, Any]:
    """在 4 个历史极端情景下对比「当前组合」vs「风险平价组合」vs「基准指数」。"""
    names = asset_names or {}
    results: list[dict[str, Any]] = []

    for sc in STRESS_SCENARIOS:
        s_dt = pd.to_datetime(sc["start_date"])
        e_dt = pd.to_datetime(sc["end_date"])

        active_series: dict[str, pd.Series] = {}
        excluded: list[dict[str, str]] = []

        for sym, ser in full_prices_map.items():
            if ser is None or ser.empty:
                excluded.append({"symbol": sym, "name": names.get(sym, sym), "reason": "无历史行情数据"})
                continue
            first_dt = ser.index.min()
            # 若资产首次上市交易日晚于情景起始日超过 15 天，则自动剔除
            if first_dt > s_dt + pd.Timedelta(days=15):
                excluded.append(
                    {
                        "symbol": sym,
                        "name": names.get(sym, sym),
                        "first_date": first_dt.strftime("%Y-%m-%d"),
                        "reason": f"上市日期（{first_dt.strftime('%Y-%m-%d')}）晚于情景起点",
                    }
                )
                continue
            sub = ser.loc[(ser.index >= s_dt) & (ser.index <= e_dt)]
            if len(sub) < 10:
                excluded.append(
                    {
                        "symbol": sym,
                        "name": names.get(sym, sym),
                        "first_date": first_dt.strftime("%Y-%m-%d"),
                        "reason": "窗口内有效交易日不足 10 天",
                    }
                )
                continue
            active_series[sym] = sub

        if not active_series:
            results.append(
                {
                    **sc,
                    "available": False,
                    "excluded_assets": excluded,
                    "note": "组合内全部标的均晚于该历史情景上市，无法回放该窗口",
                }
            )
            continue

        df = pd.DataFrame(active_series).dropna(how="any").sort_index()
        ret_df = df.pct_change().dropna(how="any")
        if len(ret_df) < 8:
            results.append(
                {
                    **sc,
                    "available": False,
                    "excluded_assets": excluded,
                    "note": "剩余资产共同交易日不足 8 天，无法计算该窗口表现",
                }
            )
            continue

        active_syms = list(df.columns)
        w_curr_sub = _renormalize_subset(current_weights, active_syms)
        w_rp_sub = _renormalize_subset(rp_weights, active_syms)

        vec_curr = np.array([w_curr_sub[s] for s in active_syms], dtype=float)
        vec_rp = np.array([w_rp_sub[s] for s in active_syms], dtype=float)

        r_curr = pd.Series(ret_df.values @ vec_curr, index=ret_df.index)
        r_rp = pd.Series(ret_df.values @ vec_rp, index=ret_df.index)

        curr_cum, curr_mdd = _window_cum_and_mdd(r_curr)
        rp_cum, rp_mdd = _window_cum_and_mdd(r_rp)

        bench_cum: float | None = None
        bench_mdd: float | None = None
        if benchmark_series is not None and not benchmark_series.empty:
            b_sub = benchmark_series.loc[(benchmark_series.index >= s_dt) & (benchmark_series.index <= e_dt)]
            b_ret = b_sub.reindex(df.index).ffill().pct_change().dropna()
            if len(b_ret) >= 8:
                bench_cum, bench_mdd = _window_cum_and_mdd(b_ret)

        renorm_note = ""
        if excluded:
            ex_txt = "、".join(f"{e['name']}({e['symbol']})" for e in excluded)
            renorm_note = f"已自动剔除晚于情景上市的标的：{ex_txt}，并按剩余 {len(active_syms)} 只资产权重归一化重算"

        results.append(
            {
                **sc,
                "available": True,
                "days": int(len(ret_df)),
                "active_assets": [{"symbol": s, "name": names.get(s, s), "weight_pct": round(w_curr_sub[s] * 100.0, 1)} for s in active_syms],
                "excluded_assets": excluded,
                "renormalized_note": renorm_note,
                "current": {"cum_return_pct": curr_cum, "max_drawdown_pct": curr_mdd},
                "risk_parity": {"cum_return_pct": rp_cum, "max_drawdown_pct": rp_mdd},
                "benchmark": {"cum_return_pct": bench_cum, "max_drawdown_pct": bench_mdd, "name": benchmark_name},
                "rp_mdd_improvement_pct": round(rp_mdd - curr_mdd, 2),  # 正值说明回撤更小（如 -15% - (-25%) = +10%）
            }
        )

    return {"scenarios": results, "benchmark_name": benchmark_name}
