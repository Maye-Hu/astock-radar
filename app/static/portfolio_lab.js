/**
 * 模块二：智能资产配置与组合风控诊断平台 (Portfolio & Risk Lab)
 * 绩效与VaR诊断 | 多模型优化 (MVO+LedoitWolf / MinVar / RiskParity / Black-Litterman) | 极端压力测试 | 实盘台账
 */
(function (global) {
  const labState = {
    initialized: false,
    activeTab: "diag",
    templates: [],
    benchmarks: [],
    assets: [
      { symbol: "510300", name: "沪深300ETF", weight: 30 },
      { symbol: "511010", name: "国债ETF", weight: 40 },
      { symbol: "518880", name: "黄金ETF", weight: 15 },
      { symbol: "513100", name: "纳指ETF", weight: 15 },
    ],
    blViews: [
      { type: "absolute", asset: "513100", asset_a: "513100", asset_b: "510300", expected_return_pct: 12.0, confidence_pct: 70 },
    ],
    diagData: null,
    optData: null,
    stressData: null,
  };

  function fmt(v, d = 2, suffix = "") {
    if (v === null || v === undefined || Number.isNaN(Number(v))) return "-";
    return Number(v).toFixed(d) + suffix;
  }

  async function initLab() {
    if (labState.initialized) return;
    labState.initialized = true;
    const endEl = document.getElementById("labEndDate");
    if (endEl) {
      endEl.value = new Date().toISOString().slice(0, 10);
    }
    try {
      const res = await global.api("/api/portfolio-lab/templates");
      labState.templates = res.templates || [];
      labState.benchmarks = res.benchmarks || [];
      const bmSel = document.getElementById("labBenchmark");
      if (bmSel && labState.benchmarks.length) {
        bmSel.innerHTML = labState.benchmarks.map((b) => `<option value="${b.code}">${b.name} (${b.code})</option>`).join("");
      }
      renderAssetRows();
      renderBlViews();
      await runAllLab();
    } catch (e) {
      showLabError("初始化组合实验室失败：" + e.message);
    }
  }

  function showLabError(msg) {
    const el = document.getElementById("labStatusBanner");
    if (!el) return;
    if (!msg) {
      el.style.display = "none";
      el.textContent = "";
      return;
    }
    el.style.display = "block";
    el.className = "warn-banner";
    el.textContent = msg;
  }

  function showLabInfo(msg) {
    const el = document.getElementById("labStatusBanner");
    if (!el) return;
    el.style.display = "block";
    el.className = "info-banner";
    el.textContent = msg;
  }

  function applyTemplate(tplId) {
    const tpl = labState.templates.find((t) => t.id === tplId);
    if (!tpl) return;
    labState.assets = tpl.assets.map((a) => ({ symbol: a.symbol, name: a.name || "", weight: a.weight }));
    const bmSel = document.getElementById("labBenchmark");
    if (bmSel && tpl.benchmark) bmSel.value = tpl.benchmark;
    // 更新 BL 默认观点到当前资产池首只标的
    if (labState.assets.length >= 2) {
      labState.blViews = [
        {
          type: "absolute",
          asset: labState.assets[0].symbol,
          asset_a: labState.assets[0].symbol,
          asset_b: labState.assets[1].symbol,
          expected_return_pct: 10.0,
          confidence_pct: 65,
        },
      ];
    }
    renderAssetRows();
    renderBlViews();
    runAllLab();
  }

  async function importFromHoldings() {
    try {
      const d = await global.api("/api/portfolio");
      const pos = d.positions || [];
      if (!pos.length) {
        showLabError("实盘持仓台账暂无持仓，请先在「实盘持仓台账」页签添加持仓");
        return;
      }
      labState.assets = pos.map((p) => ({
        symbol: p.symbol,
        name: p.name || "",
        weight: Number(p.weight_pct || 0) || Math.round((100 / pos.length) * 10) / 10,
      }));
      normalizeAssetWeights();
      renderBlViews();
      runAllLab();
    } catch (e) {
      showLabError("导入实盘持仓失败：" + e.message);
    }
  }

  function renderAssetRows() {
    const tbody = document.getElementById("labAssetTbody");
    if (!tbody) return;
    tbody.innerHTML = labState.assets
      .map(
        (a, idx) => `
      <tr>
        <td><input value="${a.symbol}" style="width:95px;" onchange="PortfolioLab.updateAsset(${idx}, 'symbol', this.value)" placeholder="510300 / 110011" /></td>
        <td class="ta-meta" style="max-width:140px;">${a.name || "待识别"}</td>
        <td><input type="number" step="0.5" min="0" max="100" value="${a.weight}" style="width:82px;" oninput="PortfolioLab.updateAsset(${idx}, 'weight', this.value)" /> %</td>
        <td><button class="mini" onclick="PortfolioLab.removeAsset(${idx})">删除</button></td>
      </tr>`
      )
      .join("");
    updateWeightSumLabel();
  }

  function updateWeightSumLabel() {
    const sum = labState.assets.reduce((acc, a) => acc + (Number(a.weight) || 0), 0);
    const el = document.getElementById("labWeightSum");
    if (!el) return;
    const ok = Math.abs(sum - 100) <= 0.05;
    const hint = sum > 100.05 ? "（超过100%，点「一键归一化」自动按比例缩回）" : "（不足100%，点「一键归一化」自动按比例拉齐）";
    el.innerHTML = `权重合计：<strong style="color:${ok ? "var(--green)" : "var(--amber)"}">${sum.toFixed(1)}%</strong> ${ok ? "✓" : hint}`;
  }

  function updateAsset(idx, field, val) {
    if (!labState.assets[idx]) return;
    if (field === "weight") {
      labState.assets[idx].weight = Math.max(0, Number(val) || 0);
      updateWeightSumLabel();
    } else {
      labState.assets[idx].symbol = String(val || "").trim();
      labState.assets[idx].name = "";
    }
  }

  function addAssetRow() {
    labState.assets.push({ symbol: "", name: "", weight: 0 });
    renderAssetRows();
  }

  function removeAsset(idx) {
    if (labState.assets.length <= 1) {
      showLabError("组合至少需要保留 1 个资产");
      return;
    }
    labState.assets.splice(idx, 1);
    renderAssetRows();
  }

  function normalizeAssetWeights() {
    // 先把输入框当前可见数值同步回状态，防止失焦前点击漏同步
    const rows = document.querySelectorAll("#labAssetTbody tr");
    rows.forEach((tr, idx) => {
      const wInp = tr.querySelector('input[type="number"]');
      if (wInp && labState.assets[idx]) {
        labState.assets[idx].weight = Math.max(0, Number(wInp.value) || 0);
      }
    });

    const total = labState.assets.reduce((acc, a) => acc + Math.max(0, Number(a.weight) || 0), 0);
    const btn = document.getElementById("labNormBtn");
    const flashBtn = (txt) => {
      if (!btn) return;
      const old = "一键归一化";
      btn.textContent = txt;
      setTimeout(() => { btn.textContent = old; }, 1800);
    };

    if (Math.abs(total - 100) <= 0.05 && total > 0) {
      renderAssetRows();
      flashBtn("已是 100% ✓");
      showLabInfo("当前资产权重合计已经是 100.0%，无需调整（修改任意权重后再点即可按比例拉齐）。");
      return;
    }

    if (total <= 0) {
      const base = Math.floor((10000 / labState.assets.length)) / 100;
      labState.assets.forEach((a) => (a.weight = base));
      const diff = Number((100 - labState.assets.reduce((s, a) => s + a.weight, 0)).toFixed(2));
      if (labState.assets.length) labState.assets[labState.assets.length - 1].weight = Number((labState.assets[labState.assets.length - 1].weight + diff).toFixed(2));
    } else {
      let lastPos = -1;
      labState.assets.forEach((a, i) => {
        const w = Math.max(0, Number(a.weight) || 0);
        if (w > 0) lastPos = i;
        a.weight = Number(((w / total) * 100).toFixed(2));
      });
      if (lastPos >= 0) {
        const sumNow = labState.assets.reduce((s, a) => s + a.weight, 0);
        const diff = Number((100 - sumNow).toFixed(2));
        labState.assets[lastPos].weight = Number((labState.assets[lastPos].weight + diff).toFixed(2));
      }
    }
    renderAssetRows();
    flashBtn("已拉齐 100% ✓");
    showLabInfo("已将资产权重按比例归一化为 100.0%，正在自动刷新组合诊断与优化结果...");
    runAllLab();
  }

  function getPayload() {
    const cleanAssets = labState.assets
      .filter((a) => String(a.symbol || "").trim())
      .map((a) => ({ symbol: String(a.symbol).trim(), weight: Math.max(0, Number(a.weight) || 0) }));
    if (!cleanAssets.length) throw new Error("请至少输入 1 个有效的 6 位资产代码");

    const start_date = document.getElementById("labStartDate")?.value || "2020-01-01";
    const end_date = document.getElementById("labEndDate")?.value || new Date().toISOString().slice(0, 10);
    const benchmark = document.getElementById("labBenchmark")?.value || "000300";
    const risk_free_pct = Number(document.getElementById("labRfRate")?.value ?? 2.0);
    const max_weight_pct = Number(document.getElementById("labMaxWeight")?.value ?? 40.0);
    const use_ledoit_wolf = Boolean(document.getElementById("labLedoitWolf")?.checked ?? true);

    return {
      assets: cleanAssets,
      start_date,
      end_date,
      benchmark,
      risk_free_pct,
      max_weight_pct,
      use_ledoit_wolf,
      bl_views: labState.blViews,
    };
  }

  function switchTab(tab) {
    labState.activeTab = tab;
    document.querySelectorAll("#labSubtabs .subtab").forEach((b) => {
      b.classList.toggle("on", b.dataset.ltab === tab);
    });
    document.querySelectorAll(".lab-pane").forEach((p) => {
      p.classList.toggle("on", p.id === `labPane-${tab}`);
    });
    if (tab === "diag" && labState.diagData) renderDiagPane(labState.diagData);
    if (tab === "opt" && labState.optData) renderOptPane(labState.optData);
    if (tab === "stress" && labState.stressData) renderStressPane(labState.stressData);
    if (tab === "holdings" && typeof global.loadPortfolio === "function") global.loadPortfolio();
  }

  async function runAllLab() {
    const btn = document.getElementById("labRunBtn");
    if (btn) {
      btn.disabled = true;
      btn.textContent = "计算中...";
    }
    showLabInfo("正在拉取对齐历史行情，并按序求解风控诊断、四模型权重与极端情景压力测试...");
    try {
      const payload = getPayload();
      // 先单路完成价格拉取与缓存预热，再并行求解优化与压力测试，避免冷缓存并发重拉
      const diag = await global.api("/api/portfolio-lab/analyze", { method: "POST", body: JSON.stringify(payload) });
      const [opt, stress] = await Promise.all([
        payload.assets.length >= 2
          ? global.api("/api/portfolio-lab/optimize", { method: "POST", body: JSON.stringify(payload) })
          : Promise.resolve(null),
        global.api("/api/portfolio-lab/stress-test", { method: "POST", body: JSON.stringify(payload) }),
      ]);

      // 回填资产真实中文名称
      if (diag && diag.names) {
        labState.assets.forEach((a) => {
          const digits = (a.symbol || "").replace(/\D/g, "");
          if (diag.names[digits]) {
            a.symbol = digits;
            a.name = diag.names[digits];
          }
        });
        renderAssetRows();
        renderBlViews();
      }

      labState.diagData = diag;
      labState.optData = opt;
      labState.stressData = stress;

      showLabInfo(`已对齐 ${diag.aligned_start} ~ ${diag.aligned_end}（共 ${diag.aligned_days} 个交易日），数据已缓存（TTL 1小时）。`);
      renderDiagPane(diag);
      if (opt) renderOptPane(opt);
      else document.getElementById("labOptResults").innerHTML = `<div class="empty-hint">组合优化至少需要 2 个不同资产</div>`;
      renderStressPane(stress);
    } catch (e) {
      showLabError(e.message);
    } finally {
      if (btn) {
        btn.disabled = false;
        btn.textContent = "运行诊断与优化";
      }
    }
  }

  async function rerunOptimizationOnly() {
    try {
      const payload = getPayload();
      if (payload.assets.length < 2) {
        showLabError("多模型优化至少需要 2 个不同资产");
        return;
      }
      const opt = await global.api("/api/portfolio-lab/optimize", { method: "POST", body: JSON.stringify(payload) });
      labState.optData = opt;
      renderOptPane(opt);
    } catch (e) {
      showLabError("优化求解失败：" + e.message);
    }
  }

  function renderDiagPane(d) {
    const pane = document.getElementById("labPane-diag");
    if (!pane || !d) return;
    const p = d.portfolio || {};
    const b = d.benchmark;
    const v95 = d.tail_risk.var_95;
    const v99 = d.tail_risk.var_99;

    const cmpRows = [
      ["累计总收益", fmt(p.total_return_pct, 2, "%"), b ? fmt(b.total_return_pct, 2, "%") : "-"],
      ["年化收益率 (CAGR)", fmt(p.annual_return_pct, 2, "%"), b ? fmt(b.annual_return_pct, 2, "%") : "-"],
      ["年化波动率", fmt(p.annual_vol_pct, 2, "%"), b ? fmt(b.annual_vol_pct, 2, "%") : "-"],
      ["夏普比率 (Sharpe)", fmt(p.sharpe, 3), b ? fmt(b.sharpe, 3) : "-"],
      ["索提诺比率 (Sortino)", fmt(p.sortino, 3), b ? fmt(b.sortino, 3) : "-"],
      ["最大回撤 (MaxDD)", fmt(p.max_drawdown_pct, 2, "%"), b ? fmt(b.max_drawdown_pct, 2, "%") : "-"],
      ["卡玛比率 (Calmar)", fmt(p.calmar, 3), b ? fmt(b.calmar, 3) : "-"],
      ["超额年化 Alpha / Beta", d.alpha_pct != null ? `${d.alpha_pct >= 0 ? "+" : ""}${fmt(d.alpha_pct, 2, "%")} (β=${fmt(d.beta, 2)})` : "-", "基准 β=1.00"],
    ]
      .map(([k, pv, bv]) => `<tr><td>${k}</td><td style="font-weight:700;">${pv}</td><td>${bv}</td></tr>`)
      .join("");

    pane.innerHTML = `
      <div class="mini-kpis" style="grid-template-columns:repeat(6,1fr);margin-bottom:12px;">
        <div class="mkpi"><div class="l">年化收益</div><div class="v" style="color:${p.annual_return_pct >= 0 ? "var(--green)" : "var(--red)"}">${fmt(p.annual_return_pct, 2, "%")}</div></div>
        <div class="mkpi"><div class="l">年化波动</div><div class="v">${fmt(p.annual_vol_pct, 2, "%")}</div></div>
        <div class="mkpi"><div class="l">夏普比率</div><div class="v">${fmt(p.sharpe, 2)}</div></div>
        <div class="mkpi"><div class="l">索提诺比率</div><div class="v">${fmt(p.sortino, 2)}</div></div>
        <div class="mkpi"><div class="l">最大回撤</div><div class="v" style="color:var(--red)">${fmt(p.max_drawdown_pct, 2, "%")}</div></div>
        <div class="mkpi"><div class="l">卡玛比率</div><div class="v">${fmt(p.calmar, 2)}</div></div>
      </div>

      <div class="cc-two" style="margin-bottom:12px;">
        <div class="card">
          <div class="card-header"><strong>组合 vs 基准 核心绩效指标</strong><span class="th-sub">无风险利率 ${fmt(d.risk_free_pct, 1)}%</span></div>
          <div style="padding:10px 14px;">
            <table class="mini-table">
              <thead><tr><th>风险收益指标</th><th>当前组合</th><th>${b ? b.label : "基准"}</th></tr></thead>
              <tbody>${cmpRows}</tbody>
            </table>
            <div class="th-sub" style="margin-top:6px;">最大回撤区间：${p.max_dd_peak_date} → ${p.max_dd_trough_date}</div>
          </div>
        </div>
        <div class="card">
          <div class="card-header"><strong>尾部风险度量 (单日 VaR & CVaR)</strong><span class="th-sub">历史模拟法 vs 正态参数法</span></div>
          <div style="padding:10px 14px;">
            <table class="mini-table">
              <thead><tr><th>置信度</th><th>历史模拟 VaR</th><th>历史模拟 CVaR</th><th>参数法 VaR</th><th>参数法 CVaR</th></tr></thead>
              <tbody>
                <tr><td><strong>95% 置信度</strong></td><td style="color:var(--amber);font-weight:700;">-${fmt(v95.hist_var_pct, 2, "%")}</td><td style="color:var(--red);font-weight:700;">-${fmt(v95.hist_cvar_pct, 2, "%")}</td><td>-${fmt(v95.param_var_pct, 2, "%")}</td><td>-${fmt(v95.param_cvar_pct, 2, "%")}</td></tr>
                <tr><td><strong>99% 置信度</strong></td><td style="color:var(--amber);font-weight:700;">-${fmt(v99.hist_var_pct, 2, "%")}</td><td style="color:var(--red);font-weight:700;">-${fmt(v99.hist_cvar_pct, 2, "%")}</td><td>-${fmt(v99.param_var_pct, 2, "%")}</td><td>-${fmt(v99.param_cvar_pct, 2, "%")}</td></tr>
              </tbody>
            </table>
            <div class="th-sub" style="margin-top:8px;line-height:1.6;">
              解读：在 95% 置信度下，单日最大可能亏损不超过 <b>${fmt(v95.hist_var_pct, 2)}%</b>；若发生极端尾部事件（最差 5% 交易日），平均单日亏损约为 <b>${fmt(v95.hist_cvar_pct, 2)}%</b>。
            </div>
          </div>
        </div>
      </div>

      <div class="card" style="margin-bottom:12px;">
        <div style="padding:10px 12px;">
          <div id="labNavChart"></div>
          <div id="labDdChart"></div>
        </div>
      </div>

      <div class="cc-two">
        <div class="card" style="padding:10px 12px;"><div id="labVarHistChart"></div></div>
        <div class="card" style="padding:10px 12px;"><div id="labCorrChart"></div></div>
      </div>
    `;

    global.StudioCharts.renderNavDrawdownCharts("labNavChart", "labDdChart", d);
    global.StudioCharts.renderVarHistogram("labVarHistChart", d);
    global.StudioCharts.renderCorrHeatmap("labCorrChart", d.correlation);
  }

  function renderBlViews() {
    const box = document.getElementById("labBlViewsBox");
    if (!box) return;
    const opts = labState.assets
      .filter((a) => a.symbol)
      .map((a) => `<option value="${a.symbol}">${a.name || a.symbol} (${a.symbol})</option>`)
      .join("");

    box.innerHTML = labState.blViews
      .map((v, idx) => {
        const isRel = v.type === "relative";
        return `
        <div class="inline-row" style="margin-bottom:6px;background:#f8fafc;padding:6px 8px;border-radius:6px;border:1px solid var(--border);">
          <select onchange="PortfolioLab.updateBlView(${idx}, 'type', this.value)" style="width:110px;">
            <option value="absolute" ${!isRel ? "selected" : ""}>绝对收益观点</option>
            <option value="relative" ${isRel ? "selected" : ""}>相对跑赢观点</option>
          </select>
          ${
            !isRel
              ? `<span>资产</span><select onchange="PortfolioLab.updateBlView(${idx}, 'asset', this.value)">${opts}</select><span>年化预期收益</span>`
              : `<select onchange="PortfolioLab.updateBlView(${idx}, 'asset_a', this.value)">${opts}</select><span>跑赢</span><select onchange="PortfolioLab.updateBlView(${idx}, 'asset_b', this.value)">${opts}</select>`
          }
          <input type="number" step="0.5" value="${v.expected_return_pct}" style="width:68px;" onchange="PortfolioLab.updateBlView(${idx}, 'expected_return_pct', this.value)" /> %
          <span>置信度</span>
          <input type="number" min="10" max="95" step="5" value="${v.confidence_pct}" style="width:62px;" onchange="PortfolioLab.updateBlView(${idx}, 'confidence_pct', this.value)" /> %
          <button class="mini" onclick="PortfolioLab.removeBlView(${idx})">移除</button>
        </div>`;
      })
      .join("");

    // 同步选中值
    box.querySelectorAll("div.inline-row").forEach((row, idx) => {
      const v = labState.blViews[idx];
      const selects = row.querySelectorAll("select");
      if (v.type === "absolute" && selects[1]) selects[1].value = v.asset;
      if (v.type === "relative" && selects[1] && selects[2]) {
        selects[1].value = v.asset_a;
        selects[2].value = v.asset_b;
      }
    });
  }

  function updateBlView(idx, field, val) {
    if (!labState.blViews[idx]) return;
    if (field === "expected_return_pct" || field === "confidence_pct") {
      labState.blViews[idx][field] = Number(val) || 0;
    } else {
      labState.blViews[idx][field] = val;
      if (field === "type") renderBlViews();
    }
  }

  function addBlView() {
    const syms = labState.assets.map((a) => a.symbol).filter(Boolean);
    labState.blViews.push({
      type: "absolute",
      asset: syms[0] || "",
      asset_a: syms[0] || "",
      asset_b: syms[1] || syms[0] || "",
      expected_return_pct: 8.0,
      confidence_pct: 65,
    });
    renderBlViews();
  }

  function removeBlView(idx) {
    labState.blViews.splice(idx, 1);
    renderBlViews();
  }

  function renderOptPane(opt) {
    const box = document.getElementById("labOptResults");
    if (!box || !opt) return;
    const cov = opt.covariance_info || {};
    const cons = opt.constraints || {};

    const rebalRows = (opt.rebalance_table || [])
      .map((r) => {
        const dRp = r.delta_rp_pct;
        const dBl = r.delta_bl_pct;
        return `<tr>
          <td><strong>${r.name}</strong><div class="ta-meta">${r.symbol}</div></td>
          <td>${fmt(r.current_pct, 1, "%")}</td>
          <td>${fmt(r.max_sharpe_pct, 1, "%")}</td>
          <td>${fmt(r.min_var_pct, 1, "%")}</td>
          <td><strong>${fmt(r.risk_parity_pct, 1, "%")}</strong> <span style="color:${dRp >= 0 ? "var(--green)" : "var(--red)"};font-size:12px;">(${dRp >= 0 ? "+" : ""}${fmt(dRp, 1)}%)</span></td>
          <td>${fmt(r.rp_trc_pct, 1, "%")}</td>
          <td><strong>${fmt(r.black_litterman_pct, 1, "%")}</strong> <span style="color:${dBl >= 0 ? "var(--green)" : "var(--red)"};font-size:12px;">(${dBl >= 0 ? "+" : ""}${fmt(dBl, 1)}%)</span></td>
          <td>${fmt(r.bl_prior_ret_pct, 1, "%")} → <b>${fmt(r.bl_post_ret_pct, 1, "%")}</b></td>
        </tr>`;
      })
      .join("");

    const btRows = (opt.backtest?.metrics || [])
      .map(
        (m) => `<tr>
        <td><strong>${m.label}</strong></td>
        <td style="color:${m.annual_return_pct >= 0 ? "var(--green)" : "var(--red)"}">${fmt(m.annual_return_pct, 2, "%")}</td>
        <td>${fmt(m.annual_vol_pct, 2, "%")}</td>
        <td><strong>${fmt(m.sharpe, 3)}</strong></td>
        <td>${fmt(m.sortino, 3)}</td>
        <td style="color:var(--red)">${fmt(m.max_drawdown_pct, 2, "%")}</td>
        <td>${fmt(m.calmar, 3)}</td>
      </tr>`
      )
      .join("");

    box.innerHTML = `
      ${cons.was_clamped ? `<div class="warn-banner">${cons.clamp_note}</div>` : ""}
      <div class="info-banner">
        <strong>协方差矩阵估计：</strong>${cov.use_ledoit_wolf ? `已启用 Ledoit-Wolf 收缩（收缩系数 α = <b>${cov.shrinkage_alpha}</b>），对比传统样本协方差 MVO 单边权重换手差异 <b>${cov.lw_vs_sample_mvo_diff_pct}%</b>` : "使用传统样本协方差矩阵（未收缩）"}。
      </div>
      <div class="card" style="padding:10px 12px;margin-bottom:12px;">
        <div id="labEfChart"></div>
      </div>
      <div class="card" style="margin-bottom:12px;">
        <div class="card-header">
          <div class="toolbar">
            <strong>多模型推荐权重 & 调仓建议对比</strong>
            <span class="th-sub">含风险平价风险贡献率(TRC%)与 BL 先验→后验预期收益</span>
          </div>
          <button class="mini" id="copyRebalBtn" onclick="PortfolioLab.copyRebalanceSummary()">复制调仓建议</button>
        </div>
        <div class="table-wrap">
          <table>
            <thead><tr><th>资产</th><th>当前权重</th><th>最大夏普 MVO</th><th>最小方差</th><th>风险平价 (vs当前)</th><th>RP 风险贡献</th><th>Black-Litterman</th><th>BL 预期收益(先→后)</th></tr></thead>
            <tbody>${rebalRows}</tbody>
          </table>
        </div>
      </div>
      <div class="cc-two">
        <div class="card" style="padding:10px 12px;"><div id="labOptBtChart"></div></div>
        <div class="card">
          <div class="card-header"><strong>样本内回测绩效对比</strong></div>
          <div style="padding:10px 14px;" class="mini-wrap">
            <table class="mini-table">
              <thead><tr><th>模型</th><th>年化收益</th><th>年化波动</th><th>Sharpe</th><th>Sortino</th><th>最大回撤</th><th>Calmar</th></tr></thead>
              <tbody>${btRows}</tbody>
            </table>
          </div>
        </div>
      </div>
    `;

    global.StudioCharts.renderEfficientFrontier("labEfChart", opt);
    global.StudioCharts.renderOptBacktestChart("labOptBtChart", opt);
  }

  function renderStressPane(st) {
    const pane = document.getElementById("labPane-stress");
    if (!pane || !st) return;
    const cards = (st.scenarios || [])
      .map((sc) => {
        if (!sc.available) {
          return `<div class="card" style="padding:12px 14px;">
            <strong>${sc.name}</strong> <span class="th-sub">(${sc.start_date} ~ ${sc.end_date})</span>
            <div class="warn-banner" style="margin-top:8px;">${sc.note}</div>
          </div>`;
        }
        const imp = sc.rp_mdd_improvement_pct;
        return `<div class="card" style="padding:12px 14px;">
          <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap;">
            <strong>${sc.name}</strong>
            <span class="badge ${imp >= 0 ? "b-green" : "b-amber"}">风险平价最大回撤改善 ${imp >= 0 ? "+" : ""}${fmt(imp, 2)}%</span>
          </div>
          <div class="th-sub" style="margin:2px 0 8px;">${sc.start_date} ~ ${sc.end_date}（${sc.days} 个交易日）· ${sc.description}</div>
          ${sc.renormalized_note ? `<div class="warn-banner" style="margin-bottom:8px;">ℹ️ ${sc.renormalized_note}</div>` : ""}
          <table class="mini-table">
            <thead><tr><th>对比对象</th><th>区间累计收益</th><th>区间最大回撤</th></tr></thead>
            <tbody>
              <tr><td>当前组合</td><td style="color:${sc.current.cum_return_pct >= 0 ? "var(--green)" : "var(--red)"};font-weight:700;">${fmt(sc.current.cum_return_pct, 2, "%")}</td><td style="color:var(--red);font-weight:700;">${fmt(sc.current.max_drawdown_pct, 2, "%")}</td></tr>
              <tr><td>风险平价优化组合</td><td style="color:${sc.risk_parity.cum_return_pct >= 0 ? "var(--green)" : "var(--red)"};font-weight:700;">${fmt(sc.risk_parity.cum_return_pct, 2, "%")}</td><td style="color:var(--red);font-weight:700;">${fmt(sc.risk_parity.max_drawdown_pct, 2, "%")}</td></tr>
              <tr><td>${sc.benchmark.name || "基准"}</td><td>${fmt(sc.benchmark.cum_return_pct, 2, "%")}</td><td>${fmt(sc.benchmark.max_drawdown_pct, 2, "%")}</td></tr>
            </tbody>
          </table>
        </div>`;
      })
      .join("");

    pane.innerHTML = `
      <div class="card" style="padding:10px 12px;margin-bottom:12px;"><div id="labStressBarChart"></div></div>
      <div class="cc-two">${cards}</div>
    `;
    global.StudioCharts.renderStressBarChart("labStressBarChart", st);
  }

  async function copyRebalanceSummary() {
    const opt = labState.optData;
    if (!opt || !opt.rebalance_table) return;
    const lines = [
      `Quantamental Studio 调仓建议 (${opt.aligned_start || ""} ~ ${opt.aligned_end || ""})`,
      "资产 | 代码 | 当前 | 最大夏普MVO | 最小方差 | 风险平价(调仓) | Black-Litterman",
      ...opt.rebalance_table.map(
        (r) =>
          `${r.name} | ${r.symbol} | ${fmt(r.current_pct, 1)}% | ${fmt(r.max_sharpe_pct, 1)}% | ${fmt(r.min_var_pct, 1)}% | ${fmt(r.risk_parity_pct, 1)}% (${r.delta_rp_pct >= 0 ? "+" : ""}${fmt(r.delta_rp_pct, 1)}%) | ${fmt(r.black_litterman_pct, 1)}%`
      ),
    ];
    try {
      await navigator.clipboard.writeText(lines.join("\n"));
      const btn = document.getElementById("copyRebalBtn");
      if (btn) {
        const old = btn.textContent;
        btn.textContent = "已复制 ✓";
        setTimeout(() => { btn.textContent = old; }, 1600);
      }
    } catch (e) {
      showLabInfo("已生成调仓摘要（浏览器禁止剪贴板时可手动复制表格）");
    }
  }

  global.PortfolioLab = {
    initLab,
    applyTemplate,
    importFromHoldings,
    updateAsset,
    addAssetRow,
    removeAsset,
    normalizeAssetWeights,
    switchTab,
    runAllLab,
    rerunOptimizationOnly,
    copyRebalanceSummary,
    updateBlView,
    addBlView,
    removeBlView,
  };
})(window);
