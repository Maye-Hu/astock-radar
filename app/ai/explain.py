"""AI 一键解读：把量化体检数据翻译成大白话。

分工：
- `engine/conclusion.py` 负责「结构化的结论卡片」（不用 AI，永远可用）；
- 本模块负责「一段人话解释 + 为什么现在 / 可能怎么亏 / 怎么做」，用 LLM 写，
  没配 Key 或调用失败时用规则文案兜底，功能不中断。

缓存：同一只股票的 payload 指纹不变就不重复花 token。
"""

from __future__ import annotations

import hashlib
import json
import re
from typing import Any

import httpx

from app.ai.analyzer import _extract_json_block, _is_domestic_endpoint
from app.db import get_conn, get_llm_settings

PROMPT_TEMPLATE = """你是给投资小白讲人话的投顾。下面是一只 A 股的量化体检结果(JSON)。
你的任务是把这些数字翻译成大白话，让完全不懂估值的人也能明白：它现在便宜不便宜、为什么、便宜能不能拿到手、什么情况下会亏。

硬性要求：
1) 每个判断都要挂一个来自 JSON 的具体数字，不要空泛地说"估值合理""注意风险"；
2) 必须点出「便宜的原因」——是市场错杀、行业下滑、还是盈利在周期顶部（看 peak_low_pe / cycle_stage）；
3) 必须点出「时间成本」——名义便宜和扣掉等待成本后便宜是两件事（看 margin_raw vs margin_time_adj vs years_to_target）；
4) 用第二人称对读者说话，像朋友解释，不用术语堆砌，不写免责声明，不写"建议咨询专业人士"；
5) 只输出 JSON，不要 markdown 代码块，不要多余文字。

输出格式（字段顺序即输出顺序，plain 控制在 150-220 字，不要为了凑字数铺陈）：
{{"headline": "15 字以内一句话结论",
  "plain": "150-220 字大白话解释，先说结论再说理由",
  "how_to_act": {{"first": "第一步怎么做（含仓位建议）", "add": "什么信号出现才加", "cut": "什么信号出现就走"}},
  "why_now": ["3 条为什么现在是机会/不是机会，每条 40 字内，带数字"],
  "what_can_go_wrong": ["3 条最可能亏钱的原因，每条 40 字内，带数字"],
  "confidence": "high|medium|low",
  "questions": ["小白该追问自己的 3 个问题，每条 30 字内"]}}

注意：how_to_act 三个子字段、why_now、what_can_go_wrong、questions 都必须有内容，不能留空字符串。

体检数据：
{payload}
"""


def _r(v: Any, digits: int = 2) -> float | None:
    try:
        if v is None or v == "":
            return None
        f = float(v)
        if f != f:
            return None
        return round(f, digits)
    except (TypeError, ValueError):
        return None


