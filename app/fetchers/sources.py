"""插件化资讯/研报/招中标数据源。

设计要点（对应财联社电报窗口短、非交易日命中率为 0 的问题）：
1. 每个源是一个独立 SourceSpec：可单独开/关、独立窗口、独立健康度统计；
2. 抓到的条目先进「新闻池」（未命中赛道的也留档），后续新增赛道可回补匹配；
3. 长尾源（研报、全市场公告、财经早餐）按需开启，成本可预算；
4. 每轮写入 source_stats，前端能看到哪个源在空转、连续失败还是样本稀疏。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Callable

import akshare as ak

from app.config import CONFIG
from app.db import (
    get_conn,
    list_stocks,
    list_unmatched_events,
    now_iso,
    update_event_sector,
    upsert_source_stat,
)
from app.fetchers.common import make_content_hash, normalize_symbol

POOL_WATCH_KEYWORDS = (
    "中标",
    "中选",
    "订单",
    "合同",
    "采购",
    "招标",
    "涨价",
    "提价",
    "降价",
    "扩产",
    "扩能",
    "停产",
    "复产",
    "产能",
    "出口",
    "关税",
    "获批",
    "业绩预告",
    "业绩快报",
    "回购",
    "增持",
    "减持",
    "分红",
    "算力",
    "光模块",
    "储能",
    "固态电池",
    "机器人",
    "集采",
)

BID_KEYWORDS = ("中标", "中选", "成交", "合同", "订单", "采购", "框架协议", "战略合作", "招标")


@dataclass
class SourceSpec:
    key: str
    name: str
    kind: str  # telegraph / news / notice / research / macro
    window_hours: int
    runner: Callable[["SourceContext"], list[dict[str, Any]]]
    slow: bool = False
    note: str = ""


@dataclass
class SourceContext:
    sectors: list[dict[str, Any]]
    symbol_sector: dict[str, str]
    window_hours: int
    backfill_days: int
    research_lookback_days: int
    notice_keywords: tuple[str, ...]

    def within_window(self, pub: str) -> bool:
        if not pub:
            return True
        try:
            ts = datetime.strptime(pub[:19], "%Y-%m-%d %H:%M:%S")
        except ValueError:
            try:
                ts = datetime.strptime(pub[:10], "%Y-%m-%d")
            except ValueError:
                return True
        return ts >= datetime.now() - timedelta(hours=max(self.window_hours, self.backfill_days * 24))


def _item(
    title: str,
    content: str,
    pub: str,
    url: str,
    source: str,
    kind: str,
    symbol: str | None = None,
) -> dict[str, Any]:
    return {
        "title": (title or "").strip(),
        "content": (content or "").strip(),
        "pub": (pub or "").strip(),
        "url": (url or "").strip(),
        "source": source,
        "kind": kind,
        "symbol": symbol,
    }


# ─────────────────────────── 各数据源实现 ───────────────────────────


def _fetch_cls_all(ctx: SourceContext) -> list[dict[str, Any]]:
    df = ak.stock_news_global_cls(symbol="全部")
    items: list[dict[str, Any]] = []
    if df is None or df.empty:
        return items
    for _, r in df.iterrows():
        pub = f"{str(r.get('发布日期', '')).strip()} {str(r.get('发布时间', '')).strip()}".strip()
        items.append(
            _item(str(r.get("标题", "")), str(r.get("内容", "")), pub, "", "财联社电报", "telegraph")
        )
    return items


def _fetch_cls_key(ctx: SourceContext) -> list[dict[str, Any]]:
    df = ak.stock_news_global_cls(symbol="重点")
    items: list[dict[str, Any]] = []
    if df is None or df.empty:
        return items
    for _, r in df.iterrows():
        pub = f"{str(r.get('发布日期', '')).strip()} {str(r.get('发布时间', '')).strip()}".strip()
        items.append(
            _item(str(r.get("标题", "")), str(r.get("内容", "")), pub, "", "财联社重点", "telegraph")
        )
    return items


def _fetch_em(ctx: SourceContext) -> list[dict[str, Any]]:
    df = ak.stock_news_global_em()
    items: list[dict[str, Any]] = []
    if df is None or df.empty:
        return items
    for _, r in df.iterrows():
        items.append(
            _item(
                str(r.get("标题", "")),
                str(r.get("摘要", "")),
                str(r.get("发布时间", "")),
                str(r.get("链接", "")),
                "东财快讯",
                "news",
            )
        )
    return items


def _fetch_ths(ctx: SourceContext) -> list[dict[str, Any]]:
    df = ak.stock_news_global_ths()
    items: list[dict[str, Any]] = []
    if df is None or df.empty:
        return items
    for _, r in df.iterrows():
        items.append(
            _item(
                str(r.get("标题", "")),
                str(r.get("内容", "")),
                str(r.get("发布时间", "")),
                str(r.get("链接", "")),
                "同花顺要闻",
                "news",
            )
        )
    return items


def _fetch_sina(ctx: SourceContext) -> list[dict[str, Any]]:
    df = ak.stock_news_global_sina()
    items: list[dict[str, Any]] = []
    if df is None or df.empty:
        return items
    for _, r in df.iterrows():
        items.append(
            _item(
                str(r.get("时间", "") or r.get("发布时间", "")),
                str(r.get("内容", "") or r.get("摘要", "")),
                str(r.get("时间", "") or r.get("发布时间", "")),
                str(r.get("链接", "")),
                "新浪财经",
                "news",
            )
        )
    return items


def _fetch_cjzc(ctx: SourceContext) -> list[dict[str, Any]]:
    """财经早餐：每天固定更新，专门解决非交易日宏观消息命中率为 0 的问题。"""
    df = ak.stock_news_cjzc_em()
    items: list[dict[str, Any]] = []
    if df is None or df.empty:
        return items
    for _, r in df.iterrows():
        items.append(
            _item(
                str(r.get("标题", "财经早餐")),
                str(r.get("摘要", "") or r.get("内容", "")),
                str(r.get("发布时间", "")),
                str(r.get("链接", "")),
                "财经早餐",
                "macro",
            )
        )
    return items


def _fetch_notices(ctx: SourceContext) -> list[dict[str, Any]]:
    """全市场公告中的招中标/订单/合同类，覆盖事件驱动信号（此前完全缺失）。"""
    items: list[dict[str, Any]] = []
    for offset in range(0, min(ctx.backfill_days, 3)):
        date_str = (datetime.now() - timedelta(days=offset)).strftime("%Y%m%d")
        try:
            df = ak.stock_notice_report(symbol="全部", date=date_str)
        except Exception:
            continue
        if df is None or df.empty:
            continue
        for _, r in df.iterrows():
            title = str(r.get("公告标题", "")).strip()
            if not title:
                continue
            if not any(kw in title for kw in ctx.notice_keywords):
                continue
            sym = normalize_symbol(str(r.get("代码", "")).strip())
            items.append(
                _item(
                    title,
                    str(r.get("公告类型", "")),
                    str(r.get("公告日期", ""))[:10] + " 09:00:00",
                    str(r.get("网址", "")),
                    "巨潮公告池",
                    "notice",
                    symbol=sym or None,
                )
            )
    return items


def _fetch_research(ctx: SourceContext) -> list[dict[str, Any]]:
    """个股研报：补充行业逻辑与目标价共识（按监控标的轮询，成本可控）。"""
    items: list[dict[str, Any]] = []
    cutoff = (datetime.now() - timedelta(days=ctx.research_lookback_days)).strftime("%Y-%m-%d")
    symbols = list(ctx.symbol_sector.keys())[:30]
    for sym in symbols:
        try:
            df = ak.stock_research_report_em(symbol=sym)
        except Exception:
            continue
        if df is None or df.empty:
            continue
        for _, r in df.head(6).iterrows():
            date_str = str(r.get("报告日期", ""))[:10]
            if date_str and date_str < cutoff:
                continue
            name = str(r.get("报告名称", "")).strip()
            org = str(r.get("机构", "")).strip()
            if not name:
                continue
            items.append(
                _item(
                    f"研报｜{org or '机构'}｜{name}",
                    f"评级: {r.get('东财评级', '')}；行业: {r.get('行业', '')}",
                    f"{date_str} 08:00:00",
                    "",
                    "东财研报",
                    "research",
                    symbol=sym,
                )
            )
    return items


SOURCE_REGISTRY: tuple[SourceSpec, ...] = (
    SourceSpec("cls_all", "财联社电报(全部)", "telegraph", 24, _fetch_cls_all, note="只返回最新约20条，非交易日易空转"),
    SourceSpec("cls_key", "财联社电报(重点)", "telegraph", 24, _fetch_cls_key, note="重点电报，条数更少但信息密度高"),
    SourceSpec("em", "东财快讯", "news", 72, _fetch_em, note="约200条快讯，主力资讯源"),
    SourceSpec("ths", "同花顺要闻", "news", 72, _fetch_ths),
    SourceSpec("sina", "新浪财经", "news", 72, _fetch_sina),
    SourceSpec("cjzc", "财经早餐", "macro", 48, _fetch_cjzc, slow=True, note="每日固定更新，兜底非交易日"),
    SourceSpec("notice", "巨潮公告池(招中标/订单)", "notice", 72, _fetch_notices, slow=True, note="全市场公告关键词过滤，补事件驱动"),
    SourceSpec("research", "东财个股研报", "research", 480, _fetch_research, slow=True, note="按监控标的轮询，回看14天"),
)


def _sector_match(blob: str, sectors: list[dict[str, Any]]) -> list[str]:
    hits = []
    for s in sectors:
        kws = [k for k in (s.get("keywords") or []) if k]
        if not kws:
            kws = [s.get("name", ""), s["id"]]
        if any(kw and kw in blob for kw in kws):
            hits.append(s["id"])
    return hits


def _is_pool_worthy(blob: str) -> bool:
    return any(kw in blob for kw in POOL_WATCH_KEYWORDS)


def _insert_pool_rows(rows: list[dict[str, Any]]) -> int:
    if not rows:
        return 0
    inserted = 0
    ts = now_iso()
    with get_conn() as conn:
        for ev in rows:
            cur = conn.execute(
                """
                INSERT OR IGNORE INTO public_events (
                    symbol, sector_id, event_type, title, published_at, source, url,
                    content_snippet, content_hash, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    ev.get("symbol"),
                    ev.get("sector_id"),
                    ev["event_type"],
                    ev["title"][:200],
                    ev["published_at"],
                    ev["source"],
                    ev.get("url", ""),
                    ev.get("content_snippet", "")[:800],
                    ev["content_hash"],
                    ts,
                ),
            )
            if cur.rowcount > 0:
                inserted += 1
    return inserted


