/**
 * 模块一：基本面与估值深度分析 Tab 扩展
 * 财务与杜邦拆解 | PE/PB 分位带 | 交互式 DCF & 热力图 | AI 财报/MD&A 洞察
 */
(function (global) {
  const fundState = {
    symbol: null,
    activeTab: "overview",
    years: 5,
    bandMode: "pe",
    dcfTimer: null,
    cache: {},
  };

  function fmtNum(v, digits = 2, suffix = "") {
    if (v === null || v === undefined || Number.isNaN(Number(v))) return "-";
    return Number(v).toFixed(digits) + suffix;
  }

  function setAnalysisYears(years) {
    fundState.years = Number(years) === 3 ? 3 : 5;
    document.querySelectorAll("[data-fund-years]").forEach((btn) => {
      btn.classList.toggle("on", Number(btn.dataset.fundYears) === fundState.years);
    });
    if (fundState.symbol) {
      delete fundState.cache[`dupont:${fundState.symbol}`];
      delete fundState.cache[`bands:${fundState.symbol}`];
      if (fundState.activeTab === "dupont") loadDupontTab(fundState.symbol);
      if (fundState.activeTab === "bands") loadBandsTab(fundState.symbol);
    }
  }

  function injectSubTabs(symbol) {
    fundState.symbol = symbol;
    const body = document.getElementById("detailBody");
    if (!body) return;

    // 把原有综合估值内容包进 fundTab-overview
    const originalHtml = body.innerHTML;
    body.innerHTML = `
      <div class="subtabs" id="fundSubtabs">
        <button class="subtab ${fundState.activeTab === "overview" ? "on" : ""}" data-ftab="overview" onclick="FundStudio.switchTab('overview')">综合估值与结论</button>
        <button class="subtab ${fundState.activeTab === "dupont" ? "on" : ""}" data-ftab="dupont" onclick="FundStudio.switchTab('dupont')">财务与杜邦</button>
        <button class="subtab ${fundState.activeTab === "bands" ? "on" : ""}" data-ftab="bands" onclick="FundStudio.switchTab('bands')">PE/PB分位带</button>
        <button class="subtab ${fundState.activeTab === "dcf" ? "on" : ""}" data-ftab="dcf" onclick="FundStudio.switchTab('dcf')">交互式DCF</button>
        <button class="subtab ${fundState.activeTab === "mda" ? "on" : ""}" data-ftab="mda" onclick="FundStudio.switchTab('mda')">AI财报洞察</button>
      </div>
      <div id="fundPane-overview" class="fund-pane ${fundState.activeTab === "overview" ? "on" : ""}">${originalHtml}</div>
      <div id="fundPane-dupont" class="fund-pane ${fundState.activeTab === "dupont" ? "on" : ""}"></div>
      <div id="fundPane-bands" class="fund-pane ${fundState.activeTab === "bands" ? "on" : ""}"></div>
      <div id="fundPane-dcf" class="fund-pane ${fundState.activeTab === "dcf" ? "on" : ""}"></div>
      <div id="fundPane-mda" class="fund-pane ${fundState.activeTab === "mda" ? "on" : ""}"></div>
    `;
    loadActiveTabData();
  }

  function switchTab(tab) {
    fundState.activeTab = tab;
    document.querySelectorAll("#fundSubtabs .subtab").forEach((b) => {
      b.classList.toggle("on", b.dataset.ftab === tab);
    });
    document.querySelectorAll(".fund-pane").forEach((p) => {
      p.classList.toggle("on", p.id === `fundPane-${tab}`);
    });
    loadActiveTabData();
  }

  function loadActiveTabData() {
    const sym = fundState.symbol;
    if (!sym) return;
    if (fundState.activeTab === "dupont") loadDupontTab(sym);
    else if (fundState.activeTab === "bands") loadBandsTab(sym);
    else if (fundState.activeTab === "dcf") loadDcfTab(sym);
    else if (fundState.activeTab === "mda") renderMdaSkeleton(sym);
  }

  async function loadDupontTab(sym) {
    const pane = document.getElementById("fundPane-dupont");
    if (!pane) return;
    pane.innerHTML = `<div class="empty-hint">正在计算近 ${fundState.years} 年杜邦拆解与盈利质量...</div>`;
    try {
      const d = await global.api(`/api/stocks/${sym}/dupont?years=${fundState.years}`);
      if (!d.available) {
        pane.innerHTML = `<div class="empty-hint">${d.message || "暂无杜邦财务数据"}</div>`;
        return;
      }
      const k = d.kpis || {};
      const rows = (d.series || [])
        .map(
          (r) => `<tr>
          <td>${r.report_date}</td>
          <td>${fmtNum(r.roe_pct, 2, "%")}</td>
          <td>${fmtNum(r.net_margin_pct, 2, "%")}</td>
          <td>${fmtNum(r.asset_turnover, 3, "x")}</td>
          <td>${fmtNum(r.equity_multiplier, 2, "x")}</td>
          <td>${fmtNum(r.debt_ratio_pct, 1, "%")}</td>
          <td>${fmtNum(r.ocf_to_profit, 2)}</td>
        </tr>`
        )
        .join("");

      pane.innerHTML = `
        <div class="mini-kpis">
          <div class="mkpi"><div class="l">最新 ROE (${d.latest_report_date || ""})</div><div class="v">${fmtNum(k.roe_pct, 2, "%")}</div></div>
          <div class="mkpi"><div class="l">销售净利率</div><div class="v">${fmtNum(k.net_margin_pct, 2, "%")}</div></div>
          <div class="mkpi"><div class="l">资产负债率</div><div class="v">${fmtNum(k.debt_ratio_pct, 1, "%")}</div></div>
          <div class="mkpi"><div class="l">经营现金流/净利</div><div class="v" style="color:${(k.ocf_to_profit || 0) >= 0.8 ? "var(--green)" : "var(--amber)"}">${fmtNum(k.ocf_to_profit, 2, "x")}</div></div>
        </div>
        <div class="info-banner">
          <span class="badge b-blue">${d.quality_label || ""}</span>
          <span class="badge b-gray">${d.data_caliber || "杜邦三因子"}</span>
          ${d.driver_note || ""}
        </div>
        <div id="dupontChartBox" class="plotly-box"></div>
        <div class="section-title">近 ${d.years} 年杜邦拆解明细</div>
        <div class="mini-wrap"><table class="mini-table">
          <thead><tr><th>报告期</th><th>ROE</th><th>销售净利率</th><th>资产周转率</th><th>权益乘数</th><th>资产负债率</th><th>OCF/净利</th></tr></thead>
          <tbody>${rows}</tbody>
        </table></div>
      `;
      global.StudioCharts.renderDupontChart("dupontChartBox", d);
    } catch (e) {
      pane.innerHTML = `<div class="empty-hint" style="color:var(--red)">杜邦数据加载失败：${e.message}</div>`;
    }
  }

  async function loadBandsTab(sym) {
    const pane = document.getElementById("fundPane-bands");
    if (!pane) return;
    pane.innerHTML = `<div class="empty-hint">正在计算近 ${fundState.years} 年 PE/PB 历史分位带...</div>`;
    try {
      const b = await global.api(`/api/stocks/${sym}/bands?years=${fundState.years}`);
      fundState.cache[`bands:${sym}`] = b;
      drawBandsPane(b);
    } catch (e) {
      pane.innerHTML = `<div class="empty-hint" style="color:var(--red)">估值分位带加载失败：${e.message}</div>`;
    }
  }

  function switchBandMode(mode) {
    fundState.bandMode = mode;
    const b = fundState.cache[`bands:${fundState.symbol}`];
    if (b) drawBandsPane(b);
  }

  function statusBadgeCls(st) {
    if (st === "undervalued") return "b-green";
    if (st === "overvalued") return "b-red";
    return "b-amber";
  }

  function drawBandsPane(b) {
    const pane = document.getElementById("fundPane-bands");
    if (!pane) return;
    const pe = b.pe || {};
    const pb = b.pb || {};
    const mode = fundState.bandMode;
    const active = mode === "pb" ? pb : pe;

    pane.innerHTML = `
      <div class="toolbar" style="justify-content:space-between;margin-bottom:10px;">
        <div class="range-tabs">
          <button class="${mode === "pe" ? "on" : ""}" onclick="FundStudio.switchBandMode('pe')">PE-TTM 分位带</button>
          <button class="${mode === "pb" ? "on" : ""}" onclick="FundStudio.switchBandMode('pb')">PB 分位带</button>
        </div>
        <span class="th-sub">区间：${b.date_start || "-"} ~ ${b.date_end || "-"}（近 ${b.years} 年）</span>
      </div>
      <div class="mini-kpis" style="grid-template-columns:repeat(2,1fr);">
        <div class="mkpi">
          <div class="l">PE-TTM 历史分位</div>
          <div class="v">${pe.available ? `${fmtNum(pe.current_value, 2, "x")} <span class="badge ${statusBadgeCls(pe.status)}">${pe.percentile}% · ${pe.status_cn}</span>` : "暂不可用"}</div>
        </div>
        <div class="mkpi">
          <div class="l">PB 历史分位</div>
          <div class="v">${pb.available ? `${fmtNum(pb.current_value, 2, "x")} <span class="badge ${statusBadgeCls(pb.status)}">${pb.percentile}% · ${pb.status_cn}</span>` : "暂不可用"}</div>
        </div>
      </div>
      ${
        active.available
          ? `<div class="info-banner">20% 低估线 <b>${active.q20}x</b> · 50% 中枢 <b>${active.q50}x</b> · 80% 高估线 <b>${active.q80}x</b>（样本 ${active.sample_days} 个交易日）</div>
             <div id="valBandChartBox" class="plotly-box"></div>`
          : `<div class="warn-banner">${active.reason || "该指标暂无法绘制估值通道"}</div>`
      }
    `;
    if (active.available) {
      global.StudioCharts.renderValuationBandChart("valBandChartBox", active, mode === "pb" ? "PB" : "PE-TTM");
    }
  }

  async function loadDcfTab(sym, overrides) {
    const pane = document.getElementById("fundPane-dcf");
    if (!pane) return;
    if (!overrides) {
      pane.innerHTML = `<div class="empty-hint">正在运行交互式 DCF 估值与敏感性矩阵...</div>`;
    }
    try {
      const d = await global.api(`/api/stocks/${sym}/dcf`, {
        method: "POST",
        body: JSON.stringify(overrides || {}),
      });
      const app = d.applicability || {};
      const p = d.params || {};
      const ref = d.pb_roe_reference || {};
      const gVal = p.growth_pct ?? 10.0;
      const wVal = p.wacc_pct ?? 9.5;
      const tgVal = p.terminal_g_pct ?? 2.5;

      const warnHtml = !app.applicable
        ? `<div class="warn-banner">
             <strong>⚠️ 模型边界提示：</strong>${app.reason}（${(app.warnings || []).join("；")}）
           </div>
           <div class="range-box" style="border-left:4px solid var(--amber);">
             <strong>📊 推荐替代估值锚：PB-ROE 与相对估值参考</strong>
             <div class="mini-kpis" style="margin-top:8px;">
               <div class="mkpi"><div class="l">当前 PB</div><div class="v">${fmtNum(ref.pb_now, 2, "x")}</div></div>
               <div class="mkpi"><div class="l">5年 PB 中枢</div><div class="v">${fmtNum(ref.pb_median, 2, "x")}</div></div>
               <div class="mkpi"><div class="l">年报参考 ROE</div><div class="v">${fmtNum(ref.roe_pct, 2, "%")}</div></div>
               <div class="mkpi"><div class="l">PB-ROE 合理价</div><div class="v" style="color:var(--primary)">${ref.implied_price ? `${fmtNum(ref.implied_price, 2, " 元")} (${ref.upside_pct >= 0 ? "+" : ""}${fmtNum(ref.upside_pct, 1, "%")})` : "-"}</div></div>
             </div>
           </div>`
        : `<div class="info-banner"><span class="badge b-blue">${d.fcf_source || "自由现金流贴现"}</span> 基准每股 FCF：<b>${fmtNum(p.fcf_per_share, 2, " 元")}</b></div>`;

      const kpiHtml = d.available
        ? `<div class="mini-kpis">
             <div class="mkpi"><div class="l">DCF 每股内在价值</div><div class="v" style="color:var(--primary)">${fmtNum(d.intrinsic_value, 2, " 元")}</div></div>
             <div class="mkpi"><div class="l">当前股价</div><div class="v">${fmtNum(d.current_price, 2, " 元")}</div></div>
             <div class="mkpi"><div class="l">安全边际 / 溢价</div><div class="v" style="color:${(d.margin_pct || 0) >= 0 ? "var(--green)" : "var(--red)"}">${d.margin_pct >= 0 ? "+" : ""}${fmtNum(d.margin_pct, 1, "%")}</div></div>
             <div class="mkpi"><div class="l">基准每股 FCF</div><div class="v">${fmtNum(p.fcf_per_share, 2, " 元")}</div></div>
           </div>`
        : `<div class="warn-banner">${d.reason || "暂无法计算 DCF 内在价值"}</div>`;

      const dcfCoreHtml = `
        <div class="sliders">
          <div class="slider-item">
            <label><span>5年 FCF 预期增速</span><strong id="dcfLblG">${Number(gVal).toFixed(1)}%</strong></label>
            <input type="range" id="dcfSlG" min="-10" max="35" step="0.5" value="${gVal}" oninput="FundStudio.onDcfSlide()" />
          </div>
          <div class="slider-item">
            <label><span>折现率 WACC</span><strong id="dcfLblW">${Number(wVal).toFixed(1)}%</strong></label>
            <input type="range" id="dcfSlW" min="5.5" max="15" step="0.5" value="${wVal}" oninput="FundStudio.onDcfSlide()" />
          </div>
          <div class="slider-item">
            <label><span>永续增长率 g</span><strong id="dcfLblTg">${Number(tgVal).toFixed(1)}%</strong></label>
            <input type="range" id="dcfSlTg" min="1.0" max="4.5" step="0.5" value="${tgVal}" oninput="FundStudio.onDcfSlide()" />
          </div>
        </div>
        <div id="dcfResultWrap">
          ${kpiHtml}
          ${d.available ? `<div id="dcfHeatmapBox" class="plotly-box"></div>` : ""}
        </div>`;

      if (!app.applicable) {
        pane.innerHTML = `
          ${warnHtml}
          <div style="margin-bottom:10px;">
            <button class="ghost-btn" onclick="FundStudio.toggleDcfOverride(this)">展开 DCF 参数试算（仅供模型对比，该类标的结果可能失真）</button>
          </div>
          <div id="dcfOverrideBox" style="display:none;">${dcfCoreHtml}</div>
        `;
      } else {
        pane.innerHTML = `${warnHtml}${dcfCoreHtml}`;
        if (d.available) {
          global.StudioCharts.renderDcfHeatmap("dcfHeatmapBox", d);
        }
      }
    } catch (e) {
      pane.innerHTML = `<div class="empty-hint" style="color:var(--red)">DCF 计算失败：${e.message}</div>`;
    }
  }

  function onDcfSlide() {
    const g = parseFloat(document.getElementById("dcfSlG").value);
    const w = parseFloat(document.getElementById("dcfSlW").value);
    const tg = parseFloat(document.getElementById("dcfSlTg").value);
    document.getElementById("dcfLblG").textContent = `${g.toFixed(1)}%`;
    document.getElementById("dcfLblW").textContent = `${w.toFixed(1)}%`;
    document.getElementById("dcfLblTg").textContent = `${tg.toFixed(1)}%`;
    clearTimeout(fundState.dcfTimer);
    fundState.dcfTimer = setTimeout(async () => {
      try {
        const d = await global.api(`/api/stocks/${fundState.symbol}/dcf`, {
          method: "POST",
          body: JSON.stringify({ growth_pct: g, wacc_pct: w, terminal_g_pct: tg }),
        });
        const wrap = document.getElementById("dcfResultWrap");
        if (!wrap) return;
        if (!d.available) {
          wrap.innerHTML = `<div class="warn-banner">${d.reason}</div>`;
          return;
        }
        wrap.innerHTML = `
          <div class="mini-kpis">
            <div class="mkpi"><div class="l">DCF 每股内在价值</div><div class="v" style="color:var(--primary)">${fmtNum(d.intrinsic_value, 2, " 元")}</div></div>
            <div class="mkpi"><div class="l">当前股价</div><div class="v">${fmtNum(d.current_price, 2, " 元")}</div></div>
            <div class="mkpi"><div class="l">安全边际 / 溢价</div><div class="v" style="color:${(d.margin_pct || 0) >= 0 ? "var(--green)" : "var(--red)"}">${d.margin_pct >= 0 ? "+" : ""}${fmtNum(d.margin_pct, 1, "%")}</div></div>
            <div class="mkpi"><div class="l">基准每股 FCF</div><div class="v">${fmtNum(d.params?.fcf_per_share, 2, " 元")}</div></div>
          </div>
          <div id="dcfHeatmapBox" class="plotly-box"></div>
        `;
        global.StudioCharts.renderDcfHeatmap("dcfHeatmapBox", d);
      } catch (e) {
        // ignore transient slider abort
      }
    }, 180);
  }

  function renderMdaSkeleton(sym) {
    const pane = document.getElementById("fundPane-mda");
    if (!pane) return;
    const cached = fundState.cache[`mda:${sym}`];
    pane.innerHTML = `
      <div class="range-box">
        <div class="toolbar" style="justify-content:space-between;margin-bottom:8px;">
          <strong>AI 财报 MD&A 与风险洞察</strong>
          <label style="font-size:12px;display:flex;align-items:center;gap:5px;">
            <input type="checkbox" id="mdaMockChk" checked /> Mock 演示模式（离线零延迟）
          </label>
        </div>
        <textarea id="mdaInputText" rows="4" style="width:100%;" placeholder="粘贴公司年报 MD&A 经营讨论段落或研报摘要；留空则自动聚合本地最新财报快照与公告事件进行提炼..."></textarea>
        <div class="toolbar" style="margin-top:8px;justify-content:flex-end;">
          <button class="primary" id="mdaRunBtn" onclick="FundStudio.runMdaInsight()">生成结构化 AI 洞察</button>
        </div>
      </div>
      <div id="mdaOutputWrap"></div>
    `;
    if (cached) {
      renderMdaResult(cached);
    } else {
      runMdaInsight();
    }
  }

  async function runMdaInsight() {
    const sym = fundState.symbol;
    if (!sym) return;
    const wrap = document.getElementById("mdaOutputWrap");
    const btn = document.getElementById("mdaRunBtn");
    const text = (document.getElementById("mdaInputText")?.value || "").trim();
    const useMock = Boolean(document.getElementById("mdaMockChk")?.checked);
    if (btn) btn.disabled = true;
    if (wrap) wrap.innerHTML = `<div class="empty-hint">正在提炼核心竞争优势、潜在风险与情绪得分...</div>`;
    try {
      const res = await global.api(`/api/stocks/${sym}/mda-insight`, {
        method: "POST",
        body: JSON.stringify({ text, use_mock: useMock }),
      });
      fundState.cache[`mda:${sym}`] = res;
      renderMdaResult(res);
    } catch (e) {
      if (wrap) wrap.innerHTML = `<div class="warn-banner">洞察生成失败：${e.message}</div>`;
    } finally {
      if (btn) btn.disabled = false;
    }
  }

  function renderMdaResult(res) {
    const wrap = document.getElementById("mdaOutputWrap");
    if (!wrap) return;
    const advHtml = (res.advantages || []).map((a) => `<li>${a}</li>`).join("");
    const riskHtml = (res.risks || []).map((r) => `<li>${r}</li>`).join("");
    wrap.innerHTML = `
      <div class="info-banner"><span class="badge b-blue">${res.source === "llm" ? "大模型实时" : res.source === "mock" ? "Mock演示" : "量化规则"}</span> ${res.note || res.summary || ""}</div>
      <div id="mdaGaugeBox" class="plotly-box" style="margin-bottom:10px;"></div>
      <div class="cc-two">
        <div class="range-box" style="border-top:3px solid var(--green);">
          <strong style="color:var(--green);">✅ 核心竞争优势（3条）</strong>
          <ol style="margin:8px 0 0;padding-left:18px;font-size:12px;line-height:1.7;">${advHtml}</ol>
        </div>
        <div class="range-box" style="border-top:3px solid var(--red);">
          <strong style="color:var(--red);">⚠️ 潜在财务 / 经营风险（3条）</strong>
          <ol style="margin:8px 0 0;padding-left:18px;font-size:12px;line-height:1.7;">${riskHtml}</ol>
        </div>
      </div>
    `;
    global.StudioCharts.renderSentimentGauge("mdaGaugeBox", res.sentiment_score, res.sentiment_label);
  }

  async function jumpPresetStock(sym) {
    // 切换回全市场标签以确保一定能找到该预设演示标的
    if (typeof global.selectSector === "function") {
      await global.selectSector("");
    }
    if (typeof global.selectStock === "function") {
      await global.selectStock(sym);
    }
  }

  function toggleDcfOverride(btn) {
    const box = document.getElementById("dcfOverrideBox");
    if (!box) return;
    const show = box.style.display === "none";
    box.style.display = show ? "block" : "none";
    if (btn) btn.textContent = show ? "收起 DCF 试算" : "展开 DCF 参数试算（仅供模型对比，该类标的结果可能失真）";
    if (show && window.Plotly && document.getElementById("dcfHeatmapBox")) {
      onDcfSlide();
    }
  }

  async function quickAnalyzeStock() {
    const inp = document.getElementById("quickSymInput");
    const btn = document.getElementById("quickSymBtn");
    const raw = (inp?.value || "").trim();
    if (!raw) {
      alert("请输入 6 位 A 股代码（如 000858）");
      return;
    }
    const oldTxt = btn ? btn.textContent : "";
    if (btn) {
      btn.disabled = true;
      btn.textContent = "拉取分析中...";
    }
    try {
      const res = await global.api("/api/stocks/quick-analyze", {
        method: "POST",
        body: JSON.stringify({ symbol: raw }),
      });
      if (typeof global.loadOverview === "function") await global.loadOverview();
      if (typeof global.selectSector === "function") await global.selectSector("");
      if (typeof global.selectStock === "function") await global.selectStock(res.symbol);
    } catch (e) {
      alert("直查失败：" + e.message);
    } finally {
      if (btn) {
        btn.disabled = false;
        btn.textContent = oldTxt;
      }
    }
  }

  global.FundStudio = {
    injectSubTabs,
    switchTab,
    setAnalysisYears,
    switchBandMode,
    onDcfSlide,
    toggleDcfOverride,
    runMdaInsight,
    jumpPresetStock,
    quickAnalyzeStock,
  };
})(window);
