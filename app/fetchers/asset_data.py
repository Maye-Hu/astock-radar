"""统一多资产日线价格抓取与对齐模块（覆盖 A 股、场内 ETF、宽基指数）。

所有外部数据源均走 `direct_network_if_configured()` + 双层缓存（进程内 TTL=3600s + SQLite `asset_bars_cache`），
同时内置 ETF 拆分（如 513100 纳指 ETF 5 拆 1）自动复权修复与友好中文错误提示。
"""

from __future__ import annotations

import re
import threading
import time
from datetime import datetime
from typing import Any

import akshare as ak
import pandas as pd

from app.db import get_cached_asset_bars, get_conn, save_cached_asset_bars
from app.fetchers.common import direct_network_if_configured, safe_float

CACHE_TTL_SEC = 3600

KNOWN_ASSET_NAMES: dict[str, str] = {
    # 宽基/风格/跨境/债券/商品 ETF
    "510300": "沪深300ETF",
    "510500": "中证500ETF",
    "510050": "上证50ETF",
    "512100": "中证1000ETF",
    "159915": "创业板ETF",
    "159919": "沪深300ETF(深)",
    "588000": "科创50ETF",
    "511010": "国债ETF",
    "511260": "十年国债ETF",
    "511360": "短融ETF",
    "518880": "黄金ETF",
    "159934": "黄金ETF(易方达)",
    "513100": "纳指ETF",
    "513500": "标普500ETF",
    "513050": "中概互联ETF",
    "513180": "恒生科技指数ETF",
    "512880": "证券ETF",
    "512480": "半导体ETF",
    "515030": "新能源车ETF",
    "512010": "医药ETF",
    "510880": "红利ETF",
    "512800": "银行ETF",
    # 常见指数基准
    "000300": "沪深300指数",
    "000905": "中证500指数",
    "399006": "创业板指",
    "000001": "上证指数",
    "000688": "科创50指数",
    # 常见权重股预设名称兜底
    "600519": "贵州茅台",
    "300750": "宁德时代",
    "601318": "中国平安",
    "601138": "工业富联",
    "300308": "中际旭创",
    "002371": "北方华创",
}

BENCHMARK_INDEX_CODES = {"000300", "000905", "399006", "000001", "000688"}

_MEM_CACHE: dict[str, tuple[float, list[dict[str, Any]]]] = {}
_MEM_LOCK = threading.Lock()


def parse_asset_code(raw: str, prefer_index: bool = False) -> tuple[str, str]:
    """解析资产代码并返回 `(6位数字代码, 资产类型)`。

    资产类型: `'index' | 'etf' | 'stock'`。
    支持 `index:000300`、`sh510300`、`510300.SH`、`600519` 等写法。
    """
    text = (raw or "").strip()
    explicit_index = prefer_index or text.lower().startswith("index:")
    digits = re.sub(r"\D", "", text)
    if len(digits) != 6:
        raise ValueError(f"资产代码「{raw}」格式无效，请输入 6 位 A 股或场内 ETF 代码（如 600519、510300）")

    if explicit_index or (digits in BENCHMARK_INDEX_CODES and text.lower().startswith(("idx", "index", "sh000", "sz399"))):
        return digits, "index"

    if digits.startswith(("51", "56", "58", "15", "16", "50")):
        return digits, "etf"
    if digits.startswith(("60", "68", "00", "30")):
        return digits, "stock"

    raise ValueError(f"暂不支持的资产代码「{digits}」，当前支持沪深 A 股及场内 ETF")


def _to_sina_symbol(code: str, asset_type: str) -> str:
    if asset_type == "index":
        if code.startswith("399"):
            return f"sz{code}"
        return f"sh{code}"
    if asset_type == "etf":
        if code.startswith(("15", "16")):
            return f"sz{code}"
        return f"sh{code}"
    if code.startswith(("6", "9")):
        return f"sh{code}"
    return f"sz{code}"


def resolve_asset_name(code: str, asset_type: str = "stock") -> str:
    """优先从本地 stocks 表查名称，其次从内置常见资产名表获取。"""
    if asset_type == "index":
        return KNOWN_ASSET_NAMES.get(code, f"指数 {code}")
    try:
        with get_conn() as conn:
            row = conn.execute("SELECT name FROM stocks WHERE symbol = ?", (code,)).fetchone()
            if row and row["name"]:
                return str(row["name"])
    except Exception:
        pass
    return KNOWN_ASSET_NAMES.get(code, code)


