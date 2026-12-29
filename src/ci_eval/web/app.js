/* CI Self-Healing Eval 前端控制台逻辑（纯原生 JS，零构建、可离线运行） */

const state = {
  view: "batches",
  health: null,
  batches: [],
  tasks: [],
  samples: [],
  samplesInitialized: false,
  selectedBatchId: null,
  selectedTaskId: null,
  selectedFileKey: "pipeline.log",
  selectedSamples: new Set(),
  logKeyword: "",
  lastFileContent: "",
  timer: null,
};

const STEP_NAMES = [
  { key: "step_0_reproduce_material", label: "Step 0 材料" },
  { key: "step_1_env_setup", label: "Step 1 环境" },
  { key: "step_2_reproduce_heal", label: "Step 2 复现+修复" },
  { key: "step_3_patch_eval", label: "Step 3 评估" },
  { key: "step_4_collect_organize", label: "Step 4 指标" },
];

async function api(path, options = {}) {
  const resp = await fetch(path, {
    headers: { "Content-Type": "application/json", ...(options.headers || {}) },
    ...options,
  });
  const text = await resp.text();
  let data = null;
  try {
    data = text ? JSON.parse(text) : null;
  } catch {
    data = text;
  }
  if (!resp.ok) {
    const msg =
      (data && data.detail && (data.detail.message || JSON.stringify(data.detail))) ||
      `HTTP ${resp.status}`;
    throw new Error(msg);
  }
  return data;
}

