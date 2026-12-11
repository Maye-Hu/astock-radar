"""大模型财报 MD&A 与公告风险洞察分析器。

支持两种输入模式：
1. 用户粘贴公司年报 MD&A 段落；
2. 留空时自动聚合该股最新的财报快照 + 公告/研报事件摘要。
输出严格结构化结果：核心竞争优势（3 条）、潜在财务/经营风险（3 条）、市场情绪得分（0-100）。
支持 Mock 演示模式及无 Key 时的确定性规则兜底，保证演示环境永不报错。
"""

from __future__ import annotations

import json
import re
from typing import Any

import httpx

from app.ai.analyzer import _extract_json_block, _is_domestic_endpoint
from app.db import get_llm_settings

MDA_PROMPT = """你是一位资深的 A 股买方基本面研究员。请根据下面提供的上市公司财务摘要、近期公告/新闻及年报 MD&A 文本，提炼结构化洞察。

要求：
1. 必须严格输出 JSON，不要包含 markdown 代码块或多余解释文字。
2. `advantages` 必须为恰好 3 条字符串，每条 20~55 字，结合具体数据或业务壁垒；
3. `risks` 必须为恰好 3 条字符串，每条 20~55 字，指出具体的财务或经营隐患；
4. `sentiment_score` 为 0~100 整数（0 极度悲观，50 中性，100 极度乐观）；
5. `sentiment_label` 只能取：`积极`、`偏多`、`中性`、`偏空`、`谨慎` 之一；
6. `summary` 为 1~2 句总评（80 字以内）。

JSON 格式：
{{"advantages": ["...", "...", "..."], "risks": ["...", "...", "..."], "sentiment_score": 68, "sentiment_label": "偏多", "summary": "..."}}

分析材料：
{material}
"""


def _clip_score(v: Any, default: int = 55) -> int:
    try:
        n = int(round(float(v)))
        return max(0, min(100, n))
    except (TypeError, ValueError):
        return default


def _label_from_score(score: int) -> str:
    if score >= 75:
        return "积极"
    if score >= 60:
        return "偏多"
    if score >= 45:
        return "中性"
    if score >= 30:
        return "偏空"
    return "谨慎"


def build_auto_digest(
    symbol: str,
    stock_name: str,
    financials: list[dict[str, Any]],
    valuation: dict[str, Any] | None,
    events: list[dict[str, Any]],
) -> str:
    """当用户未手动粘贴 MD&A 时，自动聚合本地财报快照 + 公告/研报线索。"""
    parts: list[str] = [f"标的：{stock_name}（{symbol}）"]
    if financials:
        f0 = financials[0]
        rev = f0.get("revenue")
        np_ = f0.get("net_profit")
        ocf = f0.get("ocf")
        roe = f0.get("roe")
        yoy_p = f0.get("yoy_deducted_profit")
        debt = f0.get("debt_ratio")
        parts.append(
            f"最新财报（{f0.get('report_date', '')}）：ROE {roe or '-'}%，"
            f"营业收入 {round(rev/1e8, 2) if rev else '-'} 亿元，净利润 {round(np_/1e8, 2) if np_ else '-'} 亿元，"
            f"扣非净利同比 {yoy_p or '-'}%，资产负债率 {debt or '-'}%，"
            f"经营现金流/净利 {round(ocf/np_, 2) if (ocf and np_) else '-'}。"
        )
    if valuation:
        parts.append(
            f"估值概览：现价 {valuation.get('current_price') or '-'} 元，PE-TTM {valuation.get('pe_ttm') or '-'}x"
            f"（5年分位 {valuation.get('pe_percentile_5y') or '-'}%），PB {valuation.get('pb') or '-'}x，"
            f"安全边际 {valuation.get('time_adjusted_margin_pct') or valuation.get('margin_of_safety_pct') or '-'}%。"
        )
    if events:
        titles = [f"[{e.get('published_at', '')[:10]}] {e.get('title', '')}" for e in events[:6]]
        parts.append("近期公告与资讯：\n- " + "\n- ".join(titles))
    return "\n".join(parts)


