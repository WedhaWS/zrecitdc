// static/js/main.js
let recordings = [];
let hasFetched = false;
let pollInterval = null;
let chosenFolder = "";
let isCanceled = false;
let currentController = null;
let sortField = "start_time";
let sortAsc = false;
let searchTerm = "";
const sortFields = [
  "meeting_id",
  "topic",
  "start_time",
  "file_type",
  "file_size",
  "owner_email",
];
let myDownloadedKeys = new Set();
let isOnline = navigator.onLine;
let rowMap = {};
let wakeLock = null;

let downloadBusy = false;

function formatFileSize(bytesOrMB) {
  if (!bytesOrMB || bytesOrMB === 0) return '0.00 MB';
  let sizeInBytes = bytesOrMB > 100000 ? bytesOrMB : bytesOrMB * 1024 * 1024;
  
  if (sizeInBytes >= 1073741824) {
    return (sizeInBytes / 1073741824).toFixed(2) + ' GB';
  } else if (sizeInBytes >= 1048576) {
    return (sizeInBytes / 1048576).toFixed(2) + ' MB';
  } else {
    return (sizeInBytes / 1024).toFixed(0) + ' KB';
  }
}

function renderCircularProgress(pct) {
  const size = 36;
  const r = 14;
  const circ = 2 * Math.PI * r;
  const offset = Math.round(circ * (1 - Math.max(0, Math.min(100, pct)) / 100));
  return `
    <svg width="${size}" height="${size}" viewBox="0 0 ${size} ${size}" xmlns="http://www.w3.org/2000/svg">
      <circle cx="${size / 2}" cy="${size / 2}" r="${r}" fill="none" stroke="#e9ecef" stroke-width="4" />
      <circle cx="${size / 2}" cy="${size / 2}" r="${r}" fill="none" stroke="#0d6efd" stroke-width="4" stroke-dasharray="${circ}" stroke-dashoffset="${offset}" transform="rotate(-90 ${size / 2} ${size / 2})" />
      <text x="50%" y="50%" dominant-baseline="middle" text-anchor="middle" font-size="10" fill="#212529">${pct}%</text>
    </svg>
  `;
}

function updateFileProgress(key, pct) {
  try {
    const tr = rowMap[key];
    if (!tr) return;
    const statusCell = tr.querySelector(".statusCell");
    if (!statusCell) return;
    statusCell.innerHTML = renderCircularProgress(pct);
  } catch (e) {}
}

function markFileDownloadedUI(key) {
  try {
    myDownloadedKeys.add(key);
    const tr = rowMap[key];
    if (!tr) return;
    const statusCell = tr.querySelector(".statusCell");
    if (statusCell)
      statusCell.innerHTML =
        '<span title="Downloaded" style="color:green;font-weight:700;">&#10003;</span>';
  } catch (e) {}
}

async function fetchWithRetries(url, options = {}, maxRetries = 5) {
  let attempt = 0;
  let delay = 1000;
  while (attempt < maxRetries) {
    if (!navigator.onLine) {
      appendLog("Offline: waiting to retry fetch " + url);
      await new Promise((res) => {
        window.addEventListener("online", function onOnline() {
          window.removeEventListener("online", onOnline);
          res();
        });
      });
    }
    try {
      const resp = await fetch(url, options);
      if (resp && resp.ok) return resp;
      if (
        resp &&
        (resp.status >= 500 ||
          resp.status === 524 ||
          resp.status === 523 ||
          resp.status === 502)
      ) {
        attempt += 1;
        appendLog(
          `Server error ${resp.status} on ${url}, retry ${attempt}/${maxRetries}`
        );
        await new Promise((r) => setTimeout(r, delay));
        delay = Math.min(delay * 2, 30000);
        continue;
      }
      return resp;
    } catch (err) {
      attempt += 1;
      appendLog(
        `Network error fetching ${url}: ${err} (retry ${attempt}/${maxRetries})`
      );
      await new Promise((r) => setTimeout(r, delay));
      delay = Math.min(delay * 2, 30000);
      continue;
    }
  }
  return null;
}