function escapeHtml(str) {
  return String(str ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}

function fmtTime(iso) {
  if (!iso) return "-";
  const d = new Date(iso);
  return isNaN(d.getTime()) ? iso : d.toLocaleString("zh-CN", { hour12: false });
}

function fmtBytes(n) {
  if (!n) return "0 B";
  if (n < 1024) return `${n} B`;
  if (n < 1024 * 1024) return `${(n / 1024).toFixed(1)} KB`;
  return `${(n / (1024 * 1024)).toFixed(2)} MB`;
}

function statusPill(status) {
  const cls = `pill-${status || "muted"}`;
  return `<span class="pill ${cls}">${escapeHtml(status || "unknown")}</span>`;
}

function toast(msg, isError = false) {
  const el = document.createElement("div");
  el.className = `toast ${isError ? "error" : ""}`;
  el.textContent = msg;
  document.getElementById("toastContainer").appendChild(el);
  setTimeout(() => el.remove(), 3500);
}

function switchView(view) {
  state.view = view;
  document.querySelectorAll(".nav-item").forEach((b) => {
    b.classList.toggle("active", b.dataset.view === view);
  });
  document.querySelectorAll(".view").forEach((s) => {
    s.classList.toggle("active", s.id === `view-${view}`);
  });
}

async function refreshAll() {
  try {
    const [health, batches, tasks, samples] = await Promise.all([
      api("/api/v1/health"),
      api("/api/v1/batches?limit=50"),
      api("/api/v1/evaluations?limit=200"),
      api("/api/v1/samples"),
    ]);
    state.health = health;
    state.batches = batches || [];
    state.tasks = tasks || [];
    state.samples = samples || [];

    if (!state.samplesInitialized && state.samples.length > 0) {
      state.samples.forEach((s) => state.selectedSamples.add(s.id));
      state.samplesInitialized = true;
    }

    renderHealth();
    renderBatches();
    renderTaskList();
    renderSamples();

    if (state.selectedBatchId) {
      renderBatchDetail(state.selectedBatchId);
    }
    if (state.selectedTaskId && state.view === "tasks") {
      // 若用户正在日志搜索框输入或正在选中文本复制，跳过本轮整块重绘避免打断操作
      const activeId = document.activeElement && document.activeElement.id;
      const selection = window.getSelection ? String(window.getSelection()) : "";
      if (activeId !== "logKeywordInput" && !selection) {
        await loadAndRenderInspector(state.selectedTaskId, true);
      }
    }
  } catch (err) {
    toast(`刷新失败: ${err.message}`, true);
  }
}

function renderHealth() {
  const h = state.health;
  if (!h) return;
  const pill = (name, ok) =>
    `<span class="pill ${ok ? "pill-success" : "pill-failed"}">${name}: ${ok ? "OK" : "DOWN"}</span>`;

  document.getElementById("healthBar").innerHTML = [
    pill("API", h.status === "healthy"),
    pill("PostgreSQL/DB", h.database),
    pill("MinIO/S3", h.storage !== false),
    pill("Queue", h.redis),
    pill("Runtime", h.docker),
  ].join("");

  const r = h.readiness;
  const modeBox = document.getElementById("runtimeModeBox");
  const banner = document.getElementById("readinessBanner");
  if (r) {
    modeBox.textContent = `模式: ${r.runtime_mode.toUpperCase()}`;
    if (r.missing_assets && r.missing_assets.length > 0) {
      banner.classList.remove("hidden");
      banner.innerHTML =
        `<strong>生产资产待补齐（当前运行模式: ${escapeHtml(r.runtime_mode)}）：</strong>` +
        r.missing_assets.map((m) => `<code>${escapeHtml(m)}</code>`).join(" · ") +
        ` — 当前可正常使用 Mock 模式验证全链路，补齐后切回 <code>docker</code> 模式即可。`;
    } else {
      banner.classList.add("hidden");
    }
  }

  document.getElementById("navBatchCount").textContent = String(state.batches.length);
  document.getElementById("navTaskCount").textContent = String(state.tasks.length);
  document.getElementById("navSampleCount").textContent = String(state.samples.length);
}

function renderBatches() {
  const totalTasks = state.tasks.length;
  const runningTasks = state.tasks.filter((t) => t.status === "running" || t.status === "queued").length;
  const failedTasks = state.tasks.filter((t) => t.status === "failed").length;
  const scores = state.tasks
    .filter((t) => t.metrics && t.metrics.repair_result && t.metrics.repair_result.score != null)
    .map((t) => t.metrics.repair_result.score);
  const avgScore = scores.length ? (scores.reduce((a, b) => a + b, 0) / scores.length).toFixed(1) : "-";

  document.getElementById("batchKpiGrid").innerHTML = `
    <div class="kpi-card"><div class="kpi-label">评测批次</div><div class="kpi-value">${state.batches.length}</div><div class="kpi-sub">已入库样本 ${state.samples.length} 条</div></div>
    <div class="kpi-card"><div class="kpi-label">总任务数</div><div class="kpi-value">${totalTasks}</div><div class="kpi-sub">队列/运行中 ${runningTasks}</div></div>
    <div class="kpi-card"><div class="kpi-label">平均得分</div><div class="kpi-value">${avgScore}</div><div class="kpi-sub">已评分任务 ${scores.length}</div></div>
    <div class="kpi-card"><div class="kpi-label">失败待排查</div><div class="kpi-value" style="color:${failedTasks ? "#f87171" : "#4ade80"}">${failedTasks}</div><div class="kpi-sub">点击任务可查看日志</div></div>
  `;

  document.getElementById("batchListMeta").textContent = `共 ${state.batches.length} 个批次`;
  const tbody = document.getElementById("batchTableBody");
  if (state.batches.length === 0) {
    tbody.innerHTML = `<tr><td colspan="8" class="muted">暂无批次，点击右上角「+ 发起评测」创建第一个批次。</td></tr>`;
    return;
  }

  tbody.innerHTML = state.batches
    .map((b) => {
      const s = b.summary;
      const model = (b.metadata && b.metadata.model_name) || "-";
      const skillVer = (b.metadata && b.metadata.skill_version) || "";
      return `
        <tr onclick="openBatchDetail('${b.batch_id}')">
          <td>
            <div><strong>${escapeHtml(b.name)}</strong></div>
            <div class="mono muted">${b.batch_id.slice(0, 8)} · ${escapeHtml(b.trigger_source)}</div>
          </td>
          <td>${escapeHtml(model)} ${skillVer ? `<span class="pill pill-muted">${escapeHtml(skillVer)}</span>` : ""}</td>
          <td>${b.sample_ids.length} 样本 / ${s.total_tasks} 任务</td>
          <td>
            <span class="pill pill-success">成 ${s.success}</span>
            ${s.running ? `<span class="pill pill-running">跑 ${s.running}</span>` : ""}
            ${s.queued ? `<span class="pill pill-queued">排 ${s.queued}</span>` : ""}
            ${s.failed ? `<span class="pill pill-failed">败 ${s.failed}</span>` : ""}
            ${s.cancelled ? `<span class="pill pill-cancelled">撤 ${s.cancelled}</span>` : ""}
          </td>
          <td>
            <span class="progress-track"><span class="progress-fill" style="width:${s.completion_rate}%"></span></span>
            <span>${s.completion_rate}%</span>
          </td>
          <td><strong>${s.avg_score != null ? s.avg_score : "-"}</strong></td>
          <td class="mono">${s.total_tokens.toLocaleString()}</td>
          <td class="muted">${fmtTime(b.created_at)}</td>
        </tr>
      `;
    })
    .join("");
}

window.openBatchDetail = function (batchId) {
  state.selectedBatchId = batchId;
  renderBatchDetail(batchId);
};

function renderBatchDetail(batchId) {
  const b = state.batches.find((x) => x.batch_id === batchId);
  const panel = document.getElementById("batchDetailPanel");
  if (!b) {
    panel.classList.add("hidden");
    return;
  }
  panel.classList.remove("hidden");
  document.getElementById("batchDetailTitle").textContent = `批次详情：${b.name}`;
  document.getElementById("batchDetailSubtitle").textContent =
    `batch_id=${b.batch_id} | samples=${b.sample_ids.length} | metadata=${JSON.stringify(b.metadata)}`;

  document.getElementById("batchSamplesBar").innerHTML =
    `<span class="muted">批次规划样本：</span>` +
    b.sample_ids.map((sid) => `<span class="pill pill-muted mono">${escapeHtml(sid)}</span>`).join("");

  document.getElementById("batchTasksTableBody").innerHTML = b.tasks
    .map(
      (t) => `
      <tr onclick="inspectTask('${t.id}')">
        <td class="mono">${t.id.slice(0, 8)}</td>
        <td class="mono">${escapeHtml(t.task_id)}</td>
        <td>${escapeHtml(t.category || "-")} / ${escapeHtml(t.subcategory || "-")}</td>
        <td>#${t.run_index}</td>
        <td>${statusPill(t.status)}</td>
        <td class="mono">${escapeHtml(t.failed_step || t.current_step || "-")}</td>
        <td>${escapeHtml(t.verdict || "-")}</td>
        <td><strong>${t.score != null ? t.score : "-"}</strong></td>
        <td>
          <button class="btn btn-secondary btn-sm" onclick="event.stopPropagation(); inspectTask('${t.id}')">排查</button>
        </td>
      </tr>
    `
    )
    .join("");
}

function renderTaskList() {
  const statusFilter = document.getElementById("taskStatusFilter").value;
  const kw = document.getElementById("taskSearchInput").value.trim().toLowerCase();

  const filtered = state.tasks.filter((t) => {
    if (statusFilter && t.status !== statusFilter) return false;
    if (kw) {
      const hay = `${t.id} ${t.task_id} ${t.batch_id || ""} ${t.category || ""} ${t.error?.type || ""}`.toLowerCase();
      if (!hay.includes(kw)) return false;
    }
    return true;
  });

  const container = document.getElementById("taskCardList");
  if (filtered.length === 0) {
    container.innerHTML = `<div class="muted" style="padding:16px;">无匹配任务</div>`;
    return;
  }

  container.innerHTML = filtered
    .map((t) => {
      const selected = t.id === state.selectedTaskId ? "selected" : "";
      const score = t.metrics?.repair_result?.score;
      return `
        <div class="task-card ${selected}" onclick="inspectTask('${t.id}')">
          <div class="task-card-top">
            <span class="task-card-sample mono">${escapeHtml(t.task_id)}</span>
            ${statusPill(t.status)}
          </div>
          <div class="task-card-meta">
            <span class="mono">${t.id.slice(0, 8)} ${t.batch_id ? `· batch:${t.batch_id.slice(0, 6)}` : ""}</span>
            <span>${score != null ? `得分 ${score}` : t.failed_step || t.current_step || fmtTime(t.created_at)}</span>
          </div>
        </div>
      `;
    })
    .join("");
}

window.inspectTask = async function (taskId) {
  state.selectedTaskId = taskId;
  switchView("tasks");
  renderTaskList();
  await loadAndRenderInspector(taskId, false);
};

async function loadAndRenderInspector(taskId, silent) {
  try {
    const [detail, diag] = await Promise.all([
      api(`/api/v1/evaluations/${taskId}`),
      api(`/api/v1/evaluations/${taskId}/diagnostic`),
    ]);

    const files = diag.available_files || [];
    if (!files.some((f) => f.key === state.selectedFileKey)) {
      state.selectedFileKey = files.length ? files[0].key : "pipeline.log";
    }
    const fileRes = files.length
      ? await api(`/api/v1/evaluations/${taskId}/files/${encodeURIComponent(state.selectedFileKey)}`)
      : { exists: false, content: "", size_bytes: 0, truncated: false };

    state.lastFileContent = fileRes.content || "";
    renderInspectorDOM(detail, diag, fileRes);
  } catch (err) {
    if (!silent) toast(`加载任务详情失败: ${err.message}`, true);
  }
}

function renderInspectorDOM(detail, diag, fileRes) {
  const diagSteps = diag.diagnostic || {};
  const stepperHtml = STEP_NAMES.map((st, idx) => {
    const d = diagSteps[st.key] || {};
    let cls = "";
    if (detail.failed_step === st.key) cls = "failed";
    else if (d.status === "success" || (detail.progress && idx < detail.progress.completed)) cls = "done";
    else if (detail.status === "running" && detail.current_step === st.key) cls = "running";
    const dur = d.duration_ms != null ? `${d.duration_ms} ms` : d.status || "pending";
    return `
      <div class="step-box ${cls}">
        <div class="step-title">${st.label}</div>
        <div class="step-sub">${escapeHtml(dur)}</div>
      </div>
    `;
  }).join("");

  const errorHtml = detail.error
    ? `
      <div class="error-box">
        <div class="error-box-title">错误诊断：${escapeHtml(detail.error.type)} ${detail.failed_step ? `@ ${escapeHtml(detail.failed_step)}` : ""}</div>
        <pre>${escapeHtml(detail.error.message)}</pre>
      </div>
    `
    : "";

  let metricsHtml = "";
  if (detail.metrics) {
    const rr = detail.metrics.repair_result;
    const tk = detail.metrics.token_usage;
    const ep = detail.metrics.execution_process;
    const items = rr.acceptance_item_results || [];
    metricsHtml = `
      <div class="metrics-grid">
        <div class="metric-tile"><div class="metric-tile-label">评估判定 / 得分</div><div class="metric-tile-val">${escapeHtml(rr.verdict || "-")} (${rr.score ?? "-"})</div></div>
        <div class="metric-tile"><div class="metric-tile-label">补丁改动行 (+/-)</div><div class="metric-tile-val">+${rr.patch_added_lines ?? 0} / -${rr.patch_deleted_lines ?? 0}</div></div>
        <div class="metric-tile"><div class="metric-tile-label">Total / Cache Tokens</div><div class="metric-tile-val">${(tk.total_tokens ?? 0).toLocaleString()}</div><div class="muted mono">cache_r=${(tk.cache_read_tokens ?? 0).toLocaleString()}</div></div>
        <div class="metric-tile"><div class="metric-tile-label">轮次 / 工具 / 验证</div><div class="metric-tile-val">${ep.interaction_round_count ?? 0} / ${ep.tool_call_count ?? 0} / ${ep.validation_count ?? 0}</div><div class="muted mono">${ep.end_to_end_duration_ms ?? "-"} ms</div></div>
      </div>
      ${
        items.length
          ? `<div class="table-wrap" style="margin-bottom:14px;"><table class="data-table"><thead><tr><th>维度序号</th><th>评估维度</th><th>得分</th><th>状态</th></tr></thead><tbody>${items
              .map(
                (it) =>
                  `<tr><td>${escapeHtml(it.step)}</td><td>${escapeHtml(it.dimension)}</td><td>${escapeHtml(it.score)}</td><td>${statusPill(String(it.status || "").toLowerCase() === "pass" ? "success" : "failed")}</td></tr>`
              )
              .join("")}</tbody></table></div>`
          : ""
      }
    `;
  }

  const files = diag.available_files || [];
  const tabsHtml = files.length
    ? files
        .map(
          (f) => `
          <button class="file-tab ${f.key === state.selectedFileKey ? "active" : ""}"
                  onclick="selectInspectorFile('${escapeHtml(f.key)}')">
            ${escapeHtml(f.key)} <span class="muted">(${fmtBytes(f.size_bytes)})</span>
          </button>`
        )
        .join("")
    : `<span class="muted">暂无可查看的本地日志文件</span>`;

  const canCancel = detail.status === "queued" || detail.status === "running";

  const prevViewer = document.getElementById("codeViewer");
  const prevScrollTop = prevViewer ? prevViewer.scrollTop : 0;

  document.getElementById("taskInspector").innerHTML = `
    <div class="inspector-header">
      <div>
        <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap;">
          <h2 style="margin:0;" class="mono">${escapeHtml(detail.task_id)}</h2>
          ${statusPill(detail.status)}
          ${detail.timed_out ? '<span class="pill pill-queued">TIMED OUT</span>' : ""}
        </div>
        <div class="muted mono" style="margin-top:4px;">
          id=${detail.id} · ${escapeHtml(detail.category || "-")} / ${escapeHtml(detail.subcategory || "-")}
          ${detail.batch_id ? ` · batch=${detail.batch_id.slice(0, 8)}` : ""}
        </div>
        <div class="muted" style="font-size:12px;margin-top:2px;">
          创建 ${fmtTime(detail.created_at)} · 开始 ${fmtTime(detail.started_at)} · 完成 ${fmtTime(detail.completed_at)}
        </div>
      </div>
      <div style="display:flex;gap:8px;">
        <button class="btn btn-secondary btn-sm" onclick="retryTask('${detail.id}')">重跑一次</button>
        ${canCancel ? `<button class="btn btn-danger btn-sm" onclick="cancelTask('${detail.id}')">取消任务</button>` : ""}
      </div>
    </div>

    <div class="stepper">${stepperHtml}</div>
    ${errorHtml}
    ${metricsHtml}

    <div>
      <div class="panel-header" style="margin-bottom:8px;">
        <h2>在线日志 / 诊断 / 补丁查看器</h2>
        <div class="viewer-toolbar">
          <input type="text" id="logKeywordInput" class="input-sm" placeholder="过滤关键字..." value="${escapeHtml(state.logKeyword)}" oninput="onLogKeywordChange(this.value)" />
          <button class="btn btn-secondary btn-sm" onclick="copyCurrentFile()">复制内容</button>
        </div>
      </div>
      <div class="file-tabs">${tabsHtml}</div>
      <div class="code-viewer" id="codeViewer">${formatFileContent(state.selectedFileKey, fileRes.content || "", state.logKeyword)}</div>
    </div>
  `;
  const nextViewer = document.getElementById("codeViewer");
  if (nextViewer && prevScrollTop > 0) {
    nextViewer.scrollTop = prevScrollTop;
  }
}

function formatFileContent(fileKey, content, keyword) {
  if (!content) return `<span class="muted">（文件内容为空）</span>`;
  let displayText = content;
  if (fileKey.endsWith(".json")) {
    try {
      displayText = JSON.stringify(JSON.parse(content), null, 2);
    } catch {
      /* keep raw */
    }
  }
  const kw = (keyword || "").trim().toLowerCase();
  const lines = displayText.split("\n").filter((l) => !kw || l.toLowerCase().includes(kw));
  if (lines.length === 0) return `<span class="muted">（没有包含关键字 "${escapeHtml(keyword)}" 的行）</span>`;

  if (fileKey.endsWith(".patch")) {
    return lines
      .map((line) => {
        const esc = escapeHtml(line);
        if (line.startsWith("+") && !line.startsWith("+++")) return `<span class="diff-add">${esc}</span>`;
        if (line.startsWith("-") && !line.startsWith("---")) return `<span class="diff-del">${esc}</span>`;
        if (line.startsWith("@@")) return `<span class="diff-hunk">${esc}</span>`;
        return `<span>${esc}\n</span>`;
      })
      .join("");
  }

  if (fileKey.endsWith(".log")) {
    return lines
      .map((line) => {
        const esc = escapeHtml(line);
        if (line.includes("[ERROR]") || line.includes("ERROR:")) return `<span class="log-err">${esc}</span>`;
        if (line.includes("[WARNING]") || line.includes("WARN")) return `<span class="log-warn">${esc}</span>`;
        return `<span class="log-info">${esc}</span>`;
      })
      .join("");
  }

  return escapeHtml(lines.join("\n"));
}

window.selectInspectorFile = async function (fileKey) {
  state.selectedFileKey = fileKey;
  if (state.selectedTaskId) {
    await loadAndRenderInspector(state.selectedTaskId, false);
  }
};

window.onLogKeywordChange = function (val) {
  state.logKeyword = val;
  const el = document.getElementById("codeViewer");
  if (el) el.innerHTML = formatFileContent(state.selectedFileKey, state.lastFileContent, val);
};

window.copyCurrentFile = async function () {
  try {
    await navigator.clipboard.writeText(state.lastFileContent || "");
    toast(`已复制 ${state.selectedFileKey}`);
  } catch {
    toast("复制失败，请手动选中复制", true);
  }
};

window.retryTask = async function (taskId) {
  try {
    const res = await api(`/api/v1/evaluations/${taskId}/retry`, { method: "POST" });
    toast(`已发起重试，新任务 ID: ${res.id.slice(0, 8)}`);
    state.selectedTaskId = res.id;
    await refreshAll();
  } catch (err) {
    toast(`重试失败: ${err.message}`, true);
  }
};

window.cancelTask = async function (taskId) {
  try {
    await api(`/api/v1/evaluations/${taskId}/cancel`, { method: "POST" });
    toast("任务已取消");
    await refreshAll();
  } catch (err) {
    toast(`取消失败: ${err.message}`, true);
  }
};

function getFilteredSamples() {
  const kw = document.getElementById("sampleFilterInput").value.trim().toLowerCase();
  return state.samples.filter((s) => {
    if (!kw) return true;
    return `${s.id} ${s.category} ${s.subcategory} ${s.task_language} ${s.build_framework || ""}`
      .toLowerCase()
      .includes(kw);
  });
}

function renderSamples() {
  const filtered = getFilteredSamples();

  const tbody = document.getElementById("sampleTableBody");
  tbody.innerHTML = filtered
    .map((s) => {
      const checked = state.selectedSamples.has(s.id) ? "checked" : "";
      const safeId = escapeHtml(s.id);
      return `
        <tr data-sample-id="${safeId}" onclick="toggleSample(this.dataset.sampleId)">
          <td><input type="checkbox" ${checked} data-sample-id="${safeId}" onclick="event.stopPropagation(); toggleSample(this.dataset.sampleId)" /></td>
          <td class="mono">${safeId}</td>
          <td>${escapeHtml(s.category)} / ${escapeHtml(s.subcategory)}</td>
          <td>${escapeHtml(s.task_language)} ${s.build_framework ? `(${escapeHtml(s.build_framework)})` : ""}</td>
          <td class="mono muted">${escapeHtml((s.commit_hash || "").slice(0, 10))}</td>
        </tr>
      `;
    })
    .join("");

  document.getElementById("launchSummary").textContent =
    `已选择 ${state.selectedSamples.size} / ${state.samples.length} 个样本（当前筛选 ${filtered.length} 条）`;
}

window.toggleSample = function (id) {
  if (state.selectedSamples.has(id)) state.selectedSamples.delete(id);
  else state.selectedSamples.add(id);
  renderSamples();
};

function initEvents() {
  document.querySelectorAll(".nav-item").forEach((btn) => {
    btn.addEventListener("click", () => switchView(btn.dataset.view));
  });

  document.getElementById("refreshNowBtn").addEventListener("click", refreshAll);
  document.getElementById("quickLaunchBtn").addEventListener("click", () => switchView("launch"));
  document.getElementById("closeBatchDetailBtn").addEventListener("click", () => {
    state.selectedBatchId = null;
    document.getElementById("batchDetailPanel").classList.add("hidden");
  });

  document.getElementById("taskStatusFilter").addEventListener("change", renderTaskList);
  document.getElementById("taskSearchInput").addEventListener("input", renderTaskList);
  document.getElementById("sampleFilterInput").addEventListener("input", renderSamples);

  document.getElementById("selectAllSamplesBtn").addEventListener("click", () => {
    getFilteredSamples().forEach((s) => state.selectedSamples.add(s.id));
    renderSamples();
  });
  document.getElementById("clearSamplesBtn").addEventListener("click", () => {
    state.selectedSamples.clear();
    renderSamples();
  });

  document.querySelectorAll('input[name="launchMode"]').forEach((radio) => {
    radio.addEventListener("change", () => {
      const isBatch = radio.value === "batch" && radio.checked;
      document.getElementById("batchNameGroup").classList.toggle("hidden", !isBatch);
      document.getElementById("batchNameInput").required = isBatch;
    });
  });

  const nowTag = new Date().toISOString().slice(0, 16).replace("T", "-").replace(":", "");
  document.getElementById("batchNameInput").value = `eval-${nowTag}`;

  document.getElementById("launchForm").addEventListener("submit", async (e) => {
    e.preventDefault();
    const selected = Array.from(state.selectedSamples);
    if (selected.length === 0) {
      toast("请至少选择一个样本", true);
      return;
    }

    const mode = document.querySelector('input[name="launchMode"]:checked').value;
    const modelName = document.getElementById("modelNameInput").value.trim() || null;
    const skillVersion = document.getElementById("skillVersionInput").value.trim();
    const repeatCount = Number(document.getElementById("repeatCountInput").value) || 1;
    const keepContainer = document.getElementById("keepContainerInput").checked;
    const submitBtn = document.getElementById("submitLaunchBtn");

    submitBtn.disabled = true;
    try {
      if (mode === "batch") {
        const name = document.getElementById("batchNameInput").value.trim() || `batch-${Date.now()}`;
        const desc = document.getElementById("batchDescInput").value.trim() || null;
        const metadata = {};
        if (skillVersion) metadata.skill_version = skillVersion;
        const res = await api("/api/v1/batches", {
          method: "POST",
          body: JSON.stringify({
            name,
            description: desc,
            trigger_source: "web-ui",
            sample_ids: selected,
            repeat_count: repeatCount,
            model_name: modelName,
            metadata,
            options: { keep_container: keepContainer, skip_env_setup: false },
          }),
        });
        toast(`批次已提交：${res.name}（${res.total_tasks} 个任务）`);
        state.selectedBatchId = res.batch_id;
        switchView("batches");
        await refreshAll();
      } else {
        const res = await api("/api/v1/evaluations", {
          method: "POST",
          body: JSON.stringify({
            task_id: selected[0],
            model_name: modelName,
            options: { keep_container: keepContainer, skip_env_setup: false },
          }),
        });
        toast(`单任务已提交：${res.id.slice(0, 8)}`);
        state.selectedTaskId = res.id;
        switchView("tasks");
        await refreshAll();
      }
    } catch (err) {
      toast(`提交失败: ${err.message}`, true);
    } finally {
      submitBtn.disabled = false;
    }
  });

  const toggle = document.getElementById("autoRefreshToggle");
  const startTimer = () => {
    if (state.timer) clearInterval(state.timer);
    if (toggle.checked) state.timer = setInterval(refreshAll, 4000);
  };
  toggle.addEventListener("change", startTimer);
  startTimer();
}

initEvents();
refreshAll();
