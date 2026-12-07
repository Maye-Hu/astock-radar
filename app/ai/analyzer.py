"""增量 AI 信息研判与高安全边际标的 PDF 全文精读校验。"""

from __future__ import annotations

import json
import re
from datetime import datetime, timedelta
from typing import Any

import httpx

from app.config import CONFIG
from app.db import get_conn, get_llm_settings, now_iso
from app.fetchers.public_info import extract_cninfo_pdf_document, find_latest_core_announcement

POSITIVE_HINTS = ("预增", "扭亏", "大幅增长", "重大合同", "中标", "增持", "回购", "订单饱满", "高增长", "突破", "出海")
EARNINGS_CATALYST_HINTS = ("业绩预告", "业绩快报", "年度报告", "季度报告", "半年度报告", "预增", "扭亏", "大幅增长")
NEGATIVE_HINTS = ("预减", "亏损", "下降", "减持", "问询函", "关注函", "诉讼", "仲裁", "商誉减值", "立案", "处罚", "风险提示")


def _is_domestic_endpoint(base_url: str) -> bool:
    u = base_url.lower()
    return any(
        dom in u
        for dom in ("volces.com", "deepseek.com", "aliyuncs.com", "bigmodel.cn", "siliconflow.cn", "127.0.0.1", "localhost")
    )


def _rule_analyze_event(ev: dict[str, Any]) -> dict[str, Any]:
    text = f"{ev.get('title', '')} {ev.get('content_snippet', '')}"
    pos_hits = [kw for kw in POSITIVE_HINTS if kw in text]
    neg_hits = [kw for kw in NEGATIVE_HINTS if kw in text]

    if len(pos_hits) > len(neg_hits):
        sentiment = "positive"
        impact = "high" if any(k in text for k in ("预增", "重大合同", "中标", "回购")) else "medium"
        delta = 2.0 if impact == "high" else 1.0
        catalysts = pos_hits[:3]
        risks = neg_hits[:2]
        summary = f"规则提取积极信号：{', '.join(catalysts)}。"
    elif len(neg_hits) > len(pos_hits):
        sentiment = "negative"
        impact = "high" if any(k in text for k in ("亏损", "问询函", "立案", "商誉减值", "减持")) else "medium"
        delta = -2.5 if impact == "high" else -1.0
        catalysts = pos_hits[:2]
        risks = neg_hits[:3]
        summary = f"规则提取风险信号：{', '.join(risks)}。"
    else:
        sentiment = "neutral"
        impact = "low"
        delta = 0.0
        catalysts = []
        risks = []
        summary = "常规公开披露，暂未见明显超预期或重大风险词。"

    return {
        "sentiment": sentiment,
        "impact_level": impact,
        "summary": summary,
        "growth_delta_pct": delta,
        "catalysts": catalysts,
        "risks": risks,
    }


def _extract_json_block(raw: str) -> dict[str, Any]:
    text = raw.strip()
    m = re.search(r"```(?:json)?\s*(\{.*\})\s*```", text, re.DOTALL)
    if m:
        text = m.group(1)
    else:
        start = text.find("{")
        end = text.rfind("}")
        if start != -1 and end != -1 and end > start:
            text = text[start : end + 1]
    return json.loads(text)


def test_llm_connection(base_url: str, api_key: str, model: str) -> tuple[bool, str]:
    if not api_key.strip():
        return False, "API Key 为空"
    url = f"{base_url.rstrip('/')}/chat/completions"
    headers = {"Authorization": f"Bearer {api_key.strip()}", "Content-Type": "application/json"}
    payload = {
        "model": model.strip(),
        "messages": [{"role": "user", "content": "请只回复 OK"}],
        "max_tokens": 256,
        "temperature": 0,
    }
    try:
        with httpx.Client(trust_env=not _is_domestic_endpoint(base_url), timeout=25.0) as client:
            resp = client.post(url, headers=headers, json=payload)
        if resp.status_code >= 400:
            return False, f"HTTP {resp.status_code}: {resp.text[:240]}"
        data = resp.json()
        reply = data.get("choices", [{}])[0].get("message", {}).get("content", "")
        return True, f"连接成功，模型响应: {reply.strip()[:60] or 'OK'}"
    except Exception as e:
        return False, f"请求异常: {type(e).__name__}: {e}"


