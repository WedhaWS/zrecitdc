// static/js/scheduler.js
// Task Scheduler UI. All schedules are stored and executed on the server,
// so page refreshes, logouts, or server restarts do not reset them.
(function () {
  "use strict";
  const API = "/api/tasks";
  const $ = (id) => document.getElementById(id);
  if (!$("btnOpenTaskScheduler")) return;

  let tasks = [];
  let editingId = null;
  let logTaskId = null;
  let logFilter = "all"; // 'all' | 'success' | 'failed'

  const esc = (s) =>
    String(s == null ? "" : s).replace(/[&<>"']/g, (c) =>
      ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c])
    );

  async function api(method, url, body) {
    const resp = await fetch(url, {
      method,
      headers: { "Content-Type": "application/json" },
      body: body ? JSON.stringify(body) : undefined,
      cache: "no-store",
    });
    let j = {};
    try { j = await resp.json(); } catch (e) {}
    if (!resp.ok || j.ok === false) throw new Error(j.error || "HTTP " + resp.status);
    return j;
  }

  const listOpen = () => $("taskListModal") && $("taskListModal").style.display === "flex";

  // ---------- Sidebar & Header Summary ----------
  function renderSummary() {
    const badge = $("schedulerStatusBadge");
    const info = $("activeTaskInfo");
    const text = $("activeTaskText");

    const active = tasks.filter((t) => t.enabled);
    const runningCount = tasks.filter((t) => t.running).length;

    if ($("statTotalTasks")) $("statTotalTasks").innerText = tasks.length;
    if ($("statActiveTasks")) $("statActiveTasks").innerText = active.length;
    if ($("statRunningTasks")) $("statRunningTasks").innerText = runningCount;

    if (!badge || !info || !text) return;

    if (!tasks.length) {
      badge.className = "badge bg-secondary";
      badge.innerText = "Idle";
      info.style.display = "none";
      return;
    }
    if (runningCount > 0) {
      badge.className = "badge bg-warning text-dark";
      badge.innerText = "Running";
    } else if (active.length) {
      badge.className = "badge bg-success";
      badge.innerText = "Active";
    } else {
      badge.className = "badge bg-secondary";
      badge.innerText = "Paused";
    }
    info.style.display = "block";
    text.innerHTML =
      `<div><b>${active.length}</b> active / ${tasks.length} task(s)</div>` +
      active.slice(0, 3).map((t) =>
        `<div>${esc(t.name)}: ${esc(t.run_time)}${t.next_run ? " &rarr; " + esc(t.next_run) : ""}</div>`
      ).join("");
  }

  // ---------- Task List ----------
  function statusBadge(t) {
    if (t.running)
      return '<span class="badge rounded-pill bg-warning text-dark px-2.5"><i class="fa-solid fa-spinner fa-spin me-1"></i>Running</span>';
    if (!t.enabled)
      return '<span class="badge rounded-pill bg-secondary px-2.5">Paused</span>';
    if (t.last_status === "error")
      return `<span class="badge rounded-pill bg-danger px-2.5" title="${esc(t.last_message)}"><i class="fa-solid fa-circle-xmark me-1"></i>Failed</span>`;
    if (t.last_status === "ok")
      return `<span class="badge rounded-pill bg-success px-2.5" title="${esc(t.last_message)}"><i class="fa-solid fa-circle-check me-1"></i>Success</span>`;
    return '<span class="badge rounded-pill bg-success px-2.5"><i class="fa-solid fa-bolt me-1"></i>Active</span>';
  }

  function renderList() {
    const body = $("taskListBody");
    if (!body) return;
    if (!tasks.length) {
      body.innerHTML =
        '<tr><td colspan="7" class="text-center text-muted py-5"><i class="fa-regular fa-calendar-xmark fs-3 d-block mb-2 text-secondary"></i>No scheduled tasks yet. Click <b>+ New Task</b> to create one.</td></tr>';
      return;
    }
    body.innerHTML = tasks.map((t) => `
      <tr>
        <td>
          <div class="fw-bold text-dark">${esc(t.name)}</div>
          ${t.report_email ? `<div class="small text-muted" style="font-size:0.71rem;"><i class="fa-regular fa-envelope me-1"></i>${esc(t.report_email)}</div>` : ""}
        </td>
        <td class="text-nowrap">
          <div class="fw-semibold text-primary"><i class="fa-regular fa-clock me-1"></i>${esc(t.run_time)}</div>
          <div class="small text-muted" style="font-size:0.72rem;">next: ${esc(t.next_run || "-")}</div>
        </td>
        <td>${(t.types || []).map((tp) => `<span class="ts-type-tag">${esc(tp)}</span>`).join("")}</td>
        <td class="small font-monospace text-secondary" style="word-break:break-all; max-width:210px;">${esc(t.folder)}</td>
        <td>${statusBadge(t)}</td>
        <td class="small" style="max-width:220px;">
          <div class="fw-semibold text-dark">${esc(t.last_run_at || "-")}</div>
          <div class="text-muted text-truncate" style="font-size:0.73rem;" title="${esc(t.last_message || "")}">${esc(t.last_message || "Waiting for schedule")}</div>
        </td>
        <td class="text-nowrap text-end">
          <button class="btn btn-sm btn-outline-secondary ts-act-btn" data-act="edit" data-id="${t.id}" title="Edit Task"><i class="fa-solid fa-pen"></i></button>
          <button class="btn btn-sm btn-outline-${t.enabled ? "warning" : "success"} ts-act-btn" data-act="toggle" data-id="${t.id}" title="${t.enabled ? "Pause Task" : "Resume Task"}"><i class="fa-solid fa-${t.enabled ? "pause" : "play"}"></i></button>
          <button class="btn btn-sm btn-outline-primary ts-act-btn" data-act="run" data-id="${t.id}" title="Run Now (H-1)"${t.running ? " disabled" : ""}><i class="fa-solid fa-bolt"></i></button>
          <button class="btn btn-sm btn-outline-info ts-act-btn" data-act="logs" data-id="${t.id}" title="View Execution Logs"><i class="fa-solid fa-terminal"></i></button>
          <button class="btn btn-sm btn-outline-danger ts-act-btn" data-act="delete" data-id="${t.id}" title="Delete Task"><i class="fa-solid fa-trash"></i></button>
        </td>
      </tr>`).join("");
  }

  async function loadTasks(quiet) {
    try {
      const j = await api("GET", API);
      tasks = j.tasks || [];
    } catch (e) {
      if (!quiet) appendLog("Task Scheduler: " + e.message);
      return;
    }
    renderSummary();
    if (listOpen()) {
      renderList();
      if (logTaskId) loadLogs(logTaskId, logFilter);
    }
  }

  function updateLogTabUI(counts) {
    const tabs = $("taskLogTabs");
    if (!tabs) return;
    tabs.querySelectorAll("button[data-log-filter]").forEach((btn) => {
      if (btn.dataset.logFilter === logFilter) {
        btn.classList.add("active");
      } else {
        btn.classList.remove("active");
      }
    });
    if (counts) {
      if ($("logCountAll")) $("logCountAll").innerText = counts.all ?? 0;
      if ($("logCountSuccess")) $("logCountSuccess").innerText = counts.success ?? 0;
      if ($("logCountFailed")) $("logCountFailed").innerText = counts.failed ?? 0;
    }
  }

  function formatLogLine(l) {
    const lvl = String(l.level || "INFO").toUpperCase();
    let badgeColor = "#38bdf8"; // INFO
    if (lvl === "SUCCESS") badgeColor = "#34d399";
    else if (lvl === "FAILED" || lvl === "ERROR") badgeColor = "#f87171";
    else if (lvl === "WARN") badgeColor = "#fbbf24";

    return `<div><span style="color:#64748b;">${esc(l.ts)}</span> <span style="color:${badgeColor};font-weight:700;">[${esc(lvl)}]</span> <span style="color:#e2e8f0;">${esc(l.message)}</span></div>`;
  }

  async function loadLogs(id, filter) {
    logTaskId = id;
    if (filter) logFilter = filter;
    updateLogTabUI();

    const t = tasks.find((x) => x.id === id);
    $("taskLogTitle").innerText = `Console: ${t ? t.name : "Task"}`;
    $("taskLogWrap").style.display = "block";

    try {
      const j = await api("GET", `${API}/${id}/logs?status=${encodeURIComponent(logFilter)}`);
      updateLogTabUI(j.counts);

      const box = $("taskLogBox");
      const emptyMsg =
        logFilter === "success"
          ? '<span style="color:#64748b;">No successful runs recorded yet.</span>'
          : logFilter === "failed"
          ? '<span style="color:#64748b;">No failed runs recorded.</span>'
          : '<span style="color:#64748b;">No logs available yet.</span>';

      const rows = j.logs || [];
      box.innerHTML = rows.length ? rows.map(formatLogLine).join("") : emptyMsg;
      box.scrollTop = box.scrollHeight;
    } catch (e) {
      $("taskLogBox").innerHTML = `<span style="color:#f87171;">Failed to load logs: ${esc(e.message)}</span>`;
    }
  }

  // ---------- Form create / edit ----------
  function openForm(t) {
    editingId = t ? t.id : null;
    $("taskFormTitle").innerText = t ? "Edit Task" : "New Task";
    $("taskName").value = t ? t.name : "Daily download";
    $("taskFolderPath").value = t ? t.folder : "";
    $("taskStartTime").value = t ? t.run_time : "";
    $("taskReportEmail").value = t ? (t.report_email || "") : "";
    $("taskEnabled").checked = t ? t.enabled : true;
    document.querySelectorAll(".task-type").forEach((cb) => {
      cb.checked = t ? t.types.includes(cb.value) : cb.value === "MP4";
    });
    $("taskSchedulerModal").style.display = "flex";
  }

  function closeForm() {
    $("taskSchedulerModal").style.display = "none";
    editingId = null;
  }

  async function saveForm() {
    const payload = {
      name: $("taskName").value.trim(),
      folder: $("taskFolderPath").value.trim(),
      run_time: $("taskStartTime").value,
      types: Array.from(document.querySelectorAll(".task-type:checked")).map((i) => i.value),
      report_email: $("taskReportEmail").value.trim(),
      enabled: $("taskEnabled").checked,
    };
    if (!payload.folder) return alert("Please enter the download folder path on the server.");
    if (!payload.run_time) return alert("Please set the time the task runs every day.");
    if (!payload.types.length) return alert("Please choose at least one file type.");

    const btn = $("btnSaveTask");
    btn.disabled = true;
    try {
      const j = editingId
        ? await api("PUT", `${API}/${editingId}`, payload)
        : await api("POST", API, payload);
      appendLog(`Task ${editingId ? "updated" : "created"}: ${j.task.name} (daily ${j.task.run_time}), folder ${j.task.folder}`);
      setStatus("Task Scheduler saved.");
      closeForm();
      await loadTasks();
    } catch (e) {
      alert("Save failed: " + e.message);
    } finally {
      btn.disabled = false;
    }
  }

  async function onAction(act, id) {
    const t = tasks.find((x) => x.id === id);
    if (!t) return;
    try {
      if (act === "edit") return openForm(t);
      if (act === "logs") return loadLogs(id, "all");
      if (act === "toggle") {
        await api("PUT", `${API}/${id}`, { enabled: !t.enabled });
        appendLog(`Task "${t.name}" ${t.enabled ? "paused" : "resumed"}.`);
      } else if (act === "run") {
        await api("POST", `${API}/${id}/run`);
        appendLog(`Task "${t.name}" started manually.`);
        loadLogs(id, "all");
      } else if (act === "delete") {
        if (!confirm(`Delete task "${t.name}"? Downloaded files are not removed.`)) return;
        await api("DELETE", `${API}/${id}`);
        appendLog(`Task "${t.name}" deleted.`);
        if (logTaskId === id) { logTaskId = null; $("taskLogWrap").style.display = "none"; }
      }
      await loadTasks();
    } catch (e) {
      alert(e.message);
    }
  }

  // ---------- Wiring ----------
  $("btnOpenTaskScheduler").addEventListener("click", async () => {
    $("taskListModal").style.display = "flex";
    await loadTasks();
  });
  $("closeTaskListModal").addEventListener("click", () => {
    $("taskListModal").style.display = "none";
    logTaskId = null;
    $("taskLogWrap").style.display = "none";
  });
  $("btnNewTask").addEventListener("click", () => openForm(null));
  $("closeTaskSchedulerModal").addEventListener("click", closeForm);
  $("btnCancelTask").addEventListener("click", closeForm);
  $("btnSaveTask").addEventListener("click", saveForm);
  $("taskListBody").addEventListener("click", (e) => {
    const b = e.target.closest("button[data-act]");
    if (b && !b.disabled) onAction(b.dataset.act, Number(b.dataset.id));
  });

  if ($("taskLogTabs")) {
    $("taskLogTabs").addEventListener("click", (e) => {
      const btn = e.target.closest("button[data-log-filter]");
      if (btn && logTaskId) {
        loadLogs(logTaskId, btn.dataset.logFilter);
      }
    });
  }

  loadTasks(true);
  setInterval(() => loadTasks(true), 10000);
})();