(() => {
  "use strict";

  const state = {
    activeTab: "overview",
    overview: null,
    tasksData: null,
    botsData: null,
    auditData: null,
    logSourceInitialized: false,
    modalCallback: null,
    gatewayRecovering: false,
    lastLogRaw: "",
  };

  const $ = (sel) => document.querySelector(sel);
  const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"
  }[c]));

  function toast(msg, ok = true) {
    const box = document.createElement("div");
    box.className = `toast ${ok ? "toast-ok" : "toast-err"}`;
    box.textContent = msg;
    $("#toast-container").appendChild(box);
    setTimeout(() => box.remove(), 4500);
  }

  async function apiGet(url) {
    const resp = await fetch(url, { credentials: "same-origin" });
    if (resp.status === 401) {
      showLogin();
      throw new Error("未登录");
    }
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok) throw new Error(data.error || `HTTP ${resp.status}`);
    return data;
  }

  async function apiPost(url, body = {}) {
    const resp = await fetch(url, {
      method: "POST",
      credentials: "same-origin",
      headers: {
        "Content-Type": "application/json",
        "X-Requested-With": "ops-panel",
      },
      body: JSON.stringify(body),
    });
    if (resp.status === 401 && !url.endsWith("api/login")) {
      showLogin();
      throw new Error("会话已过期，请重新登录");
    }
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok) throw new Error(data.error || data.message || `HTTP ${resp.status}`);
    return data;
  }

  function showLogin() {
    $("#login-view").classList.remove("hidden");
    $("#app-view").classList.add("hidden");
  }

  function showApp() {
    $("#login-view").classList.add("hidden");
    $("#app-view").classList.remove("hidden");
  }

  function fmtDuration(sec) {
    if (sec === null || sec === undefined) return "-";
    sec = Math.max(0, Math.floor(sec));
    const d = Math.floor(sec / 86400);
    const h = Math.floor((sec % 86400) / 3600);
    const m = Math.floor((sec % 3600) / 60);
    const s = sec % 60;
    if (d > 0) return `${d}天 ${h}时${m}分`;
    if (h > 0) return `${h}时${m}分`;
    if (m > 0) return `${m}分${s}秒`;
    return `${s}秒`;
  }

  function fmtTime(iso) {
    if (!iso) return "-";
    return iso.replace("T", " ").replace("+08:00", "");
  }

  function openModal(title, message, warning, onConfirm) {
    $("#modal-title").textContent = title;
    $("#modal-message").textContent = message;
    if (warning) {
      $("#modal-warning").textContent = warning;
      $("#modal-warning").classList.remove("hidden");
    } else {
      $("#modal-warning").classList.add("hidden");
    }
    state.modalCallback = onConfirm;
    $("#modal-backdrop").classList.remove("hidden");
  }

  function closeModal() {
    $("#modal-backdrop").classList.add("hidden");
    state.modalCallback = null;
  }

  $("#modal-cancel").addEventListener("click", closeModal);
  $("#modal-confirm").addEventListener("click", async () => {
    const cb = state.modalCallback;
    closeModal();
    if (cb) await cb();
  });

  // Charts
  function drawLineChart(canvasId, seriesList, yUnit = "") {
    const canvas = document.getElementById(canvasId);
    if (!canvas) return;
    const dpr = window.devicePixelRatio || 1;
    const w = canvas.clientWidth || 500;
    const h = 190;
    canvas.width = Math.round(w * dpr);
    canvas.height = Math.round(h * dpr);
    const ctx = canvas.getContext("2d");
    ctx.scale(dpr, dpr);
    ctx.clearRect(0, 0, w, h);

    const padL = 42, padR = 12, padT = 12, padB = 24;
    const cw = w - padL - padR;
    const ch = h - padT - padB;

    const allVals = seriesList.flatMap((s) => s.values);
    let maxY = Math.max(10, ...allVals);
    if (yUnit === "%") maxY = 100;
    else maxY = Math.ceil(maxY * 1.15);

    ctx.strokeStyle = "#e2e8f0";
    ctx.lineWidth = 1;
    ctx.fillStyle = "#64748b";
    ctx.font = "11px sans-serif";
    for (let i = 0; i <= 4; i++) {
      const y = padT + (ch * i) / 4;
      ctx.beginPath();
      ctx.moveTo(padL, y);
      ctx.lineTo(w - padR, y);
      ctx.stroke();
      const val = Math.round(maxY * (1 - i / 4));
      ctx.fillText(`${val}${yUnit}`, 4, y + 4);
    }

    for (const s of seriesList) {
      const vals = s.values;
      if (!vals.length) continue;
      ctx.strokeStyle = s.color;
      ctx.lineWidth = 2;
      ctx.beginPath();
      vals.forEach((v, idx) => {
        const x = padL + (vals.length === 1 ? cw : (cw * idx) / (vals.length - 1));
        const y = padT + ch - (Math.min(maxY, Math.max(0, v)) / maxY) * ch;
        if (idx === 0) ctx.moveTo(x, y);
        else ctx.lineTo(x, y);
      });
      ctx.stroke();
    }

    // X-axis endpoints
    const pts = seriesList[0]?.timestamps || [];
    if (pts.length > 0) {
      const fmtClock = (ts) => {
        const d = new Date(ts * 1000);
        return `${String(d.getHours()).padStart(2, "0")}:${String(d.getMinutes()).padStart(2, "0")}`;
      };
      ctx.fillStyle = "#64748b";
      ctx.fillText(fmtClock(pts[0]), padL, h - 6);
      if (pts.length > 1) {
        const endLbl = fmtClock(pts[pts.length - 1]);
        ctx.fillText(endLbl, w - padR - 32, h - 6);
      }
    }
  }

  function renderOverview(data) {
    state.overview = data;
    const host = data.host || {};
    const mem = host.mem || {};
    const disk = host.disk || {};
    const net = host.net || {};
    const load = host.load || [0, 0, 0];

    $("#host-subtitle").textContent = `${host.hostname || "app-node"} · 运行 ${fmtDuration(host.uptime_sec)} · ${host.cpu_cores || "-"} 核`;

    $("#metric-cards").innerHTML = `
      <div class="metric-card">
        <div class="metric-label">CPU 使用率</div>
        <div class="metric-val">${host.cpu_pct ?? "-"}%</div>
        <div class="metric-sub">${host.cpu_cores ?? "-"} 核</div>
      </div>
      <div class="metric-card">
        <div class="metric-label">内存使用</div>
        <div class="metric-val">${mem.percent ?? "-"}%</div>
        <div class="metric-sub">${mem.used_mb ?? 0} / ${mem.total_mb ?? 0} MB</div>
      </div>
      <div class="metric-card">
        <div class="metric-label">根分区磁盘 (/)</div>
        <div class="metric-val">${disk.percent ?? "-"}%</div>
        <div class="metric-sub">${disk.used_gb ?? 0} / ${disk.total_gb ?? 0} GB (余 ${disk.free_gb ?? 0} GB)</div>
      </div>
      <div class="metric-card">
        <div class="metric-label">系统负载 (1/5/15m)</div>
        <div class="metric-val">${load[0]}</div>
        <div class="metric-sub">${load[0]} / ${load[1]} / ${load[2]}</div>
      </div>
      <div class="metric-card">
        <div class="metric-label">网络吞吐</div>
        <div class="metric-val">${net.rx_kbps ?? 0} KB/s</div>
        <div class="metric-sub">下行 ${net.rx_kbps ?? 0} · 上行 ${net.tx_kbps ?? 0} KB/s</div>
      </div>
    `;

    const hist = data.history || [];
    const tsArr = hist.map((p) => p.ts);
    drawLineChart("chart-cpu-mem", [
      { color: "#2563eb", values: hist.map((p) => p.cpu_pct), timestamps: tsArr },
      { color: "#16a34a", values: hist.map((p) => p.mem_pct), timestamps: tsArr },
    ], "%");
    drawLineChart("chart-net", [
      { color: "#0891b2", values: hist.map((p) => p.net_rx_kbps), timestamps: tsArr },
      { color: "#d97706", values: hist.map((p) => p.net_tx_kbps), timestamps: tsArr },
    ], "");

    const sysHtml = (data.systems || []).map((s) => {
      const dotCls = s.status === "up" ? "dot-up" : (s.status === "degraded" ? "dot-degraded" : "dot-down");
      const statusText = s.status === "up" ? "正常" : (s.status === "degraded" ? "异常" : "离线");
      const pillCls = s.status === "up" ? "pill-ok" : (s.status === "degraded" ? "pill-warn" : "pill-err");
      const healthStr = s.health_code !== null ? `HTTP ${s.health_code} (${s.health_ms}ms)` : `失败 (${esc(s.health_error)})`;
      return `
        <div class="sys-card">
          <div class="sys-card-top">
            <div class="sys-name"><span class="dot ${dotCls}"></span>${esc(s.name)}</div>
            <span class="pill ${pillCls}">${statusText}</span>
          </div>
          <div class="kv-grid">
            <div>端口: <strong>:${s.port} (${esc(s.proto)})</strong></div>
            <div>PID: <strong>${s.pid ?? "-"}</strong></div>
            <div>运行时长: <strong>${fmtDuration(s.uptime_sec)}</strong></div>
            <div>内存 / CPU: <strong>${s.mem_mb ?? "-"} MB / ${s.cpu_pct ?? "-"}%</strong></div>
            <div style="grid-column: span 2">健康探测: <strong>${healthStr}</strong></div>
          </div>
        </div>
      `;
    }).join("");
    $("#overview-systems").innerHTML = sysHtml;

    const procsHtml = (data.top_procs || []).map((p) => `
      <tr>
        <td class="mono">${p.pid}</td>
        <td>${esc(p.comm)}</td>
        <td class="mono">${p.cpu_pct}%</td>
        <td class="mono">${p.rss_mb}</td>
        <td class="cmd-cell">${esc(p.cmd)}</td>
      </tr>
    `).join("");
    $("#top-procs-body").innerHTML = procsHtml;

    renderSystemsTab(data.systems || []);
  }

  function renderSystemsTab(systems) {
    const cardsHtml = systems.map((s) => {
      const pillCls = s.status === "up" ? "pill-ok" : (s.status === "degraded" ? "pill-warn" : "pill-err");
      const statusLabel = s.status === "up" ? "运行中" : (s.status === "degraded" ? "健康检查异常" : "未运行");
      const firstLogId = s.logs?.[0]?.id || "";
      const isDown = s.status === "down";
      const restartLabel = isDown ? "启动系统" : "重启系统";
      const restartCls = isDown ? "btn-primary" : "btn-danger";
      return `
        <div class="sys-card">
          <div class="sys-card-top">
            <div class="sys-name">${esc(s.name)}</div>
            <div class="toolbar">
              ${s.watchdog_paused ? '<span class="pill pill-warn">已暂停探活</span>' : ""}
              <span class="pill ${pillCls}">${statusLabel}</span>
            </div>
          </div>
          <div class="kv-grid mb-8">
            <div>端口: <strong>:${s.port}</strong></div>
            <div>PID: <strong>${s.pid ?? "-"}</strong></div>
            <div>运行时长: <strong>${fmtDuration(s.uptime_sec)}</strong></div>
            <div>内存: <strong>${s.mem_mb ?? "-"} MB</strong></div>
            <div style="grid-column: span 2">探测: <strong class="mono">${esc(s.health_url)}</strong> (${s.health_code ?? "ERR"}, ${s.health_ms ?? "-"}ms)</div>
          </div>
          <div class="toolbar">
            ${s.can_restart
              ? `<button class="btn btn-sm ${restartCls}" data-restart="${esc(s.id)}">${restartLabel}</button>`
              : `<button class="btn btn-sm" disabled title="为防止面板自断，不支持在页面内重启自身">不支持自我重启</button>`}
            ${s.can_stop
              ? `<button class="btn btn-sm btn-warn" data-stop="${esc(s.id)}" ${isDown ? "disabled" : ""}>${isDown ? "已关闭" : "关闭系统"}</button>`
              : ""}
            ${firstLogId ? `<button class="btn btn-sm" data-viewlog="${esc(firstLogId)}">查看日志</button>` : ""}
          </div>
        </div>
      `;
    }).join("");
    $("#systems-detail-list").innerHTML = cardsHtml;

    // Bind restart, stop & log buttons
    $("#systems-detail-list").querySelectorAll("[data-restart]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const sid = btn.getAttribute("data-restart");
        const sys = systems.find((x) => x.id === sid);
        if (!sys) return;
        const actionWord = sys.status === "down" ? "启动" : "重启";
        openModal(
          `确认${actionWord} ${sys.name}`,
          `确定要${actionWord}「${sys.name}」（端口 :${sys.port}）吗？`,
          sys.restart_warning || (sys.watchdog_paused ? "启动后将自动恢复该系统的 watchdog 探活。" : ""),
          async () => {
            try {
              if (sid === "gateway") {
                state.gatewayRecovering = true;
                $("#gateway-banner").classList.remove("hidden");
              }
              const res = await apiPost(`api/systems/${encodeURIComponent(sid)}/restart`, {});
              toast(res.message || `已触发${actionWord}`);
              setTimeout(refreshOverview, 1500);
            } catch (e) {
              if (sid === "gateway") {
                toast("网关重启指令已发出，正在等待恢复...", true);
              } else {
                toast(e.message, false);
              }
            }
          }
        );
      });
    });

    $("#systems-detail-list").querySelectorAll("[data-stop]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const sid = btn.getAttribute("data-stop");
        const sys = systems.find((x) => x.id === sid);
        if (!sys) return;
        openModal(
          `确认关闭 ${sys.name}`,
          `确定要暂时关闭「${sys.name}」（端口 :${sys.port}）吗？关闭后该业务将停止提供服务。`,
          "若该系统配置了 crontab watchdog 探活，关闭时会自动暂停探活以防 2 分钟后被自动拉起；需要恢复时点击「启动系统」即可。",
          async () => {
            try {
              const res = await apiPost(`api/systems/${encodeURIComponent(sid)}/stop`, {});
              toast(res.message || "系统已关闭");
              setTimeout(refreshOverview, 800);
            } catch (e) {
              toast(e.message, false);
            }
          }
        );
      });
    });

    $("#systems-detail-list").querySelectorAll("[data-viewlog]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const lid = btn.getAttribute("data-viewlog");
        $("#log-source-select").value = lid;
        loadLogs();
      });
    });

    // Populate log select once
    if (!state.logSourceInitialized) {
      const sel = $("#log-source-select");
      sel.innerHTML = "";
      for (const s of systems) {
        if (!s.logs || !s.logs.length) continue;
        const grp = document.createElement("optgroup");
        grp.label = s.name;
        for (const l of s.logs) {
          const opt = document.createElement("option");
          opt.value = l.id;
          opt.textContent = l.label;
          grp.appendChild(opt);
        }
        sel.appendChild(grp);
      }
      state.logSourceInitialized = true;
      if (sel.value) loadLogs();
    }
  }

  async function loadLogs() {
    const src = $("#log-source-select").value;
    const lines = $("#log-lines-select").value || "200";
    if (!src) return;
    try {
      const data = await apiGet(`api/logs?source=${encodeURIComponent(src)}&lines=${encodeURIComponent(lines)}`);
      $("#log-note").textContent = data.note || `${data.label} · 共显示最近 ${lines} 行`;
      state.lastLogRaw = data.content || "";
      renderLogContent(state.lastLogRaw);
    } catch (e) {
      $("#log-note").textContent = e.message;
      $("#log-viewer").textContent = "";
    }
  }

  function renderLogContent(raw) {
    const kw = ($("#log-filter-input").value || "").trim();
    const box = $("#log-viewer");
    if (!kw) {
      box.textContent = raw || "(暂无日志内容)";
    } else {
      const lines = raw.split("\n").filter((ln) => ln.toLowerCase().includes(kw.toLowerCase()));
      const kwEsc = kw.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
      const re = new RegExp(`(${kwEsc})`, "gi");
      box.innerHTML = lines.map((ln) => esc(ln).replace(re, '<span class="hl">$1</span>')).join("\n") || "(无匹配行)";
    }
    box.scrollTop = box.scrollHeight;
  }

  // Tasks
  async function loadTasks() {
    try {
      const data = await apiGet("api/tasks");
      state.tasksData = data;
      populateTaskSystemFilter(data.tasks || []);
      renderTasks();
    } catch (e) {
      toast("加载定时任务失败: " + e.message, false);
    }
  }

  function populateTaskSystemFilter(items) {
    const sel = $("#task-system-filter");
    const cur = sel.value;
    const seen = new Map();
    for (const t of items) {
      if (!seen.has(t.system_id)) seen.set(t.system_id, t.system_name);
    }
    sel.innerHTML = '<option value="all">全部系统</option>';
    for (const [id, name] of seen.entries()) {
      const opt = document.createElement("option");
      opt.value = id;
      opt.textContent = name;
      sel.appendChild(opt);
    }
    if (seen.has(cur) || cur === "all") sel.value = cur;
  }

  function renderTasks() {
    const data = state.tasksData;
    if (!data) return;
    const sysF = $("#task-system-filter").value;
    const srcF = $("#task-source-filter").value;
    const c = data.counts || {};
    $("#tasks-summary").textContent = `crontab: ${c.cron || 0} 条 · 用户级 timer: ${c.user_timer || 0} 个 · 系统级 timer: ${c.sys_timer || 0} 个`;

    const items = (data.tasks || []).filter((t) => {
      if (sysF !== "all" && t.system_id !== sysF) return false;
      if (srcF !== "all" && t.source !== srcF) return false;
      return true;
    });

    const srcLabels = {
      cron: '<span class="pill pill-blue">cron</span>',
      user_timer: '<span class="pill pill-ok">用户timer</span>',
      sys_timer: '<span class="pill pill-muted">系统timer</span>',
    };

    $("#tasks-body").innerHTML = items.map((t) => {
      const countdown = t.next_in_sec !== null && t.next_in_sec !== undefined ? ` (${fmtDuration(t.next_in_sec)}后)` : "";
      const nextStr = t.next_run ? `${fmtTime(t.next_run)}${countdown}` : "-";
      const enabledPill = t.enabled ? '<span class="pill pill-ok">启用</span>' : '<span class="pill pill-muted">停用</span>';
      const runBtn = t.can_run
        ? `<button class="btn btn-sm btn-primary" data-run-task="${esc(t.id)}" data-task-name="${esc(t.name)}">立即执行</button>`
        : `<button class="btn btn-sm" disabled title="${esc(t.run_disabled_reason || '只读系统任务')}">只读</button>`;
      const toggleBtn = t.can_toggle
        ? `<button class="btn btn-sm" data-toggle-task="${esc(t.id)}" data-next-enabled="${!t.enabled}" data-task-name="${esc(t.name)}">${t.enabled ? "停用" : "启用"}</button>`
        : "";
      return `
        <tr>
          <td>${srcLabels[t.source] || esc(t.source)}</td>
          <td>${esc(t.system_name)}</td>
          <td>
            <div><strong>${esc(t.name)}</strong></div>
            ${t.description ? `<div class="muted small">${esc(t.description)}</div>` : ""}
            <div class="cmd-cell">${esc(t.command)}</div>
          </td>
          <td class="mono small">${esc(t.schedule)}</td>
          <td class="mono small">${esc(nextStr)}</td>
          <td class="mono small">${esc(fmtTime(t.last_run))}</td>
          <td class="small">${esc(t.last_result || "-")}</td>
          <td>${enabledPill}</td>
          <td>
            <div class="toolbar">${runBtn}${toggleBtn}</div>
          </td>
        </tr>
      `;
    }).join("");

    $("#tasks-body").querySelectorAll("[data-run-task]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const tid = btn.getAttribute("data-run-task");
        const name = btn.getAttribute("data-task-name");
        openModal(
          "确认立即执行任务",
          `确定要立即在后台触发「${name}」吗？`,
          "",
          async () => {
            try {
              const res = await apiPost("api/tasks/run", { id: tid });
              toast(res.message || "任务已触发");
              setTimeout(loadTasks, 1200);
            } catch (e) {
              toast(e.message, false);
            }
          }
        );
      });
    });

    $("#tasks-body").querySelectorAll("[data-toggle-task]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const tid = btn.getAttribute("data-toggle-task");
        const name = btn.getAttribute("data-task-name");
        const nextEn = btn.getAttribute("data-next-enabled") === "true";
        openModal(
          `确认${nextEn ? "启用" : "停用"}定时器`,
          `确定要${nextEn ? "启用" : "停用"}「${name}」吗？`,
          nextEn ? "" : "停用后该定时任务将不再按计划自动运行。",
          async () => {
            try {
              const res = await apiPost("api/tasks/toggle", { id: tid, enabled: nextEn });
              toast(res.message || "操作成功");
              loadTasks();
            } catch (e) {
              toast(e.message, false);
            }
          }
        );
      });
    });
  }

  // Bots
  async function loadBots() {
    try {
      const data = await apiGet("api/bots");
      state.botsData = data;
      renderBots(data);
    } catch (e) {
      toast("加载机器人配置失败: " + e.message, false);
    }
  }

  function renderBotGroupsTable(groups) {
    if (!groups || !groups.length) return '<div class="muted small">暂未配置钉钉 Webhook 群</div>';
    return `
      <div class="table-wrap">
        <table class="data-table">
          <thead>
            <tr>
              <th>群名称</th>
              <th>状态</th>
              <th>Webhook (脱敏)</th>
              <th>加签密钥</th>
              <th>附加条件</th>
              <th>操作</th>
            </tr>
          </thead>
          <tbody>
            ${groups.map((g) => `
              <tr>
                <td><strong>${esc(g.name)}</strong><div class="muted small mono">${esc(g.id)}</div></td>
                <td>${g.enabled !== false ? '<span class="pill pill-ok">启用</span>' : '<span class="pill pill-muted">停用</span>'}</td>
                <td class="mono small">${esc(g.webhook_masked || "-")}</td>
                <td>${g.secret_configured ? '<span class="pill pill-ok">已配置</span>' : '<span class="pill pill-muted">未配置</span>'}</td>
                <td class="small">
                  ${g.keyword ? `关键词: ${esc(g.keyword)} ` : ""}
                  ${g.region_filter ? `区域: ${esc(g.region_filter)} ` : ""}
                  ${g.at_mode ? `@模式: ${esc(g.at_mode)}` : ""}
                  ${g.webhook_env ? `Env: ${esc(g.webhook_env)}` : ""}
                </td>
                <td>
                  ${g.can_test
                    ? `<button class="btn btn-sm" data-test-bot="${esc(g.target_id)}" data-bot-name="${esc(g.name)}">测试发送</button>`
                    : `<span class="muted small">不可测</span>`}
                </td>
              </tr>
            `).join("")}
          </tbody>
        </table>
      </div>
    `;
  }

  function renderBots(data) {
    const html = (data.systems || []).map((sys) => {
      let extraHtml = "";

      // Event matrix for pickup/delivery
      if (sys.event_defs && sys.event_defs.length && sys.groups && sys.groups.length) {
        extraHtml += `
          <div class="sub-heading">事件推送订阅矩阵</div>
          <div class="table-wrap">
            <table class="data-table">
              <thead>
                <tr>
                  <th>事件</th>
                  <th>分组</th>
                  ${sys.groups.map((g) => `<th>${esc(g.name)}</th>`).join("")}
                </tr>
              </thead>
              <tbody>
                ${sys.event_defs.map((ev) => `
                  <tr>
                    <td><strong>${esc(ev.label)}</strong><div class="muted small mono">${esc(ev.key)} · ${esc(ev.desc)}</div></td>
                    <td>${ev.group === "sec" ? '<span class="pill pill-warn">安全</span>' : '<span class="pill pill-blue">业务</span>'}</td>
                    ${sys.groups.map((g) => {
                      const has = (g.events || []).includes(ev.key);
                      return `<td>${has ? '<span class="matrix-check">✓</span>' : '<span class="matrix-dash">-</span>'}</td>`;
                    }).join("")}
                  </tr>
                `).join("")}
              </tbody>
            </table>
          </div>
        `;
      }

      // Rules table (cockpit / forecast)
      if (sys.rules && sys.rules.length) {
        extraHtml += `
          <div class="sub-heading">规则列表</div>
          <div class="table-wrap">
            <table class="data-table">
              <thead><tr><th>规则 ID</th><th>名称</th><th>状态</th><th>目标群 / 级别</th><th>说明</th></tr></thead>
              <tbody>
                ${sys.rules.map((r) => `
                  <tr>
                    <td class="mono">${esc(r.id)}</td>
                    <td>${esc(r.name)}</td>
                    <td>${r.enabled ? '<span class="pill pill-ok">启用</span>' : '<span class="pill pill-muted">停用</span>'}</td>
                    <td class="small">${esc(r.group || r.group_id || "-")} ${r.severity ? `(${esc(r.severity)})` : ""}</td>
                    <td class="small muted">${esc(r.pending_reason || (r.metric ? `${r.metric} / ${r.group_by} / 阈值≥${r.min_gap}` : ""))}</td>
                  </tr>
                `).join("")}
              </tbody>
            </table>
          </div>
        `;
      }

      // Forecast schedule
      if (sys.schedule) {
        extraHtml += `
          <div class="sub-heading">调度计划</div>
          <div class="small">
            启用: <strong>${sys.schedule.enabled ? "是" : "否"}</strong> ·
            触发时间: <strong class="mono">${esc((sys.schedule.times || []).join(", "))}</strong> ·
            时区: <span class="mono">${esc(sys.schedule.timezone || "")}</span>
          </div>
        `;
      }

      // Related scheduled tasks
      if (sys.related_tasks && sys.related_tasks.length) {
        extraHtml += `
          <div class="sub-heading">关联定时任务</div>
          <div class="toolbar">
            ${sys.related_tasks.map((t) => `
              <span class="pill ${t.enabled ? "pill-blue" : "pill-muted"}">${esc(t.name)} (${esc(t.schedule)})</span>
            `).join("")}
          </div>
        `;
      }

      // Recent push records
      if (sys.recent && sys.recent.length) {
        extraHtml += `
          <div class="sub-heading">最近推送 / 执行记录 (最多 50 条)</div>
          <div class="table-wrap" style="max-height:260px;overflow:auto;">
            <table class="data-table">
              <thead><tr><th>时间</th><th>事件/规则</th><th>目标</th><th>结果</th><th>详情</th></tr></thead>
              <tbody>
                ${sys.recent.map((r) => `
                  <tr>
                    <td class="mono small">${esc(fmtTime(r.time))}</td>
                    <td class="small">${esc(r.event)}</td>
                    <td class="small">${esc(r.target)}</td>
                    <td class="small">${esc(r.result)}</td>
                    <td class="small muted">${esc(r.detail)}</td>
                  </tr>
                `).join("")}
              </tbody>
            </table>
          </div>
        `;
      }

      return `
        <div class="card bot-section">
          <div class="card-head">
            <h3>${esc(sys.system_name)} (${esc(sys.system_id)})</h3>
            ${sys.env_fallback_active ? '<span class="pill pill-warn">使用环境变量兜底</span>' : ""}
          </div>
          ${renderBotGroupsTable(sys.groups)}
          ${extraHtml}
        </div>
      `;
    }).join("");

    $("#bots-container").innerHTML = html;

    $("#bots-container").querySelectorAll("[data-test-bot]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const tid = btn.getAttribute("data-test-bot");
        const bname = btn.getAttribute("data-bot-name");
        openModal(
          "确认发送测试消息",
          `将会向真实钉钉群「${bname}」发送一条文本消息：【运维面板】机器人连通性测试。确定继续吗？`,
          "注意：若该群配置了自定义关键词安全限制且消息未包含关键词，钉钉将返回 errcode=310000 提示。",
          async () => {
            try {
              const res = await apiPost("api/bots/test", { target_id: tid });
              toast(res.message || "发送成功", true);
            } catch (e) {
              toast("测试发送返回: " + e.message, false);
            }
          }
        );
      });
    });
  }

  // Audit
  async function loadAudit() {
    try {
      const data = await apiGet("api/audit?limit=200");
      $("#audit-body").innerHTML = (data.items || []).map((a) => `
        <tr>
          <td class="mono small">${esc(fmtTime(a.ts))}</td>
          <td class="mono small">${esc(a.ip)}</td>
          <td class="mono small">${esc(a.action)}</td>
          <td class="mono small">${esc(a.target)}</td>
          <td>${a.ok ? '<span class="pill pill-ok">成功</span>' : '<span class="pill pill-err">失败</span>'}</td>
          <td class="small">${esc(a.detail)}</td>
        </tr>
      `).join("") || '<tr><td colspan="6" class="muted">暂无操作记录</td></tr>';
    } catch (e) {
      toast("加载操作记录失败: " + e.message, false);
    }
  }

  async function refreshOverview() {
    try {
      const data = await apiGet("api/overview");
      if (state.gatewayRecovering) {
        state.gatewayRecovering = false;
        $("#gateway-banner").classList.add("hidden");
        toast("Caddy 网关已恢复连接", true);
      }
      renderOverview(data);
    } catch (e) {
      // ignore during polling if recovering
    }
  }

  // Tab switching
  $("#nav-tabs").querySelectorAll(".tab-btn").forEach((btn) => {
    btn.addEventListener("click", () => {
      const tab = btn.getAttribute("data-tab");
      state.activeTab = tab;
      $("#nav-tabs").querySelectorAll(".tab-btn").forEach((b) => b.classList.toggle("active", b === btn));
      document.querySelectorAll(".tab-panel").forEach((p) => p.classList.toggle("active", p.id === `tab-${tab}`));
      if (tab === "tasks") loadTasks();
      if (tab === "bots") loadBots();
      if (tab === "audit") loadAudit();
      if (tab === "systems" && $("#log-source-select").value) loadLogs();
    });
  });

  // Event bindings
  $("#login-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    const errEl = $("#login-error");
    errEl.classList.add("hidden");
    const pwd = $("#login-password").value;
    try {
      await apiPost("api/login", { password: pwd });
      $("#login-password").value = "";
      showApp();
      await refreshOverview();
    } catch (err) {
      errEl.textContent = err.message;
      errEl.classList.remove("hidden");
    }
  });

  $("#logout-btn").addEventListener("click", async () => {
    try { await apiPost("api/logout", {}); } catch (_) {}
    showLogin();
  });

  $("#refresh-now-btn").addEventListener("click", () => {
    refreshOverview();
    if (state.activeTab === "tasks") loadTasks();
    if (state.activeTab === "bots") loadBots();
    if (state.activeTab === "audit") loadAudit();
    if (state.activeTab === "systems") loadLogs();
  });

  $("#log-source-select").addEventListener("change", loadLogs);
  $("#log-lines-select").addEventListener("change", loadLogs);
  $("#log-refresh-btn").addEventListener("click", loadLogs);
  $("#log-filter-input").addEventListener("input", () => renderLogContent(state.lastLogRaw));
  $("#task-system-filter").addEventListener("change", renderTasks);
  $("#task-source-filter").addEventListener("change", renderTasks);
  $("#tasks-refresh-btn").addEventListener("click", loadTasks);
  $("#audit-refresh-btn").addEventListener("click", loadAudit);

  // Timers
  setInterval(() => {
    if ($("#app-view").classList.contains("hidden")) return;
    refreshOverview();
    if (state.activeTab === "systems" && $("#log-auto-refresh").checked) {
      loadLogs();
    }
  }, 5000);

  // Boot
  (async () => {
    try {
      await apiGet("api/me");
      showApp();
      await refreshOverview();
    } catch (_) {
      showLogin();
    }
  })();
})();
