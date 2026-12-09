"""关键词选股：输入一个行业/主题词，自动从最新业绩报表里挑出业绩较好的几只。

链路选择说明：
- 东方财富的板块成分接口（stock_board_industry_cons_em）依赖 push2 行情服务器，
  该服务器对同一 IP 有较强限流，实测在本机经常直接连不上；
- 而「业绩报表」接口（stock_yjbb_em）走的是 datacenter，稳定且一次能取全市场 5800+ 只，
  自带 净资产收益率 / 净利润同比 / 营收同比 / 毛利率 / 所处行业 五个字段，
  正好是"业绩好不好"需要的全部维度。
因此选股只依赖业绩报表，估值交给后续的估值引擎，保证在限流环境下也能用。
"""

from __future__ import annotations

import math
import re
import threading
import time
from datetime import date
from typing import Any

# 业绩质量打分权重（经验值：ROE 看盈利能力，增速看趋势，营收规模做稳健性代理）
W_ROE = 1.6
W_PROFIT_YOY = 0.15
W_REV_YOY = 0.10
W_GROSS = 0.06
W_SCALE = 8.0  # 营收规模（对数）权重：大公司业绩更可验证，避免只靠一次低基数暴增夺冠

# 只保留沪深主板/创业板/科创板，排除北交所与 B 股（流动性与数据口径差异大）
_ALLOWED_PREFIX = ("60", "00", "30", "68")

_CACHE_TTL = 1800  # 业绩报表全市场拉一次约 3~5 秒，缓存 30 分钟
_SNAPSHOT_MAX_AGE = 18 * 3600  # 磁盘快照 18 小时内视为新鲜；超过则先返回旧的、后台再刷新
_cache: dict[str, tuple[float, Any]] = {}
_lock = threading.Lock()


CYCLICAL_WORDS = (
    "煤炭", "钢铁", "有色", "贵金属", "黄金", "白银", "稀土", "小金属", "石油", "石化", "化工",
    "化学", "电力", "公用", "燃气", "银行", "保险", "证券", "航运", "港口", "机场", "高速",
    "建材", "水泥", "玻璃", "农牧", "养殖", "种植", "造纸", "房地产", "建筑", "机械", "汽车",
)
GROWTH_WORDS = (
    "半导体", "芯片", "集成电路", "软件", "计算机", "人工智能", "算力", "光模块", "通信设备",
    "创新药", "生物", "疫苗", "医疗", "军工", "航天", "机器人", "自动化", "电子", "消费电子",
    "云计算", "数据", "游戏", "传媒",
)


def _clip(v: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, v))


def infer_template(keyword: str, industry: str = "") -> str:
    """按关键词/行业名推断合适的估值模板。"""
    text = f"{keyword}{industry}"
    for w in GROWTH_WORDS:
        if w in text:
            return "growth_peg_ps"
    for w in CYCLICAL_WORDS:
        if w in text:
            return "cyclical_pb_roe"
    return "manufacturing_pe_dcf"


def latest_report_period(today: date | None = None) -> str:
    """推导最近一个可用的报告期（YYYYMMDD）。财报披露有滞后，这里按月份近似。"""
    d = today or date.today()
    y, m = d.year, d.month
    if m >= 11:
        return f"{y}0930"
    if m >= 9:
        return f"{y}0630"
    if m >= 5:
        return f"{y}0331"
    if m >= 3:
        return f"{y - 1}1231"
    return f"{y - 1}1231"


def _period_fallbacks(period: str) -> list[str]:
    """从目标报告期往前退，防止某季度报表尚未齐全。"""
    out = [period]
    y = int(period[:4])
    seq = ["1231", "0930", "0630", "0331"]
    cur = period[4:]
    idx = seq.index(cur) if cur in seq else 0
    for step in range(1, 4):
        j = idx + step
        yy = y - (1 if j >= len(seq) else 0)
        out.append(f"{yy}{seq[j % len(seq)]}")
    return out


def _fetch_report(period: str) -> Any:
    """拉全市场业绩报表，带 30 分钟缓存。返回 DataFrame（失败返回 None）。"""
    now = time.time()
    with _lock:
        hit = _cache.get(period)
        if hit and now - hit[0] < _CACHE_TTL:
            return hit[1]
    try:
        import akshare as ak

        df = ak.stock_yjbb_em(date=period)
    except Exception:
        return None
    if df is None or df.empty:
        return None
    with _lock:
        _cache[period] = (now, df, period)
    return df


