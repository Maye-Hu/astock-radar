"""把数据库里的分析结果导出为一个纯静态网站（零依赖、可双击打开）。

产物：
  dist/site/index.html            总览 + 评分榜 + 全池表
  dist/site/<symbol>.html         每只股票的结论卡片 / 时间分档 / 六法 / 周期 / 风险 / 财务 / 事件
  dist/site/style.css
  dist/site.zip                   整站压缩包，可直接拖到 Cloudflare Pages / Netlify

用法：
  .venv\\Scripts\\python.exe scripts\\export_static.py
  .venv\\Scripts\\python.exe scripts\\export_static.py --limit 20
"""

from __future__ import annotations

import argparse
import html
import json
import shutil
import sqlite3
import zipfile
from datetime import datetime
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
OUT_DIR = ROOT / "dist" / "site"
ZIP_PATH = ROOT / "dist" / "site.zip"
SINGLE_PATH = ROOT / "dist" / "radar-snapshot.html"

import sys  # noqa: E402

if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.config import CONFIG  # noqa: E402
from app.db import list_stocks  # noqa: E402
from app.engine.cycle import STAGE_LABELS  # noqa: E402

STAGE_TONE = {
    "expansion": "good",
    "expansion_discount": "warn",
    "trough_repair": "info",
    "neutral": "mute",
    "late_cycle": "warn",
    "downturn_repricing": "bad",
}
LEVEL_TONE = {"buy": "good", "wait": "warn", "watch": "info", "avoid": "bad"}
LEVEL_LABEL = {"buy": "可以动手", "wait": "便宜，但要等", "watch": "先看着", "avoid": "别碰"}
LEVEL_CN = {"high": "高", "medium": "中", "low": "低"}
LEVEL_TONE_SMALL = {"high": "bad", "medium": "warn", "low": "mute"}
GRADE_TONE = {"strong_buy": "good", "buy": "good", "watch": "warn", "avoid": "bad"}
GRADE_TONE_CARD = {"strong_buy": "good", "buy": "good", "watch": "warn", "avoid": "bad"}

CSS = """
:root{--bg:#0b0f16;--panel:#131a26;--panel2:#0f1520;--line:#233047;--text:#dfe7f3;
--mute:#7f8ea6;--good:#2fbf71;--warn:#e0a02b;--bad:#e05a5a;--info:#4a90e2;--accent:#6ea8fe}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--text);
font:14px/1.65 -apple-system,"Segoe UI","Microsoft YaHei",system-ui,sans-serif}
a{color:var(--accent);text-decoration:none}
a:hover{text-decoration:underline}
.wrap{max-width:1180px;margin:0 auto;padding:22px 18px 60px}
header.top{display:flex;flex-wrap:wrap;align-items:baseline;gap:12px;margin-bottom:6px}
header.top h1{font-size:20px;margin:0;letter-spacing:.4px}
.stamp{color:var(--mute);font-size:12px}
.note{color:var(--mute);font-size:12.5px;margin:4px 0 18px}
.kpis{display:grid;grid-template-columns:repeat(auto-fit,minmax(140px,1fr));gap:10px;margin-bottom:20px}
.kpi{background:var(--panel);border:1px solid var(--line);border-radius:10px;padding:12px 14px}
.kpi .k{color:var(--mute);font-size:12px}
.kpi .v{font-size:22px;font-weight:700;margin-top:2px}
h2{font-size:15px;margin:26px 0 10px;padding-left:9px;border-left:3px solid var(--accent)}
table{width:100%;border-collapse:collapse;font-size:13px;background:var(--panel);
border:1px solid var(--line);border-radius:10px;overflow:hidden}
th,td{padding:8px 10px;text-align:right;border-bottom:1px solid var(--line);white-space:nowrap}
th{color:var(--mute);font-weight:600;font-size:12px;background:var(--panel2)}
th:first-child,td:first-child,th.l,td.l{text-align:left}
tr:last-child td{border-bottom:none}
tbody tr:hover{background:#182231}
.b{display:inline-block;padding:1px 7px;border-radius:999px;font-size:11.5px;
border:1px solid transparent;white-space:nowrap}
.b.good{color:var(--good);border-color:#1e6b45;background:#0f2a20}
.b.warn{color:var(--warn);border-color:#6b5220;background:#2a2210}
.b.bad{color:var(--bad);border-color:#6b2b2b;background:#2a1414}
.b.info{color:var(--info);border-color:#26507f;background:#101d2e}
.b.mute{color:var(--mute);border-color:#2a3546;background:#151c28}
.num-good{color:var(--good)}.num-bad{color:var(--bad)}.num-mute{color:var(--mute)}
.cards{display:grid;gap:14px}
.card{background:var(--panel);border:1px solid var(--line);border-radius:12px;padding:16px 18px}
.card.cc{border-left:4px solid var(--mute)}
.card.cc.good{border-left-color:var(--good)}
.card.cc.warn{border-left-color:var(--warn)}
.card.cc.info{border-left-color:var(--info)}
.card.cc.bad{border-left-color:var(--bad)}
.cc-head{display:flex;flex-wrap:wrap;gap:10px;align-items:center;margin-bottom:6px}
.cc-level{font-size:16px;font-weight:700}
.cc-headline{font-size:15.5px;line-height:1.7;margin:2px 0 14px}
.checks{display:grid;grid-template-columns:repeat(auto-fit,minmax(260px,1fr));gap:10px}
.check{border:1px solid var(--line);border-radius:9px;padding:10px 12px;background:var(--panel2);
border-top:3px solid var(--mute)}
.check.good{border-top-color:var(--good)}
.check.warn{border-top-color:var(--warn)}
.check.bad{border-top-color:var(--bad)}
.check.info{border-top-color:var(--info)}
.check .q{color:var(--mute);font-size:12px}
.check .a{font-weight:700;margin:2px 0 4px}
.check .d{font-size:12.5px;color:#b9c6d8;line-height:1.6}
.two{display:grid;grid-template-columns:repeat(auto-fit,minmax(300px,1fr));gap:14px}
.acts{display:grid;grid-template-columns:repeat(auto-fit,minmax(200px,1fr));gap:10px;margin-top:12px}
.act{background:var(--panel2);border:1px solid var(--line);border-radius:9px;padding:10px 12px}
.act .t{color:var(--mute);font-size:12px;margin-bottom:3px}
ul.plain{margin:6px 0 0;padding-left:18px;font-size:13px;line-height:1.8;color:#c3cfe0}
ul.plain li{margin-bottom:2px}
.mini{font-size:12.5px;color:#b9c6d8}
.grid2{display:grid;grid-template-columns:repeat(auto-fit,minmax(240px,1fr));gap:12px}
.kv{display:flex;justify-content:space-between;gap:10px;padding:5px 0;
border-bottom:1px dashed #1d2735;font-size:13px}
.kv:last-child{border-bottom:none}
.kv .k{color:var(--mute)}
.heat{font-variant-numeric:tabular-nums}
.discl{color:var(--mute);font-size:12px;margin-top:26px;border-top:1px solid var(--line);padding-top:12px}
.backlink{display:inline-block;margin-bottom:14px;font-size:13px}
.explain{background:#101826;border:1px solid #22314a;border-radius:10px;padding:14px 16px;margin-top:12px}
.explain .t{color:var(--accent);font-size:12.5px;margin-bottom:6px}
@media(max-width:760px){th,td{padding:6px 7px;font-size:12px}.wrap{padding:14px 10px 40px}}
"""


