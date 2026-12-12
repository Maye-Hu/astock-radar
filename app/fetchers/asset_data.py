"""统一多资产日线价格抓取与对齐模块（覆盖 A 股、场内 ETF、场外公募基金、宽基指数）。

核心工程保障：
1. 全局 `_SINA_FETCH_LOCK` 串行保护所有 AkShare/Sina 远端抓取，防止底层 V8 (`py_mini_racer`) 多线程并发初始化崩溃；
2. Stale-While-Revalidate 双层缓存：SQLite 有历史快照时毫秒级先返回，过期数据在后台单飞线程静默更新；
3. 内置场内 ETF 份额拆分前复权修复（如 513100 五拆一）与场外基金累计净值接入（如 110011、005827）。
"""

from __future__ import annotations

import re
import threading
import time
from datetime import datetime
from typing import Any

import akshare as ak
import pandas as pd

from app.db import (
    get_cached_asset_bars,
    get_cached_asset_bars_with_meta,
    get_conn,
    save_cached_asset_bars,
)
from app.fetchers.common import direct_network_if_configured, safe_float

CACHE_TTL_SEC = 3600

KNOWN_FUND_NAMES: dict[str, str] = {
    "110011": "易方达优质精选混合",
    "005827": "易方达蓝筹精选混合",
    "003095": "中欧医疗健康混合A",
    "001156": "申万菱信新能源汽车",
    "161725": "招商中证白酒指数",
    "161005": "富国天惠成长混合",
    "163406": "兴全合润混合",
    "110022": "易方达消费行业股票",
    "000961": "天弘沪深300ETF联接A",
}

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
    "000858": "五粮液",
    "600036": "招商银行",
    **KNOWN_FUND_NAMES,
}

BENCHMARK_INDEX_CODES = {"000300", "000905", "399006", "000001", "000688"}

_MEM_CACHE: dict[str, tuple[float, list[dict[str, Any]]]] = {}
_MEM_LOCK = threading.Lock()
# 保护 AkShare / py_mini_racer V8 引擎不被多线程并发初始化导致进程崩溃
_SINA_FETCH_LOCK = threading.Lock()
_REFRESHING_KEYS: set[str] = set()
_REFRESH_GUARD = threading.Lock()

# 常见场外公募基金代码前缀（避开 00/30/60/68 股票号段及 15/50/51/56/58 ETF 号段）
_OTC_FUND_PREFIXES = (
    "01", "02", "04", "05", "06", "07", "08", "09",
    "10", "11", "12", "16", "20", "21", "24", "25",
    "26", "27", "29", "31", "32", "34", "36", "37",
    "39", "40", "41", "42", "45", "46", "47", "48",
    "519", "53", "54", "55", "57", "59",
)


def parse_asset_code(raw: str, prefer_index: bool = False) -> tuple[str, str]:
    """解析资产代码并返回 `(6位数字代码, 资产类型)`。

    资产类型: `'index' | 'etf' | 'fund' | 'stock'`。
    支持 `index:000300`、`fund:005827`、`sh510300`、`110011`、`600519` 等写法。
    """
    text = (raw or "").strip()
    lower = text.lower()
    explicit_index = prefer_index or lower.startswith(("index:", "idx:"))
    explicit_fund = lower.startswith("fund:")
    digits = re.sub(r"\D", "", text)
    if len(digits) != 6:
        raise ValueError(f"资产代码「{raw}」格式无效，请输入 6 位 A 股、场内 ETF 或场外基金代码（如 600519、510300、110011）")

    if explicit_index or (digits in BENCHMARK_INDEX_CODES and lower.startswith(("idx", "index", "sh000", "sz399"))):
        return digits, "index"
    if explicit_fund or digits in KNOWN_FUND_NAMES:
        return digits, "fund"

    # 519xxx 属于老牌场外公募基金号段（如 519674），必须优先于 51xxxx ETF 判定
    if digits.startswith("519"):
        return digits, "fund"
    if digits.startswith(("51", "56", "58", "15", "50")):
        return digits, "etf"
    if digits.startswith("16"):
        return digits, "etf"  # 16xxxx LOF/基金在抓取层支持回退到场外基金接口
    if digits.startswith(("60", "68", "00", "30")):
        return digits, "stock"
    if digits.startswith(_OTC_FUND_PREFIXES):
        return digits, "fund"

    raise ValueError(f"暂不支持的资产代码「{digits}」，当前支持沪深 A 股、场内 ETF 及场外公募基金")