def _mock_or_rule_insight(
    symbol: str,
    stock_name: str,
    text: str,
    financials: list[dict[str, Any]],
    valuation: dict[str, Any] | None,
    events: list[dict[str, Any]],
    source: str = "mock",
    note: str = "",
) -> dict[str, Any]:
    f0 = financials[0] if financials else {}
    roe = f0.get("roe")
    debt = f0.get("debt_ratio")
    yoy = f0.get("yoy_deducted_profit")
    np_ = f0.get("net_profit")
    ocf = f0.get("ocf")
    ocf_ratio = round(ocf / np_, 2) if (ocf is not None and np_ and np_ > 0) else None
    pe_pct = (valuation or {}).get("pe_percentile_5y")
    margin = (valuation or {}).get("time_adjusted_margin_pct")

    # 按公司真实指标与文本关键词推导合理情绪分
    score = 56
    if roe is not None:
        score += 10 if roe >= 15 else (4 if roe >= 10 else -8)
    if yoy is not None:
        score += 8 if yoy >= 15 else (-10 if yoy <= -15 else 0)
    if ocf_ratio is not None:
        score += 6 if ocf_ratio >= 0.9 else (-6 if ocf_ratio < 0.4 else 0)
    if margin is not None:
        score += 6 if margin >= 15 else (-6 if margin <= -15 else 0)
    if any(k in text for k in ("增长", "突破", "回购", "增持", "龙头", "扩产", "中标", "超预期")):
        score += 5
    if any(k in text for k in ("减持", "下滑", "亏损", "诉讼", "存货", "承压", "不及预期")):
        score -= 6
    score = _clip_score(score)

    adv = [
        f"盈利能力表现：最新报告期 ROE 达 {roe:.1f}%，{'显著高于行业均值，护城河稳固' if (roe or 0) >= 15 else '维持稳健水平'}。"
        if roe is not None
        else f"{stock_name}在核心主业具备规模与品牌优势，产品结构持续升级。",
        f"现金流与盈利质量：经营性现金流/净利润为 {ocf_ratio:.2f} 倍，{'回款能力强劲、利润含金量高' if ocf_ratio >= 0.85 else '具备一定现金创造能力'}。"
        if ocf_ratio is not None
        else "经营性现金流整体匹配业务扩张节奏，产业链议价能力稳定。",
        f"成长与估值安全垫：扣非净利同比 {yoy:+.1f}%，当前 PE 处于近 5 年 {pe_pct:.0f}% 分位，具备估值保护。"
        if (yoy is not None and pe_pct is not None)
        else "长期需求逻辑清晰，产能与研发投入有望转化为中长期业绩增量。",
    ]

    risks = [
        f"财务杠杆与负债压力：资产负债率 {debt:.1f}%，{'处于偏高水平，需关注利率与偿债波动' if (debt or 0) >= 65 else '需持续跟踪资本开支带来的负债变化'}。"
        if debt is not None
        else "需关注宏观经济波动及下游资本开支节奏放缓对订单兑现的扰动。",
        f"盈利波动风险：扣非净利同比 {yoy:+.1f}%，若行业竞争加剧或原材料价格反弹可能挤压净利率。"
        if yoy is not None
        else "行业价格战与产能周期切换可能阶段性压低毛利率与估值中枢。",
        "信息与外部环境风险：需跟踪大股东减持、海外关税/汇率波动以及财报应收账款周转变化。",
    ]

    if events:
        pos_cnt = sum(1 for e in events if e.get("ai_sentiment") == "positive")
        neg_cnt = sum(1 for e in events if e.get("ai_sentiment") == "negative")
        if neg_cnt > pos_cnt:
            risks[2] = f"近期公开事件中出现 {neg_cnt} 条偏负面线索（如监管/业绩/减持波动），短期情绪或承压。"
        elif pos_cnt > 0:
            adv[2] = f"近期捕捉到 {pos_cnt} 条积极事件催化（公告/研报正向跟踪），基本面预期边际向好。"

    label = _label_from_score(score)
    summary = (
        f"{stock_name}（{symbol}）综合财务与文本情绪得分 {score}/100（{label}）："
        f"{'盈利质量与现金流支撑较强，关注估值兑现节奏。' if score >= 60 else '基本面存在一定结构性承压点，建议严控安全边际。'}"
    )
    return {
        "symbol": symbol,
        "name": stock_name,
        "source": source,
        "note": note,
        "sentiment_score": score,
        "sentiment_label": label,
        "advantages": adv,
        "risks": risks,
        "summary": summary,
        "input_preview": text[:260],
    }


