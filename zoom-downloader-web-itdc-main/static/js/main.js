// static/js/main.js
let recordings = [];
let pollInterval = null;
let chosenFolder = "";
let isCanceled = false; // flag to cancel ongoing downloads
let currentController = null; // AbortController for current fetch
let sortField = null;
let sortAsc = true;
let searchTerm = "";
const sortFields = ["meeting_id","topic","start_time","file_type","file_size","owner_email"];
let myDownloadedKeys = new Set();
let isOnline = navigator.onLine;
let rowMap = {}; // map file key -> table row element for quick updates

function renderCircularProgress(pct){
  const size = 36;
  const r = 14;
  const circ = 2 * Math.PI * r;
  const offset = Math.round(circ * (1 - Math.max(0, Math.min(100, pct)) / 100));
  return `
    <svg width="${size}" height="${size}" viewBox="0 0 ${size} ${size}" xmlns="http://www.w3.org/2000/svg">
      <circle cx="${size/2}" cy="${size/2}" r="${r}" fill="none" stroke="#e9ecef" stroke-width="4" />
      <circle cx="${size/2}" cy="${size/2}" r="${r}" fill="none" stroke="#0d6efd" stroke-width="4" stroke-dasharray="${circ}" stroke-dashoffset="${offset}" transform="rotate(-90 ${size/2} ${size/2})" />
      <text x="50%" y="50%" dominant-baseline="middle" text-anchor="middle" font-size="10" fill="#212529">${pct}%</text>
    </svg>
  `;
}

function updateFileProgress(key, pct){
  try{
    const tr = rowMap[key];
    if(!tr) return;
    const statusCell = tr.querySelector('.statusCell');
    if(!statusCell) return;
    statusCell.innerHTML = renderCircularProgress(pct);
  }catch(e){ /* ignore UI errors */ }
}

function markFileDownloadedUI(key){
  try{
    myDownloadedKeys.add(key);
    const tr = rowMap[key];
    if(!tr) return;
    const statusCell = tr.querySelector('.statusCell');
    if(statusCell) statusCell.innerHTML = '<span title="Downloaded" style="color:green;font-weight:700;">&#10003;</span>';
  }catch(e){ /* ignore */ }
}
// Helper: resilient fetch with retries and backoff. Waits for navigator.onLine when offline.
async function fetchWithRetries(url, options = {}, maxRetries = 5){
  let attempt = 0;
  let delay = 1000;
  while(attempt < maxRetries){
    if(!navigator.onLine){
      appendLog('Offline: waiting to retry fetch ' + url);
      await new Promise(res=>{
        window.addEventListener('online', function onOnline(){ window.removeEventListener('online', onOnline); res(); });
      });
    }
    try{
      const resp = await fetch(url, options);
      // treat 5xx responses and some 4xx from Cloudflare as retryable
      if(resp && resp.ok) return resp;
      if(resp && (resp.status >= 500 || resp.status === 524 || resp.status === 523 || resp.status === 502)){
        attempt += 1;
        appendLog(`Server error ${resp.status} on ${url}, retry ${attempt}/${maxRetries}`);
        await new Promise(r=>setTimeout(r, delay));
        delay = Math.min(delay*2, 30000);
        continue;
      }
      // non-retryable response, return as-is
      return resp;
    }catch(err){
      // network-level error (TypeError: network error) - retry
      attempt += 1;
      appendLog(`Network error fetching ${url}: ${err} (retry ${attempt}/${maxRetries})`);
      await new Promise(r=>setTimeout(r, delay));
      delay = Math.min(delay*2, 30000);
      continue;
    }
  }
  return null;
}
// Avoid caching directory handles to reduce InvalidState/NotFound errors with FileSystem handles

function el(id){return document.getElementById(id);}