def load_report(period: str | None = None) -> tuple[Any, str]:
    """取一份可用的业绩报表，返回 (df, 实际报告期)。

    取值顺序（毫秒级优先，网络永远排最后）：
    1. 进程内内存缓存（30 分钟）；
    2. 磁盘快照 gzip JSON —— 云端容器里这是唯一快路径，随镜像分发；
    3. 都没命中才联网拉，并顺手写快照。

    快照过期不清空、只在后台刷新：东财抖动或云端限流时页面依然可用，
    只是看到的是最近一次成功的数据，前端会标注报表期。
    """
    from app.fetchers import report_snapshot

    want = period or latest_report_period()
    now = time.time()

    # 1) 内存
    with _lock:
        hit = _cache.get(want)
        if hit and now - hit[0] < _CACHE_TTL:
            return hit[1], hit[2] if len(hit) > 2 else want

    # 2) 磁盘快照
    snap_df, snap_period, snap_age = report_snapshot.load()
    if snap_df is not None and (period is None or snap_period == period):
        with _lock:
            _cache[want] = (now, snap_df, snap_period)
        if snap_age > _SNAPSHOT_MAX_AGE:
            # 陈旧但可用：先给数据，后台悄悄换成新的
            report_snapshot.refresh_async()
        return snap_df, snap_period

    # 3) 联网
    for p in _period_fallbacks(want):
        df = _fetch_report(p)
        if df is not None:
            report_snapshot.save(df, p)
            return df, p
    return None, ""


def _is_normal_symbol(code: str) -> bool:
    return isinstance(code, str) and len(code) == 6 and code[:2] in _ALLOWED_PREFIX


def match_industries(df: Any, keyword: str) -> list[str]:
    """报表行业字段里包含关键词的全部行业名。"""
    if df is None or "所处行业" not in df.columns:
        return []
    words = [w for w in df["所处行业"].dropna().unique() if keyword and keyword in str(w)]
    return sorted(words)


def _score_row(row: Any) -> float | None:
    """业绩质量原始分。

    几个刻意的压制（都是实盘踩过的坑）：
    - ROE 超过 100% 多半是净资产极薄或一次性收益，PB 会高到没法估值，乘 0.4 降权；
    - 净利润同比动辄几万个百分点是低基数幻觉，先裁到 120，再对 >500 的额外乘 0.6；
    - 营收规模做对数变换，让"业绩好且体量大"的公司排在"小盘一次性暴增"前面。
    """
    try:
        roe = float(row.get("净资产收益率"))
        profit_yoy = float(row.get("净利润-同比增长"))
        rev_yoy = float(row.get("营业总收入-同比增长"))
        gross = float(row.get("销售毛利率"))
        revenue = float(row.get("营业总收入-营业总收入"))
    except (TypeError, ValueError):
        return None
    if roe != roe or roe <= 0:  # NaN 或亏损
        return None
    profit_yoy = 0.0 if profit_yoy != profit_yoy else profit_yoy
    rev_yoy = 0.0 if rev_yoy != rev_yoy else rev_yoy
    gross = 0.0 if gross != gross else gross
    revenue = 0.0 if revenue != revenue or revenue <= 0 else revenue

    roe_eff = _clip(roe, 0, 45)
    if roe > 100:
        roe_eff *= 0.4
    elif roe > 60:
        roe_eff *= 0.7

    yoy_eff = _clip(profit_yoy, -50, 120)
    if profit_yoy > 500:
        yoy_eff *= 0.6

    scale = math.log10(max(revenue, 1e8)) - 8.0  # 1亿 -> 0，100亿 -> 2，1000亿 -> 3
    return round(
        roe_eff * W_ROE
        + yoy_eff * W_PROFIT_YOY
        + _clip(rev_yoy, -30, 80) * W_REV_YOY
        + _clip(gross, -10, 70) * W_GROSS
        + max(0.0, scale) * W_SCALE,
        2,
    )