def _to_sina_symbol(code: str, asset_type: str) -> str:
    if asset_type == "index":
        return f"sz{code}" if code.startswith("399") else f"sh{code}"
    if asset_type == "etf":
        return f"sz{code}" if code.startswith(("15", "16")) else f"sh{code}"
    return f"sh{code}" if code.startswith(("6", "9")) else f"sz{code}"


def resolve_asset_name(code: str, asset_type: str = "stock") -> str:
    """优先从本地 stocks 表查名称，其次从内置常见资产名表获取。"""
    if asset_type == "index":
        return KNOWN_ASSET_NAMES.get(code, f"指数 {code}")
    if asset_type == "fund":
        return KNOWN_ASSET_NAMES.get(code, f"基金 {code}")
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
    split_before = [1.0] * len(closes)

    for i in range(1, len(closes)):
        prev_c, curr_c = closes[i - 1], closes[i]
        if prev_c <= 0 or curr_c <= 0:
            continue
        ratio = prev_c / curr_c
        if ratio >= 1.6:
            n = round(ratio)
            if n >= 2 and abs(ratio - n) / n <= 0.25:
                split_before[i] = 1.0 / n
        elif (1.0 / ratio) >= 1.6:
            n = round(1.0 / ratio)
            if n >= 2 and abs((1.0 / ratio) - n) / n <= 0.25:
                split_before[i] = float(n)

    cum = 1.0
    adjusted: list[float] = [0.0] * len(closes)
    for i in range(len(closes) - 1, -1, -1):
        adjusted[i] = round(closes[i] * cum, 6)
        cum *= split_before[i]

    return [{"trade_date": d, "close": c} for d, c in zip(dates, adjusted)]


def _df_to_rows(df: pd.DataFrame) -> list[dict[str, Any]]:
    if df is None or df.empty:
        return []
    date_col = next((c for c in ("date", "日期", "净值日期") if c in df.columns), df.columns[0])
    close_col = next((c for c in ("close", "收盘", "累计净值", "单位净值") if c in df.columns), None)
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


def _fetch_fund_bars(code: str) -> list[dict[str, Any]]:
    with direct_network_if_configured():
        df = ak.fund_open_fund_info_em(symbol=code, indicator="累计净值走势")
        return _df_to_rows(df)


def _fetch_remote_bars_locked(code: str, asset_type: str) -> list[dict[str, Any]]:
    """在 `_SINA_FETCH_LOCK` 串行锁内执行远端抓取，防止 V8 并发崩溃与重复请求。"""
    if asset_type == "fund":
        return _fetch_fund_bars(code)

    sina_sym = _to_sina_symbol(code, asset_type)
    today_str = datetime.now().strftime("%Y%m%d")

    with direct_network_if_configured():
        if asset_type == "index":
            df = ak.index_zh_daily_sina(symbol=sina_sym)
            return _df_to_rows(df)
        if asset_type == "etf":
            try:
                df = ak.fund_etf_hist_sina(symbol=sina_sym)
                rows = _df_to_rows(df)
                if rows:
                    return adjust_etf_splits(rows)
            except Exception:
                if not code.startswith("16"):
                    raise
            if code.startswith("16"):
                return _fetch_fund_bars(code)
            return []
        try:
            df = ak.stock_zh_a_hist_sina(
                symbol=sina_sym,
                start_date="20150101",
                end_date=today_str,
                adjust="qfq",
            )
            rows = _df_to_rows(df)
            if rows:
                return rows
        except Exception:
            if not code.startswith("00"):
                raise
        if code.startswith("00"):
            return _fetch_fund_bars(code)
        return []


