"""A 股交易日历与市场状态判断（北京时间 UTC+8，零网络依赖）。"""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from typing import Any

BEIJING_TZ = timezone(timedelta(hours=8))
WEEKDAY_CN = ("周一", "周二", "周三", "周四", "周五", "周六", "周日")

# 中国证监会/交易所公告的 A 股法定节假日（仅列周一~周五休市日；周六日由 weekday>=5 自动判定，
# 调休补班的周六日 A 股同样休市）
ASHARE_HOLIDAYS: dict[str, str] = {
    # 2025
    "2025-01-01": "元旦",
    "2025-01-28": "春节",
    "2025-01-29": "春节",
    "2025-01-30": "春节",
    "2025-01-31": "春节",
    "2025-02-03": "春节",
    "2025-02-04": "春节",
    "2025-04-04": "清明节",
    "2025-05-01": "劳动节",
    "2025-05-02": "劳动节",
    "2025-05-05": "劳动节",
    "2025-06-02": "端午节",
    "2025-10-01": "国庆节",
    "2025-10-02": "国庆节",
    "2025-10-03": "国庆节",
    "2025-10-06": "中秋节",
    "2025-10-07": "国庆节",
    "2025-10-08": "国庆节",
    # 2026
    "2026-01-01": "元旦",
    "2026-01-02": "元旦",
    "2026-02-16": "春节",
    "2026-02-17": "春节",
    "2026-02-18": "春节",
    "2026-02-19": "春节",
    "2026-02-20": "春节",
    "2026-02-23": "春节",
    "2026-04-06": "清明节",
    "2026-05-01": "劳动节",
    "2026-05-04": "劳动节",
    "2026-05-05": "劳动节",
    "2026-06-19": "端午节",
    "2026-09-25": "中秋节",
    "2026-10-01": "国庆节",
    "2026-10-02": "国庆节",
    "2026-10-05": "国庆节",
    "2026-10-06": "国庆节",
    "2026-10-07": "国庆节",
    # 2027
    "2027-01-01": "元旦",
    "2027-02-05": "春节",
    "2027-02-08": "春节",
    "2027-02-09": "春节",
    "2027-02-10": "春节",
    "2027-02-11": "春节",
    "2027-04-05": "清明节",
    "2027-05-03": "劳动节",
    "2027-05-04": "劳动节",
    "2027-05-05": "劳动节",
    "2027-06-09": "端午节",
    "2027-09-15": "中秋节",
    "2027-10-01": "国庆节",
    "2027-10-04": "国庆节",
    "2027-10-05": "国庆节",
    "2027-10-06": "国庆节",
    "2027-10-07": "国庆节",
}


def beijing_now(now_dt: datetime | None = None) -> datetime:
    """返回北京时间（UTC+8）。"""
    if now_dt is None:
        return datetime.now(BEIJING_TZ)
    if now_dt.tzinfo is None:
        return now_dt.replace(tzinfo=BEIJING_TZ)
    return now_dt.astimezone(BEIJING_TZ)


def holiday_name(d: date) -> str | None:
    """若日期属于法定节假日休市日，返回节日名；否则返回 None。"""
    return ASHARE_HOLIDAYS.get(d.isoformat())


def is_trading_day(d: date) -> bool:
    """A 股是否开盘：非周末且非法定节假日。"""
    return d.weekday() < 5 and holiday_name(d) is None


def prev_trading_day(d: date) -> date:
    """严格早于 d 的最近一个 A 股交易日。"""
    cur = d - timedelta(days=1)
    while not is_trading_day(cur):
        cur -= timedelta(days=1)
    return cur


def next_trading_day(d: date) -> date:
    """严格晚于 d 的最近一个 A 股交易日。"""
    cur = d + timedelta(days=1)
    while not is_trading_day(cur):
        cur += timedelta(days=1)
    return cur


def latest_expected_close_date(now_dt: datetime | None = None) -> date:
    """给定时间点应当已具备收盘数据的最近交易日（工作日 15:15 后计入当日）。"""
    now = beijing_now(now_dt)
    today = now.date()
    hhmm = now.hour * 60 + now.minute
    if is_trading_day(today) and hhmm >= 15 * 60 + 15:
        return today
    return prev_trading_day(today)