# ---------- 格式化 ----------
def e(value: Any) -> str:
    return html.escape("" if value is None else str(value))


def fnum(value: Any, digits: int = 2) -> str:
    if value is None:
        return "-"
    try:
        v = float(value)
    except (TypeError, ValueError):
        return "-"
    if v != v:  # NaN
        return "-"
    return f"{v:,.{digits}f}"


def fpct(value: Any, digits: int = 1, signed: bool = True) -> str:
    if value is None:
        return "-"
    try:
        v = float(value)
    except (TypeError, ValueError):
        return "-"
    if v != v:
        return "-"
    if abs(v) > 9999:
        return "-"
    return f"{v:+.{digits}f}%" if signed else f"{v:.{digits}f}%"


def pct_cls(value: Any) -> str:
    try:
        v = float(value)
    except (TypeError, ValueError):
        return "num-mute"
    if v >= 8:
        return "num-good"
    if v <= -8:
        return "num-bad"
    return "num-mute"


def yi(value: Any, digits: int = 1) -> str:
    if value is None:
        return "-"
    try:
        return f"{float(value) / 1e8:,.{digits}f}"
    except (TypeError, ValueError):
        return "-"


def badge(text: str, tone: str) -> str:
    return f'<span class="b {tone}">{e(text)}</span>'


# ---------- 组件 ----------
def render_checks(checks: list[dict] | None) -> str:
    if not checks:
        return ""
    parts = []
    for c in checks:
        tone = c.get("tone") or "mute"
        parts.append(
            f'<div class="check {e(tone)}"><div class="q">{e(c.get("question"))}</div>'
            f'<div class="a">{e(c.get("answer"))}</div>'
            f'<div class="d">{e(c.get("detail"))}</div></div>'
        )
    return f'<div class="checks">{"".join(parts)}</div>'


def render_conclusion(c: dict | None) -> str:
    if not c:
        return ""
    tone = LEVEL_TONE.get(str(c.get("level")), "mute")
    level_cn = c.get("level_cn") or LEVEL_LABEL.get(str(c.get("level")), "-")
    action = c.get("action") or {}
    acts = "".join(
        f'<div class="act"><div class="t">{t}</div><div>{e(v)}</div></div>'
        for t, v in (
            ("第一步", action.get("first")),
            ("什么时候加", action.get("add")),
            ("什么时候走", action.get("cut")),
            ("仓位纪律", action.get("size")),
            ("参考入场区间", action.get("entry_window")),
        )
        if v
    )
    watch = c.get("watch") or []
    change = c.get("change_mind") or []

    def _watch_item(w: Any) -> str:
        if isinstance(w, dict):
            metric = w.get("metric") or ""
            now = w.get("now") or ""
            rule = w.get("rule") or ""
            why = w.get("why") or ""
            head = f"<b>{e(metric)}</b>" if metric else ""
            if now:
                head += f' 现在 <b>{e(now)}</b>'
            tail = f"；{e(rule)}" if rule else ""
            why_html = f'<div class="mini">{e(why)}</div>' if why else ""
            return f"<li>{head}{tail}{why_html}</li>"
        return f"<li>{e(w)}</li>"

    def _change_item(w: Any) -> str:
        if isinstance(w, dict):
            trig = w.get("trigger") or w.get("if") or w.get("when") or ""
            mean = w.get("meaning") or w.get("then") or w.get("why") or ""
            return f"<li>{e(trig)}{('：' + e(mean)) if mean else ''}</li>"
        return f"<li>{e(w)}</li>"

    watch_html = (
        '<ul class="plain">' + "".join(_watch_item(w) for w in watch) + "</ul>"
        if watch
        else '<div class="mini">-</div>'
    )
    change_html = (
        '<ul class="plain">' + "".join(_change_item(w) for w in change) + "</ul>"
        if change
        else '<div class="mini">-</div>'
    )
    return f"""
    <div class="card cc {tone}">
      <div class="cc-head">
        <span class="b {tone}">结论</span>
        <span class="cc-level">{e(level_cn)}</span>
        <span class="mini">现价 {fnum(c.get("price"))} · 模型锚 {fnum(c.get("neutral_price"))}</span>
      </div>
      <div class="cc-headline">{e(c.get("headline"))}</div>
      {render_checks(c.get("checks"))}
      <div class="acts">{acts}</div>
      <div class="two" style="margin-top:14px">
        <div><div class="mini" style="color:var(--accent)">盯住这几个数</div>{watch_html}</div>
        <div><div class="mini" style="color:var(--accent)">什么情况说明判断错了</div>{change_html}</div>
      </div>
      <div class="two" style="margin-top:12px">
        <div class="mini"><b>适合谁：</b>{e(c.get("suitable_for"))}</div>
        <div class="mini"><b>不适合谁：</b>{e(c.get("not_suitable_for"))}</div>
      </div>
    </div>
    """