def _call_llm_batch(stock_label: str, events: list[dict[str, Any]], llm_cfg: dict[str, str]) -> dict[int, dict[str, Any]]:
    url = f"{llm_cfg['base_url']}/chat/completions"
    headers = {"Authorization": f"Bearer {llm_cfg['api_key']}", "Content-Type": "application/json"}
    compact_items = [
        {
            "id": ev["id"],
            "type": ev["event_type"],
            "date": ev["published_at"],
            "title": ev["title"],
            "snippet": ev["content_snippet"][:320],
        }
        for ev in events
    ]
    prompt = (
        f"你是严谨的A股基本面研究员。请评估标的公司【{stock_label}】以下最新公开信息对未来1-2年盈利预期与估值的增量影响。\n"
        "注意识别行业景气拐点（如产能过剩/价格战/需求放缓），不要盲目乐观。\n"
        "严格输出 JSON 对象，格式如下，不要输出多余说明：\n"
        '{"items":[{"id":1,"sentiment":"positive|neutral|negative","impact_level":"high|medium|low",'
        '"summary":"不超过45字的一句话结论","growth_delta_pct":0.0,"catalysts":["最多2条"],"risks":["最多2条"]}]}\n'
        "其中 growth_delta_pct 为对年化盈利增速的修正百分点，范围严格限制在 [-5.0, +5.0]，无实质业绩影响填 0。\n"
        f"待分析事件：\n{json.dumps(compact_items, ensure_ascii=False)}"
    )
    payload = {
        "model": llm_cfg["model"],
        "messages": [{"role": "user", "content": prompt}],
        "temperature": 0.1,
        "max_tokens": 2400,
    }
    with httpx.Client(trust_env=not _is_domestic_endpoint(llm_cfg["base_url"]), timeout=45.0) as client:
        resp = client.post(url, headers=headers, json=payload)
        resp.raise_for_status()
        raw = resp.json()["choices"][0]["message"]["content"]
    parsed = _extract_json_block(raw)
    out: dict[int, dict[str, Any]] = {}
    for item in parsed.get("items", []):
        eid = int(item["id"])
        delta = max(-5.0, min(5.0, float(item.get("growth_delta_pct", 0.0))))
        sent = item.get("sentiment", "neutral")
        if sent not in ("positive", "neutral", "negative"):
            sent = "neutral"
        imp = item.get("impact_level", "low")
        if imp not in ("high", "medium", "low"):
            imp = "low"
        out[eid] = {
            "sentiment": sent,
            "impact_level": imp,
            "summary": str(item.get("summary", ""))[:120],
            "growth_delta_pct": delta,
            "catalysts": list(item.get("catalysts", []))[:3],
            "risks": list(item.get("risks", []))[:3],
        }
    return out


def analyze_pending_events(limit_stocks: int = 160) -> int:
    """对尚未分析的新事件按标的分批执行增量研判，返回本次调用 LLM 的次数。"""
    llm_cfg = get_llm_settings()
    use_llm = bool(llm_cfg.get("api_key"))
    llm_calls = 0

    with get_conn() as conn:
        pending = conn.execute(
            """
            SELECT e.*, COALESCE(s.name, sc.name, '行业') AS target_name
            FROM public_events e
            LEFT JOIN stocks s ON s.symbol = e.symbol
            LEFT JOIN sectors sc ON sc.id = e.sector_id
            WHERE e.ai_analyzed = 0
            ORDER BY e.published_at DESC
            """
        ).fetchall()

    if not pending:
        return 0

    grouped: dict[str, list[dict[str, Any]]] = {}
    for row in pending:
        d = dict(row)
        key = d["symbol"] or f"sector:{d['sector_id'] or 'general'}"
        grouped.setdefault(key, []).append(d)

    for idx, (group_key, ev_list) in enumerate(grouped.items()):
        if idx >= limit_stocks:
            break
        batch = ev_list[:6]
        label = f"{ev_list[0]['target_name']}({group_key})"
        ai_results: dict[int, dict[str, Any]] = {}

        if use_llm:
            try:
                ai_results = _call_llm_batch(label, batch, llm_cfg)
                llm_calls += 1
            except Exception:
                ai_results = {}

        with get_conn() as conn:
            for ev in ev_list:
                res = ai_results.get(ev["id"]) or _rule_analyze_event(ev)
                conn.execute(
                    """
                    UPDATE public_events
                    SET ai_analyzed = 1,
                        ai_sentiment = ?,
                        ai_impact_level = ?,
                        ai_summary = ?,
                        ai_growth_delta_pct = ?,
                        ai_catalysts_json = ?,
                        ai_risks_json = ?
                    WHERE id = ?
                    """,
                    (
                        res["sentiment"],
                        res["impact_level"],
                        res["summary"],
                        res["growth_delta_pct"],
                        json.dumps(res["catalysts"], ensure_ascii=False),
                        json.dumps(res["risks"], ensure_ascii=False),
                        ev["id"],
                    ),
                )
    return llm_calls