def build_payload(ctx: dict[str, Any]) -> dict[str, Any]:
    """把 ctx 压缩成给模型看的最小信息集（控制在 ~1.5K token）。"""
    fins = ctx.get("financials") or {}
    cycle = ctx.get("cycle") or {}
    tp = ctx.get("time_plan") or {}
    horizons = {h.get("key"): h for h in (tp.get("horizons") or [])}
    methods = ctx.get("methods") or {}
    risk = ctx.get("risk") or {}
    deep = ctx.get("deep_report") or {}
    events = []
    for ev in (ctx.get("events") or [])[:4]:
        events.append(
            {
                "title": (ev.get("title") or "")[:60],
                "type": ev.get("event_type"),
                "ai": ev.get("ai_summary") or "",
            }
        )

    def band(key: str) -> list[float] | None:
        h = horizons.get(key)
        if not h:
            return None
        return [_r(h.get("low")), _r(h.get("mid")), _r(h.get("high"))]

    return {
        "name": ctx.get("name"),
        "symbol": ctx.get("symbol"),
        "price": _r(ctx.get("price")),
        "pe_ttm": _r(ctx.get("pe")),
        "pe_pct_5y": _r(ctx.get("pe_percentile_5y"), 1),
        "pb_pct_5y": _r(ctx.get("pb_percentile_5y"), 1),
        "fair_value_neutral": _r(ctx.get("neutral_price")),
        "margin_raw_pct": _r(ctx.get("margin_raw_pct"), 1),
        "margin_time_adj_pct": _r(ctx.get("margin_time_adjusted_pct"), 1),
        "years_to_target": _r(ctx.get("years_to_target"), 2),
        "time_label": ctx.get("time_label"),
        "valuetion_status": ctx.get("valuation_status"),
        "valuation_status": ctx.get("valuation_status"),
        "cycle_stage": ctx.get("cycle_stage"),
        "cycle_label": ctx.get("cycle_label"),
        "sector_pe_derating_pct": _r(cycle.get("derating_pct"), 1),
        "sector_yoy_pct": _r(cycle.get("earnings_yoy_median"), 1),
        "margin_quality": ctx.get("margin_quality"),
        "peak_low_pe": bool(ctx.get("peak_low_pe")),
        "rank_score": _r(ctx.get("rank_score"), 1),
        "rank_grade_cn": ctx.get("rank_grade_cn"),
        "risk_score": _r(ctx.get("risk_score"), 1),
        "risk_grade_cn": ctx.get("risk_grade_cn"),
        "risk_flags": [f.get("text") for f in (risk.get("flags") or []) if f.get("level") != "low"][:4],
        "method_consensus": _r(methods.get("consensus")),
        "method_range": [_r(methods.get("low")), _r(methods.get("high"))],
        "method_dispersion_pct": _r(methods.get("dispersion_pct"), 1),
        "method_agreement_cn": methods.get("agreement_cn"),
        "next_1m_range": band("1m"),
        "next_1y_range": band("1y"),
        "financials": {
            "roe": _r(fins.get("roe"), 1),
            "debt_ratio": _r(fins.get("debt_ratio"), 1),
            "net_profit_deducted_yoy": _r(fins.get("net_profit_deducted_yoy"), 1),
            "ocf_over_profit": _r((_r(fins.get("ocf"), 0) or 0) / fins["net_profit"], 2)
            if fins.get("net_profit")
            else None,
        },
        "deep_read": {
            "verdict": deep.get("verdict"),
            "credibility": deep.get("margin_credibility"),
            "months_to_thesis": deep.get("time_to_thesis_months"),
            "time_risk": (deep.get("time_risk") or "")[:80],
        }
        if deep
        else None,
        "recent_events": events,
    }


def _rule_explain(payload: dict[str, Any], card: dict[str, Any]) -> dict[str, Any]:
    """规则兜底：没有 Key 时也要有一段能读的话。"""
    checks = {c["key"]: c for c in card.get("checks") or []}
    price = payload.get("price")
    fair = payload.get("fair_value_neutral")
    margin = payload.get("margin_time_adj_pct")
    years = payload.get("years_to_target")
    action = card.get("action") or {}

    plain_bits = [
        f"{payload.get('name')} 现在 {price} 元。模型按它自己的盈利和历史估值水平算出来，合理价大约 {fair} 元，"
        f"扣掉等待成本后还有 {margin}% 的空间。"
        if price and fair and margin is not None
        else f"{payload.get('name')} 现在 {price} 元，估值数据还不完整。"
    ]
    if checks.get("cheap"):
        plain_bits.append(f"便宜吗？{checks['cheap']['answer']}——{checks['cheap']['detail']}。")
    if checks.get("speed"):
        plain_bits.append(f"多久能看到？{checks['speed']['answer']}——{checks['speed']['detail']}。")
    if checks.get("quality"):
        plain_bits.append(f"质量稳吗？{checks['quality']['answer']}——{checks['quality']['detail']}。")
    if checks.get("cycle"):
        plain_bits.append(f"行业顺风吗？{checks['cycle']['answer']}——{checks['cycle']['detail']}。")
    if years and years > 3:
        plain_bits.append("重点是：便宜是真的，但要等很久，这类票只适合放三年内不用的钱。")

    return {
        "headline": card.get("headline") or "数据不足以下结论",
        "plain": "".join(plain_bits),
        "why_now": [
            f"{c['question']}：{c['answer']}" for c in (card.get("checks") or []) if c.get("tone") in ("good", "warn")
        ][:3],
        "what_can_go_wrong": (card.get("change_mind") or [])[:3],
        "how_to_act": {
            "first": action.get("first", ""),
            "add": action.get("add", ""),
            "cut": action.get("cut", ""),
        },
        "confidence": "low",
        "questions": [
            "这个便宜是市场情绪造成的，还是公司真的变差了？",
            f"我能不能接受 {years or '几'} 年不动这笔钱？",
            "如果下一季业绩不及预期，我的退出条件是什么？",
        ],
        "source": "rule",
        "model": "",
    }