def render_time_plan(tp: dict | None) -> str:
    if not tp:
        return '<div class="mini">暂无时间维度数据</div>'
    rows = []
    for h in tp.get("horizons") or []:
        reach = badge("可达", "good") if h.get("reachable") else badge("未到", "mute")
        rows.append(
            "<tr>"
            f'<td class="l">{e(h.get("label"))}</td>'
            f'<td>{fnum(h.get("low"))} ~ {fnum(h.get("high"))}</td>'
            f'<td>{fnum(h.get("mid"))}</td>'
            f'<td class="{pct_cls(h.get("expected_return_pct"))}">{fpct(h.get("expected_return_pct"))}</td>'
            f'<td>{reach}</td>'
            "</tr>"
        )
    table = (
        '<table><thead><tr><th class="l">时间窗口</th><th>现实区间</th><th>中枢</th>'
        "<th>预期收益</th><th>能否到锚</th></tr></thead><tbody>"
        + "".join(rows)
        + "</tbody></table>"
    )
    kv = "".join(
        f'<div class="kv"><span class="k">{k}</span><span>{v}</span></div>'
        for k, v in (
            ("要求年化收益（你的门槛）", fpct(tp.get("hurdle_rate_pct"), 1, False)),
            ("模型隐含年化", fpct(tp.get("expected_cagr_pct"), 1, False)),
            ("到达锚价需要", f'{fnum(tp.get("years_to_target"), 1)} 年'),
            ("等待的时间成本", fpct(tp.get("time_cost_pct"), 1, False)),
            ("折现后的锚价", fnum(tp.get("discounted_anchor"))),
            ("扣时间成本后边际", fpct(tp.get("time_adjusted_margin_pct"))),
            ("兑现节奏", e(tp.get("time_verdict"))),
        )
    )
    return f'<div class="grid2"><div>{table}</div><div class="card" style="padding:12px 14px">{kv}</div></div>'


def render_cycle(cy: dict | None, valuation: dict | None) -> str:
    if not cy:
        return '<div class="mini">暂无行业周期数据</div>'
    stage = str(cy.get("stage") or "neutral")
    tone = STAGE_TONE.get(stage, "mute")
    label = cy.get("label") or STAGE_LABELS.get(stage, stage)
    reasons = cy.get("reasons") or []
    reasons_html = (
        '<ul class="plain">' + "".join(f"<li>{e(r)}</li>" for r in reasons) + "</ul>"
        if reasons
        else ""
    )
    kv = "".join(
        f'<div class="kv"><span class="k">{k}</span><span>{v}</span></div>'
        for k, v in (
            ("赛道阶段", badge(label, tone)),
            ("PE 中枢（5 年 → 2 年 → 最新）",
             f'{fnum(cy.get("pe_median_5y"), 1)} → {fnum(cy.get("pe_median_2y"), 1)} → {fnum(cy.get("pe_median_latest"), 1)}'),
            ("估值压缩幅度", fpct(cy.get("derating_pct"))),
            ("盈利同比中位", fpct(cy.get("earnings_yoy_median"))),
            ("盈利增速变化", fpct(cy.get("earnings_accel"))),
            ("赛道 60 日涨幅", fpct(cy.get("price_trend_60d_pct"))),
            ("目标价折价系数", fnum(cy.get("multiple_discount"), 2)),
            ("增速折让", fpct(cy.get("growth_haircut_pct"))),
            ("样本数", f'{cy.get("members") or "-"} 只'),
        )
    )
    peak = ""
    if valuation and valuation.get("peak_low_pe"):
        peak = '<div class="mini" style="margin-top:8px">⚠ 已识别峰值盈利：当前低 PE 可能来自周期顶部利润，模型已用正常化 EPS 折价。</div>'
    return f'<div class="card" style="padding:12px 14px">{kv}{peak}{reasons_html}</div>'