DEEP_READ_TIERS = {
    "light": ("light", 6000, 18),
    "standard": ("standard", 14000, 45),
    "full": ("full", 30000, 120),
}


def decide_deep_read(
    margin_raw_pct: float | None,
    margin_time_adj_pct: float | None,
    years_to_target: float | None,
    cycle_stage: str | None = None,
    peak_low_pe: bool = False,
    margin_quality: str = "medium",
    valuation_status: str = "fair",
    has_catalyst: bool = False,
) -> dict[str, Any]:
    """PDF 全文精读闸门：只有「安全边际高 + 兑现周期不过长」才值得花 Token 读原文。

    分级依据（安全边际越高、周期风险越大 → 读得越深）：
      light(6k字/18页) 用于 20%~30%；
      standard(14k字/45页) 用于 30%~40% 或需升级核验；
      full(30k字/120页) 用于 ≥40%，或长兑现周期/周期下行/峰值盈利需彻底核对。
    """
    floor = CONFIG.deep_read_margin_floor
    std = CONFIG.deep_read_margin_standard
    full = CONFIG.deep_read_margin_full
    force_years = CONFIG.deep_read_force_years

    reasons: list[str] = []
    if margin_raw_pct is None:
        return {"allowed": False, "tier": "", "reason": "无可用估值数据", "reasons": [], "max_chars": 0, "max_pages": 0}

    if valuation_status == "overvalued" or (margin_raw_pct is not None and margin_raw_pct < floor):
        return {
            "allowed": False,
            "tier": "",
            "reason": f"安全边际 {margin_raw_pct:+.1f}% 未达精读门槛 {floor:.0f}%，不消耗全文解析预算",
            "reasons": [],
            "max_chars": 0,
            "max_pages": 0,
        }

    years = float(years_to_target or 0.0)
    time_adj = float(margin_time_adj_pct or 0.0)

    # 时间限制：兑现周期太长，读全文也无法在持有期内兑现
    if years > 8.0:
        return {
            "allowed": False,
            "tier": "",
            "reason": f"按可实现年化推算需 {years:.1f} 年才到中性锚，超过 8 年持有上限，精读性价比不足",
            "reasons": [],
            "max_chars": 0,
            "max_pages": 0,
        }
    if time_adj < 0 and not (margin_raw_pct >= 45.0 and years <= 3.0):
        return {
            "allowed": False,
            "tier": "",
            "reason": f"名义安全边际 {margin_raw_pct:+.1f}% 但扣除时间成本后为 {time_adj:+.1f}%，不构成可兑现低估",
            "reasons": [],
            "max_chars": 0,
            "max_pages": 0,
        }

    tier = "light"
    if margin_raw_pct >= full:
        tier = "full"
        reasons.append(f"名义安全边际 {margin_raw_pct:+.1f}% ≥ {full:.0f}%，直接进入全文深度精读")
    elif margin_raw_pct >= std:
        tier = "standard"
        reasons.append(f"名义安全边际 {margin_raw_pct:+.1f}% ≥ {std:.0f}%，进入标准精读")
    else:
        reasons.append(f"名义安全边际 {margin_raw_pct:+.1f}% 达门槛 {floor:.0f}%，先做轻量精读")

    upgrade = False
    if cycle_stage in ("downturn_repricing", "late_cycle"):
        upgrade = True
        reasons.append("行业处于降估值/高位钝化阶段，需原文核实是否为价值陷阱")
    if peak_low_pe:
        upgrade = True
        reasons.append("当期盈利疑似周期峰值，低 PE 需用原文订单/毛利数据复核")
    if margin_quality == "low":
        upgrade = True
        reasons.append("安全边际质量评级为低（周期或时间成本侵蚀）")
    if years > force_years:
        upgrade = True
        reasons.append(f"兑现周期约 {years:.1f} 年 > {force_years:.0f} 年，必须读全文确认中期路径")
    if upgrade and tier == "light":
        tier = "standard"
    elif upgrade and tier == "standard":
        tier = "full"

    _, max_chars, max_pages = DEEP_READ_TIERS[tier]
    if has_catalyst and tier == "light":
        reasons.append("存在正向业绩催化，轻量精读即可覆盖")
    reasons.append(f"最终档位 {tier}：最多 {max_chars} 字 / {max_pages} 页")
    return {
        "allowed": True,
        "tier": tier,
        "reason": "；".join(reasons),
        "reasons": reasons,
        "max_chars": max_chars,
        "max_pages": max_pages,
    }