async function requestWakeLock() {
  try {
    if ("wakeLock" in navigator) {
      wakeLock = await navigator.wakeLock.request("screen");
      wakeLock.addEventListener("release", () => {});
    }
  } catch (err) {}
}

function releaseWakeLock() {
  if (wakeLock !== null) {
    wakeLock.release();
    wakeLock = null;
  }
}

function el(id) {
  return document.getElementById(id);
}

function makeSafeName(s) {
  if (!s) return "";
  return String(s)
    .replace(/\s+/g, " ")
    .trim()
    .replace(/[\[\]]/g, "")
    .replace(/[<>:"\/\\|?*\x00-\x1F]/g, "_")
    .replace(/\.+$/, "")
    .slice(0, 120);
}

function appendLog(msg) {
  const log = el("logArea");
  if (log) {
    log.innerText += `\n${new Date().toLocaleString()} - ${msg}`;
    log.scrollTop = log.scrollHeight;
  }
}

function setStatus(msg) {
  if (el("statusBox")) el("statusBox").innerText = msg;
}

// Format tanggal lokal (yyyy-mm-dd), bukan UTC
function localDateStr(d) {
  const p = (n) => String(n).padStart(2, "0");
  return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())}`;
}

function addDays(d, n) {
  const x = new Date(d);
  x.setDate(x.getDate() + n);
  return x;
}

// Sinkronkan checkbox header (select all) dengan checkbox pada baris
function syncHeaderCheckbox() {
  const header = el("selectAllHeader");
  if (!header) return;
  const total = document.querySelectorAll("#resultsBody input[type=checkbox]").length;
  const checked = document.querySelectorAll("#resultsBody input[type=checkbox]:checked").length;
  header.checked = total > 0 && checked === total;
  header.indeterminate = checked > 0 && checked < total;
}

// Panah indikator sort pada header kolom
function updateSortArrows() {
  sortFields.forEach((f) => {
    const arrow = document.getElementById("arrow_" + f);
    if (!arrow) return;
    if (sortField === f) {
      arrow.innerHTML = sortAsc ? "&#9650;" : "&#9660;";
    } else {
      arrow.innerHTML = "";
    }
  });
}

// Baris pesan saat tabel kosong
function renderEmptyRow(tbody, iconClass, title, text) {
  const tr = document.createElement("tr");
  const td = document.createElement("td");
  td.colSpan = 8;
  td.style.textAlign = "center";
  td.style.padding = "48px 16px";
  td.style.whiteSpace = "normal";
  td.innerHTML =
    `<div style="color:#94a3b8;font-size:2.2rem;margin-bottom:8px;"><i class="${iconClass}"></i></div>` +
    `<div style="font-weight:700;color:#475569;">${title}</div>` +
    `<div style="font-size:0.8rem;color:#94a3b8;margin-top:2px;">${text}</div>`;
  tr.appendChild(td);
  tbody.appendChild(tr);
}

function buildTable() {
  const tbody = el("resultsBody");
  if (!tbody) return;
  tbody.innerHTML = "";
  rowMap = {};
  const selectedType = el("filter_type")?.value || "All";

  let filtered = recordings;
  if (selectedType !== "All") {
    filtered = recordings.filter((r) => r.file_type === selectedType);
  }
  if (searchTerm && searchTerm.trim()) {
    const term = searchTerm.trim().toLowerCase();
    filtered = filtered.filter((r) => {
      return [
        r.meeting_id,
        r.topic,
        r.start_time,
        r.file_type,
        r.owner_email,
        r.file_size !== undefined ? formatFileSize(r.file_size) : "",
      ].some((val) => (val || "").toString().toLowerCase().includes(term));
    });
  } else {
    filtered = recordings.filter(
      (r) => selectedType === "All" || r.file_type === selectedType
    );
  }

  if (sortField) {
    filtered = filtered.slice().sort((a, b) => {
      let va = a[sortField],
        vb = b[sortField];
      if (sortField === "file_size") {
        va = Number(va) || 0;
        vb = Number(vb) || 0;
      } else {
        va = (va || "").toString().toLowerCase();
        vb = (vb || "").toString().toLowerCase();
      }
      if (va < vb) return sortAsc ? -1 : 1;
      if (va > vb) return sortAsc ? 1 : -1;
      return 0;
    });
  }

  if (filtered.length === 0) {
    if (!hasFetched) {
      renderEmptyRow(
        tbody,
        "fa-regular fa-calendar-check",
        "No data yet",
        "Choose Date From and Date To, then click Fetch."
      );
    } else {
      renderEmptyRow(
        tbody,
        "fa-regular fa-folder-open",
        "No recordings found",
        "Try a different date range, type, or search keyword."
      );
    }
    syncHeaderCheckbox();
    return;
  }

  filtered.forEach((r) => {
    const tr = document.createElement("tr");
    tr.dataset.key = r.key;
    rowMap[r.key] = tr;

    const cb = document.createElement("input");
    cb.type = "checkbox";
    cb.className = "form-check-input";
    cb.dataset.key = r.key;
    const tdCb = document.createElement("td");
    tdCb.className = "col-cb";
    tdCb.appendChild(cb);
    tr.appendChild(tdCb);

    const tdId = document.createElement("td");
    tdId.className = "col-id";
    tdId.innerText = r.meeting_id || "";
    tr.appendChild(tdId);

    const tdTopic = document.createElement("td");
    tdTopic.className = "col-topic";
    tdTopic.innerText = r.topic || "";
    tr.appendChild(tdTopic);

    const tdStart = document.createElement("td");
    tdStart.className = "col-start";
    if (r.start_time) {
      try {
        const d = new Date(r.start_time);
        const opts = {
          year: "numeric",
          month: "short",
          day: "2-digit",
          hour: "2-digit",
          minute: "2-digit",
          hour12: false,
        };
        tdStart.innerText = d
          .toLocaleString("en-US", opts)
          .replace(/,\s(\d{2}:\d{2})/, " $1");
      } catch (e) {
        tdStart.innerText = r.start_time;
      }
    } else {
      tdStart.innerText = "";
    }
    tr.appendChild(tdStart);

    const tdType = document.createElement("td");
    tdType.className = "col-type";
    tdType.innerText = r.file_type || "";
    tr.appendChild(tdType);

    const tdSize = document.createElement("td");
    tdSize.className = "col-size fw-semibold";
    tdSize.innerText = formatFileSize(r.file_size);
    tr.appendChild(tdSize);

    const tdOwner = document.createElement("td");
    tdOwner.className = "col-owner";
    tdOwner.innerText = r.owner_email || "-";
    tr.appendChild(tdOwner);

    const tdStatus = document.createElement("td");
    tdStatus.className = "col-status statusCell";
    if (myDownloadedKeys.has(r.key)) {
      tdStatus.innerHTML =
        '<span title="Downloaded" style="color:green;font-weight:700;">&#10003;</span>';
    } else {
      tdStatus.innerHTML = "";
    }
    tr.appendChild(tdStatus);

    tbody.appendChild(tr);
  });

  syncHeaderCheckbox();
}

// Mengembalikan true jika berhasil, false jika gagal
async function fetchRecordings() {
  const dfrom = el("date_from").value;
  const dto = el("date_to").value;

  // Validasi tanggal: user wajib mengisi sendiri
  if (!dfrom || !dto) {
    setStatus("Please fill Date From and Date To first.");
    appendLog("Fetch canceled: Date From and Date To must be filled.");
    return false;
  }
  if (dfrom > dto) {
    setStatus("Date From cannot be later than Date To.");
    appendLog("Fetch canceled: Date From is later than Date To.");
    return false;
  }

  setStatus("Fetching recordings...");
  appendLog(`Fetching recordings (${dfrom} to ${dto})...`);
  el("resultsBody").innerHTML = "";

  const fetchModal = el("fetchModal");
  if (fetchModal) fetchModal.style.display = "flex";

  try {
    const resp = await fetch("/api/fetch", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ date_from: dfrom, date_to: dto }),
    });
    const j = await resp.json();

    if (fetchModal) fetchModal.style.display = "none";

    if (!j.ok) {
      setStatus("Fetch failed: " + (j.error || "unknown"));
      appendLog("Fetch failed: " + (j.error || "unknown"));
      buildTable();
      return false;
    }

    recordings = j.files || [];
    hasFetched = true;

    if (el("filter_type")) {
      let types = new Set(["All"]);
      recordings.forEach((r) => { if (r.file_type) types.add(r.file_type); });
      el("filter_type").innerHTML = Array.from(types)
        .map((t) => `<option value="${t}">${t}</option>`)
        .join("");
      el("filter_type").value = "All";
    }

    buildTable();
    updateSortArrows();
    setStatus(`Loaded ${recordings.length} items.`);
    appendLog(`Loaded ${recordings.length} items.`);
    return true;
  } catch (err) {
    if (fetchModal) fetchModal.style.display = "none";
    setStatus("Fetch error");
    appendLog("Fetch error: " + err);
    buildTable();
    return false;
  }
}

// Render daftar rekaman ke filter + tabel (dipakai saat memulihkan data tersimpan)
function applyRecordings(list) {
  recordings = list || [];
  hasFetched = true;
  if (el("filter_type")) {
    const types = new Set(["All"]);
    recordings.forEach((r) => { if (r.file_type) types.add(r.file_type); });
    el("filter_type").innerHTML = Array.from(types)
      .map((t) => `<option value="${t}">${t}</option>`)
      .join("");
    el("filter_type").value = "All";
  }
  buildTable();
  updateSortArrows();
  setStatus(`Loaded ${recordings.length} items.`);
  appendLog(`Loaded ${recordings.length} items (restored).`);
}

// Batasi pilihan tanggal: Date To tidak boleh lebih awal dari Date From
function syncDateLimits() {
  const f = el("date_from");
  const t = el("date_to");
  if (!f || !t) return;
  t.min = f.value || "";
  f.max = t.value || "";
}

// Saat halaman dibuka: tanggal dikosongkan, tidak ada fetch otomatis.
async function initDatesAndFetch() {
  if (el("date_from")) el("date_from").value = "";
  if (el("date_to")) el("date_to").value = "";
  buildTable();

  try {
    const sresp = await fetch("/api/state", { cache: "no-store" });
    const s = await sresp.json();
    if (s.ok && s.has_data) {
      try {
        const dresp = await fetch("/api/my_downloads", { cache: "no-store" });
        const dj = await dresp.json();
        if (dj && dj.keys) myDownloadedKeys = new Set(dj.keys);
      } catch (e) {}
      if (el("date_from")) el("date_from").value = s.date_from;
      if (el("date_to")) el("date_to").value = s.date_to;
      syncDateLimits();
      applyRecordings(s.files);
      return;
    }
  } catch (e) {}

  setStatus("Ready. Set Date From and Date To, then click Fetch.");
  appendLog("Ready. Set Date From and Date To, then click Fetch.");
}

function closeProgressModal() {
  const m = el("progressModal");
  if (m) m.style.display = "none";
}

// ============================================================
// UNDUH FILE (dipakai oleh tombol Download dan Task Scheduler)
// opts: { doDelete: bool, rangeName: string, auto: bool, folder: DirHandle }
// ============================================================
async function downloadFiles(checked, opts) {
  opts = opts || {};
  const doDeleteAfter = !!opts.doDelete;
  const baseFolder = opts.folder || chosenFolder;
  downloadBusy = true;

  try {
    // Reset Modal Progress
    const progressModal = el("progressModal");
    el("modalProgressTitle").innerText = "Downloading...";
    el("modalBatchBadge").innerText = `0 / ${checked.length}`;
    el("modalOverallBar").style.width = "0%";
    el("modalOverallPercent").innerText = "0%";
    el("modalCurrentFileTopic").innerText = "Topic: -";
    el("modalCurrentFileName").innerText = "Preparing...";

    if (el("modalSpinner")) el("modalSpinner").style.setProperty("display", "inline-block", "important");
    if (el("modalHeaderIcon")) el("modalHeaderIcon").style.setProperty("display", "none", "important");

    el("modalBtnCancel").style.display = "inline-block";
    el("modalBtnClose").style.display = "none";
    progressModal.style.display = "flex";

    setStatus("Starting download...");
    requestWakeLock();
    appendLog(`Starting batch download of ${checked.length} files...`);
    isCanceled = false;

    let totalBytes = 0;
    let fileSizes = {};
    checked.forEach((key) => {
      const meta = recordings.find((r) => r.key === key);
      if (meta && meta.file_size) {
        fileSizes[key] = Number(meta.file_size);
        totalBytes += Number(meta.file_size);
      } else { fileSizes[key] = 0; }
    });
    let downloadedBytes = 0;

    const meetingsToFiles = {};
    const meetingsSelectedKeys = {};
    checked.forEach((k) => {
      const meta = recordings.find((r) => r.key === k);
      if (!meta) return;
      const mid = meta.meeting_id;
      if (!meetingsToFiles[mid]) meetingsToFiles[mid] = new Set();
      meetingsToFiles[mid].add(k);
      if (!meetingsSelectedKeys[mid]) meetingsSelectedKeys[mid] = new Set();
      meetingsSelectedKeys[mid].add(k);
    });

    if (baseFolder && (baseFolder.kind === "directory" || typeof baseFolder.getDirectoryHandle === "function")) {
      const dfrom = el("date_from").value || "";
      const dto = el("date_to").value || "";
      const rangeName = makeSafeName(
        opts.rangeName || (dfrom && dto ? `${dfrom}_${dto}` : dfrom || dto || "all")
      );
      let rangeDir = baseFolder;
      try {
        rangeDir = await baseFolder.getDirectoryHandle(rangeName, { create: true });
      } catch (e) {}

      for (let i = 0; i < checked.length; i++) {
        const key = checked[i];
        if (isCanceled) break;

        const meta = recordings.find((r) => r.key === key) || {};
        const fileTopic = meta.topic || "No Topic";

        el("modalBatchBadge").innerText = `${i + 1} / ${checked.length}`;
        el("modalCurrentFileTopic").innerText = `Topic: ${fileTopic}`;
        el("modalCurrentFileName").innerText = `Fetching ${meta.file_type || 'file'}...`;

        try {
          const meetingIdRaw = (meta.meeting_id || "unknown").toString();
          const meetingId = makeSafeName(meetingIdRaw).slice(0, 32);
          const topicShort = makeSafeName(fileTopic).slice(0, 30);
          const startDate = makeSafeName((meta.start_time || "").slice(0, 10) || "").slice(0, 12);
          let meetingFolderName = `${meetingId}_${topicShort}` + (startDate ? `_${startDate}` : "");
          if (meetingFolderName.length > 80) meetingFolderName = meetingFolderName.slice(0, 77) + "...";

          let meetingDir = rangeDir;
          try { meetingDir = await rangeDir.getDirectoryHandle(meetingFolderName, { create: true }); } catch (e) { meetingDir = rangeDir; }

          currentController = new AbortController();
          const resp = await fetchWithRetries("/api/file?key=" + encodeURIComponent(key), { signal: currentController.signal }, 5);
          if (!resp || !resp.ok) {
            appendLog("Failed to fetch file: " + fileTopic + " (" + (meta.file_type || "") + ")");
            continue;
          }

          let filename = "download.bin";
          const cd = resp.headers.get("Content-Disposition");
          if (cd) {
            const m = cd.match(/filename="?(.*?)"?(;|$)/);
            if (m) filename = m[1];
          }
          filename = makeSafeName(filename);
          el("modalCurrentFileName").innerText = filename;

          let fileHandle = null;
          const extMatch = filename.match(/(\.[^.]*)$/);
          const ext = extMatch ? extMatch[1] : "";
          const topicShortForName = topicShort.slice(0, 40).replace(/\s+/g, "_");
          const datePart = startDate || "";
          const candidates = [
            filename,
            `${meetingId}_${topicShortForName}_${datePart}${ext}`,
            `${meetingId}_${topicShortForName}${ext}`,
            `${meetingId}${ext}`
          ];

          for (let c of candidates) {
            try {
              const short = makeSafeName(c).slice(0, 120);
              let unique = short;
              let idx = 1;
              while (true) {
                try {
                  await meetingDir.getFileHandle(unique, { create: false });
                  const m = unique.match(/^(.*?)(\.[^.]*)?$/);
                  unique = `${m ? m[1] : unique}_${idx}${m && m[2] ? m[2] : ""}`;
                  idx += 1;
                } catch (e) { break; }
              }
              fileHandle = await meetingDir.getFileHandle(unique, { create: true });
              filename = unique;
              break;
            } catch (err) { fileHandle = null; }
          }

          if (!fileHandle) continue;

          const writable = await fileHandle.createWritable();
          const reader = resp.body.getReader();
          let received = 0;

          while (true) {
            const { done, value } = await reader.read();
            if (isCanceled) {
              try { await reader.cancel(); } catch (e) {}
              break;
            }
            if (done) break;
            if (value) {
              received += value.length;
              downloadedBytes += value.length;
              const expected = fileSizes[key] || 0;
              if (expected > 0) {
                const pct = Math.round((received / expected) * 100);
                updateFileProgress(key, pct);
              }
              let percentOverall = totalBytes > 0 ? Math.round((downloadedBytes / totalBytes) * 100) : 0;
              el("modalOverallBar").style.width = percentOverall + "%";
              el("modalOverallPercent").innerText = percentOverall + "%";
            }
            await writable.write(value);
          }
          await writable.close();
          appendLog("Saved: " + filename);
          markFileDownloadedUI(key);

          const mid = meta.meeting_id;
          if (mid && meetingsToFiles[mid]) {
            meetingsToFiles[mid].delete(key);
            if (doDeleteAfter && meetingsToFiles[mid].size === 0 && !isCanceled) {
              try {
                await fetch("/api/delete_meeting", {
                  method: "POST",
                  headers: { "Content-Type": "application/json" },
                  body: JSON.stringify({ meeting_id: mid, selected_keys: Array.from(meetingsSelectedKeys[mid] || []) }),
                });
                appendLog("Deleted meeting " + mid + " from Zoom storage");
              } catch (e) {}
            }
          }
          currentController = null;
        } catch (e) {
          appendLog("Error while saving a file: " + e);
        }
      }

      releaseWakeLock();
      if (isCanceled) {
        el("modalProgressTitle").innerText = "Canceled";
        el("modalCurrentFileName").innerText = "Process was canceled.";

        if (el("modalSpinner")) el("modalSpinner").style.setProperty("display", "none", "important");
        if (el("modalHeaderIcon")) {
          el("modalHeaderIcon").className = "fa-solid fa-circle-xmark text-danger";
          el("modalHeaderIcon").style.setProperty("display", "inline-block", "important");
        }
        setStatus("Download canceled");
        appendLog("Batch download canceled.");
      } else {
        el("modalProgressTitle").innerText = "Completed!";
        el("modalOverallBar").style.width = "100%";
        el("modalOverallPercent").innerText = "100%";
        el("modalCurrentFileName").innerText = "All selected files have been saved.";

        if (el("modalSpinner")) el("modalSpinner").style.setProperty("display", "none", "important");
        if (el("modalHeaderIcon")) {
          el("modalHeaderIcon").className = "fa-solid fa-circle-check text-success";
          el("modalHeaderIcon").style.setProperty("display", "inline-block", "important");
        }

        setStatus("Download completed");
        appendLog("Batch download completed successfully.");
      }
      el("modalBtnCancel").style.display = "none";
      el("modalBtnClose").style.display = "inline-block";

      // Download otomatis (Task Scheduler): tutup pop-up sendiri setelah 5 detik
      if (opts.auto && !isCanceled) setTimeout(closeProgressModal, 5000);
    } else {
      releaseWakeLock();
      closeProgressModal();
      setStatus("No valid download folder.");
      appendLog("Download aborted: no valid download folder.");
    }
  } finally {
    downloadBusy = false;
  }
}

document.addEventListener("DOMContentLoaded", function () {
  initDatesAndFetch();

  if (el("date_from")) el("date_from").addEventListener("change", syncDateLimits);
  if (el("date_to")) el("date_to").addEventListener("change", syncDateLimits);

  if (el("closeFetchModal")) {
    el("closeFetchModal").addEventListener("click", () => {
      el("fetchModal").style.display = "none";
    });
  }

  (async function () {
    try {
      const resp = await fetch("/api/zoom_check");
      if (resp.ok) {
        const j = await resp.json();
        if (j && j.version) {
          const localVer = sessionStorage.getItem("cred_version");
          if (localVer && localVer !== j.version) {
            sessionStorage.removeItem("recordings_cache");
          }
          sessionStorage.setItem("cred_version", j.version);
        }
      }
    } catch (e) {}
  })();

  (async function () {
    try {
      const resp = await fetch("/api/my_downloads", { cache: "no-store" });
      if (resp && resp.ok) {
        const j = await resp.json();
        if (j && j.keys) {
          myDownloadedKeys = new Set(j.keys || []);
        }
      }
    } catch (e) {}
  })();

  window.addEventListener("online", () => {
    isOnline = true;
    appendLog("Network: online");
    setStatus("Online");
  });
  window.addEventListener("offline", () => {
    isOnline = false;
    appendLog("Network: offline");
    setStatus("Offline — downloads will pause and retry automatically");
  });

  const searchBox = el("searchRecordings");
  if (searchBox) {
    searchBox.addEventListener("input", () => {
      searchTerm = searchBox.value;
      buildTable();
    });
  }

  document.querySelectorAll(".sortable").forEach((th) => {
    th.style.cursor = "pointer";
    th.addEventListener("click", () => {
      const field = th.getAttribute("data-sort");
      if (sortField === field) {
        sortAsc = !sortAsc;
      } else {
        sortField = field;
        sortAsc = true;
      }
      buildTable();
      updateSortArrows();
    });
  });

  updateSortArrows();

  if (el("filter_type")) el("filter_type").addEventListener("change", buildTable);
  if (el("btnFetch")) el("btnFetch").addEventListener("click", fetchRecordings);

  if (el("btnChooseFolder")) {
    el("btnChooseFolder").addEventListener("click", async () => {
      setStatus("Opening folder picker...");
      appendLog("Opening folder picker...");
      if (window.showDirectoryPicker) {
        try {
          const dirHandle = await window.showDirectoryPicker();
          chosenFolder = dirHandle;
          const name = dirHandle.name || "local-folder";
          el("chosenFolder").innerText = `Local folder: ${name}`;
          appendLog("Local folder selected: " + name);
          setStatus("Folder selected (local)");
        } catch (e) {
          appendLog("Folder picker cancelled or failed: " + e);
          setStatus("Folder not chosen");
        }
      } else {
        chosenFolder = null;
        el("chosenFolder").innerText = "Browser download (no local folder API)";
        appendLog("File System Access API not available; using browser downloads fallback");
        setStatus("Using browser download fallback");
      }
    });
  }

  // --- LOGIKA SELECT ALL / RESET / CHECKBOX HEADER ---
  if (el("btnSelectAll")) {
    el("btnSelectAll").addEventListener("click", () => {
      document.querySelectorAll("#resultsBody input[type=checkbox]").forEach((cb) => (cb.checked = true));
      syncHeaderCheckbox();
    });
  }

  if (el("btnDeselectAll")) {
    el("btnDeselectAll").addEventListener("click", () => {
      document.querySelectorAll("#resultsBody input[type=checkbox]").forEach((cb) => (cb.checked = false));
      syncHeaderCheckbox();
    });
  }

  // Checkbox header = pilih / batal pilih semua baris yang sedang tampil
  const headerCb = el("selectAllHeader");
  if (headerCb) {
    headerCb.addEventListener("change", () => {
      document.querySelectorAll("#resultsBody input[type=checkbox]").forEach((cb) => (cb.checked = headerCb.checked));
      headerCb.indeterminate = false;
    });
    headerCb.addEventListener("click", (e) => e.stopPropagation());
  }

  // Sinkronkan header saat satu baris dicentang / dibatalkan
  if (el("resultsBody")) {
    el("resultsBody").addEventListener("change", (e) => {
      if (e.target.matches("input[type=checkbox]")) syncHeaderCheckbox();
    });
  }

  // --- LOGIKA DOWNLOAD MANUAL DENGAN POP-UP KONFIRMASI ---
  if (el("btnDownload")) {
    el("btnDownload").addEventListener("click", async () => {
      if (downloadBusy) {
        setStatus("A download is already running.");
        return;
      }
      const checked = Array.from(
        document.querySelectorAll("#resultsBody input[type=checkbox]:checked")
      ).map((i) => i.dataset.key);
      if (!checked.length) {
        setStatus("Select at least one file.");
        appendLog("Select at least one file before downloading.");
        return;
      }
      if (!chosenFolder) {
        setStatus("Please select a download folder first.");
        appendLog("Select folder first before downloading.");
        return;
      }

      const modal = document.getElementById("downloadConfirmBox");
      const chk = document.getElementById("chkDeleteAfter");
      const deleteSummary = document.getElementById("deleteSummary");
      const meetingIds = Array.from(
        new Set(
          checked
            .map((k) => {
              const r = recordings.find((x) => x.key === k);
              return r ? r.meeting_id : null;
            })
            .filter(Boolean)
        )
      );

      deleteSummary.innerText = `Selected ${checked.length} file(s) across ${meetingIds.length} meeting(s). Recordings are never deleted from Zoom storage.`;
      chk.disabled = true;
      chk.checked = false;
      modal.style.display = "flex";

      const confirmed = await new Promise((res) => {
        document.getElementById("confirmDownloadBtn").onclick = () => {
          modal.style.display = "none";
          res(true);
        };
        document.getElementById("cancelDownloadBtn").onclick = () => {
          modal.style.display = "none";
          res(false);
        };
      });
      if (!confirmed) return;

      await downloadFiles(checked, { doDelete: false, auto: false });
    });
  }

  if (el("modalBtnCloseIcon")) el("modalBtnCloseIcon").addEventListener("click", closeProgressModal);
  if (el("modalBtnClose")) el("modalBtnClose").addEventListener("click", closeProgressModal);

  if (el("modalBtnCancel")) {
    el("modalBtnCancel").addEventListener("click", () => {
      isCanceled = true;
      releaseWakeLock();
      if (currentController) try { currentController.abort(); } catch (e) {}
      el("progressModal").style.display = "none";
      setStatus("Download canceled");
      appendLog("Download process canceled from Pop-up.");
    });
  }
  document.addEventListener('click', function() {
  const audio = document.getElementById('bgMusic');
  if (audio && audio.paused) {
    audio.play().catch(error => {
      console.log("Autoplay diblokir oleh browser:", error);
    });
  }
}, { once: true }); // Executed only once on first click
});