def analyze_mda_text(
    symbol: str,
    stock_name: str,
    text: str = "",
    use_mock: bool = False,
    financials: list[dict[str, Any]] | None = None,
    valuation: dict[str, Any] | None = None,
    events: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """执行财报 MD&A / 公告文本洞察；Mock 模式或无 Key 时自动降级不报错。"""
    fins = financials or []
    evs = events or []
    clean_text = (text or "").strip()
    auto_digest = build_auto_digest(symbol, stock_name, fins, valuation, evs)
    material = clean_text if clean_text else auto_digest
    if clean_text:
        material = f"{auto_digest}\n\n用户提供 MD&A / 研报正文：\n{clean_text[:5000]}"

    if use_mock:
        return _mock_or_rule_insight(
            symbol,
            stock_name,
            material,
            fins,
            valuation,
            evs,
            source="mock",
            note="已启用 Mock 演示模式（基于真实财报指标与事件生成结构化演示数据）",
        )

    settings = get_llm_settings()
    if not settings.get("api_key"):
        return _mock_or_rule_insight(
            symbol,
            stock_name,
            material,
            fins,
            valuation,
            evs,
            source="rule_fallback",
            note="未配置 LLM API Key，已自动切换为本地规则与财报量化洞察（可在右上角配置 Key 或开启 Mock 演示）",
        )

    url = f"{settings['base_url'].rstrip('/')}/chat/completions"
    headers = {"Authorization": f"Bearer {settings['api_key']}", "Content-Type": "application/json"}
    body = {
        "model": settings["model"],
        "messages": [{"role": "user", "content": MDA_PROMPT.format(material=material)}],
        "temperature": 0.2,
        "max_tokens": 1200,
    }
    try:
        trust_env = not _is_domestic_endpoint(settings["base_url"])
        with httpx.Client(timeout=45.0, trust_env=trust_env) as client:
            resp = client.post(url, headers=headers, json=body)
            resp.raise_for_status()
            data = resp.json()
        raw_content = data["choices"][0]["message"]["content"]
        parsed = _extract_json_block(raw_content)
        if not isinstance(parsed, dict):
            raise ValueError("LLM 返回非 JSON 结构")

        adv = [str(x).strip() for x in (parsed.get("advantages") or []) if str(x).strip()][:3]
        risks = [str(x).strip() for x in (parsed.get("risks") or []) if str(x).strip()][:3]
        score = _clip_score(parsed.get("sentiment_score"), 60)
        label = str(parsed.get("sentiment_label") or _label_from_score(score)).strip()
        if label not in ("积极", "偏多", "中性", "偏空", "谨慎"):
            label = _label_from_score(score)
        summary = str(parsed.get("summary") or "").strip()

        fallback = _mock_or_rule_insight(symbol, stock_name, material, fins, valuation, evs, source="llm")
        while len(adv) < 3:
            adv.append(fallback["advantages"][len(adv)])
        while len(risks) < 3:
            risks.append(fallback["risks"][len(risks)])
        if not summary:
            summary = fallback["summary"]

        return {
            "symbol": symbol,
            "name": stock_name,
            "source": "llm",
            "model": settings["model"],
            "note": f"由大模型 {settings['model']} 实时生成",
            "sentiment_score": score,
            "sentiment_label": label,
            "advantages": adv,
            "risks": risks,
            "summary": summary,
            "input_preview": material[:260],
        }
    except Exception as exc:
        return _mock_or_rule_insight(
            symbol,
            stock_name,
            material,
            fins,
            valuation,
            evs,
            source="rule_fallback",
            note=f"大模型调用超时或解析异常（{type(exc).__name__}），已自动降级为本地量化洞察",
        )