def render_methods(m: dict | None) -> str:
    if not m or not m.get("methods"):
        return '<div class="mini">暂无多方法数据</div>'
    rows = []
    for item in m["methods"]:
        w = item.get("weight")
        rows.append(
            "<tr>"
            f'<td class="l">{e(item.get("name"))}</td>'
            f'<td>{fnum(item.get("value"))}</td>'
            f'<td class="{pct_cls(item.get("upside_pct"))}">{fpct(item.get("upside_pct"))}</td>'
            f'<td>{fnum((float(w) * 100) if w is not None else None, 0)}%</td>'
            f'<td class="l mini">{e(item.get("note"))}</td>'
            "</tr>"
        )
    table = (
        '<table><thead><tr><th class="l">方法</th><th>每股价值</th><th>相对现价</th>'
        '<th>权重</th><th class="l">依据</th></tr></thead><tbody>'
        + "".join(rows)
        + "</tbody></table>"
    )
    head = (
        f'<div class="kv"><span class="k">加权共识</span><span><b>{fnum(m.get("consensus"))}</b> '
        f'({fpct(m.get("consensus_upside_pct"))})</span></div>'
        f'<div class="kv"><span class="k">方法区间</span><span>{fnum(m.get("low"))} ~ {fnum(m.get("high"))}</span></div>'
        f'<div class="kv"><span class="k">方法分歧度</span><span>{fpct(m.get("dispersion_pct"), 1, False)} · {e(m.get("agreement_cn"))}</span></div>'
    )
    return f'{head}{table}'


def render_risk(r: dict | None) -> str:
    if not r:
        return '<div class="mini">暂无风险数据</div>'
    grade = str(r.get("risk_grade") or "unknown")
    tone = {"high": "bad", "medium": "warn", "low": "good"}.get(grade, "mute")
    dims = r.get("dimensions") or {}
    dim_html = ""
    for key, cn in (("financial", "财务风险"), ("valuation", "估值风险"), ("market", "市场风险")):
        items = dims.get(key) or []
        lis_parts = []
        for i in items:
            lv = str(i.get("level"))
            lis_parts.append(
                f'<li>{badge(LEVEL_CN.get(lv, "-"), LEVEL_TONE_SMALL.get(lv, "mute"))} '
                f'{e(i.get("text"))}</li>'
            )
        lis = "".join(lis_parts)
        score = (r.get("dimension_scores") or {}).get(key)
        dim_html += (
            f'<div><div class="mini" style="color:var(--accent)">{cn}（{fnum(score, 0)} 分）</div>'
            f'<ul class="plain">{lis or "<li>-</li>"}</ul></div>'
        )
    stress = r.get("stress") or []
    stress_rows = "".join(
        "<tr>"
        f'<td class="l">{e(s.get("name"))}</td>'
        f'<td>{fnum(s.get("target"))}</td>'
        f'<td class="{pct_cls(s.get("drawdown_pct"))}">{fpct(s.get("drawdown_pct"))}</td>'
        f'<td class="l mini">{e(s.get("note"))}</td>'
        "</tr>"
        for s in stress
    )
    stress_table = (
        '<table><thead><tr><th class="l">压力情景</th><th>对应股价</th><th>相对现价</th>'
        '<th class="l">说明</th></tr></thead><tbody>'
        + stress_rows
        + "</tbody></table>"
        if stress_rows
        else ""
    )
    return f"""
    <div class="kv"><span class="k">综合风险分</span><span><b>{fnum(r.get("risk_score"), 0)}</b> / 100 {badge(r.get("risk_grade_cn") or grade, tone)}</span></div>
    <div class="two" style="margin-top:10px">{dim_html}</div>
    {f'<div style="margin-top:14px">{stress_table}</div>' if stress_table else ''}
    """


def render_financials(rows: list[dict] | None) -> str:
    if not rows:
        return '<div class="mini">暂无财务数据</div>'
    body = []
    for f in rows[:8]:
        body.append(
            "<tr>"
            f'<td class="l">{e(f.get("report_date"))}</td>'
            f'<td>{fnum(f.get("eps"))}</td>'
            f'<td>{fnum(f.get("roe"), 1)}</td>'
            f'<td>{yi(f.get("revenue"))}</td>'
            f'<td>{yi(f.get("net_profit"))}</td>'
            f'<td class="{pct_cls(f.get("yoy_deducted_profit"))}">{fpct(f.get("yoy_deducted_profit"))}</td>'
            f'<td>{fnum(f.get("debt_ratio"), 1)}</td>'
            f'<td>{yi(f.get("ocf"))}</td>'
            "</tr>"
        )
    return (
        '<table><thead><tr><th class="l">报告期</th><th>EPS</th><th>ROE%</th><th>营收(亿)</th>'
        "<th>净利(亿)</th><th>扣非同比</th><th>负债率%</th><th>现金流(亿)</th></tr></thead><tbody>"
        + "".join(body)
        + "</tbody></table>"
    )


def render_events(rows: list[dict] | None) -> str:
    if not rows:
        return '<div class="mini">暂无事件</div>'
    lis = []
    for ev in rows[:8]:
        title = e(ev.get("title"))
        url = ev.get("url")
        link = f'<a href="{e(url)}" target="_blank" rel="noopener">{title}</a>' if url else title
        meta = " · ".join(
            x
            for x in (
                e(ev.get("published_at") or ""),
                e(ev.get("source") or ""),
                e(ev.get("ai_sentiment") or ""),
            )
            if x
        )
        lis.append(f'<li>{link}<div class="mini">{meta}</div></li>')
    return '<ul class="plain">' + "".join(lis) + "</ul>"


