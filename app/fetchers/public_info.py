"""公开信息采集层：巨潮法定公告(+PDF全文抽取) + 互动易/e互动 + 机构调研 + 多源行业资讯。"""

from __future__ import annotations

import json
import re
from datetime import datetime, timedelta
from io import BytesIO
from typing import Any
from urllib.parse import parse_qs, urlparse

import akshare as ak
import httpx
from pypdf import PdfReader

from app.config import CONFIG
from app.db import get_conn, now_iso
from app.fetchers.common import direct_network_if_configured, make_content_hash, normalize_symbol

IMPORTANT_ANNOUNCEMENT_KEYWORDS = (
    "年度报告",
    "半年度报告",
    "季度报告",
    "业绩预告",
    "业绩快报",
    "重大合同",
    "中标",
    "增持",
    "减持",
    "回购",
    "分红",
    "权益分派",
    "问询函",
    "关注函",
    "收购",
    "定增",
    "股权激励",
    "订单",
    "投资",
)

CORE_PDF_REPORT_KEYWORDS = ("年度报告", "半年度报告", "季度报告", "业绩预告", "业绩快报", "重大合同", "中标")
PDF_SECTION_HINTS = (
    "主要会计数据",
    "主要财务指标",
    "管理层讨论与分析",
    "经营情况讨论与分析",
    "主营业务分析",
    "核心竞争力",
    "未来发展的展望",
    "风险因素",
    "可能面对的风险",
    "业绩变动原因",
    "合同主要内容",
)


