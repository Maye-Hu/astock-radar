"""行情与财务数据采集层：BaoStock（5年日线与估值序列）+ 东财财务指标（按报告期）。"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

import akshare as ak
import baostock as bs
import httpx

from app.db import get_conn, now_iso
from app.fetchers.common import (
    direct_network_if_configured,
    normalize_symbol,
    safe_float,
    to_baostock_code,
    to_em_symbol,
)


def fetch_baostock_bars(symbol: str, years: int = 5) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """通过 BaoStock 拉取近 N 年前复权日线、换手率与 PE/PB/PS 序列。"""
    sym = normalize_symbol(symbol)
    bs_code = to_baostock_code(sym)
    end_dt = datetime.now().strftime("%Y-%m-%d")
    start_dt = (datetime.now() - timedelta(days=365 * years + 15)).strftime("%Y-%m-%d")

    bars: list[dict[str, Any]] = []
    meta: dict[str, Any] = {"name": "", "is_st": False}

    with direct_network_if_configured():
        lg = bs.login()
        if lg.error_code != "0":
            raise RuntimeError(f"BaoStock 登录失败: {lg.error_msg}")
        try:
            rs_basic = bs.query_stock_basic(code=bs_code)
            if rs_basic.error_code == "0" and rs_basic.next():
                row = rs_basic.get_row_data()
                # fields: code, code_name, ipoDate, outDate, type, status
                if len(row) >= 2 and row[1]:
                    meta["name"] = row[1].strip()

            rs = bs.query_history_k_data_plus(
                bs_code,
                "date,close,pctChg,turn,amount,peTTM,pbMRQ,psTTM,isST",
                start_date=start_dt,
                end_date=end_dt,
                frequency="d",
                adjustflag="2",
            )
            if rs.error_code != "0":
                raise RuntimeError(f"BaoStock 行情查询失败 ({bs_code}): {rs.error_msg}")
            while rs.next():
                row = rs.get_row_data()
                close = safe_float(row[1])
                if close is None or close <= 0:
                    continue
                is_st_flag = str(row[8]).strip() == "1"
                meta["is_st"] = is_st_flag
                bars.append(
                    {
                        "symbol": sym,
                        "trade_date": row[0],
                        "close": close,
                        "pct_chg": safe_float(row[2]),
                        "turnover_rate": safe_float(row[3]),
                        "amount": safe_float(row[4]),
                        "pe_ttm": safe_float(row[5]),
                        "pb": safe_float(row[6]),
                        "ps_ttm": safe_float(row[7]),
                        "total_mv": None,
                    }
                )
        finally:
            bs.logout()

    return bars, meta


def _fetch_cashflow_capex(em_code: str, limit: int = 20) -> dict[str, tuple[float | None, float | None]]:
    """直连东财现金流量表 1 页快查接口，获取真实经营现金流与资本开支（购建固定/无形/长期资产支付的现金）。"""
    url = "https://datacenter.eastmoney.com/securities/api/data/get"
    params = {
        "type": "RPT_F10_FINANCE_GCASHFLOW",
        "sty": "REPORT_DATE,NETCASH_OPERATE,CONSTRUCT_LONG_ASSET",
        "filter": f'(SECUCODE="{em_code}")',
        "p": 1,
        "ps": max(8, limit),
        "sr": -1,
        "st": "REPORT_DATE",
        "source": "HSF10",
        "client": "PC",
    }
    out: dict[str, tuple[float | None, float | None]] = {}
    try:
        with direct_network_if_configured():
            with httpx.Client(timeout=8.0, trust_env=False) as client:
                resp = client.get(url, params=params)
                resp.raise_for_status()
                rows = (resp.json().get("result") or {}).get("data") or []
        for r in rows:
            dt = str(r.get("REPORT_DATE", "")).strip()[:10]
            if not dt:
                continue
            out[dt] = (
                safe_float(r.get("NETCASH_OPERATE")),
                safe_float(r.get("CONSTRUCT_LONG_ASSET")),
            )
    except Exception:
        pass
    return out


def fetch_financial_snapshots(symbol: str, limit: int = 16) -> list[dict[str, Any]]:
    """通过 AKShare 东财财务指标接口拉取最近多期报告期关键财务数据（含杜邦原始三因子与 CapEx/FCF）。"""
    sym = normalize_symbol(symbol)
    em_code = to_em_symbol(sym)
    snapshots: list[dict[str, Any]] = []
    ts = now_iso()

    with direct_network_if_configured():
        df = ak.stock_financial_analysis_indicator_em(symbol=em_code, indicator="按报告期")

    if df is None or df.empty:
        return snapshots

    cf_map = _fetch_cashflow_capex(em_code, limit=limit + 4)

    for _, row in df.head(limit).iterrows():
        raw_date = str(row.get("REPORT_DATE", "")).strip()
        report_date = raw_date[:10]
        if not report_date:
            continue

        net_profit = safe_float(row.get("PARENTNETPROFIT"))
        deducted_profit = safe_float(row.get("KCFJCXSYJLR"))
        nco_ratio = safe_float(row.get("NCO_NETPROFIT"))
        ocf_est = (net_profit * nco_ratio) if (net_profit is not None and nco_ratio is not None) else None

        cf_ocf, cf_capex = cf_map.get(report_date, (None, None))
        ocf = cf_ocf if cf_ocf is not None else ocf_est
        capex = abs(cf_capex) if cf_capex is not None else None
        fcf = (ocf - capex) if (ocf is not None and capex is not None) else None

        eps = safe_float(row.get("EPSJB"))
        bps = safe_float(row.get("BPS"))
        total_shares = None
        if net_profit and eps and abs(eps) > 1e-6:
            # 粗略总股本估算（用于衍生每股现金流）
            total_shares = abs(net_profit / eps)

        snapshots.append(
            {
                "symbol": sym,
                "report_date": report_date,
                "eps": eps,
                "bps": bps,
                "roe": safe_float(row.get("ROEJQ")),
                "revenue": safe_float(row.get("TOTALOPERATEREVE")),
                "net_profit": net_profit,
                "deducted_profit": deducted_profit,
                "ocf": ocf,
                "total_shares": total_shares,
                "debt_ratio": safe_float(row.get("ZCFZL")),
                "yoy_rev": safe_float(row.get("TOTALOPERATEREVETZ")),
                "yoy_deducted_profit": safe_float(row.get("KCFJCXSYJLRTZ"))
                or safe_float(row.get("PARENTNETPROFITTZ")),
                "net_margin": safe_float(row.get("XSJLL")),
                "asset_turnover": safe_float(row.get("TOAZZL")),
                "equity_multiplier": safe_float(row.get("QYCS")),
                "capex": capex,
                "fcf": fcf,
                "source": "eastmoney_fin",
                "updated_at": ts,
            }
        )
    return snapshots


def save_bars_and_financials(
    symbol: str,
    bars: list[dict[str, Any]],
    financials: list[dict[str, Any]],
    meta: dict[str, Any],
) -> None:
    sym = normalize_symbol(symbol)
    with get_conn() as conn:
        if meta.get("name"):
            conn.execute(
                "UPDATE stocks SET name = ?, is_st = ?, updated_at = ? WHERE symbol = ?",
                (meta["name"], 1 if meta.get("is_st") else 0, now_iso(), sym),
            )
        if bars:
            conn.executemany(
                """
                INSERT INTO daily_bars (symbol, trade_date, close, pct_chg, turnover_rate, amount, pe_ttm, pb, ps_ttm, total_mv)
                VALUES (:symbol, :trade_date, :close, :pct_chg, :turnover_rate, :amount, :pe_ttm, :pb, :ps_ttm, :total_mv)
                ON CONFLICT(symbol, trade_date) DO UPDATE SET
                    close = excluded.close,
                    pct_chg = excluded.pct_chg,
                    turnover_rate = excluded.turnover_rate,
                    amount = excluded.amount,
                    pe_ttm = excluded.pe_ttm,
                    pb = excluded.pb,
                    ps_ttm = excluded.ps_ttm
                """,
                bars,
            )
        if financials:
            norm_fins = [
                {
                    **f,
                    "net_margin": f.get("net_margin"),
                    "asset_turnover": f.get("asset_turnover"),
                    "equity_multiplier": f.get("equity_multiplier"),
                    "capex": f.get("capex"),
                    "fcf": f.get("fcf"),
                }
                for f in financials
            ]
            conn.executemany(
                """
                INSERT INTO financial_snapshots (
                    symbol, report_date, eps, bps, roe, revenue, net_profit, deducted_profit,
                    ocf, total_shares, debt_ratio, yoy_rev, yoy_deducted_profit,
                    net_margin, asset_turnover, equity_multiplier, capex, fcf,
                    source, updated_at
                )
                VALUES (
                    :symbol, :report_date, :eps, :bps, :roe, :revenue, :net_profit, :deducted_profit,
                    :ocf, :total_shares, :debt_ratio, :yoy_rev, :yoy_deducted_profit,
                    :net_margin, :asset_turnover, :equity_multiplier, :capex, :fcf,
                    :source, :updated_at
                )
                ON CONFLICT(symbol, report_date) DO UPDATE SET
                    eps = excluded.eps,
                    bps = excluded.bps,
                    roe = excluded.roe,
                    revenue = excluded.revenue,
                    net_profit = excluded.net_profit,
                    deducted_profit = excluded.deducted_profit,
                    ocf = excluded.ocf,
                    total_shares = excluded.total_shares,
                    debt_ratio = excluded.debt_ratio,
                    yoy_rev = excluded.yoy_rev,
                    yoy_deducted_profit = excluded.yoy_deducted_profit,
                    net_margin = COALESCE(excluded.net_margin, financial_snapshots.net_margin),
                    asset_turnover = COALESCE(excluded.asset_turnover, financial_snapshots.asset_turnover),
                    equity_multiplier = COALESCE(excluded.equity_multiplier, financial_snapshots.equity_multiplier),
                    capex = COALESCE(excluded.capex, financial_snapshots.capex),
                    fcf = COALESCE(excluded.fcf, financial_snapshots.fcf),
                    updated_at = excluded.updated_at
                """,
                norm_fins,
            )


def list_baostock_industries() -> list[dict[str, str]]:
    """获取 BaoStock 行业分类快照（用于看板按行业批量导入，避免东财 push2 限流）。"""
    rows: list[dict[str, str]] = []
    with direct_network_if_configured():
        lg = bs.login()
        if lg.error_code != "0":
            return rows
        try:
            rs = bs.query_stock_industry()
            while rs.error_code == "0" and rs.next():
                r = rs.get_row_data()
                # updateDate, code, code_name, industry, industryClassification
                if len(r) >= 4 and r[3]:
                    rows.append(
                        {
                            "symbol": r[1].split(".")[-1],
                            "name": r[2],
                            "industry": r[3],
                        }
                    )
        finally:
            bs.logout()
    return rows
