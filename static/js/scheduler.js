// static/js/scheduler.js
// UI Task Scheduler. Semua jadwal disimpan dan dijalankan di server,
// jadi refresh, logout, atau restart server tidak mengubahnya.
(function () {
  "use strict";
  const API = "/api/tasks";
  const $ = (id) => document.getElementById(id);
  if (!$("btnOpenTaskScheduler")) return; // bukan admin

  let tasks = [];
  let editingId = null;
  let logTaskId = null;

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

  // ---------- Ringkasan di sidebar ----------
  function renderSummary() {
    const badge = $("schedulerStatusBadge");
    const info = $("activeTaskInfo");
    const text = $("activeTaskText");
    if (!badge || !info || !text) return;

    if (!tasks.length) {
      badge.className = "badge bg-secondary";
      badge.innerText = "Idle";
      info.style.display = "none";
      return;
    }
    const active = tasks.filter((t) => t.enabled);
    if (tasks.some((t) => t.running)) {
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

  // ---------- Daftar task ----------
  function statusBadge(t) {
    if (t.running) return '<span class="badge bg-warning text-dark">Running</span>';
    if (!t.enabled) return '<span class="badge bg-secondary">Paused</span>';
    if (t.last_status === "error")
      return `<span class="badge bg-danger" title="${esc(t.last_message)}">Error</span>`;
    return '<span class="badge bg-success">Active</span>';
  }

  function renderList() {
    const body = $("taskListBody");
    if (!body) return;
    if (!tasks.length) {
      body.innerHTML =
        '<tr><td colspan="7" class="text-center text-muted py-4">No tasks yet. Click <b>New Task</b>.</td></tr>';
      return;
    }
    body.innerHTML = tasks.map((t) => `
      <tr>
        <td class="fw-semibold">${esc(t.name)}</td>
        <td class="text-nowrap">${esc(t.run_time)}<div class="small text-muted">next: ${esc(t.next_run || "-")}</div></td>
        <td>${esc((t.types || []).join(", "))}</td>
        <td class="small" style="word-break:break-all;">${esc(t.folder)}</td>
        <td>${statusBadge(t)}</td>
        <td class="small">${esc(t.last_run_at || "-")}<div class="text-muted">${esc(t.last_message || "")}</div></td>
        <td class="text-nowrap">
          <button class="btn btn-sm btn-outline-secondary" data-act="edit" data-id="${t.id}" title="Edit"><i class="fa-solid fa-pen"></i></button>
          <button class="btn btn-sm btn-outline-${t.enabled ? "warning" : "success"}" data-act="toggle" data-id="${t.id}" title="${t.enabled ? "Pause" : "Resume"}"><i class="fa-solid fa-${t.enabled ? "pause" : "play"}"></i></button>
          <button class="btn btn-sm btn-outline-primary" data-act="run" data-id="${t.id}" title="Run now (yesterday's meetings)"${t.running ? " disabled" : ""}><i class="fa-solid fa-bolt"></i></button>
          <button class="btn btn-sm btn-outline-info" data-act="logs" data-id="${t.id}" title="Logs"><i class="fa-solid fa-terminal"></i></button>
          <button class="btn btn-sm btn-outline-danger" data-act="delete" data-id="${t.id}" title="Delete"><i class="fa-solid fa-trash"></i></button>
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
      if (logTaskId) loadLogs(logTaskId);
    }
  }

  async function loadLogs(id) {
    logTaskId = id;
    const t = tasks.find((x) => x.id === id);
    $("taskLogTitle").innerText = "Logs: " + (t ? t.name : "#" + id);
    $("taskLogWrap").style.display = "block";
    try {
      const j = await api("GET", `${API}/${id}/logs`);
      const box = $("taskLogBox");
      box.textContent = (j.logs || []).map((l) => `${l.ts} [${l.level}] ${l.message}`).join("\n") || "No logs yet.";
      box.scrollTop = box.scrollHeight;
    } catch (e) {
      $("taskLogBox").textContent = "Failed to load logs: " + e.message;
    }
  }

  // ---------- Form create / edit ----------
  function openForm(t) {
    editingId = t ? t.id : null;
    $("taskFormTitle").innerText = t ? "Edit Task" : "New Task";
    $("taskName").value = t ? t.name : "Daily download";
    $("taskFolderPath").value = t ? t.folder : "";
    $("taskStartTime").value = t ? t.run_time : "";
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
      enabled: $("taskEnabled").checked,
    };
    if (!payload.folder) return alert("Please enter the download folder path on the server.");
    if (!payload.run_time) return alert("Please set the time the task runs every day.");
    if (!payload.types.length) return alert("Please choose at least one file type.");

    const btn = $("btnSaveTask");
    btn.disabled  = true;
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
      if (act === "logs") return loadLogs(id);
      if (act === "toggle") {
        await api("PUT", `${API}/${id}`, { enabled: !t.enabled });
        appendLog(`Task "${t.name}" ${t.enabled ? "paused" : "resumed"}.`);
      } else if (act === "run") {
        await api("POST", `${API}/${id}/run`);
        appendLog(`Task "${t.name}" started manually.`);
        loadLogs(id);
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

  loadTasks(true);
  setInterval(() => loadTasks(true), 10000);
})();