def _salvage_fields(raw: str) -> dict[str, Any]:
    """模型输出被 max_tokens 截断时，抢救出能用的字段，避免整次调用白花钱。"""
    out: dict[str, Any] = {}
    for key in ("headline", "plain", "confidence"):
        m = re.search(r'"%s"\s*:\s*"((?:[^"\\]|\\.)*)"' % key, raw)
        if m:
            out[key] = m.group(1).strip()
    for key in ("why_now", "what_can_go_wrong", "questions"):
        m = re.search(r'"%s"\s*:\s*\[(.*?)\]' % key, raw, re.DOTALL)
        if m:
            out[key] = re.findall(r'"((?:[^"\\]|\\.)*)"', m.group(1))[:3]
    return out


def _call_llm(payload: dict[str, Any], llm_cfg: dict[str, str]) -> dict[str, Any]:
    prompt = PROMPT_TEMPLATE.format(payload=json.dumps(payload, ensure_ascii=False, separators=(",", ":")))
    url = f"{llm_cfg['base_url']}/chat/completions"
    headers = {"Authorization": f"Bearer {llm_cfg['api_key']}", "Content-Type": "application/json"}
    body = {
        "model": llm_cfg["model"],
        "messages": [{"role": "user", "content": prompt}],
        "temperature": 0.3,
        "max_tokens": 8000,
    }
    with httpx.Client(trust_env=not _is_domestic_endpoint(llm_cfg["base_url"]), timeout=120.0) as client:
        resp = client.post(url, headers=headers, json=body)
    if resp.status_code >= 400:
        raise RuntimeError(f"HTTP {resp.status_code}: {resp.text[:200]}")
    choice = resp.json().get("choices", [{}])[0]
    raw = choice.get("message", {}).get("content", "") or ""
    finish = choice.get("finish_reason")

    data: dict[str, Any] | None = None
    try:
        data = _extract_json_block(raw or "{}")
    except Exception:  # noqa: BLE001 - 截断/非严格 JSON，走抢救
        data = None
    if not isinstance(data, dict) or not str(data.get("plain") or "").strip():
        salvaged = _salvage_fields(raw)
        if len(str(salvaged.get("plain") or "")) >= 60:
            data = salvaged
        else:
            raise RuntimeError(f"输出不完整（finish_reason={finish}），已回退规则文案")
    if not str(data.get("plain") or "").strip():
        raise RuntimeError(f"输出缺少 plain 字段（finish_reason={finish}）")

    def _str_list(key: str, limit: int = 3) -> list[str]:
        val = data.get(key) or []
        if isinstance(val, str):
            val = [val]
        return [str(x).strip()[:120] for x in val if str(x).strip()][:limit]

    action = data.get("how_to_act") or {}
    if not isinstance(action, dict):
        action = {}
    return {
        "headline": str(data.get("headline") or "").strip()[:40],
        "plain": str(data.get("plain") or "").strip()[:900],
        "why_now": _str_list("why_now"),
        "what_can_go_wrong": _str_list("what_can_go_wrong"),
        "how_to_act": {
            "first": str(action.get("first") or "").strip()[:160],
            "add": str(action.get("add") or "").strip()[:160],
            "cut": str(action.get("cut") or "").strip()[:160],
        },
        "confidence": str(data.get("confidence") or "medium").strip().lower()[:10],
        "questions": _str_list("questions"),
        "source": "llm",
        "model": llm_cfg["model"],
    }