def run_news_sources(sectors: list[dict[str, Any]], include_slow: bool | None = None) -> dict[str, Any]:
    """执行全部已启用数据源，落库并写健康度。返回汇总统计。"""
    from app.fetchers.common import direct_network_if_configured

    if include_slow is None:
        include_slow = CONFIG.enable_slow_sources
    stock_rows = list_stocks(include_filtered=True)
    symbol_sector = {r["symbol"]: r["sector_id"] for r in stock_rows}
    ctx = SourceContext(
        sectors=sectors,
        symbol_sector=symbol_sector,
        window_hours=CONFIG.news_window_hours,
        backfill_days=CONFIG.news_backfill_days,
        research_lookback_days=CONFIG.research_lookback_days,
        notice_keywords=tuple(k.strip() for k in CONFIG.notice_keyword_filters.split(",") if k.strip()),
    )

    total_fetched = 0
    total_matched = 0
    total_inserted = 0
    per_source: list[dict[str, Any]] = []

    for spec in SOURCE_REGISTRY:
        if spec.slow and not include_slow:
            per_source.append({"key": spec.key, "name": spec.name, "skipped": True, "fetched": 0, "matched": 0})
            continue
        ok = True
        error = ""
        raw: list[dict[str, Any]] = []
        try:
            with direct_network_if_configured():
                raw = spec.runner(ctx) or []
        except Exception as exc:  # 单源失败不影响其他源
            ok = False
            error = f"{type(exc).__name__}: {exc}"
            raw = []

        rows: list[dict[str, Any]] = []
        matched = 0
        for it in raw:
            title = it["title"] or it["content"][:60]
            blob = f"{it['title']} {it['content']}"
            if not blob.strip():
                continue
            if not ctx.within_window(it["pub"]):
                continue
            symbol = it.get("symbol")
            matched_sectors = _sector_match(blob, sectors)
            if symbol and symbol in symbol_sector and symbol_sector[symbol] not in matched_sectors:
                matched_sectors.append(symbol_sector[symbol])
            if not matched_sectors:
                # 未命中赛道但含行业信号词 → 进新闻池，等新赛道回补匹配
                if _is_pool_worthy(blob):
                    rows.append(
                        {
                            "symbol": symbol,
                            "sector_id": None,
                            "event_type": "industry_news_pool",
                            "title": title,
                            "published_at": (it["pub"] or now_iso())[:19],
                            "source": it["source"],
                            "url": it["url"],
                            "content_snippet": it["content"][:600],
                            "content_hash": make_content_hash(f"pool{spec.key}", title[:80], it["pub"][:10]),
                        }
                    )
                continue
            matched += len(matched_sectors)
            for sec_id in matched_sectors:
                rows.append(
                    {
                        "symbol": symbol,
                        "sector_id": sec_id,
                        "event_type": "industry_news" if spec.kind != "notice" else "announcement",
                        "title": title,
                        "published_at": (it["pub"] or now_iso())[:19],
                        "source": it["source"],
                        "url": it["url"],
                        "content_snippet": it["content"][:600],
                        "content_hash": make_content_hash(f"news{spec.key}", sec_id, title[:80], it["pub"][:10]),
                    }
                )

        inserted = _insert_pool_rows(rows)
        total_fetched += len(raw)
        total_matched += matched
        total_inserted += inserted
        upsert_source_stat(
            key=spec.key,
            name=spec.name,
            kind=spec.kind,
            window_hours=spec.window_hours,
            fetched=len(raw),
            matched=matched,
            ok=ok,
            error=error,
        )
        per_source.append(
            {
                "key": spec.key,
                "name": spec.name,
                "kind": spec.kind,
                "fetched": len(raw),
                "matched": matched,
                "inserted": inserted,
                "error": error,
                "note": spec.note,
            }
        )

    return {
        "fetched": total_fetched,
        "matched": total_matched,
        "inserted": total_inserted,
        "sources": per_source,
        "ran_at": now_iso(),
    }