def describe_market_status(
    snapshot_date: str | None,
    prev_date: str | None,
    now_dt: datetime | None = None,
    stale_stock_count: int = 0,
    total_stock_count: int = 0,
) -> dict[str, Any]:
    """生成前端与 API 使用的开休市状态与数据新鲜度诊断信息。"""
    now = beijing_now(now_dt)
    today = now.date()
    today_iso = today.isoformat()
    wd_cn = WEEKDAY_CN[today.weekday()]
    hol = holiday_name(today)
    is_td = is_trading_day(today)
    expected_close = latest_expected_close_date(now)
    expected_close_iso = expected_close.isoformat()
    next_td_iso = next_trading_day(today).isoformat()

    hhmm = now.hour * 60 + now.minute
    is_market_open = is_td and ((570 <= hhmm <= 690) or (780 <= hhmm <= 900))
    is_pre_open = is_td and hhmm < 570
    is_midday_or_trading = is_td and 570 <= hhmm < 915

    snap = str(snapshot_date)[:10] if snapshot_date else ""
    prev = str(prev_date)[:10] if prev_date else ""
    cmp_txt = f"{snap} vs {prev}" if (snap and prev) else (snap or "暂无快照")

    has_snapshot_lag = bool(snap and snap < expected_close_iso) or not snap
    snapshot_is_latest = bool(snap and snap >= expected_close_iso and stale_stock_count == 0)

    if not is_td:
        closure_tag = hol or wd_cn
        closed_reason = f"今日（{today_iso} {wd_cn}）为{hol}休市" if hol else f"今日（{today_iso} {wd_cn}）周末休市"
        if not snap:
            status_code = "holiday" if hol else "weekend"
            tone = "amber"
            badge = f"休市 · {closure_tag}"
            headline = f"{closed_reason}，当前尚无估值快照；下一交易日为 {next_td_iso}。"
        elif snap < expected_close_iso:
            status_code = "data_lag"
            tone = "amber"
            badge = "休市 · 数据滞后"
            headline = (
                f"{closed_reason}（下一交易日 {next_td_iso}）；但当前全池最新快照仅到 {snap}，"
                f"滞后于最近收盘日 {expected_close_iso}，下方对比（{cmp_txt}）非最新交易日数据。"
            )
        elif stale_stock_count > 0:
            status_code = "data_lag"
            tone = "amber"
            badge = f"休市 · {stale_stock_count} 只滞后"
            denom = total_stock_count or stale_stock_count
            headline = (
                f"{closed_reason}（下一交易日 {next_td_iso}），下方展示最近交易日对比（{cmp_txt}）；"
                f"其中 {stale_stock_count}/{denom} 只标的日线早于 {snap}（停牌或未同步）。"
            )
        else:
            status_code = "holiday" if hol else "weekend"
            tone = "info"
            badge = f"休市 · {closure_tag}"
            headline = (
                f"{closed_reason}，今日不开盘（下一交易日 {next_td_iso}）；"
                f"下方展示最近两个真实交易日（{cmp_txt}）的收盘估值对比。"
            )
    else:
        if is_pre_open:
            phase = "盘前待开盘"
        elif is_market_open:
            phase = "盘中交易时段"
        elif is_midday_or_trading:
            phase = "盘中/待收盘结算"
        else:
            phase = "今日已收盘"

        if has_snapshot_lag:
            status_code = "data_lag"
            tone = "amber"
            badge = "数据滞后"
            headline = (
                f"今日（{today_iso} {wd_cn}）{phase}；最近应已收盘日为 {expected_close_iso}，"
                f"当前库内最新快照仅到 {snap or '空'}，请在「个股雷达」同步全池行情。"
            )
        elif stale_stock_count > 0:
            status_code = "data_lag"
            tone = "amber"
            badge = f"部分滞后 ({stale_stock_count}只)"
            denom = total_stock_count or stale_stock_count
            headline = (
                f"今日（{today_iso} {wd_cn}）{phase}，下方展示 {cmp_txt}；"
                f"其中 {stale_stock_count}/{denom} 只标的日线早于 {snap}（停牌或未同步）。"
            )
        elif is_pre_open:
            status_code = "pre_open"
            tone = "info"
            badge = "盘前 · 展示上日收盘"
            headline = f"今日（{today_iso} {wd_cn}）尚未开盘，下方展示上一已收盘交易日对比（{cmp_txt}）。"
        elif is_midday_or_trading:
            status_code = "trading" if is_market_open else "post_close_pending"
            tone = "info"
            badge = "盘中 · 展示上日收盘"
            headline = (
                f"今日（{today_iso} {wd_cn}）处于{phase}，收盘后日线约于 15:30~17:30 归档；"
                f"当前展示上一已收盘交易日对比（{cmp_txt}）。"
            )
        else:
            status_code = "synced"
            tone = "green"
            badge = "已收盘 · 数据最新"
            headline = f"今日（{today_iso} {wd_cn}）已收盘且全池已同步，下方为今日与上一交易日对比（{cmp_txt}）。"

    return {
        "calendar_date": today_iso,
        "weekday_cn": wd_cn,
        "is_trading_day": is_td,
        "is_market_open": is_market_open,
        "holiday_name": hol,
        "expected_close_date": expected_close_iso,
        "next_trading_day": next_td_iso,
        "snapshot_date": snap or None,
        "prev_date": prev or None,
        "snapshot_is_latest": snapshot_is_latest,
        "stale_stock_count": int(stale_stock_count),
        "status_code": status_code,
        "tone": tone,
        "badge": badge,
        "headline": headline,
    }