def _cache_get(symbol: str, fingerprint: str) -> dict[str, Any] | None:
    with get_conn() as conn:
        row = conn.execute(
            "SELECT payload_hash, model, content_json, created_at FROM ai_explain WHERE symbol = ?",
            (symbol,),
        ).fetchone()
    if not row or row["payload_hash"] != fingerprint:
        return None
    try:
        data = json.loads(row["content_json"] or "{}")
    except json.JSONDecodeError:
        return None
    if not isinstance(data, dict) or not data.get("plain"):
        return None
    data["cached"] = True
    data["created_at"] = row["created_at"]
    return data


def _cache_put(symbol: str, fingerprint: str, model: str, data: dict[str, Any]) -> None:
    with get_conn() as conn:
        conn.execute(
            """
            INSERT INTO ai_explain (symbol, payload_hash, model, content_json, created_at)
            VALUES (?, ?, ?, ?, datetime('now'))
            ON CONFLICT(symbol) DO UPDATE SET
                payload_hash = excluded.payload_hash,
                model = excluded.model,
                content_json = excluded.content_json,
                created_at = datetime('now')
            """,
            (symbol, fingerprint, model, json.dumps(data, ensure_ascii=False)),
        )
        conn.commit()


def _fill_gaps(out: dict[str, Any], card: dict[str, Any], payload: dict[str, Any]) -> dict[str, Any]:
    """模型没写全的字段用规则卡片补齐，保证界面上不出现空条目。"""
    filled: list[str] = []
    act = card.get("action") or {}
    hay = out.get("how_to_act") or {}
    merged_act = {
        "first": hay.get("first") or act.get("first", ""),
        "add": hay.get("add") or act.get("add", ""),
        "cut": hay.get("cut") or act.get("cut", ""),
    }
    if not (hay.get("first") and hay.get("add") and hay.get("cut")):
        filled.append("how_to_act")
    out["how_to_act"] = merged_act

    if not out.get("why_now"):
        out["why_now"] = [
            f"{c['question']}：{c['answer']}" for c in (card.get("checks") or []) if c.get("tone") in ("good", "warn")
        ][:3]
        filled.append("why_now")
    if not out.get("what_can_go_wrong"):
        out["what_can_go_wrong"] = (card.get("change_mind") or [])[:3]
        filled.append("what_can_go_wrong")
    if not out.get("questions"):
        years = payload.get("years_to_target")
        out["questions"] = [
            "这个便宜是市场情绪造成的，还是公司真的变差了？",
            f"我能不能接受 {years or '几'} 年不动这笔钱？",
            "如果下一季业绩不及预期，我的退出条件是什么？",
        ]
        filled.append("questions")
    if not out.get("plain"):
        out["plain"] = _rule_explain(payload, card)["plain"]
        filled.append("plain")
    if not out.get("headline"):
        out["headline"] = card.get("headline") or ""
        filled.append("headline")
    if filled:
        out["filled_fields"] = filled
    return out


def explain_stock(
    symbol: str,
    ctx: dict[str, Any],
    card: dict[str, Any],
    force: bool = False,
) -> dict[str, Any]:
    """生成「AI 一键解读」，失败自动降级到规则文案。"""
    payload = build_payload(ctx)
    fingerprint = hashlib.sha1(
        json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
    ).hexdigest()[:16]

    if not force:
        cached = _cache_get(symbol, fingerprint)
        if cached:
            return cached

    llm_cfg = get_llm_settings()
    if llm_cfg.get("api_key"):
        try:
            out = _call_llm(payload, llm_cfg)
            out = _fill_gaps(out, card, payload)
            out["cached"] = False
            _cache_put(symbol, fingerprint, llm_cfg.get("model", ""), out)
            return out
        except Exception as e:  # noqa: BLE001 - 任何失败都要降级而不是报错
            fallback = _rule_explain(payload, card)
            fallback["cached"] = False
            fallback["error"] = f"{type(e).__name__}: {e}"[:200]
            return fallback

    fallback = _rule_explain(payload, card)
    fallback["cached"] = False
    fallback["notice"] = "未配置 AI Key，已用规则文案生成解读；填入 Key 后可获得更贴合原文的分析"
    return fallback