def render_deep(d: dict | None) -> str:
    if not d:
        return '<div class="mini">这只票还没做公告全文精读（门槛：扣时间成本后边际 ≥ 20%）。</div>'
    verdict_cn = {
        "undervalued_opportunity": ("低估机会", "good"),
        "neutral_wait": ("中性观望", "warn"),
        "value_trap": ("价值陷阱", "bad"),
    }.get(str(d.get("verdict")), (str(d.get("verdict") or "-"), "mute"))
    kv = "".join(
        f'<div class="kv"><span class="k">{k}</span><span>{v}</span></div>'
        for k, v in (
            ("AI 判断", badge(verdict_cn[0], verdict_cn[1])),
            ("边际可信度", e(d.get("margin_credibility") or "-")),
            ("兑现所需月数", f'{fnum(d.get("time_to_thesis_months"), 0)} 个月'),
            ("精读档位", e(d.get("gate_tier") or "-")),
            ("摘录字数", f'{fnum(d.get("excerpt_chars"), 0)} 字'),
        )
    )
    thesis = d.get("core_thesis") or ""
    risk = d.get("time_risk") or ""
    cats = d.get("catalysts") or []
    risks = d.get("risks") or []
    extra = ""
    if cats:
        extra += '<div class="mini" style="color:var(--good);margin-top:8px">催化</div><ul class="plain">' + "".join(
            f"<li>{e(c)}</li>" for c in cats
        ) + "</ul>"
    if risks:
        extra += '<div class="mini" style="color:var(--bad);margin-top:8px">风险</div><ul class="plain">' + "".join(
            f"<li>{e(c)}</li>" for c in risks
        ) + "</ul>"
    doc = d.get("doc_url")
    doc_html = f'<div style="margin-top:8px"><a href="{e(doc)}" target="_blank" rel="noopener">查看公告原文</a></div>' if doc else ""
    return f'<div class="card" style="padding:12px 14px">{kv}<div style="margin-top:10px">{e(thesis)}</div>{f"<div class=mini style=margin-top:6px>时间风险：{e(risk)}</div>" if risk else ""}{extra}{doc_html}</div>'


def load_ai_explain(symbol: str) -> dict | None:
    db_path = Path(CONFIG.db_path) if not Path(CONFIG.db_path).is_absolute() else Path(CONFIG.db_path)
    if not db_path.exists():
        return None
    try:
        conn = sqlite3.connect(str(db_path))
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            "SELECT content_json, model, created_at FROM ai_explain WHERE symbol = ?", (symbol,)
        ).fetchone()
        conn.close()
    except sqlite3.Error:
        return None
    if not row:
        return None
    try:
        data = json.loads(row["content_json"])
    except (TypeError, ValueError):
        return None
    data["_model"] = row["model"]
    data["_created_at"] = row["created_at"]
    return data


def render_ai_explain(x: dict | None) -> str:
    if not x:
        return ""
    src = "AI 生成" if x.get("source") == "llm" else "规则生成"
    parts = [
        f'<div class="explain"><div class="t">AI 一键解读 · {src} · 置信 {e(x.get("confidence") or "-")}'
        f'{" · 缓存于 " + e(x.get("_created_at")) if x.get("_created_at") else ""}</div>',
        f'<div style="font-weight:700;margin-bottom:6px">{e(x.get("headline"))}</div>',
        f'<div style="line-height:1.85">{e(x.get("plain"))}</div>',
    ]
    act = x.get("how_to_act") or {}
    if isinstance(act, dict) and act:
        cells = "".join(
            f'<div class="act"><div class="t">{t}</div><div>{e(act.get(k))}</div></div>'
            for k, t in (("first", "第一步"), ("add", "什么时候加"), ("cut", "什么时候走"))
            if act.get(k)
        )
        parts.append(f'<div class="acts">{cells}</div>')
    for key, title, tone in (
        ("why_now", "为什么是现在", "var(--good)"),
        ("what_can_go_wrong", "可能哪里出错", "var(--bad)"),
        ("questions", "动手前先问自己", "var(--accent)"),
    ):
        items = x.get(key) or []
        if items:
            lis = "".join(f"<li>{e(i)}</li>" for i in items)
            parts.append(f'<div class="mini" style="color:{tone};margin-top:10px">{title}</div><ul class="plain">{lis}</ul>')
    parts.append("</div>")
    return "".join(parts)


def render_rank(r: dict | None) -> str:
    if not r or r.get("score") is None:
        return ""
    grade = str(r.get("grade"))
    tone = {"strong_buy": "good", "buy": "good", "watch": "warn", "avoid": "bad"}.get(grade, "mute")
    return (
        f'<div class="kv"><span class="k">综合值得买评分</span>'
        f'<span><b>{fnum(r.get("score"), 1)}</b> / 100 {badge(r.get("grade_cn") or grade, tone)}</span></div>'
    )


# ---------- 页面 ----------
FAVICON = (
    "data:image/svg+xml,"
    "%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 100 100'%3E"
    "%3Crect width='100' height='100' rx='22' fill='%230b0f16'/%3E"
    "%3Cpath d='M20 70 L38 45 L54 58 L80 25' stroke='%232fbf71' stroke-width='9' "
    "fill='none' stroke-linecap='round' stroke-linejoin='round'/%3E%3C/svg%3E"
)

SITE_DESC = "A股估值雷达：用历史分位、时间成本与行业周期三重复核判断便宜与贵，给出可执行的持有周期与风险提示。"