def screen_by_keyword(keyword: str, pick: int = 6, period: str | None = None) -> dict[str, Any]:
    """核心函数：按关键词选出业绩较好的 pick 只。

    返回 {ok, keyword, period, industries, candidates(全部合格), picked(前 pick), message}
    """
    kw = (keyword or "").strip()
    if not kw:
        return {"ok": False, "keyword": kw, "period": "", "industries": [], "candidates": [], "picked": [],
                "message": "请先输入板块关键词，例如 贵金属、半导体、储能"}

    df, used_period = load_report(period)
    if df is None:
        return {"ok": False, "keyword": kw, "period": "", "industries": [], "candidates": [], "picked": [],
                "message": "业绩报表接口暂时不可用（可能被限流），请 1~2 分钟后再试"}

    # 1) 先按行业字段精确命中；命中不到再退化为「行业或股票简称包含关键词」
    industries = match_industries(df, kw)
    if industries:
        sub = df[df["所处行业"].isin(industries)]
        match_mode = "行业"
    else:
        mask = df["所处行业"].astype(str).str.contains(kw, na=False) | df["股票简称"].astype(str).str.contains(kw, na=False)
        sub = df[mask]
        match_mode = "行业或简称"

    if sub.empty:
        return {"ok": False, "keyword": kw, "period": used_period, "industries": [], "candidates": [], "picked": [],
                "message": f"没有找到与「{kw}」相关的行业，试试更常见的说法（如 有色、半导体、医药、电网）"}

    # 2) 剔除 ST / 退市 / 非沪深标的 / 亏损
    rows: list[dict[str, Any]] = []
    for _, r in sub.iterrows():
        code = str(r.get("股票代码", "")).strip()
        name = str(r.get("股票简称", "")).strip()
        if not _is_normal_symbol(code):
            continue
        if "ST" in name.upper() or "退" in name:
            continue
        score = _score_row(r)
        if score is None:
            continue
        rows.append({
            "symbol": code,
            "name": name,
            "industry": str(r.get("所处行业", "") or ""),
            "roe": _num(r.get("净资产收益率")),
            "profit_yoy": _num(r.get("净利润-同比增长")),
            "rev_yoy": _num(r.get("营业总收入-同比增长")),
            "gross_margin": _num(r.get("销售毛利率")),
            "eps": _num(r.get("每股收益")),
            "roe_abnormal": bool((_num(r.get("净资产收益率")) or 0) > 60),
            "score": score,
        })

    if not rows:
        return {"ok": False, "keyword": kw, "period": used_period, "industries": industries, "candidates": [],
                "picked": [], "message": f"「{kw}」里符合条件（盈利、非 ST）的股票为空，换个关键词试试"}

    rows.sort(key=lambda x: -x["score"])
    # 归一化到 0~100：第一名 100 分，小白一眼能看懂"谁最好"
    top, bottom = rows[0]["score"], rows[-1]["score"]
    span = top - bottom
    for r in rows:
        r["score_raw"] = r["score"]
        r["score"] = round(100.0 * (r["score"] - bottom) / span, 1) if span > 1e-9 else 100.0
    picked = rows[: max(1, min(pick, len(rows)))]
    return {
        "ok": True,
        "keyword": kw,
        "period": used_period,
        "match_mode": match_mode,
        "industries": industries,
        "candidates": rows,
        "picked": picked,
        "suggested_template": infer_template(kw, industries[0] if industries else ""),
        "suggested_id": make_sector_id(kw),
        "message": f"在「{'、'.join(industries) if industries else kw}」中筛出 {len(rows)} 只合格标的，已按业绩质量排序",
    }


def _num(v: Any) -> float | None:
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return None if f != f else round(f, 2)


# 公开别名：快照模块与脚本要用同一套报告期回退顺序
period_fallbacks = _period_fallbacks


def make_sector_id(keyword: str) -> str:
    """把中文关键词转成一个稳定的英文 ID（拼音依赖太重，这里用短哈希）。"""
    import hashlib

    ascii_part = re.sub(r"[^a-zA-Z0-9]+", "_", keyword).strip("_").lower()
    digest = hashlib.md5(keyword.encode("utf-8")).hexdigest()[:6]
    if ascii_part:
        return f"{ascii_part[:16]}_{digest}"
    return f"sec_{digest}"