def _fetch_remote_bars(code: str, asset_type: str) -> list[dict[str, Any]]:
    with _SINA_FETCH_LOCK:
        return _fetch_remote_bars_locked(code, asset_type)


def _refresh_in_background(cache_key: str, code: str, asset_type: str) -> None:
    """过期缓存后台静默刷新（同一资产同一时刻只允许一个后台任务）。"""
    with _REFRESH_GUARD:
        if cache_key in _REFRESHING_KEYS:
            return
        _REFRESHING_KEYS.add(cache_key)

    def _worker() -> None:
        try:
            rows = _fetch_remote_bars(code, asset_type)
            if rows:
                save_cached_asset_bars(cache_key, rows)
                with _MEM_LOCK:
                    _MEM_CACHE[cache_key] = (time.time(), rows)
        except Exception:
            pass
        finally:
            with _REFRESH_GUARD:
                _REFRESHING_KEYS.discard(cache_key)

    threading.Thread(target=_worker, daemon=True, name=f"refresh-{cache_key}").start()


def fetch_asset_history(
    raw_code: str,
    prefer_index: bool = False,
    min_start_date: str = "2015-01-01",
    ttl_sec: int = CACHE_TTL_SEC,
) -> dict[str, Any]:
    """获取单只资产全历史前复权收盘价/累计净值序列。

    - 命中新鲜缓存：毫秒级直接返回；
    - 命中过期 SQLite 缓存：立即返回旧快照并在后台单飞线程静默更新（Stale-While-Revalidate）；
    - 首次未知资产：在 `_SINA_FETCH_LOCK` 串行锁下安全拉取并双检去重。
    """
    code, asset_type = parse_asset_code(raw_code, prefer_index=prefer_index)
    cache_key = f"{asset_type}:{code}"
    name = resolve_asset_name(code, asset_type)

    # 1. 进程内 TTL 缓存
    with _MEM_LOCK:
        hit = _MEM_CACHE.get(cache_key)
        if hit and (time.time() - hit[0]) < ttl_sec and hit[1]:
            return {"code": code, "asset_type": asset_type, "name": name, "bars": hit[1]}

    # 2. SQLite 缓存（支持 Stale-While-Revalidate，避免过期后并发撞车）
    cached_rows, is_stale = get_cached_asset_bars_with_meta(cache_key, max_age_sec=ttl_sec)
    if cached_rows and len(cached_rows) >= 20:
        with _MEM_LOCK:
            _MEM_CACHE[cache_key] = (time.time(), cached_rows)
        if is_stale:
            _refresh_in_background(cache_key, code, asset_type)
        return {"code": code, "asset_type": asset_type, "name": name, "bars": cached_rows}

    # 3. 本地股票表兜底（覆盖区间满足时直接用）
    if asset_type == "stock":
        local_rows = _fetch_from_local_stocks(code, min_start_date)
        if local_rows and len(local_rows) >= 200:
            save_cached_asset_bars(cache_key, local_rows)
            with _MEM_LOCK:
                _MEM_CACHE[cache_key] = (time.time(), local_rows)
            return {"code": code, "asset_type": asset_type, "name": name, "bars": local_rows}

    # 4. 远端首次抓取（全局串行锁 + 双检内存缓存，防 V8 并发崩溃与重复拉取）
    try:
        with _SINA_FETCH_LOCK:
            with _MEM_LOCK:
                hit2 = _MEM_CACHE.get(cache_key)
                if hit2 and (time.time() - hit2[0]) < ttl_sec and hit2[1]:
                    return {"code": code, "asset_type": asset_type, "name": name, "bars": hit2[1]}
            rows = _fetch_remote_bars_locked(code, asset_type)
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
    """拉取并按日期对齐多个资产及基准的收盘价/净值矩阵。"""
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