def analyze_high_margin_pdf(
    symbol: str,
    stock_name: str,
    current_price: float | None,
    neutral_price: float | None,
    margin_pct: float | None,
    force: bool = False,
    gate: dict[str, Any] | None = None,
    time_plan: dict[str, Any] | None = None,
    cycle: dict[str, Any] | None = None,
    normalized_eps: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """
    针对高安全边际标的（或手动触发），按闸门分级抓取公告/定期报告 PDF 原文关键段落，
    用大模型交叉核验：真低估机会、周期下行价值陷阱，还是需要长周期等待。
    """
    llm_cfg = get_llm_settings()
    if not llm_cfg.get("api_key"):
        return None

    gate = gate or decide_deep_read(margin_pct, None, time_plan.get("years_to_target") if time_plan else None)
    if not gate.get("allowed"):
        return None
    max_chars = int(gate.get("max_chars") or CONFIG.deep_read_max_chars_standard)
    max_pages = int(gate.get("max_pages") or CONFIG.deep_read_max_pages_standard)
    tier = str(gate.get("tier") or "standard")

    doc = find_latest_core_announcement(symbol)
    if not doc or not doc.get("url"):
        return None

    if not force:
        with get_conn() as conn:
            existing = conn.execute(
                "SELECT * FROM deep_reports WHERE symbol = ?", (symbol,)
            ).fetchone()
            if existing and existing["doc_url"] == doc["url"]:
                d = dict(existing)
                d["catalysts"] = json.loads(d.pop("catalysts_json") or "[]")
                d["risks"] = json.loads(d.pop("risks_json") or "[]")
                return d

    pdf_meta = extract_cninfo_pdf_document(doc["url"], max_chars=max_chars, max_pages=max_pages)
    pdf_text = str(pdf_meta.get("text") or "")
    if len(pdf_text) < 200:
        return None

    plan = time_plan or {}
    horizons = {h["key"]: h for h in (plan.get("horizons") or []) if isinstance(h, dict)}
    h1m = horizons.get("1m") or {}
    h1y = horizons.get("1y") or {}

    cycle_text = "行业周期：缺样本，按中性处理"
    if cycle:
        cycle_text = (
            f"行业周期阶段：{cycle.get('label')}（{cycle.get('stage')}）；"
            f"行业PE中枢 5年 {cycle.get('pe_median_5y')} → 近2年 {cycle.get('pe_median_2y')}，"
            f"变动 {cycle.get('derating_pct')}%；盈利同比中位数 {cycle.get('earnings_yoy_median')}%；"
            f"理由：{'；'.join(cycle.get('reasons') or [])}"
        )
    eps_text = ""
    if normalized_eps and normalized_eps.get("mid_cycle_eps"):
        eps_text = (
            f"正常化 EPS：近 {normalized_eps.get('years_used')} 年报中位数 {normalized_eps.get('mid_cycle_eps')} 元，"
            f"最新年报 {normalized_eps.get('latest_annual_eps')} 元（倍数 {normalized_eps.get('peak_ratio')}），"
            f"TTM {normalized_eps.get('ttm_eps')} 元。"
        )
    time_text = ""
    if plan:
        time_text = (
            f"时间维度：按可实现年化 {plan.get('expected_cagr_pct')}% 推算需约 {plan.get('years_to_target')} 年兑现；"
            f"时间成本吞噬 {plan.get('time_cost_pct')}%，扣时间成本后安全边际 {plan.get('time_adjusted_margin_pct')}%；"
            f"1个月现实区间 {h1m.get('low')}~{h1m.get('high')} 元，1年区间 {h1y.get('low')}~{h1y.get('high')} 元；"
            f"结论标签：{plan.get('time_label')}。"
        )

    prompt = (
        f"你是审慎的买方基本面研究员。系统定量模型测算【{stock_name}({symbol})】出现较高安全边际："
        f"现价 {current_price} 元，周期调整后中性锚 {neutral_price} 元（名义安全边际 {margin_pct}%）。\n"
        f"{cycle_text}\n{eps_text}\n{time_text}\n"
        "定量低估值常常有两种陷阱：(1) 行业景气拐点、市场提前降估值；(2) 便宜但兑现极慢，几年内都难以回归。\n"
        f"请精读该公司最新公告/定期报告《{doc['title']}》（发布日 {doc['published_at']}）原文关键段落，交叉核验：\n"
        "1) 安全边际是否建立在真实经营改善之上，还是建立在周期性峰值盈利之上；\n"
        "2) 依据原文的订单/产能/毛利/现金流/在建工程/减值等信息，判断核心逻辑需要多久才能在报表上体现。\n"
        "严格返回 JSON，不要输出多余文字：\n"
        '{"verdict":"undervalued_opportunity|value_trap|neutral_wait",'
        '"core_thesis":"不超过140字的核心基本面核验结论（必须引用报告中的具体经营/订单/毛利或风险事实）",'
        '"catalysts":["最多3条原文支撑点"],'
        '"risks":["最多3条原文风险点"],'
        '"margin_credibility":"high|medium|low",'
        '"time_to_thesis_months":12,'
        '"time_risk":"不超过100字：核心逻辑兑现最大的时间风险（如产能爬坡、认证周期、价格战延续）",'
        '"growth_adj_suggestion_pct":0.0}\n'
        "其中 growth_adj_suggestion_pct 范围为 [-6.0, +6.0]；若发现主业承压、价格战或产能过剩应给负值。\n"
        f"time_to_thesis_months 用整数月表示该股核心逻辑在报表体现所需时间。\n\n"
        f"报告摘录（共 {pdf_meta.get('total_pages')} 页，已扫 {pdf_meta.get('scanned_pages')} 页，"
        f"截取 {pdf_meta.get('chars')} 字，精读档位 {tier}）：\n{pdf_text}"
    )

    url = f"{llm_cfg['base_url']}/chat/completions"
    headers = {"Authorization": f"Bearer {llm_cfg['api_key']}", "Content-Type": "application/json"}
    payload = {
        "model": llm_cfg["model"],
        "messages": [{"role": "user", "content": prompt}],
        "temperature": 0.1,
        "max_tokens": 3000,
    }
    with httpx.Client(trust_env=not _is_domestic_endpoint(llm_cfg["base_url"]), timeout=90.0) as client:
        resp = client.post(url, headers=headers, json=payload)
        resp.raise_for_status()
        raw = resp.json()["choices"][0]["message"]["content"]

    parsed = _extract_json_block(raw)
    verdict = parsed.get("verdict", "neutral_wait")
    if verdict not in ("undervalued_opportunity", "value_trap", "neutral_wait"):
        verdict = "neutral_wait"
    adj = max(-6.0, min(6.0, float(parsed.get("growth_adj_suggestion_pct", 0.0))))
    catalysts = [str(x)[:160] for x in list(parsed.get("catalysts", []))[:3]]
    risks = [str(x)[:160] for x in list(parsed.get("risks", []))[:3]]
    thesis = str(parsed.get("core_thesis", ""))[:300]
    credibility = str(parsed.get("margin_credibility", "medium")).lower()
    if credibility not in ("high", "medium", "low"):
        credibility = "medium"
    try:
        months = float(parsed.get("time_to_thesis_months", 0) or 0)
    except (TypeError, ValueError):
        months = 0.0
    months = max(0.0, min(120.0, months))
    time_risk = str(parsed.get("time_risk", ""))[:200]
    ts = now_iso()

    with get_conn() as conn:
        conn.execute(
            """
            INSERT INTO deep_reports (
                symbol, doc_title, doc_date, doc_url, margin_at_trigger,
                verdict, core_thesis, catalysts_json, risks_json,
                growth_adj_suggestion_pct, model_used,
                margin_credibility, time_to_thesis_months, time_risk, gate_tier, excerpt_chars,
                updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(symbol) DO UPDATE SET
                doc_title = excluded.doc_title,
                doc_date = excluded.doc_date,
                doc_url = excluded.doc_url,
                margin_at_trigger = excluded.margin_at_trigger,
                verdict = excluded.verdict,
                core_thesis = excluded.core_thesis,
                catalysts_json = excluded.catalysts_json,
                risks_json = excluded.risks_json,
                growth_adj_suggestion_pct = excluded.growth_adj_suggestion_pct,
                model_used = excluded.model_used,
                margin_credibility = excluded.margin_credibility,
                time_to_thesis_months = excluded.time_to_thesis_months,
                time_risk = excluded.time_risk,
                gate_tier = excluded.gate_tier,
                excerpt_chars = excluded.excerpt_chars,
                updated_at = excluded.updated_at
            """,
            (
                symbol,
                doc["title"],
                doc["published_at"],
                doc["url"],
                margin_pct,
                verdict,
                thesis,
                json.dumps(catalysts, ensure_ascii=False),
                json.dumps(risks, ensure_ascii=False),
                adj,
                llm_cfg["model"],
                credibility,
                months,
                time_risk,
                tier,
                int(pdf_meta.get("chars") or 0),
                ts,
            ),
        )

    return {
        "symbol": symbol,
        "doc_title": doc["title"],
        "doc_date": doc["published_at"],
        "doc_url": doc["url"],
        "margin_at_trigger": margin_pct,
        "verdict": verdict,
        "core_thesis": thesis,
        "catalysts": catalysts,
        "risks": risks,
        "growth_adj_suggestion_pct": adj,
        "margin_credibility": credibility,
        "time_to_thesis_months": months,
        "time_risk": time_risk,
        "gate_tier": tier,
        "excerpt_chars": int(pdf_meta.get("chars") or 0),
        "model_used": llm_cfg["model"],
        "updated_at": ts,
    }


def summarize_stock_ai_signal(symbol: str, sector_id: str, days: int = 45) -> tuple[float, bool]:
    """汇总某只股票近 N 天公开信息与深度精读报告的盈利增速修正及正面催化标记。"""
    cutoff = (datetime.now() - timedelta(days=days)).strftime("%Y-%m-%d")
    with get_conn() as conn:
        rows = conn.execute(
            """
            SELECT title, ai_sentiment, ai_impact_level, ai_growth_delta_pct
            FROM public_events
            WHERE (symbol = ? OR (symbol IS NULL AND sector_id = ?))
              AND published_at >= ?
            ORDER BY published_at DESC
            LIMIT 20
            """,
            (symbol, sector_id, cutoff),
        ).fetchall()
        deep = conn.execute(
            "SELECT growth_adj_suggestion_pct, verdict FROM deep_reports WHERE symbol = ?",
            (symbol,),
        ).fetchone()

    total_adj = 0.0
    has_earnings_pos = False
    for r in rows:
        delta = float(r["ai_growth_delta_pct"] or 0.0)
        weight = 1.0 if r["ai_impact_level"] == "high" else (0.6 if r["ai_impact_level"] == "medium" else 0.25)
        total_adj += delta * weight
        if r["ai_sentiment"] == "positive" and any(k in (r["title"] or "") for k in EARNINGS_CATALYST_HINTS):
            has_earnings_pos = True

    if deep and deep["growth_adj_suggestion_pct"] is not None:
        total_adj += float(deep["growth_adj_suggestion_pct"]) * 0.65

    return round(max(-8.0, min(10.0, total_adj)), 2), has_earnings_pos