def adjust_etf_splits(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """检测并前复权修复场内 ETF 份额拆分/合并造成的单日价格跳变（如 513100 5拆1）。"""
    if len(rows) < 2:
        return rows
    closes = [float(r["close"]) for r in rows]
    dates = [str(r["trade_date"])[:10] for r in rows]
    # split_before[i] 表示从 i-1 到 i 发生拆分/合并时，i-1 及更早价格应乘的系数
    split_before = [1.0] * len(closes)

    for i in range(1, len(closes)):
        prev_c, curr_c = closes[i - 1], closes[i]
        if prev_c <= 0 or curr_c <= 0:
            continue
        ratio = prev_c / curr_c
        # 份额拆分：前一日价格约为当日的 N 倍 (N >= 2) 且跌幅超过 35%
        if ratio >= 1.6:
            n = round(ratio)
            if n >= 2 and abs(ratio - n) / n <= 0.25:
                split_before[i] = 1.0 / n
        # 份额合并：当日价格约为前一日的 N 倍 (N >= 2)
        elif (1.0 / ratio) >= 1.6:
            n = round(1.0 / ratio)
            if n >= 2 and abs((1.0 / ratio) - n) / n <= 0.25:
                split_before[i] = float(n)

    # 从后往前累积复权因子：先用当前 cum 计算第 i 天，再应用 split_before[i] 给 i-1 及更早日期
    cum = 1.0
    adjusted: list[float] = [0.0] * len(closes)
    for i in range(len(closes) - 1, -1, -1):
        adjusted[i] = round(closes[i] * cum, 6)
        cum *= split_before[i]

    return [{"trade_date": d, "close": c} for d, c in zip(dates, adjusted)]


def _df_to_rows(df: pd.DataFrame) -> list[dict[str, Any]]:
    if df is None or df.empty:
        return []
    date_col = "date" if "date" in df.columns else ("日期" if "日期" in df.columns else df.columns[0])
    close_col = "close" if "close" in df.columns else ("收盘" if "收盘" in df.columns else None)
    if close_col is None:
        return []
    rows: list[dict[str, Any]] = []
    for _, r in df.iterrows():
        d = str(r.get(date_col, "")).strip()[:10]
        c = safe_float(r.get(close_col))
        if d and c is not None and c > 0:
            rows.append({"trade_date": d, "close": float(c)})
    rows.sort(key=lambda x: x["trade_date"])
    return rows


def _fetch_from_local_stocks(code: str, start_date: str) -> list[dict[str, Any]]:
    """若该 A 股已在本地 daily_bars 表中且时间覆盖足够，直接复用本地前复权数据。"""
    try:
        with get_conn() as conn:
            rows = conn.execute(
                "SELECT trade_date, close FROM daily_bars WHERE symbol = ? ORDER BY trade_date",
                (code,),
            ).fetchall()
        if not rows:
            return []
        out = [
            {"trade_date": str(r["trade_date"])[:10], "close": float(r["close"])}
            for r in rows
            if r["close"] is not None and float(r["close"]) > 0
        ]
        if out and out[0]["trade_date"] <= start_date:
            return out
    except Exception:
        pass
    return []


def _fetch_remote_bars(code: str, asset_type: str) -> list[dict[str, Any]]:
    sina_sym = _to_sina_symbol(code, asset_type)
    today_str = datetime.now().strftime("%Y%m%d")

    with direct_network_if_configured():
        if asset_type == "index":
            df = ak.index_zh_daily_sina(symbol=sina_sym)
            return _df_to_rows(df)
        if asset_type == "etf":
            df = ak.fund_etf_hist_sina(symbol=sina_sym)
            rows = _df_to_rows(df)
            return adjust_etf_splits(rows)
        df = ak.stock_zh_a_hist_sina(
            symbol=sina_sym,
            start_date="20150101",
            end_date=today_str,
            adjust="qfq",
        )
        return _df_to_rows(df)


def fetch_asset_history(
    raw_code: str,
    prefer_index: bool = False,
    min_start_date: str = "2015-01-01",
    ttl_sec: int = CACHE_TTL_SEC,
) -> dict[str, Any]:
    """获取单只资产全历史前复权收盘价序列，带内存 + SQLite 缓存与异常中文兜底。"""
    code, asset_type = parse_asset_code(raw_code, prefer_index=prefer_index)
    cache_key = f"{asset_type}:{code}"
    name = resolve_asset_name(code, asset_type)

    # 1. 进程内 TTL 缓存
    with _MEM_LOCK:
        hit = _MEM_CACHE.get(cache_key)
        if hit and (time.time() - hit[0]) < ttl_sec and hit[1]:
            return {"code": code, "asset_type": asset_type, "name": name, "bars": hit[1]}

    # 2. SQLite 缓存（未过期）
    cached = get_cached_asset_bars(cache_key, max_age_sec=ttl_sec)
    if cached:
        with _MEM_LOCK:
            _MEM_CACHE[cache_key] = (time.time(), cached)
        return {"code": code, "asset_type": asset_type, "name": name, "bars": cached}

    # 3. 本地股票表兜底（覆盖区间满足时直接用）
    if asset_type == "stock":
        local_rows = _fetch_from_local_stocks(code, min_start_date)
        if local_rows and len(local_rows) >= 200:
            save_cached_asset_bars(cache_key, local_rows)
            with _MEM_LOCK:
                _MEM_CACHE[cache_key] = (time.time(), local_rows)
            return {"code": code, "asset_type": asset_type, "name": name, "bars": local_rows}

    # 4. 远端 AkShare 抓取
    try:
        rows = _fetch_remote_bars(code, asset_type)
    except Exception as exc:
        stale = get_cached_asset_bars(cache_key, stale_ok=True)
        if stale:
            with _MEM_LOCK:
                _MEM_CACHE[cache_key] = (time.time(), stale)
            return {"code": code, "asset_type": asset_type, "name": name, "bars": stale}
        raise ValueError(f"拉取 {name}({code}) 历史行情失败，请检查代码是否正确或稍后重试（{type(exc).__name__}）") from exc

    if not rows:
        raise ValueError(f"未获取到 {name}({code}) 的历史行情数据，请确认代码是否有效或尚未上市")

    save_cached_asset_bars(cache_key, rows)
    with _MEM_LOCK:
        _MEM_CACHE[cache_key] = (time.time(), rows)
    return {"code": code, "asset_type": asset_type, "name": name, "bars": rows}


def fetch_aligned_prices(
    symbols: list[str],
    start_date: str,
    end_date: str,
    benchmark: str | None = None,
) -> dict[str, Any]:
    """拉取并按日期对齐多个资产及基准的收盘价矩阵。"""
    if not symbols:
        raise ValueError("请至少输入 1 个资产代码")

    series_map: dict[str, pd.Series] = {}
    full_series_map: dict[str, pd.Series] = {}
    names: dict[str, str] = {}
    coverage: list[dict[str, Any]] = []

    for raw in symbols:
        info = fetch_asset_history(raw, prefer_index=False)
        code = info["code"]
        bars = info["bars"]
        s = pd.Series(
            [b["close"] for b in bars],
            index=pd.to_datetime([b["trade_date"] for b in bars]),
            name=code,
            dtype=float,
        )
        s = s[~s.index.duplicated(keep="last")].sort_index()
        full_series_map[code] = s
        names[code] = info["name"]
        sub = s.loc[(s.index >= pd.to_datetime(start_date)) & (s.index <= pd.to_datetime(end_date))]
        if sub.empty:
            raise ValueError(
                f"资产 {info['name']}({code}) 在 {start_date} ~ {end_date} 区间无交易数据"
                f"（可用范围 {s.index.min().strftime('%Y-%m-%d')} ~ {s.index.max().strftime('%Y-%m-%d')}）"
            )
        series_map[code] = sub
        coverage.append(
            {
                "symbol": code,
                "name": info["name"],
                "asset_type": info["asset_type"],
                "first_date": s.index.min().strftime("%Y-%m-%d"),
                "last_date": s.index.max().strftime("%Y-%m-%d"),
                "window_days": int(len(sub)),
            }
        )

    prices_df = pd.DataFrame(series_map).dropna(how="any").sort_index()
    if len(prices_df) < 25:
        raise ValueError(
            f"所选资产在 {start_date} ~ {end_date} 的共同交易日仅 {len(prices_df)} 天，不足以计算稳定的组合风险指标（至少需要 25 个交易日），请缩短起始日期或调整标的"
        )

    bench_series: pd.Series | None = None
    bench_full: pd.Series | None = None
    bench_name = ""
    if benchmark:
        b_info = fetch_asset_history(benchmark, prefer_index=True)
        b_code = b_info["code"]
        bench_name = b_info["name"]
        b_bars = b_info["bars"]
        bs_all = pd.Series(
            [b["close"] for b in b_bars],
            index=pd.to_datetime([b["trade_date"] for b in b_bars]),
            name=b_code,
            dtype=float,
        )
        bs_all = bs_all[~bs_all.index.duplicated(keep="last")].sort_index()
        bench_full = bs_all
        bench_series = bs_all.reindex(prices_df.index).ffill().dropna()

    return {
        "prices_df": prices_df,
        "full_series_map": full_series_map,
        "benchmark_series": bench_series,
        "benchmark_full": bench_full,
        "benchmark_name": bench_name,
        "names": names,
        "coverage": coverage,
        "aligned_start": prices_df.index.min().strftime("%Y-%m-%d"),
        "aligned_end": prices_df.index.max().strftime("%Y-%m-%d"),
        "aligned_days": int(len(prices_df)),
    }