// Make a filesystem-safe name: replace reserved characters and trim length
function makeSafeName(s){
  if(!s) return '';
  // normalize spaces, remove control chars and reserved windows chars
  return String(s)
    .replace(/\s+/g,' ')
    .trim()
    // remove square brackets which sometimes cause issues in some environments
    .replace(/[\[\]]/g, '')
    .replace(/[<>:"\/\\|?*\x00-\x1F]/g, '_')
    .replace(/\.+$/,'')
    .slice(0,120);
}

function appendLog(msg){
  const log = el("logArea");
  log.innerText += `\n${new Date().toLocaleString()} - ${msg}`;
  log.scrollTop = log.scrollHeight;
}

function setStatus(msg){
  el("statusBox").innerText = msg;
}

function buildTable(){
  const tbody = el("resultsBody");
  tbody.innerHTML = "";
  rowMap = {};
  const selectedType = el("filter_type")?.value || "All";

  let filtered = recordings;
  if (selectedType !== "All") {
    filtered = recordings.filter(r => r.file_type === selectedType);
  }
  if (searchTerm && searchTerm.trim()) {
    const term = searchTerm.trim().toLowerCase();
    filtered = filtered.filter(r => {
      // Search all fields including ID, Topic, Start, Type, Size, Owner
      return [
        r.meeting_id,
        r.topic,
        r.start_time,
        r.file_type,
        r.owner_email,
        (r.file_size !== undefined ? (r.file_size/1024/1024).toFixed(2) : "")
      ].some(val => (val || "").toString().toLowerCase().includes(term));
    });
  } else {
    // If search is empty, show all
    filtered = recordings.filter(r => selectedType === "All" || r.file_type === selectedType);
  }
  if (sortField) {
    filtered = filtered.slice().sort((a, b) => {
      let va = a[sortField], vb = b[sortField];
      if (sortField === "file_size") {
        va = Number(va) || 0; vb = Number(vb) || 0;
      } else {
        va = (va || "").toString().toLowerCase();
        vb = (vb || "").toString().toLowerCase();
      }
      if (va < vb) return sortAsc ? -1 : 1;
      if (va > vb) return sortAsc ? 1 : -1;
      return 0;
    });
  }
  filtered.forEach(r=>{
    const tr = document.createElement("tr");
    tr.dataset.key = r.key;
    rowMap[r.key] = tr;
    const cb = document.createElement("input");
    cb.type = "checkbox";
    cb.dataset.key = r.key;
    const tdCb = document.createElement("td");
    tdCb.appendChild(cb);
    tr.appendChild(tdCb);

    const fields = ["meeting_id","topic","start_time","file_type","file_size","owner_email"];
    fields.forEach(f=>{
      const td = document.createElement("td");
      if(f === "file_size"){
        td.innerText = (r[f]/1024/1024).toFixed(2);
      } else if(f === "start_time" && r[f]){
        // Format ISO date string to 'Sep 25, 2025, 06:22'
        try {
          const d = new Date(r[f]);
          const opts = { year: 'numeric', month: 'short', day: '2-digit', hour: '2-digit', minute: '2-digit', hour12: false };
          td.innerText = d.toLocaleString('en-US', opts).replace(/,\s(\d{2}:\d{2})/, ' $1');
        } catch(e) {
          td.innerText = r[f];
        }
      } else {
        td.innerText = r[f] || "";
      }
      tr.appendChild(td);
    });
    // Status column - show if this file was previously downloaded by this user
    const tdStatus = document.createElement('td');
    tdStatus.className = 'statusCell';
    tdStatus.style.textAlign = 'center';
    tdStatus.style.verticalAlign = 'middle';
    if(myDownloadedKeys.has(r.key)){
      tdStatus.innerHTML = '<span title="Downloaded" style="color:green;font-weight:700;">&#10003;</span>';
    } else {
      tdStatus.innerHTML = ''; // will be updated by progress during download
    }
    tr.appendChild(tdStatus);
    tbody.appendChild(tr);
  });
}


async function fetchRecordings(){
  const dfrom = el("date_from").value;
  const dto = el("date_to").value;
  setStatus("Fetching recordings...");
  appendLog("Fetching recordings...");
  el("resultsBody").innerHTML = "";
  try{
    // show liveliness on overall progress bar
    try{ el('overallBar').classList.add('progress-bar-striped','progress-bar-animated'); el('overallBar').style.width='100%'; el('overallBar').innerText='Loading...'; }catch(e){}
    const resp = await fetch("/api/fetch", {
      method:"POST",
      headers: {"Content-Type":"application/json"},
      body: JSON.stringify({date_from: dfrom, date_to: dto})
    });
    const j = await resp.json();
    if(!j.ok){
      setStatus("Fetch failed: " + (j.error || "unknown"));
      appendLog("Fetch failed: " + (j.error || "unknown"));
      try{ el('overallBar').classList.remove('progress-bar-striped','progress-bar-animated'); el('overallBar').style.width='0%'; el('overallBar').innerText='0%'; }catch(e){}
      try{ sessionStorage.removeItem('recordings_cache'); }catch(e){}
      return;
    }
  recordings = j.files;
  try{ sessionStorage.setItem('recordings_cache', JSON.stringify(recordings)); sessionStorage.setItem('recordings_cache_time', Date.now().toString()); }catch(e){/* ignore storage errors */}
    buildTable();
    // populate filter types
    let types = new Set(["All"]);
    recordings.forEach(r=>types.add(r.file_type));
    el("filter_type").innerHTML = Array.from(types).map(t=>`<option>${t}</option>`).join("");
    setStatus(`Loaded ${recordings.length} items.`);
    appendLog(`Loaded ${recordings.length} items.`);
    try{ el('overallBar').classList.remove('progress-bar-striped','progress-bar-animated'); el('overallBar').style.width='0%'; el('overallBar').innerText='0%'; }catch(e){}
  } catch(err){
    setStatus("Fetch error");
    appendLog("Fetch error: " + err);
    try{ sessionStorage.removeItem('recordings_cache'); }catch(e){}
    try{ el('overallBar').classList.remove('progress-bar-striped','progress-bar-animated'); el('overallBar').style.width='0%'; el('overallBar').innerText='0%'; }catch(e){}
  }
}

document.addEventListener("DOMContentLoaded", function(){
  // Check server credential version and clear cached recordings if changed
  (async function(){
    try{
      const resp = await fetch('/api/zoom_check');
      if(resp.ok){
        const j = await resp.json();
        if(j && j.version){
          const localVer = sessionStorage.getItem('cred_version');
          if(localVer && localVer !== j.version){
            console.log('Credential version changed, clearing recordings cache');
            sessionStorage.removeItem('recordings_cache');
          }
          sessionStorage.setItem('cred_version', j.version);
        }
      }
    }catch(e){
      // ignore network errors here
    }
  })();

  // Load user's download history (keys) so we can mark downloaded rows
  (async function(){
    try{
      const resp = await fetch('/api/my_downloads');
      if(resp && resp.ok){
        const j = await resp.json();
        if(j && j.keys){
          myDownloadedKeys = new Set(j.keys || []);
        }
      }
    }catch(e){ console.warn('Could not load my downloads', e); }
  })();

  // Network and visibility handlers to inform user and help resume retries
  window.addEventListener('online', ()=>{
    isOnline = true;
    appendLog('Network: online');
    setStatus('Online');
  });
  window.addEventListener('offline', ()=>{
    isOnline = false;
    appendLog('Network: offline');
    setStatus('Offline — downloads will pause and retry automatically');
  });
  document.addEventListener('visibilitychange', ()=>{
    if(document.hidden){
      appendLog('Tab hidden — browser may throttle downloads');
    } else {
      appendLog('Tab visible — resuming activity');
    }
  });

  // Try to load cached recordings from this session so user can navigate back and forth
  // Cache is valid for 5 minutes to reduce API calls
  try{
    const cache = sessionStorage.getItem('recordings_cache');
    const cacheTime = sessionStorage.getItem('recordings_cache_time');
    const now = Date.now();
    const cacheMaxAge = 5 * 60 * 1000; // 5 minutes in milliseconds
    
    if(cache && cacheTime && (now - parseInt(cacheTime)) < cacheMaxAge){
      recordings = JSON.parse(cache) || [];
      // populate filter types from cached recordings
      let types = new Set(["All"]);
      recordings.forEach(r=>types.add(r.file_type));
      el("filter_type").innerHTML = Array.from(types).map(t=>`<option>${t}</option>`).join("");
      buildTable();
      setStatus(`Loaded ${recordings.length} items (cached).`);
    }
  }catch(e){ console.warn('Could not load recordings cache', e); }
  // Search box for recordings
  const searchBox = el("searchRecordings");
  if(searchBox){
    searchBox.addEventListener("input", e=>{
      searchTerm = searchBox.value;
      buildTable();
    });
  }
  // Sortable table header
  document.querySelectorAll('.sortable').forEach(th=>{
    th.style.cursor = 'pointer';
    th.addEventListener('click', ()=>{
      const field = th.getAttribute('data-sort');
      if(sortField === field){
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
  function updateSortArrows(){
    sortFields.forEach(f=>{
      const arrow = document.getElementById('arrow_'+f);
      if(!arrow) return;
      if(sortField === f){
        arrow.innerHTML = sortAsc ? '&#9650;' : '&#9660;';
      } else {
        arrow.innerHTML = '';
      }
    });
  }
  // default dates today

  el("filter_type").addEventListener("change", buildTable);
  const today = new Date().toISOString().slice(0,10);
  el("date_from").value = today;
  el("date_to").value = today;

  el("btnFetch").addEventListener("click", fetchRecordings);
  // Use the File System Access API when available to pick a local folder.
  el("btnChooseFolder").addEventListener("click", async ()=>{
    setStatus("Opening folder picker...");
    appendLog("Opening folder picker...");
    // feature detect
    if(window.showDirectoryPicker){
      try{
        const dirHandle = await window.showDirectoryPicker();
        // store handle in memory (not persistent across reloads unless persisted via origin-private file system)
        chosenFolder = dirHandle;
        const name = dirHandle.name || 'local-folder';
        el("chosenFolder").innerText = `Local folder: ${name}`;
        appendLog('Local folder selected: ' + name);
        setStatus('Folder selected (local)');
      } catch(e){
        appendLog('Folder picker cancelled or failed: ' + e);
        setStatus('Folder not chosen');
      }
    } else {
      // fallback: we can't pick a local folder. We'll use browser downloads instead.
      chosenFolder = null;
      el("chosenFolder").innerText = 'Browser download (no local folder API)';
      appendLog('File System Access API not available; using browser downloads fallback');
      setStatus('Using browser download fallback');
    }
  });

  el("btnSelectAll").addEventListener("click", ()=>{
    document.querySelectorAll("#resultsBody input[type=checkbox]").forEach(cb=>cb.checked=true);
  });
  el("btnSelectNotDownloaded").addEventListener("click", ()=>{
    document.querySelectorAll("#resultsBody input[type=checkbox]").forEach(cb=>{
      const key = cb.dataset.key;
      if(!key) return;
      try{
        if(!myDownloadedKeys.has(key)) cb.checked = true;
      }catch(e){ cb.checked = true; }
    });
  });
  el("btnDeselectAll").addEventListener("click", ()=>{
    document.querySelectorAll("#resultsBody input[type=checkbox]").forEach(cb=>cb.checked=false);
  });

  el("btnDownload").addEventListener("click", async ()=>{
    const checked = Array.from(document.querySelectorAll("#resultsBody input[type=checkbox]:checked")).map(i=>i.dataset.key);
    if(!checked.length){
      setStatus("Select at least one file.");
      appendLog("Select at least one file before downloading.");
      return;
    }
    if(!chosenFolder){
      setStatus("Please select a download folder first.");
      appendLog("Select folder first before downloading.");
      return;
    }

    // Show confirmation modal for delete-after-download option
    const modal = document.getElementById('downloadConfirmBox');
    const chk = document.getElementById('chkDeleteAfter');
    const deleteSummary = document.getElementById('deleteSummary');
    const meetingIds = Array.from(new Set(checked.map(k=>{ const r = recordings.find(x=>x.key===k); return r? r.meeting_id : null; }).filter(Boolean)));
    // determine if for each meeting all files in session are selected
    const meetingSelectStatus = {}; // meeting_id -> { total: n, selected: m }
    const meetingsSelectedKeys = {}; // meeting_id -> Set of selected keys (initial selection)
    meetingIds.forEach(mid => {
      const total = recordings.filter(r=>r.meeting_id===mid).length;
      const selectedKeys = checked.filter(k=>{ const r = recordings.find(x=>x.key===k); return r && r.meeting_id===mid; });
      const selected = selectedKeys.length;
      meetingSelectStatus[mid] = { total, selected };
      meetingsSelectedKeys[mid] = new Set(selectedKeys);
    });

    // If any meeting does not have all files selected, inform user that deletion won't be allowed for that meeting
    const partialMeetings = Object.keys(meetingSelectStatus).filter(mid=> meetingSelectStatus[mid].selected !== meetingSelectStatus[mid].total);
    if(partialMeetings.length){
      deleteSummary.innerText = `Selected ${checked.length} file(s) across ${meetingIds.length} meeting(s). Note: some meetings do not have all files selected; deletion will be disabled for those meetings.`;
      chk.disabled = true;
      chk.title = 'You must select all files of a meeting to enable deletion for that meeting.';
    } else {
      deleteSummary.innerText = `Selected ${checked.length} file(s) across ${meetingIds.length} meeting(s). If checked, the selected meeting recordings will be deleted from Zoom storage after successful download.`;
      chk.disabled = false;
      chk.title = '';
    }
    chk.checked = false;
    modal.style.display = 'block';

    const confirmed = await new Promise(res=>{
      document.getElementById('confirmDownloadBtn').onclick = ()=>{ modal.style.display='none'; res(true); };
      document.getElementById('cancelDownloadBtn').onclick = ()=>{ modal.style.display='none'; res(false); };
    });
    if(!confirmed) return;
    const doDeleteAfter = chk.checked;

    setStatus("Starting download...");
    const folderLabel = chosenFolder && chosenFolder.name ? chosenFolder.name : (chosenFolder ? 'local-folder' : 'browser-download');
    appendLog(`Starting download of ${checked.length} files to ${folderLabel}`);
    isCanceled = false;
    try{ el('btnDownload').disabled = true; el('btnCancel').disabled = false; } catch(e){}
    // Calculate total size of all selected files
    let totalBytes = 0;
    let fileSizes = {};
    checked.forEach(key => {
      const meta = recordings.find(r=>r.key === key);
      if(meta && meta.file_size) {
        fileSizes[key] = Number(meta.file_size);
        totalBytes += Number(meta.file_size);
      } else {
        fileSizes[key] = 0;
      }
    });
    let downloadedBytes = 0;
    try{
      // Track downloads per meeting and expected file keys for selected meetings
      const meetingsToFiles = {}; // meeting_id -> Set(keys remaining)
      checked.forEach(k=>{
        const meta = recordings.find(r=>r.key===k);
        if(!meta) return;
        const mid = meta.meeting_id;
        if(!meetingsToFiles[mid]) meetingsToFiles[mid] = new Set();
        meetingsToFiles[mid].add(k);
      });

      if(chosenFolder && (chosenFolder.kind === 'directory' || typeof chosenFolder.getDirectoryHandle === 'function')){
        setStatus('Downloading files to local folder...');
        appendLog(`Downloading ${checked.length} files to local folder`);
        if(pollInterval) clearInterval(pollInterval);
        const dfrom = el("date_from").value || '';
        const dto = el("date_to").value || '';
        const rangeName = makeSafeName(dfrom && dto ? `${dfrom}_${dto}` : (dfrom||dto||'all'));
        let rangeDir = chosenFolder;
        try{ rangeDir = await chosenFolder.getDirectoryHandle(rangeName, {create:true}); } catch(e){ appendLog('Could not create range folder, using root folder: ' + e); }

        for(let i=0; i<checked.length; i++){
          const key = checked[i];
          if(isCanceled) break;
          try{
            setStatus('Downloading file: ' + key);
            const meta = recordings.find(r=>r.key === key) || {};
            // Build conservative, short folder name: keep meeting ID + short topic + date
            const meetingIdRaw = (meta.meeting_id || 'unknown_meeting').toString();
            const meetingId = makeSafeName(meetingIdRaw).slice(0,32);
            const topicRaw = (meta.topic || 'topic').toString();
            const topicShort = makeSafeName(topicRaw).slice(0,30);
            const startDate = makeSafeName((meta.start_time || '').slice(0,10) || '').slice(0,12);
            let meetingFolderName = `${meetingId}_${topicShort}` + (startDate ? `_${startDate}` : '');
            // final truncate for safety
            if (meetingFolderName.length > 80) meetingFolderName = meetingFolderName.slice(0,77) + '...';
            let meetingDir = rangeDir;
            try {
              meetingDir = await rangeDir.getDirectoryHandle(meetingFolderName, {create:true});
            } catch(e) {
              appendLog('Could not create meeting folder, using range folder: ' + e);
              meetingDir = rangeDir;
            }

            currentController = new AbortController();
            const resp = await fetchWithRetries('/api/file?key=' + encodeURIComponent(key), {signal: currentController.signal}, 5);
            if(!resp || !resp.ok){
              let errText = '';
              try{ errText = await (resp ? resp.text() : Promise.resolve('no-response')); } catch(e){ errText = ''; }
              appendLog('Failed to fetch file ' + key + ': ' + (resp ? resp.statusText : 'no-response') + ' | ' + errText);
              await new Promise(res=>setTimeout(res, 500));
              continue;
            }
            let filename = 'download.bin';
            const cd = resp.headers.get('Content-Disposition');
            if(cd){
              const m = cd.match(/filename="?(.*?)"?(;|$)/);
              if(m) filename = m[1];
            }
            filename = makeSafeName(filename);
            // try to create file, with progressive fallbacks for shorter names if creation fails
            let fileHandle = null;
            const extMatch = filename.match(/(\.[^.]*)$/);
            const ext = extMatch ? extMatch[1] : '';
            const topicShortForName = topicShort.slice(0,40).replace(/\s+/g, '_');
            const datePart = startDate || '';
            const candidates = [
              filename,
              `${meetingId}_${topicShortForName}_${datePart}${ext}`,
              `${meetingId}_${topicShortForName}${ext}`,
              `${meetingId}${ext}`,
              `file_${meetingId}${ext}`,
              `download_${Date.now()}${ext}`
            ];
            for (let c of candidates) {
              try {
                const short = makeSafeName(c).slice(0,120);
                // If a file already exists with this name, create a unique name by appending _1, _2, ...
                let unique = short;
                let idx = 1;
                while (true) {
                  try {
                    // check existence without creating
                    await meetingDir.getFileHandle(unique, {create: false});
                    // if exists, generate a new candidate
                    const m = unique.match(/^(.*?)(\.[^.]*)?$/);
                    const namePart = m ? m[1] : unique;
                    const extPart = m && m[2] ? m[2] : '';
                    unique = `${namePart}_${idx}${extPart}`;
                    idx += 1;
                    // continue loop to check the new unique
                  } catch(e) {
                    // file does not exist -> we can use `unique`
                    break;
                  }
                }
                fileHandle = await meetingDir.getFileHandle(unique, {create: true});
                filename = unique; // adopt the actual name used
                break;
              } catch(err) {
                appendLog('Could not create file candidate ' + c + ' in folder ' + meetingFolderName + ': ' + err);
                fileHandle = null;
              }
            }
            if (!fileHandle) {
              appendLog('All attempts to create a file in folder ' + meetingFolderName + ' failed, trying fallback folder');
              // final fallback: create/use a very short folder under rangeDir
              try{
                const fallbackDir = await rangeDir.getDirectoryHandle('__files', {create:true});
                const shortName = makeSafeName((meetingId + '_' + Date.now()).toString()).slice(0,40) + ext;
                try{
                  // ensure unique fallback name as well
                  let uniqueFallback = shortName;
                  let idxfb = 1;
                  while(true){
                    try{
                      await fallbackDir.getFileHandle(uniqueFallback, {create:false});
                      const m = uniqueFallback.match(/^(.*?)(\.[^.]*)?$/);
                      const namePart = m ? m[1] : uniqueFallback;
                      const extPart = m && m[2] ? m[2] : '';
                      uniqueFallback = `${namePart}_${idxfb}${extPart}`;
                      idxfb += 1;
                    }catch(e){
                      break;
                    }
                  }
                  fileHandle = await fallbackDir.getFileHandle(uniqueFallback, {create:true});
                  filename = uniqueFallback;
                  appendLog('Using fallback file location __files/' + uniqueFallback);
                } catch(err){
                  appendLog('Fallback file creation also failed: ' + err + ' -> skipping file');
                }
              } catch(err){
                appendLog('Could not create fallback folder: ' + err + ' -> skipping file');
              }
            }
            if (!fileHandle) {
              await new Promise(res=>setTimeout(res, 300));
              continue;
            }
            const writable = await fileHandle.createWritable();
            const reader = resp.body.getReader();
            let received = 0;
            while(true){
              const {done, value} = await reader.read();
              if(isCanceled){
                try{ await reader.cancel(); }catch(e){}
                appendLog('Cancelled download: ' + filename);
                break;
              }
              if(done) break;
              if(value){
                received += value.length;
                downloadedBytes += value.length;
                // per-file progress update
                const expected = fileSizes[key] || 0;
                if(expected > 0){
                  const pct = Math.round((received/expected)*100);
                  updateFileProgress(key, pct);
                } else {
                  updateFileProgress(key, 0);
                }
                let percentOverall = totalBytes > 0 ? Math.round(downloadedBytes/totalBytes*100) : 0;
                el('overallBar').style.width = percentOverall + '%';
                el('overallBar').innerText = percentOverall + '%';
              }
              await writable.write(value);
            }
            await writable.close();
            appendLog('Saved: ' + filename);
            try{ markFileDownloadedUI(key); }catch(e){}
            // mark file as completed for meeting deletion tracking
            try{
              const meta = recordings.find(r=>r.key===key) || {};
              const mid = meta.meeting_id;
              if(mid && meetingsToFiles[mid]){
                meetingsToFiles[mid].delete(key);
                if(doDeleteAfter && meetingsToFiles[mid].size === 0){
                  if(!isCanceled){
                    appendLog('All selected files for meeting ' + mid + ' downloaded. Deleting from Zoom storage...');
                    try{
                      const respDel = await fetch('/api/delete_meeting', {method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify({meeting_id: mid, selected_keys: Array.from(meetingsSelectedKeys[mid] || [])})});
                      const jd = await respDel.json();
                      if(jd.ok){ appendLog('Deleted meeting ' + mid + ' from Zoom storage'); }
                      else { appendLog('Failed to delete meeting ' + mid + ': ' + (jd.error||'unknown')); }
                    }catch(e){ appendLog('Delete request failed for ' + mid + ': ' + e); }
                  } else {
                    appendLog('Download canceled, skipping delete for meeting ' + mid);
                  }
                }
              }
            }catch(e){/* ignore tracking errors */}
            currentController = null;
            await new Promise(res=>setTimeout(res, 300));
          } catch(e){
            if(e.name === 'AbortError'){
              appendLog('Fetch aborted for ' + key);
            } else {
              appendLog('Error saving file ' + key + ': ' + e);
            }
            await new Promise(res=>setTimeout(res, 500));
          }
        }
        setStatus('Downloads complete');
        try{ el('btnDownload').disabled = false; el('btnCancel').disabled = false; } catch(e){}
      } else {
        appendLog('Using fetch+blob fallback for ' + checked.length + ' files');
        // meetings tracking already set up above
        for(let i=0; i<checked.length; i++){
          const key = checked[i];
          if(isCanceled) break;
          try{
            setStatus('Downloading (fallback) file: ' + key);
            const meta = recordings.find(r=>r.key === key) || {};
            const topic = makeSafeName(meta.topic || 'topic');
            const startDate = (meta.start_time || '').slice(0,10) || '';
            const meetingId = meta.meeting_id || 'unknown_meeting';

            currentController = new AbortController();
            const resp = await fetchWithRetries('/api/file?key=' + encodeURIComponent(key), {signal: currentController.signal}, 5);
            if(!resp || !resp.ok){
              appendLog('Failed to fetch file ' + key + ': ' + (resp ? resp.statusText : 'no-response'));
              continue;
            }
            let filename = 'download.bin';
            const cd = resp.headers.get('Content-Disposition');
            if(cd){
              const m = cd.match(/filename="?(.*?)"?(;|$)/);
              if(m) filename = m[1];
            }
            const reader = resp.body.getReader();
            const chunks = [];
            let total = fileSizes[key] || parseInt(resp.headers.get('Content-Length')) || 0;
            let received = 0;
            while(true){
              const {done, value} = await reader.read();
              if(isCanceled){
                try{ await reader.cancel(); }catch(e){}
                appendLog('Cancelled fallback download: ' + filename);
                break;
              }
              if(done) break;
              if(value){
                chunks.push(value);
                received += value.length;
                downloadedBytes += value.length;
                // update per-file progress for fallback branch
                const tot = total || 0;
                if(tot > 0){
                  const pct = Math.round((received/tot)*100);
                  updateFileProgress(key, pct);
                } else {
                  updateFileProgress(key, 0);
                }
                let percentOverall = totalBytes > 0 ? Math.round(downloadedBytes/totalBytes*100) : 0;
                el('overallBar').style.width = percentOverall + '%';
                el('overallBar').innerText = percentOverall + '%';
              }
            }
            if(isCanceled) break;
            const blob = new Blob(chunks, {type: resp.headers.get('Content-Type') || 'application/octet-stream'});
            const url = URL.createObjectURL(blob);
            const a = document.createElement('a');
            a.href = url;
            a.download = filename;
            document.body.appendChild(a);
            a.click();
            a.remove();
            URL.revokeObjectURL(url);
            appendLog('Triggered download: ' + filename + ' (browser will save to default Downloads)');
            try{ markFileDownloadedUI(key); }catch(e){}
            // mark as downloaded in meetings tracking
            try{
              const meta2 = recordings.find(r=>r.key===key) || {};
              const mid2 = meta2.meeting_id;
              if(mid2 && meetingsToFiles[mid2]){
                meetingsToFiles[mid2].delete(key);
                if(doDeleteAfter && meetingsToFiles[mid2].size === 0){
                  if(!isCanceled){
                    appendLog('All selected files for meeting ' + mid2 + ' downloaded. Deleting from Zoom storage...');
                    try{
                      const respDel2 = await fetch('/api/delete_meeting', {method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify({meeting_id: mid2, selected_keys: Array.from(meetingsSelectedKeys[mid2] || [])})});
                      const jd2 = await respDel2.json();
                      if(jd2.ok){ appendLog('Deleted meeting ' + mid2 + ' from Zoom storage'); }
                      else { appendLog('Failed to delete meeting ' + mid2 + ': ' + (jd2.error||'unknown')); }
                    }catch(e){ appendLog('Delete request failed for ' + mid2 + ': ' + e); }
                  } else {
                    appendLog('Download canceled, skipping delete for meeting ' + mid2);
                  }
                }
              }
            }catch(e){/* ignore tracking errors */}
            currentController = null;
          } catch(e){
            if(e.name === 'AbortError'){
              appendLog('Fetch aborted for ' + key);
            } else {
              appendLog('Fallback download error for ' + key + ': ' + e);
            }
          }
        }
        setStatus('Fallback downloads done (or cancelled)');
        try{ el('btnDownload').disabled = false; el('btnCancel').disabled = false; } catch(e){}
      }
    } catch(e){
      appendLog("Download request error: " + e);
      try{ el('btnDownload').disabled = false; el('btnCancel').disabled = false; } catch(e){}
    }
  });

  el("btnCancel").addEventListener("click", async ()=>{
    // Immediately stop client-side downloads and inform server
    isCanceled = true;
    if(currentController) try{ currentController.abort(); } catch(e){}
    if(pollInterval) { clearInterval(pollInterval); pollInterval = null; }
    setStatus('Canceled');
    appendLog('Cancel requested (client-side abort)');
    // Immediately reset progress bars
    el('overallBar').classList.remove('progress-bar-striped','progress-bar-animated');
    el('overallBar').style.width = '0%';
    el('overallBar').innerText = '0%';
    // disable cancel button to prevent repeated clicks; enable download for retry
    try{ el('btnCancel').disabled = true; el('btnDownload').disabled = false; } catch(e){}
    try{
      const resp = await fetch("/api/cancel", {method:"POST"});
      const j = await resp.json();
      appendLog("Server cancel response: " + (j.ok ? "OK" : (j.error||"failed")));
    } catch(e){
      appendLog("Server cancel error: " + e);
    }
  });
});