def page(title: str, body: str, generated_at: str) -> str:
    return f"""<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{e(title)}</title>
<meta name="description" content="{e(SITE_DESC)}">
<meta name="theme-color" content="#0b0f16">
<meta property="og:type" content="website">
<meta property="og:title" content="{e(title)}">
<meta property="og:description" content="{e(SITE_DESC)}">
<link rel="icon" href="{FAVICON}">
<link rel="stylesheet" href="style.css"></head>
<body><div class="wrap">{body}
<div class="discl">静态快照 · 生成于 {e(generated_at)} · 数据来自公开行情与公告，仅用于研究记录，不构成投资建议。</div>
</div></body></html>"""


def render_index_body(
    stocks: list[dict], generated_at: str, link_href=None, subtitle: str = ""
) -> str:
    if link_href is None:
        link_href = lambda sym: f"{sym}.html"  # noqa: E731
    scored = [s for s in stocks if (s.get("rank") or {}).get("score") is not None]
    scored.sort(key=lambda s: -(s["rank"]["score"] or 0))
    def _status(s):
        return str((s.get("stock") or {}).get("valuation_status") or "")

    undervalued = sum(1 for s in stocks if _status(s) == "undervalued")
    long_dated = sum(1 for s in stocks if _status(s) == "long_dated")
    overvalued = sum(1 for s in stocks if _status(s) == "overvalued")
    high_risk = sum(1 for s in stocks if (s.get("risk") or {}).get("risk_grade") == "high")
    hype = sum(1 for s in stocks if (s.get("valuation") or {}).get("hype_warning"))

    kpi = "".join(
        f'<div class="kpi"><div class="k">{k}</div><div class="v" style="color:{c}">{v}</div></div>'
        for k, v, c in (
            ("监控标的", len(stocks), "var(--text)"),
            ("低估且能等（可动手）", undervalued, "var(--good)"),
            ("便宜但兑现慢", long_dated, "var(--warn)"),
            ("估值偏贵", overvalued, "var(--bad)"),
            ("高风险标的", high_risk, "var(--bad)"),
            ("情绪预警", hype, "var(--warn)"),
        )
    )

    top_rows = ""
    for i, s in enumerate(scored[:12], 1):
        r = s.get("rank") or {}
        vv = s.get("valuation") or {}
        stt = s.get("stock") or {}
        top_rows += (
            "<tr>"
            f"<td>{i}</td>"
            f'<td class="l"><a href="{link_href(str(stt.get("symbol") or ""))}">{e(stt.get("name"))}</a> '
            f'<span class="num-mute">{e(stt.get("symbol") or "")}</span></td>'
            f'<td class="l mini">{e(stt.get("sector_name") or "-")}</td>'
            f'<td>{fnum(vv.get("current_price"))}</td>'
            f'<td class="{pct_cls(vv.get("margin_raw_pct"))}">{fpct(vv.get("margin_raw_pct"))}</td>'
            f'<td class="{pct_cls(vv.get("time_adjusted_margin_pct"))}">{fpct(vv.get("time_adjusted_margin_pct"))}</td>'
            f'<td>{fnum((vv.get("time_plan") or {}).get("years_to_target"), 1)}</td>'
            f'<td>{badge(r.get("grade_cn") or "-", GRADE_TONE.get(str(r.get("grade")), "mute"))}</td>'
            f'<td><b>{fnum(r.get("score"), 1)}</b></td>'
            "</tr>"
        )
    top_table = (
        '<table><thead><tr><th>#</th><th class="l">标的</th><th class="l">赛道</th><th>现价</th>'
        "<th>名义边际</th><th>扣时间成本</th><th>兑现(年)</th><th>评级</th><th>评分</th></tr></thead>"
        f"<tbody>{top_rows}</tbody></table>"
        if top_rows
        else '<div class="mini">暂无评分数据</div>'
    )

    all_rows = []
    for s in stocks:
        v = s.get("valuation") or {}
        st = s.get("stock") or {}
        stage = str(v.get("cycle_stage") or "neutral")
        all_rows.append(
            "<tr>"
            f'<td class="l"><a href="{link_href(str(st.get("symbol") or ""))}">{e(st.get("name"))}</a></td>'
            f'<td>{e(st.get("symbol") or "")}</td>'
            f'<td class="l mini">{e(st.get("sector_name") or "-")}</td>'
            f'<td>{fnum(v.get("current_price"))}</td>'
            f'<td>{fnum(v.get("neutral_price"))}</td>'
            f'<td class="{pct_cls(v.get("margin_raw_pct"))}">{fpct(v.get("margin_raw_pct"))}</td>'
            f'<td class="{pct_cls(v.get("time_adjusted_margin_pct"))}">{fpct(v.get("time_adjusted_margin_pct"))}</td>'
            f'<td>{fnum((v.get("time_plan") or {}).get("years_to_target"), 1)}</td>'
            f'<td>{badge(STAGE_LABELS.get(stage, stage), STAGE_TONE.get(stage, "mute"))}</td>'
            f'<td>{fnum(v.get("pe_ttm"), 1)}</td>'
            f'<td class="mini">{e(v.get("status_cn") or "-")}</td>'
            "</tr>"
        )
    all_table = (
        '<table><thead><tr><th class="l">名称</th><th>代码</th><th class="l">赛道</th><th>现价</th>'
        "<th>模型锚</th><th>名义边际</th><th>扣时间成本</th><th>兑现(年)</th><th>行业周期</th>"
        "<th>PE</th><th class='l'>状态</th></tr></thead><tbody>"
        + "".join(all_rows)
        + "</tbody></table>"
    )

    guide = """
    <div class="card" style="padding:14px 16px">
      <div class="mini" style="line-height:1.9">
      <b>这张表怎么读：</b><br>
      · <b>名义边际</b>＝模型认为的合理价 ÷ 现价，不考虑时间，容易高估。<br>
      · <b>扣时间成本</b>＝按你的门槛年化把锚价折现到今天再算，这才是真正属于你的空间；负值表示等下来不划算。<br>
      · <b>兑现(年)</b>＝现价走到锚价需要几年，超过 3 年就是「便宜但要等」。<br>
      · <b>行业周期</b>＝同行 PE 中枢与盈利增速的变化方向，用来识别「低 PE 陷阱」（景气拐点降估值时，低 PE 不代表便宜）。<br>
      · 点任意名字进详情页，能看到结论卡片、时间分档、六法交叉验证、风险与压力测试。
      </div>
    </div>
    """
    body = f"""
    <header class="top"><h1>A股估值雷达 · 静态快照</h1>
      <span class="stamp">共 {len(stocks)} 只 · 生成于 {e(generated_at)}</span></header>
    <div class="note">判断口径：历史分位 + 时间成本 + 行业周期三重复核；安全边际会被时间与周期折价。</div>
    <div class="kpis">{kpi}</div>
    <h2>最值得买（综合评分）</h2>
    {top_table}
    <div style="margin-top:14px">{guide}</div>
    <h2>全池明细（按扣时间成本后边际排序）</h2>
    {all_table}
    """
    if subtitle:
        body = body.replace("</header>", "</header>\n" + subtitle, 1)
    return body