def rematch_news_pool(sectors: list[dict[str, Any]], days: int = 30) -> int:
    """把新闻池里此前未归属行业的条目，用最新的赛道关键词重跑匹配。"""
    if not sectors:
        return 0
    pool = list_unmatched_events(days=days)
    updated = 0
    for ev in pool:
        blob = f"{ev.get('title', '')} {ev.get('content') or ev.get('content_snippet') or ''}"
        hits = _sector_match(blob, sectors)
        if not hits:
            continue
        update_event_sector(int(ev["id"]), hits[0])
        if len(hits) > 1:
            for extra in hits[1:]:
                _insert_pool_rows(
                    [
                        {
                            "symbol": ev.get("symbol"),
                            "sector_id": extra,
                            "event_type": "industry_news",
                            "title": ev.get("title", ""),
                            "published_at": ev.get("published_at") or now_iso(),
                            "source": ev.get("source", "新闻池回补"),
                            "url": "",
                            "content_snippet": (ev.get("content_snippet") or "")[:400],
                            "content_hash": make_content_hash("rematch", extra, ev.get("title", "")[:80], str(ev.get("id"))),
                        }
                    ]
                )
        updated += 1
    return updated


def source_health_report() -> dict[str, Any]:
    """数据源健康汇总：区分「正常」「样本稀疏」「连续失败」，供前端与日志使用。"""
    from app.db import list_source_stats

    stats = list_source_stats()
    by_kind: dict[str, list[dict[str, Any]]] = {}
    for s in stats:
        by_kind.setdefault(s["kind"], []).append(s)
    telegraph = [s for s in stats if s["kind"] == "telegraph"]
    telegraph_ok = any((s.get("last_count") or 0) > 0 for s in telegraph)
    return {
        "sources": stats,
        "by_kind": by_kind,
        "telegraph_operable": telegraph_ok,
        "telegraph_note": (
            "财联社电报仅返回最新约20条，非交易日与早盘前易为空；已由财经早餐/公告池兜底"
            if telegraph_ok
            else "电报源当前全部无数据（可能是非交易日或接口限流），依赖新闻池与公告源兜底"
        ),
        "sparse_sources": [s["key"] for s in stats if s.get("status") == "sparse"],
        "failed_sources": [s["key"] for s in stats if s.get("status") == "error"],
    }
