/**
 * Quantamental Studio 统一 Plotly 图表封装
 * 统一配色、字体、悬停交互与自适应缩放规范。
 */
(function (global) {
  const FONT = '"IBM Plex Sans", -apple-system, BlinkMacSystemFont, "Segoe UI", "Microsoft YaHei", sans-serif';
  const PALETTE = {
    blue: "#1e40af",
    sky: "#0369a1",
    green: "#047857",
    amber: "#b45309",
    red: "#b91c1c",
    teal: "#0f766e",
    slate: "#475569",
    muted: "#64748b",
    grid: "#eef2f6",
  };

  function baseLayout(extra) {
    return Object.assign(
      {
        font: { family: FONT, size: 12, color: "#0b1324" },
        paper_bgcolor: "#ffffff",
        plot_bgcolor: "#ffffff",
        hovermode: "x unified",
        hoverlabel: { bgcolor: "#0b1324", bordercolor: "#0b1324", font: { color: "#f8fafc", size: 12 } },
        margin: { l: 54, r: 46, t: 38, b: 42 },
        legend: { orientation: "h", y: -0.22, x: 0.5, xanchor: "center", font: { size: 11.5 } },
      },
      extra || {}
    );
  }

  const PLOT_CFG = { responsive: true, displaylogo: false, modeBarButtonsToRemove: ["lasso2d", "select2d"] };

  function renderDupontChart(elId, data) {
    const el = document.getElementById(elId);
    if (!el || !window.Plotly || !data || !data.series || !data.series.length) return;
    const xs = data.series.map((s) => s.report_date.slice(0, 7));
    const traces = [
      {
        x: xs,
        y: data.series.map((s) => s.roe_pct),
        name: "ROE (%)",
        type: "bar",
        marker: { color: PALETTE.blue, borderRadius: 4 },
        yaxis: "y",
      },
      {
        x: xs,
        y: data.series.map((s) => s.net_margin_pct),
        name: "销售净利率 (%)",
        type: "bar",
        marker: { color: PALETTE.green, opacity: 0.82 },
        yaxis: "y",
      },
      {
        x: xs,
        y: data.series.map((s) => s.asset_turnover),
        name: "总资产周转率 (次)",
        type: "scatter",
        mode: "lines+markers",
        line: { color: PALETTE.amber, width: 2.5 },
        marker: { size: 7 },
        yaxis: "y2",
      },
      {
        x: xs,
        y: data.series.map((s) => s.equity_multiplier),
        name: "权益乘数 (倍)",
        type: "scatter",
        mode: "lines+markers",
        line: { color: PALETTE.teal, width: 2.5, dash: "dot" },
        marker: { size: 7 },
        yaxis: "y2",
      },
    ];
    const layout = baseLayout({
      title: { text: "杜邦三因子演变拆解 (ROE = 净利率 × 周转率 × 权益乘数)", font: { size: 13 } },
      barmode: "group",
      height: 330,
      xaxis: { gridcolor: PALETTE.grid },
      yaxis: { title: "盈利比率 (%)", gridcolor: PALETTE.grid, zeroline: true, zerolinecolor: "#cbd5e1" },
      yaxis2: { title: "周转率 / 杠杆倍数", overlaying: "y", side: "right", showgrid: false },
    });
    Plotly.newPlot(el, traces, layout, PLOT_CFG);
  }

  function renderValuationBandChart(elId, band, metricName) {
    const el = document.getElementById(elId);
    if (!el || !window.Plotly || !band || !band.available) return;
    const xs = band.dates;
    const traces = [
      {
        x: xs,
        y: band.band_80,
        name: `80%高估线 (${band.q80}x)`,
        type: "scatter",
        mode: "lines",
        line: { color: PALETTE.red, width: 1.5, dash: "dash" },
      },
      {
        x: xs,
        y: band.band_50,
        name: `50%中枢线 (${band.q50}x)`,
        type: "scatter",
        mode: "lines",
        line: { color: PALETTE.amber, width: 1.6, dash: "dot" },
        fill: "tonexty",
        fillcolor: "rgba(217,119,6,0.06)",
      },
      {
        x: xs,
        y: band.band_20,
        name: `20%低估线 (${band.q20}x)`,
        type: "scatter",
        mode: "lines",
        line: { color: PALETTE.green, width: 1.5, dash: "dash" },
        fill: "tonexty",
        fillcolor: "rgba(5,150,105,0.08)",
      },
      {
        x: xs,
        y: band.closes,
        name: "收盘价 (元)",
        type: "scatter",
        mode: "lines",
        line: { color: "#0f172a", width: 2.3 },
      },
    ];
    const layout = baseLayout({
      title: { text: `${metricName} 历史估值通道 (当前 ${band.current_value}x · ${band.percentile}% 分位 · ${band.status_cn})`, font: { size: 13 } },
      height: 340,
      xaxis: { gridcolor: PALETTE.grid },
      yaxis: { title: "股价 / 估值通道价 (元)", gridcolor: PALETTE.grid },
    });
    Plotly.newPlot(el, traces, layout, PLOT_CFG);
  }

  function renderDcfHeatmap(elId, dcfData) {
    const el = document.getElementById(elId);
    if (!el || !window.Plotly || !dcfData || !dcfData.available || !dcfData.heatmap) return;
    const hm = dcfData.heatmap;
    const curr = dcfData.current_price;
    const zVals = hm.margins;
    const textVals = hm.prices.map((row, i) =>
      row.map((p, j) => {
        if (p == null) return "N/A";
        const m = hm.margins[i][j];
        return `${p.toFixed(1)}元<br>(${m >= 0 ? "+" : ""}${m.toFixed(1)}%)`;
      })
    );
    const trace = {
      x: hm.tg_axis.map((g) => `${g.toFixed(1)}%`),
      y: hm.wacc_axis.map((w) => `${w.toFixed(1)}%`),
      z: zVals,
      text: textVals,
      texttemplate: "%{text}",
      textfont: { size: 11 },
      type: "heatmap",
      colorscale: [
        [0.0, "#ef4444"],
        [0.45, "#fef2f2"],
        [0.5, "#f8fafc"],
        [0.55, "#ecfdf5"],
        [1.0, "#059669"],
      ],
      zmid: 0,
      colorbar: { title: "安全边际%", ticksuffix: "%" },
      hovertemplate: "WACC: %{y}<br>永续增速 g: %{x}<br>估值空间: %{z:.1f}%<extra></extra>",
    };
    const layout = baseLayout({
      title: { text: `DCF 二维敏感性热力图 (对比现价 ${curr ? curr.toFixed(2) + "元" : "-"})`, font: { size: 13 } },
      hovermode: "closest",
      height: 330,
      margin: { l: 64, r: 30, t: 40, b: 48 },
      xaxis: { title: "永续增长率 g (步长 0.5%)", type: "category" },
      yaxis: { title: "折现率 WACC (步长 0.5%)", type: "category" },
    });
    Plotly.newPlot(el, [trace], layout, PLOT_CFG);
  }

  function renderSentimentGauge(elId, score, label) {
    const el = document.getElementById(elId);
    if (!el || !window.Plotly) return;
    const val = Number(score || 50);
    const trace = {
      type: "indicator",
      mode: "gauge+number",
      value: val,
      title: { text: `市场情绪得分 (${label || "中性"})`, font: { size: 13 } },
      number: { suffix: " / 100", font: { size: 22 } },
      gauge: {
        axis: { range: [0, 100] },
        bar: { color: val >= 65 ? PALETTE.green : val >= 45 ? PALETTE.amber : PALETTE.red },
        steps: [
          { range: [0, 35], color: "#fee2e2" },
          { range: [35, 65], color: "#fef3c7" },
          { range: [65, 100], color: "#d1fae5" },
        ],
      },
    };
    Plotly.newPlot(el, [trace], { height: 220, margin: { l: 24, r: 24, t: 40, b: 12 }, font: { family: FONT } }, PLOT_CFG);
  }

  function renderNavDrawdownCharts(navElId, ddElId, data) {
    const navEl = document.getElementById(navElId);
    const ddEl = document.getElementById(ddElId);
    if (!navEl || !ddEl || !window.Plotly || !data || !data.nav_chart) return;
    const nc = data.nav_chart;
    const navTraces = [
      { x: nc.dates, y: nc.portfolio_nav, name: "当前组合", type: "scatter", mode: "lines", line: { color: PALETTE.blue, width: 2.3 } },
    ];
    if (nc.benchmark_nav) {
      navTraces.push({
        x: nc.dates,
        y: nc.benchmark_nav,
        name: nc.benchmark_name || "基准指数",
        type: "scatter",
        mode: "lines",
        line: { color: PALETTE.slate, width: 1.7, dash: "dash" },
      });
    }
    Plotly.newPlot(
      navEl,
      navTraces,
      baseLayout({
        title: { text: "累计净值走势对比 (归一化起点=1.0)", font: { size: 13 } },
        height: 290,
        margin: { l: 50, r: 20, t: 38, b: 36 },
        yaxis: { title: "净值", gridcolor: PALETTE.grid },
        xaxis: { gridcolor: PALETTE.grid },
      }),
      PLOT_CFG
    );

    const ddTraces = [
      {
        x: nc.dates,
        y: nc.portfolio_dd_pct,
        name: "当前组合回撤",
        type: "scatter",
        mode: "lines",
        fill: "tozeroy",
        fillcolor: "rgba(220,38,38,0.14)",
        line: { color: PALETTE.red, width: 1.8 },
      },
    ];
    if (nc.benchmark_dd_pct) {
      ddTraces.push({
        x: nc.dates,
        y: nc.benchmark_dd_pct,
        name: `${nc.benchmark_name || "基准"}回撤`,
        type: "scatter",
        mode: "lines",
        line: { color: PALETTE.muted, width: 1.4, dash: "dot" },
      });
    }
    Plotly.newPlot(
      ddEl,
      ddTraces,
      baseLayout({
        title: { text: "动态水下回撤曲线 (Underwater Plot)", font: { size: 13 } },
        height: 250,
        margin: { l: 50, r: 20, t: 38, b: 38 },
        yaxis: { title: "回撤 (%)", ticksuffix: "%", gridcolor: PALETTE.grid },
        xaxis: { gridcolor: PALETTE.grid },
      }),
      PLOT_CFG
    );
  }

  function renderVarHistogram(elId, data) {
    const el = document.getElementById(elId);
    if (!el || !window.Plotly || !data || !data.daily_returns_pct) return;
    const v95 = data.tail_risk.var_95;
    const v99 = data.tail_risk.var_99;
    const trace = {
      x: data.daily_returns_pct,
      type: "histogram",
      nbinsx: 55,
      name: "日收益率分布",
      marker: { color: "rgba(29,78,216,0.68)", line: { color: "#1e40af", width: 0.5 } },
    };
    const shapes = [
      { x: v95.hist_var_ret_pct, color: PALETTE.amber, dash: "dash", label: `95% 历史VaR (${v95.hist_var_ret_pct}%)` },
      { x: v95.hist_cvar_ret_pct, color: "#ea580c", dash: "dot", label: `95% 历史CVaR (${v95.hist_cvar_ret_pct}%)` },
      { x: v99.hist_var_ret_pct, color: PALETTE.red, dash: "dash", label: `99% 历史VaR (${v99.hist_var_ret_pct}%)` },
      { x: v99.hist_cvar_ret_pct, color: "#991b1b", dash: "solid", label: `99% 历史CVaR (${v99.hist_cvar_ret_pct}%)` },
    ].map((s) => ({
      type: "line",
      x0: s.x,
      x1: s.x,
      y0: 0,
      y1: 1,
      yref: "paper",
      line: { color: s.color, width: 1.8, dash: s.dash },
    }));
    const annotations = [
      { x: v95.hist_var_ret_pct, y: 0.96, text: `95% VaR`, color: PALETTE.amber },
      { x: v95.hist_cvar_ret_pct, y: 0.84, text: `95% CVaR`, color: "#ea580c" },
      { x: v99.hist_var_ret_pct, y: 0.72, text: `99% VaR`, color: PALETTE.red },
      { x: v99.hist_cvar_ret_pct, y: 0.60, text: `99% CVaR`, color: "#991b1b" },
    ].map((a) => ({
      x: a.x,
      y: a.y,
      yref: "paper",
      text: a.text,
      showarrow: false,
      xanchor: "right",
      font: { size: 10, color: a.color, family: FONT },
      bgcolor: "rgba(255,255,255,0.8)",
    }));

    Plotly.newPlot(
      el,
      [trace],
      baseLayout({
        title: { text: "日收益率分布与尾部 VaR / CVaR 风险阈值", font: { size: 13 } },
        height: 300,
        hovermode: "closest",
        margin: { l: 50, r: 20, t: 38, b: 42 },
        xaxis: { title: "日收益率 (%)", ticksuffix: "%", gridcolor: PALETTE.grid },
        yaxis: { title: "交易日频数", gridcolor: PALETTE.grid },
        shapes,
        annotations,
        showlegend: false,
      }),
      PLOT_CFG
    );
  }

  function renderCorrHeatmap(elId, corr) {
    const el = document.getElementById(elId);
    if (!el || !window.Plotly || !corr || !corr.matrix) return;
    const text = corr.matrix.map((row) => row.map((v) => v.toFixed(2)));
    const trace = {
      x: corr.labels,
      y: corr.labels,
      z: corr.matrix,
      text,
      texttemplate: "%{text}",
      type: "heatmap",
      colorscale: [
        [0.0, "#1d4ed8"],
        [0.5, "#f8fafc"],
        [1.0, "#dc2626"],
      ],
      zmin: -1,
      zmax: 1,
      colorbar: { title: "相关系数" },
    };
    Plotly.newPlot(
      el,
      [trace],
      baseLayout({
        title: { text: "资产收益率相关性矩阵", font: { size: 13 } },
        height: 300,
        hovermode: "closest",
        margin: { l: 110, r: 24, t: 38, b: 84 },
        xaxis: { tickangle: -18 },
      }),
      PLOT_CFG
    );
  }

  function renderEfficientFrontier(elId, opt) {
    const el = document.getElementById(elId);
    if (!el || !window.Plotly || !opt || !opt.efficient_frontier) return;
    const ef = opt.efficient_frontier;
    const traces = [
      {
        x: ef.sim_vol_pct,
        y: ef.sim_ret_pct,
        mode: "markers",
        type: "scatter",
        name: "蒙特卡洛模拟 (2000组合)",
        marker: {
          size: 4.5,
          opacity: 0.55,
          color: ef.sim_sharpe,
          colorscale: "Viridis",
          showscale: true,
          colorbar: { title: "Sharpe", thickness: 12 },
        },
        text: ef.sim_sharpe.map((s) => `Sharpe: ${s.toFixed(2)}`),
        hovertemplate: "波动率: %{x:.2f}%<br>年化收益: %{y:.2f}%<br>%{text}<extra></extra>",
      },
    ];
    if (ef.frontier_curve && ef.frontier_curve.length > 1) {
      traces.push({
        x: ef.frontier_curve.map((p) => p.vol_pct),
        y: ef.frontier_curve.map((p) => p.ret_pct),
        mode: "lines",
        type: "scatter",
        name: "有效前沿",
        line: { color: "#0f172a", width: 2.2, dash: "dash" },
      });
    }
    const markerStyles = {
      current: { color: "#475569", symbol: "circle", size: 13, pos: "bottom right" },
      max_sharpe: { color: "#b91c1c", symbol: "star", size: 16, pos: "top center" },
      min_var: { color: "#047857", symbol: "diamond", size: 13, pos: "bottom left" },
      risk_parity: { color: "#b45309", symbol: "triangle-up", size: 14, pos: "top right" },
      black_litterman: { color: "#0f766e", symbol: "pentagon", size: 14, pos: "middle right" },
    };
    Object.entries(ef.markers || {}).forEach(([key, m]) => {
      const st = markerStyles[key] || { color: PALETTE.blue, symbol: "circle", size: 12, pos: "top center" };
      traces.push({
        x: [m.vol_pct],
        y: [m.ret_pct],
        mode: "markers+text",
        type: "scatter",
        name: `${m.label} (SR=${m.sharpe})`,
        text: [m.label],
        textposition: st.pos,
        textfont: { size: 11, color: "#0f172a", family: FONT },
        marker: { size: st.size, color: st.color, symbol: st.symbol, line: { color: "#fff", width: 1.5 } },
      });
    });

    Plotly.newPlot(
      el,
      traces,
      baseLayout({
        title: { text: "有效前沿与五大组合模型风险收益分布", font: { size: 13 } },
        height: 380,
        hovermode: "closest",
        margin: { l: 56, r: 44, t: 40, b: 68 },
        xaxis: { title: "年化波动率 (%)", ticksuffix: "%", gridcolor: PALETTE.grid },
        yaxis: { title: "年化收益率 (%)", ticksuffix: "%", gridcolor: PALETTE.grid },
      }),
      PLOT_CFG
    );
  }

  function renderOptBacktestChart(elId, opt) {
    const el = document.getElementById(elId);
    if (!el || !window.Plotly || !opt || !opt.backtest) return;
    const bt = opt.backtest;
    const cfg = [
      ["current", "当前组合", "#64748b", "dot"],
      ["max_sharpe", "最大夏普 (MVO)", "#b91c1c", "solid"],
      ["min_var", "最小方差", "#047857", "solid"],
      ["risk_parity", "风险平价 (RP)", "#b45309", "solid"],
      ["black_litterman", "Black-Litterman", "#0f766e", "dash"],
    ];
    const traces = cfg.map(([k, name, color, dash]) => ({
      x: bt.dates,
      y: bt.curves[k],
      name,
      type: "scatter",
      mode: "lines",
      line: { color, width: k === "current" ? 1.8 : 2.1, dash },
    }));
    Plotly.newPlot(
      el,
      traces,
      baseLayout({
        title: { text: "优化模型样本内净值回测对比", font: { size: 13 } },
        height: 310,
        margin: { l: 50, r: 24, t: 38, b: 56 },
        xaxis: { gridcolor: PALETTE.grid },
        yaxis: { title: "累计净值", gridcolor: PALETTE.grid },
      }),
      PLOT_CFG
    );
  }

  function renderStressBarChart(elId, stress) {
    const el = document.getElementById(elId);
    if (!el || !window.Plotly || !stress || !stress.scenarios) return;
    const avail = stress.scenarios.filter((s) => s.available);
    if (!avail.length) return;
    const xs = avail.map((s) => s.name);
    const traces = [
      {
        x: xs,
        y: avail.map((s) => s.current.cum_return_pct),
        name: "当前组合累计涨跌%",
        type: "bar",
        marker: { color: PALETTE.blue },
      },
      {
        x: xs,
        y: avail.map((s) => s.risk_parity.cum_return_pct),
        name: "风险平价组合累计涨跌%",
        type: "bar",
        marker: { color: PALETTE.green },
      },
      {
        x: xs,
        y: avail.map((s) => s.benchmark.cum_return_pct),
        name: `${stress.benchmark_name || "基准"}累计涨跌%`,
        type: "bar",
        marker: { color: PALETTE.muted },
      },
    ];
    Plotly.newPlot(
      el,
      traces,
      baseLayout({
        title: { text: "历史极端行情区间累计收益对比 (越接近 0 抗跌性越强)", font: { size: 13 } },
        barmode: "group",
        height: 320,
        margin: { l: 54, r: 24, t: 38, b: 64 },
        xaxis: { gridcolor: PALETTE.grid },
        yaxis: { title: "区间累计涨跌幅 (%)", ticksuffix: "%", gridcolor: PALETTE.grid, zeroline: true, zerolinecolor: "#334155" },
      }),
      PLOT_CFG
    );
  }

  global.StudioCharts = {
    renderDupontChart,
    renderValuationBandChart,
    renderDcfHeatmap,
    renderSentimentGauge,
    renderNavDrawdownCharts,
    renderVarHistogram,
    renderCorrHeatmap,
    renderEfficientFrontier,
    renderOptBacktestChart,
    renderStressBarChart,
  };
})(window);