def render_index(stocks: list[dict], generated_at: str, subtitle: str = "") -> str:
    return page(
        "A股估值雷达 · 静态快照",
        render_index_body(stocks, generated_at, subtitle=subtitle),
        generated_at,
    )


def render_stock_inner(
    b: dict, generated_at: str, back_href: str = "index.html"
) -> tuple[str, str]:
    st = b.get("stock") or {}
    v = b.get("valuation") or {}
    tp = v.get("time_plan") or {}
    symbol = str(st.get("symbol") or v.get("symbol") or "")
    name = st.get("name") or symbol
    stage = str(v.get("cycle_stage") or "neutral")
    head_kv = "".join(
        f'<div class="kv"><span class="k">{k}</span><span>{val}</span></div>'
        for k, val in (
            ("现价", fnum(v.get("current_price"))),
            ("模型锚（中性）", fnum(v.get("neutral_price"))),
            ("名义安全边际", fpct(v.get("margin_raw_pct"))),
            ("扣时间成本后边际", fpct(v.get("time_adjusted_margin_pct"))),
            ("兑现年数 / 节奏", f'{fnum(tp.get("years_to_target"), 1)} 年 · {e(v.get("time_label") or "-")}'),
            ("PE(TTM) / 5年分位", f'{fnum(v.get("pe_ttm"), 1)} / {fpct(v.get("pe_percentile_5y"), 0, False)}'),
            ("PB 5年分位", fpct(v.get("pb_percentile_5y"), 0, False)),
            ("行业周期", badge(STAGE_LABELS.get(stage, stage), STAGE_TONE.get(stage, "mute"))),
            ("状态", e(v.get("status_cn") or "-")),
        )
    )
    summary = v.get("summary_text") or ""
    ai = load_ai_explain(symbol)
    ai_html = render_ai_explain(ai) or (
        '<div class="mini" style="margin:8px 0 0">这条还没生成 AI 解读'
        "（在本机详情页点一次「AI 一键解读」，重新导出即可带上）。</div>"
    )
    body = f"""
    <a class="backlink" href="{back_href}">← 返回总览</a>
    <header class="top"><h1>{e(name)} <span class="num-mute">{e(symbol)}</span></h1>
      <span class="stamp">{e(st.get("sector_name") or "-")} · 生成于 {e(generated_at)}</span></header>
    <div class="cards">
      {render_conclusion(b.get("conclusion"))}
      {ai_html}
      <div class="card" style="padding:12px 14px">{render_rank(b.get("rank"))}{head_kv}
        <div class="mini" style="margin-top:10px;line-height:1.85">{e(summary)}</div></div>
      <h2>估值与时间：不同持有时长能看到什么</h2>
      {render_time_plan(tp)}
      <h2>六法交叉验证</h2>
      <div class="card" style="padding:12px 14px">{render_methods(b.get("methods"))}</div>
      <h2>行业周期</h2>
      {render_cycle(b.get("sector_cycle"), v)}
      <h2>风险与压力测试</h2>
      <div class="card" style="padding:12px 14px">{render_risk(b.get("risk"))}</div>
      <h2>公告全文精读</h2>
      {render_deep(b.get("deep_report"))}
      <h2>财务快照（最近几期）</h2>
      {render_financials(b.get("financials"))}
      <h2>近期事件</h2>
      {render_events(b.get("events"))}
    </div>
    """
    return f"{name} {symbol} · 估值雷达", body


def render_stock(b: dict, generated_at: str) -> str:
    title, body = render_stock_inner(b, generated_at)
    return page(title, body, generated_at)