def _insert_events(events: list[dict[str, Any]]) -> int:
    if not events:
        return 0
    inserted = 0
    ts = now_iso()
    with get_conn() as conn:
        for ev in events:
            cur = conn.execute(
                """
                INSERT OR IGNORE INTO public_events (
                    symbol, sector_id, event_type, title, published_at, source, url,
                    content_snippet, content_hash, created_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    ev.get("symbol"),
                    ev.get("sector_id"),
                    ev["event_type"],
                    ev["title"],
                    ev["published_at"],
                    ev["source"],
                    ev.get("url", ""),
                    ev.get("content_snippet", ""),
                    ev["content_hash"],
                    ts,
                ),
            )
            if cur.rowcount > 0:
                inserted += 1
    return inserted


def fetch_cninfo_announcements(symbol: str, days: int = 45, limit: int = 20) -> list[dict[str, Any]]:
    """抓取巨潮资讯网近 N 天个股法定公告列表。"""
    sym = normalize_symbol(symbol)
    end_dt = datetime.now().strftime("%Y%m%d")
    start_dt = (datetime.now() - timedelta(days=days)).strftime("%Y%m%d")
    events: list[dict[str, Any]] = []

    with direct_network_if_configured():
        df = ak.stock_zh_a_disclosure_report_cninfo(
            symbol=sym, market="沪深京", start_date=start_dt, end_date=end_dt
        )
    if df is None or df.empty:
        return events

    for _, row in df.head(limit).iterrows():
        title = str(row.get("公告标题", "")).strip()
        pub_time = str(row.get("公告时间", "")).strip()
        url = str(row.get("公告链接", "")).strip()
        if not title:
            continue
        if not any(kw in title for kw in IMPORTANT_ANNOUNCEMENT_KEYWORDS) and "提示性公告" in title:
            continue
        events.append(
            {
                "symbol": sym,
                "event_type": "announcement",
                "title": title,
                "published_at": pub_time[:19] or datetime.now().strftime("%Y-%m-%d"),
                "source": "巨潮资讯",
                "url": url,
                "content_snippet": title,
                "content_hash": make_content_hash("ann", sym, title, pub_time[:10]),
            }
        )
    return events


def resolve_cninfo_pdf_url(detail_url: str) -> str | None:
    """将巨潮公告详情页链接转换为 PDF 静态直链。"""
    if not detail_url:
        return None
    if detail_url.lower().endswith(".pdf"):
        return detail_url
    parsed = urlparse(detail_url)
    qs = parse_qs(parsed.query)
    ann_id = (qs.get("announcementId") or [""])[0].strip()
    ann_time = (qs.get("announcementTime") or [""])[0].strip()[:10]
    if ann_id and ann_time:
        return f"https://static.cninfo.com.cn/finalpage/{ann_time}/{ann_id}.PDF"
    return None


def find_latest_core_announcement(symbol: str) -> dict[str, str] | None:
    """优先从库内或巨潮近240天公告中找出最新一份定期报告/业绩预告/重大合同。"""
    sym = normalize_symbol(symbol)
    with get_conn() as conn:
        rows = conn.execute(
            """
            SELECT title, published_at, url
            FROM public_events
            WHERE symbol = ? AND event_type = 'announcement' AND url != ''
            ORDER BY published_at DESC
            LIMIT 40
            """,
            (sym,),
        ).fetchall()

    candidates = [dict(r) for r in rows]

    def _pick(items: list[dict[str, str]]) -> dict[str, str] | None:
        for kw in ("年度报告", "半年度报告", "季度报告", "业绩预告", "业绩快报", "重大合同", "中标"):
            for it in items:
                t = it["title"]
                if kw in t and "摘要" not in t and "英文" not in t and "取消" not in t:
                    return it
        for it in items:
            if any(kw in it["title"] for kw in CORE_PDF_REPORT_KEYWORDS):
                return it
        return None

    picked = _pick(candidates)
    if picked:
        return picked

    try:
        older = fetch_cninfo_announcements(sym, days=240, limit=50)
        if older:
            _insert_events(older)
            return _pick(older)
    except Exception:
        pass
    return candidates[0] if candidates else None


def extract_cninfo_pdf_document(
    detail_or_pdf_url: str,
    max_chars: int = 12000,
    max_pages: int | None = None,
) -> dict[str, Any]:
    """流式下载巨潮 PDF 至内存（不落盘囤积），按章节提示抽取，并返回抽取元信息。

    max_pages 控制扫描页数预算：分级精读时高档位才会放开到百页级别。
    """
    pdf_url = resolve_cninfo_pdf_url(detail_or_pdf_url)
    meta: dict[str, Any] = {
        "text": "",
        "pdf_url": pdf_url or "",
        "total_pages": 0,
        "scanned_pages": 0,
        "chars": 0,
        "truncated": False,
        "error": "",
    }
    if not pdf_url:
        meta["error"] = "无法解析 PDF 直链"
        return meta
    try:
        with httpx.Client(trust_env=not CONFIG.fetch_direct, timeout=25.0, follow_redirects=True) as client:
            resp = client.get(pdf_url, headers={"User-Agent": "Mozilla/5.0"})
            resp.raise_for_status()
            if not resp.content.startswith(b"%PDF"):
                meta["error"] = "返回内容不是 PDF"
                return meta
            raw_bytes = resp.content
    except Exception as exc:
        meta["error"] = f"{type(exc).__name__}: {exc}"
        return meta

    try:
        reader = PdfReader(BytesIO(raw_bytes))
    except Exception as exc:
        meta["error"] = f"PDF 解析失败: {exc}"
        return meta

    total_pages = len(reader.pages)
    meta["total_pages"] = total_pages
    if total_pages == 0:
        meta["error"] = "PDF 无页面"
        return meta

    page_budget = max_pages if max_pages and max_pages > 0 else 55
    scan_limit = total_pages if total_pages <= 20 else min(total_pages, page_budget)
    meta["scanned_pages"] = scan_limit

    selected_chunks: list[str] = []
    priority_chunks: list[str] = []

    for idx in range(scan_limit):
        try:
            txt = (reader.pages[idx].extract_text() or "").strip()
        except Exception:
            continue
        if not txt:
            continue
        cleaned = re.sub(r"[ \t]+", " ", txt)
        cleaned = re.sub(r"\n{3,}", "\n\n", cleaned)
        if idx < 4 or any(h in cleaned for h in PDF_SECTION_HINTS):
            priority_chunks.append(f"[P{idx + 1}] {cleaned}")
        elif total_pages <= 20:
            selected_chunks.append(f"[P{idx + 1}] {cleaned}")

    merged = priority_chunks + selected_chunks
    if not merged:
        for idx in range(min(total_pages, 8)):
            try:
                t = (reader.pages[idx].extract_text() or "").strip()
                if t:
                    merged.append(f"[P{idx + 1}] {t}")
            except Exception:
                continue

    out_parts: list[str] = []
    chars_used = 0
    for chunk in merged:
        if chars_used >= max_chars:
            meta["truncated"] = True
            break
        take = chunk[: max_chars - chars_used]
        out_parts.append(take)
        chars_used += len(take)
    text = "\n\n".join(out_parts)
    meta["text"] = text
    meta["chars"] = len(text)
    return meta


def extract_cninfo_pdf_text(detail_or_pdf_url: str, max_chars: int = 12000, max_pages: int | None = None) -> str:
    """兼容旧调用：只返回抽取文本。"""
    return str(extract_cninfo_pdf_document(detail_or_pdf_url, max_chars=max_chars, max_pages=max_pages).get("text") or "")


def fetch_irm_interactions(symbol: str, limit: int = 8) -> list[dict[str, Any]]:
    """抓取深交所互动易最新问答（00/30开头）。"""
    sym = normalize_symbol(symbol)
    if not sym.startswith(("0", "3")):
        return []
    events: list[dict[str, Any]] = []
    with direct_network_if_configured():
        df = ak.stock_irm_cninfo(symbol=sym)
    if df is None or df.empty:
        return events

    for _, row in df.head(limit).iterrows():
        q = str(row.get("问题", "")).strip()
        a = str(row.get("回答内容", "")).strip()
        if not a or a in ("nan", "None"):
            continue
        pub_time = str(row.get("更新时间", "") or row.get("提问时间", "")).strip()
        title = f"互动易问答：{q[:42]}{'...' if len(q) > 42 else ''}"
        snippet = f"问：{q[:200]}\n答：{a[:400]}"
        events.append(
            {
                "symbol": sym,
                "event_type": "interactive",
                "title": title,
                "published_at": pub_time[:19] or datetime.now().strftime("%Y-%m-%d"),
                "source": "深交所互动易",
                "url": "",
                "content_snippet": snippet,
                "content_hash": make_content_hash("irm", sym, q[:80], a[:80]),
            }
        )
    return events


def fetch_sseinfo_interactions(symbol: str, limit: int = 6) -> list[dict[str, Any]]:
    """抓取上交所 e 互动最新问答（60/688 开头；因接口需翻页较慢，主要用于单股精细刷新）。"""
    sym = normalize_symbol(symbol)
    if not sym.startswith(("6", "9")):
        return []
    events: list[dict[str, Any]] = []
    with direct_network_if_configured():
        df = ak.stock_sns_sseinfo(symbol=sym)
    if df is None or df.empty:
        return events

    for _, row in df.head(limit).iterrows():
        q = str(row.get("问题", "")).strip()
        a = str(row.get("回答", "")).strip()
        if not a or a in ("nan", "None"):
            continue
        pub_time = str(row.get("回答时间", "") or row.get("问题时间", "")).strip()
        title = f"上证e互动：{q[:42]}{'...' if len(q) > 42 else ''}"
        snippet = f"问：{q[:200]}\n答：{a[:400]}"
        events.append(
            {
                "symbol": sym,
                "event_type": "interactive",
                "title": title,
                "published_at": pub_time[:19] or datetime.now().strftime("%Y-%m-%d"),
                "source": "上证e互动",
                "url": "",
                "content_snippet": snippet,
                "content_hash": make_content_hash("sse", sym, q[:80], a[:80]),
            }
        )
    return events


def fetch_batch_research_events(active_symbols: set[str], days: int = 21) -> int:
    """一次批量获取全市场近期机构调研统计，筛选命中对比池的标的。"""
    start_dt = (datetime.now() - timedelta(days=days)).strftime("%Y%m%d")
    with direct_network_if_configured():
        df = ak.stock_jgdy_tj_em(date=start_dt)
    if df is None or df.empty:
        return 0

    events: list[dict[str, Any]] = []
    for _, row in df.iterrows():
        sym = str(row.get("代码", "")).strip().zfill(6)
        if sym not in active_symbols:
            continue
        cnt = str(row.get("接待机构数量", "")).strip()
        method = str(row.get("接待方式", "")).strip()
        people = str(row.get("接待人员", "")).strip()
        r_date = str(row.get("接待日期", "")).strip()[:10]
        pub_date = str(row.get("公告日期", "")).strip()[:10] or r_date
        title = f"机构调研：接待 {cnt} 家机构（{method or '调研'}）"
        snippet = f"接待日期：{r_date}；机构家数：{cnt}；方式：{method}；接待人员：{people}"
        events.append(
            {
                "symbol": sym,
                "event_type": "research",
                "title": title,
                "published_at": pub_date or datetime.now().strftime("%Y-%m-%d"),
                "source": "东财机构调研",
                "url": "",
                "content_snippet": snippet,
                "content_hash": make_content_hash("jgdy", sym, r_date, cnt),
            }
        )
    return _insert_events(events)


def fetch_industry_news_multi(sectors: list[dict[str, Any]], include_slow: bool | None = None) -> int:
    """多源融合抓取：委托给 app.fetchers.sources 插件注册表，返回新增事件数。

    相比旧实现的改进：财联社电报窗口短不再导致零命中（新增财经早餐/公告池/研报兜底），
    未命中赛道的条目进入新闻池，可在新增赛道后回补匹配。
    """
    from app.fetchers.sources import run_news_sources

    result = run_news_sources(sectors, include_slow=include_slow)
    return int(result.get("inserted") or 0)


def fetch_stock_news_direct(symbol: str, stock_name: str, limit: int = 6) -> list[dict[str, Any]]:
    """直连东方财富个股资讯搜索接口（避开 curl_cffi 在中文路径下的 SSL 异常）。"""
    sym = normalize_symbol(symbol)
    query = stock_name or sym
    url = "https://search-api-web.eastmoney.com/search/jsonp"
    params = {
        "cb": "jQuery",
        "param": f'{{"uid":"","keyword":"{query}","type":["cmsArticleWebOld"],"client":"web","clientType":"web","clientVersion":"curr","param":{{"cmsArticleWebOld":{{"searchScope":"default","sort":"default","pageIndex":1,"pageSize":{limit},"preTag":"","postTag":""}}}}}}',
    }
    events: list[dict[str, Any]] = []
    try:
        with httpx.Client(trust_env=not CONFIG.fetch_direct, timeout=10.0) as client:
            resp = client.get(url, params=params, headers={"Referer": "https://so.eastmoney.com/"})
            raw = resp.text
            start = raw.find("(")
            end = raw.rfind(")")
            if start == -1 or end == -1:
                return events
            payload = json.loads(raw[start + 1 : end])
            items = payload.get("result", {}).get("cmsArticleWebOld", []) or []
            for it in items:
                title = str(it.get("title", "")).strip()
                content = str(it.get("content", "")).strip()
                pub = str(it.get("date", "")).strip()
                art_url = str(it.get("url", "")).strip()
                if not title:
                    continue
                events.append(
                    {
                        "symbol": sym,
                        "event_type": "industry_news",
                        "title": title,
                        "published_at": pub[:19] or datetime.now().strftime("%Y-%m-%d"),
                        "source": "东方财富资讯",
                        "url": art_url,
                        "content_snippet": content[:400],
                        "content_hash": make_content_hash("emnews", sym, title, pub[:10]),
                    }
                )
    except Exception:
        return []
    return events


def sync_stock_public_events(symbol: str, stock_name: str, include_sse_slow: bool = False) -> int:
    """抓取单只股票的公告、互动易/e互动与个股资讯并增量入库。"""
    collected: list[dict[str, Any]] = []
    fetchers = [
        lambda: fetch_cninfo_announcements(symbol),
        lambda: fetch_irm_interactions(symbol),
        lambda: fetch_stock_news_direct(symbol, stock_name),
    ]
    if include_sse_slow:
        fetchers.append(lambda: fetch_sseinfo_interactions(symbol))

    for fetcher in fetchers:
        try:
            collected.extend(fetcher())
        except Exception:
            continue
    return _insert_events(collected)