def main() -> int:
    parser = argparse.ArgumentParser(description="导出静态网站快照")
    parser.add_argument("--limit", type=int, default=0, help="只导出评分最高的 N 只（0=全部）")
    parser.add_argument("--no-single", action="store_true", help="不生成单文件版")
    args = parser.parse_args()

    from app.main import _stock_bundle

    rows = list_stocks()
    symbols = [r["symbol"] for r in rows if r.get("symbol")]
    generated_at = datetime.now().strftime("%Y-%m-%d %H:%M")

    import sqlite3 as _sq

    status_map: dict[str, str] = {}
    try:
        _c = _sq.connect(str(CONFIG.db_path))
        for _sym, _st in _c.execute("SELECT symbol, valuation_status FROM valuations"):
            status_map[_sym] = _st
        _c.close()
    except _sq.Error as _exc:
        print("  读取估值状态失败:", _exc)

    bundles: list[dict] = []
    for sym in symbols:
        try:
            b = _stock_bundle(sym)
            stock = b.setdefault("stock", {})
            stock["valuation_status"] = status_map.get(sym)
            bundles.append(b)
        except Exception as exc:  # noqa: BLE001
            print(f"  跳过 {sym}: {exc}")

    if args.limit:
        bundles.sort(key=lambda b: -(((b.get("rank") or {}).get("score")) or 0))
        bundles = bundles[: args.limit]

    bundles.sort(
        key=lambda b: -(((b.get("valuation") or {}).get("time_adjusted_margin_pct")) or -999)
    )

    if OUT_DIR.exists():
        shutil.rmtree(OUT_DIR)
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    (OUT_DIR / "style.css").write_text(CSS, encoding="utf-8")

    index_html = render_index(bundles, generated_at)
    (OUT_DIR / "index.html").write_text(index_html, encoding="utf-8")

    for b in bundles:
        symbol = str((b.get("stock") or {}).get("symbol") or (b.get("valuation") or {}).get("symbol"))
        (OUT_DIR / f"{symbol}.html").write_text(render_stock(b, generated_at), encoding="utf-8")

    # 平台配套文件：404 / robots / 缓存头 / 关闭 Jekyll
    notfound_body = """
    <header class="top"><h1>页面不存在</h1></header>
    <div class="note">这个地址可能已经失效，或者链接输错了。</div>
    <div class="card" style="padding:14px 16px">
      <a href="index.html">← 回到总览页</a>
    </div>
    """
    (OUT_DIR / "404.html").write_text(
        page("页面不存在 · A股估值雷达", notfound_body, generated_at), encoding="utf-8"
    )
    (OUT_DIR / "robots.txt").write_text(
        "User-agent: *\nAllow: /\n", encoding="utf-8"
    )
    (OUT_DIR / "_headers").write_text(
        "/*\n"
        "  X-Content-Type-Options: nosniff\n"
        "  X-Frame-Options: SAMEORIGIN\n"
        "  Referrer-Policy: strict-origin-when-cross-origin\n"
        "  Cache-Control: public, max-age=300\n",
        encoding="utf-8",
    )
    (OUT_DIR / ".nojekyll").write_text("", encoding="utf-8")

    if ZIP_PATH.exists():
        ZIP_PATH.unlink()
    with zipfile.ZipFile(ZIP_PATH, "w", zipfile.ZIP_DEFLATED, compresslevel=9) as zf:
        for path in OUT_DIR.rglob("*"):
            if path.is_file():
                zf.write(path, path.relative_to(OUT_DIR))

    single_note = ""
    if not args.no_single:
        sections = []
        for b in bundles:
            sym = str((b.get("stock") or {}).get("symbol") or "")
            if not sym:
                continue
            _, frag = render_stock_inner(b, generated_at, back_href="#home")
            sections.append(f'<section class="detail" id="s-{e(sym)}" hidden>{frag}</section>')
        home = render_index_body(
            bundles,
            generated_at,
            link_href=lambda sym: f"#s-{sym}",
            subtitle='<div class="note">单文件版：点名字看详情，浏览器「后退」回到列表。'
                     '可直接转发，双击就能打开。</div>',
        )
        single_html = f"""<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>A股估值雷达 · 单文件快照</title>
<meta name="description" content="{e(SITE_DESC)}">
<meta name="theme-color" content="#0b0f16">
<link rel="icon" href="{FAVICON}">
<style>{CSS}</style></head>
<body><div class="wrap"><div id="home">{home}</div>
{"".join(sections)}
<div class="discl">静态快照 · 生成于 {e(generated_at)} · 数据来自公开行情与公告，仅用于研究记录，不构成投资建议。</div>
</div>
<script>
(function () {{
  function route() {{
    var h = location.hash.replace('#', '');
    var inDetail = h.indexOf('s-') === 0;
    document.querySelectorAll('section.detail').forEach(function (el) {{
      el.hidden = !(inDetail && el.id === h);
    }});
    var home = document.getElementById('home');
    if (home) home.hidden = inDetail;
    window.scrollTo(0, 0);
  }}
  window.addEventListener('hashchange', route);
  route();
}})();
</script>
</body></html>"""
        SINGLE_PATH.write_text(single_html, encoding="utf-8")
        single_note = f"，单文件版 {SINGLE_PATH.name} ({SINGLE_PATH.stat().st_size / 1024:.0f} KB)"

    total_kb = sum(p.stat().st_size for p in OUT_DIR.rglob("*")) / 1024
    print(f"已导出 {len(bundles)} 只股票 → {OUT_DIR}")
    print(f"页面体积 {total_kb:.0f} KB，压缩包 {ZIP_PATH} ({ZIP_PATH.stat().st_size / 1024:.0f} KB){single_note}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
