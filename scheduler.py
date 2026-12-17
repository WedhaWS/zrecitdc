# scheduler.py
"""
Server-side Task Scheduler for ZRec ITDC.

Features:
1. Persisted per-user tasks in SQLite (scheduler.db).
2. Post-download verification: re-queries Zoom API & verifies file existence/size on disk,
   auto-retrying any missing/corrupt files before finalizing.
3. Sends an HTML email report containing a styled table (no, meeting id, name meeting, type, size, date, status)
   with file & meeting completion counts, plus an Excel (.xlsx) attachment after execution finishes
   (supports SSL port 465, STARTTLS port 587, and plain SMTP relay).
"""
import os
import io
import html
import json
import time
import smtplib
import sqlite3
import threading
import traceback
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from email.mime.application import MIMEApplication
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone, date

import requests
from openpyxl import Workbook
from openpyxl.styles import Font, Alignment, PatternFill

DB_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "scheduler.db")
LOCAL_TZ = timezone(timedelta(hours=8))   # WITA (UTC+8)
CHECK_INTERVAL = 20                       # seconds between schedule checks
RETRY_DELAY = 30 * 60                     # seconds before retrying a failed task
MAX_CATCHUP_DAYS = 7                      # maximum missed days to catch up
TOKEN_MAX_AGE = 45 * 60                   # refresh Zoom token before 1 hour
VALID_TYPES = {"MP4", "M4A", "TRANSCRIPT", "CHAT", "CC", "TIMELINE"}

_deps = {}
_running = set()
_running_lock = threading.Lock()
_retry_after = {}
_started = False
_start_lock = threading.Lock()
_stop = threading.Event()


class _Stopped(Exception):
    pass


# ------------------------------------------------------------------ DB
@contextmanager
def _db():
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


def init_scheduler_db():
    with _db() as c:
        c.executescript(
            """
            CREATE TABLE IF NOT EXISTS tasks (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                run_time TEXT NOT NULL,
                types TEXT NOT NULL,
                folder TEXT NOT NULL,
                report_email TEXT,
                enabled INTEGER NOT NULL DEFAULT 1,
                last_done_target TEXT,
                last_run_at TEXT,
                last_status TEXT,
                last_message TEXT,
                created_at TEXT,
                updated_at TEXT
            );
            CREATE TABLE IF NOT EXISTS task_downloads (
                task_id INTEGER NOT NULL,
                dkey TEXT NOT NULL,
                path TEXT,
                downloaded_at TEXT,
                PRIMARY KEY (task_id, dkey)
            );
            CREATE TABLE IF NOT EXISTS task_logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                task_id INTEGER NOT NULL,
                ts TEXT NOT NULL,
                level TEXT NOT NULL,
                message TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_task_logs_task ON task_logs(task_id, id);
            """
        )
        cols = [r[1] for r in c.execute("PRAGMA table_info(tasks)")]
        if "owner" not in cols:
            c.execute("ALTER TABLE tasks ADD COLUMN owner TEXT")
        if "report_email" not in cols:
            c.execute("ALTER TABLE tasks ADD COLUMN report_email TEXT")


# ------------------------------------------------------------------ helpers
def _now():
    return datetime.now(LOCAL_TZ)


def _today():
    return _now().date()


def _hm(run_time):
    h, m = run_time.split(":")
    return int(h), int(m)


def _stamp():
    return _now().strftime("%Y-%m-%d %H:%M:%S")


def _log(task_id, level, msg):
    try:
        with _db() as c:
            c.execute(
                "INSERT INTO task_logs(task_id, ts, level, message) VALUES (?,?,?,?)",
                (task_id, _stamp(), level, str(msg)[:1000]),
            )
            c.execute("DELETE INTO task_logs WHERE id <= (SELECT MAX(id) FROM task_logs) - 5000")
    except Exception:
        pass
    print(f"[scheduler] task {task_id} {level}: {msg}")


def _set_status(task_id, status, message):
    with _db() as c:
        c.execute(
            "UPDATE tasks SET last_run_at=?, last_status=?, last_message=? WHERE id=?",
            (_stamp(), status, str(message)[:300], task_id),
        )


def _advance_cursor(task_id, target):
    with _db() as c:
        c.execute(
            "UPDATE tasks SET last_done_target=? WHERE id=? "
            "AND (last_done_target IS NULL OR last_done_target < ?)",
            (target, task_id, target),
        )


def _initial_cursor(run_time):
    now = _now()
    passed = (now.hour, now.minute) >= _hm(run_time)
    return (now.date() - timedelta(days=1 if passed else 2)).isoformat()


def _row_to_task(r):
    t = dict(r)
    try:
        t["types"] = json.loads(t.get("types") or "[]")
    except ValueError:
        t["types"] = []
    t["enabled"] = bool(t.get("enabled"))
    t["report_email"] = (t.get("report_email") or "").strip()
    return t


def _next_run(t):
    if not t["enabled"]:
        return None
    h, m = _hm(t["run_time"])
    today = _now().date()
    run_dt = datetime(today.year, today.month, today.day, h, m, tzinfo=LOCAL_TZ)
    yesterday = (today - timedelta(days=1)).isoformat()
    if t.get("last_done_target") and t["last_done_target"] >= yesterday:
        run_dt += timedelta(days=1)
    ra = _retry_after.get(t["id"])
    if ra and ra > run_dt:
        run_dt = ra
    return run_dt.strftime("%Y-%m-%d %H:%M")


def _public(t):
    t = dict(t)
    t["running"] = t["id"] in _running
    t["next_run"] = _next_run(t)
    return t


# ------------------------------------------------------------------ CRUD
def get_task(task_id):
    with _db() as c:
        r = c.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
    return _row_to_task(r) if r else None


def _list_raw():
    with _db() as c:
        rows = c.execute("SELECT * FROM tasks ORDER BY id").fetchall()
    return [_row_to_task(r) for r in rows]


def list_tasks(owner=None):
    return [_public(t) for t in _list_raw() if owner is None or t.get("owner") == owner]


def _check_folder(path):
    path = str(path or "").strip().strip('"').strip("'")
    if not path:
        raise ValueError("Folder path is required")
    path = os.path.expandvars(os.path.expanduser(path))

    if os.name != "nt" and ((len(path) >= 2 and path[1] == ":") or path.startswith("\\\\")):
        clean_sub = path.replace(":", "").replace("\\", "/").lstrip("/")
        base_server_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "downloads")
        path = os.path.join(base_server_dir, clean_sub)
    else:
        if not os.path.isabs(path):
            raise ValueError(
                "Folder must be an absolute path, "
                "e.g. D:\\Rekaman\\cobazrec or /mnt/synod/record-zoom"
            )
        path = os.path.normpath(path)

    if os.name == "nt":
        drive, _ = os.path.splitdrive(path)
        is_unc = drive.startswith("\\\\")
        if drive and not is_unc and not os.path.exists(drive + "\\"):
            raise ValueError(
                f"Drive {drive} does not exist on the server. "
                "Check that the drive is connected, or use a UNC path (\\\\PC\\share)."
            )

    probe = os.path.join(path, ".write_test_%d" % os.getpid())
    try:
        os.makedirs(path, exist_ok=True)
        with open(probe, "w") as f:
            f.write("ok")
        os.remove(probe)
    except PermissionError:
        raise ValueError(
            f"Access denied to '{path}'. Must be writable by the account that runs the app."
        )
    except FileNotFoundError:
        raise ValueError(
            f"Path '{path}' cannot be reached on the server."
        )
    except OSError as e:
        raise ValueError(f"Folder is not writable by the server: {e}")
    return path


def _validate(data):
    out = {}
    if "name" in data:
        out["name"] = (str(data["name"] or "").strip()[:80]) or "Daily download"
    if "run_time" in data:
        rt = str(data["run_time"] or "").strip()
        try:
            datetime.strptime(rt, "%H:%M")
        except ValueError:
            raise ValueError("Invalid time, use HH:MM")
        out["run_time"] = rt
    if "types" in data:
        types = list(dict.fromkeys(str(t).upper() for t in (data["types"] or [])))
        if not types:
            raise ValueError("Choose at least one file type")
        bad = [t for t in types if t not in VALID_TYPES]
        if bad:
            raise ValueError("Unknown file type: " + ", ".join(bad))
        out["types"] = types
    if "folder" in data:
        out["folder"] = _check_folder(data["folder"])
    if "report_email" in data:
        out["report_email"] = str(data["report_email"] or "").strip()[:250]
    if "enabled" in data:
        out["enabled"] = bool(data["enabled"])
    return out


def create_task(data, owner=None):
    for k in ("run_time", "types", "folder"):
        if k not in data:
            raise ValueError(f"Missing field: {k}")
    v = _validate(data)
    now = _stamp()
    with _db() as c:
        cur = c.execute(
            "INSERT INTO tasks(name, run_time, types, folder, report_email, enabled, last_done_target, created_at, updated_at, owner) "
            "VALUES (?,?,?,?,?,?,?,?,?,?)",
            (
                v.get("name", "Daily download"),
                v["run_time"],
                json.dumps(v["types"]),
                v["folder"],
                v.get("report_email", ""),
                1 if v.get("enabled", True) else 0,
                _initial_cursor(v["run_time"]),
                now,
                now,
                owner,
            ),
        )
        tid = cur.lastrowid
    _log(tid, "INFO", f"Task created by {owner}: daily at {v['run_time']}, types {', '.join(v['types'])}, folder {v['folder']}")
    return _public(get_task(tid))


def update_task(task_id, data):
    old = get_task(task_id)
    if not old:
        raise LookupError("Task not found")
    v = _validate(data)
    if not v:
        raise ValueError("Nothing to update")

    sets, vals = [], []
    for col, val in v.items():
        if col == "types":
            val = json.dumps(val)
        elif col == "enabled":
            val = 1 if val else 0
        sets.append(f"{col}=?")
        vals.append(val)

    time_changed = "run_time" in v and v["run_time"] != old["run_time"]
    resumed = v.get("enabled") is True and not old["enabled"]
    if time_changed or resumed:
        rt = v.get("run_time", old["run_time"])
        cursor = max(old.get("last_done_target") or "", _initial_cursor(rt))
        sets.append("last_done_target=?")
        vals.append(cursor)

    sets.append("updated_at=?")
    vals.append(_stamp())
    vals.append(task_id)
    with _db() as c:
        c.execute(f"UPDATE tasks SET {', '.join(sets)} WHERE id=?", vals)
    _retry_after.pop(task_id, None)
    _log(task_id, "INFO", "Task updated: " + ", ".join(sorted(v.keys())))
    return _public(get_task(task_id))


def delete_task(task_id):
    if task_id in _running:
        raise ValueError("Task is running right now. Try again after it finishes.")
    with _db() as c:
        n = c.execute("DELETE FROM tasks WHERE id=?", (task_id,)).rowcount
        c.execute("DELETE FROM task_downloads WHERE task_id=?", (task_id,))
        c.execute("DELETE FROM task_logs WHERE task_id=?", (task_id,))
    _retry_after.pop(task_id, None)
    if not n:
        raise LookupError("Task not found")


def get_logs(task_id, limit=300, status_filter=None):
    with _db() as c:
        if status_filter == "success":
            rows = c.execute(
                "SELECT ts, level, message FROM task_logs WHERE task_id=? AND level='SUCCESS' ORDER BY id DESC LIMIT ?",
                (task_id, int(limit)),
            ).fetchall()
        elif status_filter == "failed":
            rows = c.execute(
                "SELECT ts, level, message FROM task_logs WHERE task_id=? AND level IN ('FAILED', 'ERROR') ORDER BY id DESC LIMIT ?",
                (task_id, int(limit)),
            ).fetchall()
        else:
            rows = c.execute(
                "SELECT ts, level, message FROM task_logs WHERE task_id=? ORDER BY id DESC LIMIT ?",
                (task_id, int(limit)),
            ).fetchall()
    return [dict(r) for r in reversed(rows)]


def get_log_counts(task_id):
    with _db() as c:
        total = c.execute(
            "SELECT COUNT(*) FROM task_logs WHERE task_id=?", (task_id,)
        ).fetchone()[0]
        success = c.execute(
            "SELECT COUNT(*) FROM task_logs WHERE task_id=? AND level='SUCCESS'", (task_id,)
        ).fetchone()[0]
        failed = c.execute(
            "SELECT COUNT(*) FROM task_logs WHERE task_id=? AND level IN ('FAILED', 'ERROR')", (task_id,)
        ).fetchone()[0]
    return {"all": int(total), "success": int(success), "failed": int(failed)}


# ------------------------------------------------------------------ Zoom (strict)
def _token():
    creds = _deps["creds"]
    token, extra = _deps["get_token"](creds["account_id"], creds["client_id"], creds["client_secret"])
    if not token:
        raise RuntimeError(f"Cannot get Zoom access token: {extra}")
    return token


def _zoom_users(headers):
    base = _deps["base_url"]
    users, params = [], {"page_size": 300}
    while True:
        r = requests.get(f"{base}users", headers=headers, params=params, timeout=30)
        if r.status_code != 200:
            if r.status_code in (400, 403, 404) and not users:
                return [{"id": "me", "email": "me"}]
            raise RuntimeError(f"Zoom users API {r.status_code}: {r.text[:200]}")
        j = r.json()
        users.extend(j.get("users", []))
        tok = j.get("next_page_token")
        if not tok:
            break
        params["next_page_token"] = tok
    return users or [{"id": "me", "email": "me"}]


def _fetch_strict(token, date_from, date_to):
    base = _deps["base_url"]
    headers = {"Authorization": f"Bearer {token}"}
    out = []
    for u in _zoom_users(headers):
        uid = u.get("id")
        email = u.get("email") or uid
        params = {"from": date_from, "to": date_to, "page_size": 300}
        while True:
            r = requests.get(f"{base}users/{uid}/recordings", headers=headers, params=params, timeout=30)
            if r.status_code != 200:
                raise RuntimeError(f"Zoom recordings API {r.status_code} (user {uid}): {r.text[:200]}")
            j = r.json()
            for m in j.get("meetings", []):
                owner = m.get("host_email") or email or "-"
                for rf in m.get("recording_files", []):
                    out.append(
                        {
                            "meeting_id": m.get("id"),
                            "topic": m.get("topic"),
                            "start_time": m.get("start_time"),
                            "file_type": rf.get("file_type"),
                            "file_size": int(rf.get("file_size", 0) or 0),
                            "download_url": rf.get("download_url"),
                            "owner_email": owner,
                        }
                    )
            tok = j.get("next_page_token")
            if not tok:
                break
            params["next_page_token"] = tok
    return out


def _local_date(start_time):
    if not start_time:
        return None
    try:
        dt = datetime.fromisoformat(str(start_time).replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(LOCAL_TZ).date().isoformat()


def _dkey(f):
    base = f"{f['meeting_id']}_{(f['topic'] or 'NoTopic')}_{(f['start_time'] or '')}_{f['file_type']}"
    return f"{base}|{f.get('file_size', 0)}"


def _build_filename(item):
    sanitize = _deps["sanitize"]
    mid = str(item.get("meeting_id") or "unknown")
    topic = sanitize(item.get("topic") or "NoTopic")
    if len(topic) > 50:
        topic = topic[:47] + "..."
    date_part = (item.get("start_time") or "")[:10]
    ft = item.get("file_type")
    if ft == "MP4":
        name = f"{mid}_{topic}_{date_part}.mp4"
    elif ft == "M4A":
        name = f"{mid}_{topic}_{date_part}.m4a"
    elif ft == "CHAT":
        name = f"{mid}_{topic}_{date_part}_chat.txt"
    elif ft == "TRANSCRIPT":
        name = f"{mid}_{topic}_{date_part}_transcript.txt"
    else:
        name = f"{mid}_{topic}_{date_part}_{ft}"
    name = sanitize(name)
    base, ext = os.path.splitext(name)
    if len(base) > 100:
        base = base[:97] + "..."
    return base + ext


# ------------------------------------------------------------------ Report Formatting & Email
def _fmt_report_date(s):
    if not s:
        return ""
    try:
        dt = datetime.fromisoformat(str(s).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(LOCAL_TZ).strftime("%Y-%m-%d %H:%M")
    except Exception:
        return str(s)[:16].replace("T", " ")


def _fmt_report_size(b):
    try:
        b = float(b or 0)
    except Exception:
        return "0 KB"
    if b >= 1024 ** 3:
        return f"{b / 1024 ** 3:.2f} GB"
    if b >= 1024 ** 2:
        return f"{b / 1024 ** 2:.2f} MB"
    return f"{b / 1024:.0f} KB"


def _count_meetings(rows):
    """
    Returns (ok_meetings, total_meetings) based on unique meeting_id.
    A meeting is counted as OK only if ALL of its files are verified.
    """
    meeting_status = {}
    for r in rows:
        mid = str(r.get("meeting_id") or "").strip()
        if not mid:
            continue
        is_ok = bool(r.get("_verified", True))
        if mid not in meeting_status:
            meeting_status[mid] = is_ok
        else:
            meeting_status[mid] = meeting_status[mid] and is_ok
    total_meetings = len(meeting_status)
    ok_meetings = sum(1 for ok in meeting_status.values() if ok)
    return ok_meetings, total_meetings


def _build_excel_bytes(rows):
    wb = Workbook()
    ws = wb.active
    ws.title = "Sheet1"
    ws.append(["no", "meeting id", "name meeting", "type", "size", "date"])
    for c in ws[1]:
        c.font = Font(bold=True, color="FFFFFF")
        c.fill = PatternFill("solid", fgColor="2563EB")
        c.alignment = Alignment(horizontal="center", vertical="center")

    for i, r in enumerate(rows, start=1):
        ws.append([
            i,
            str(r.get("meeting_id") or ""),
            r.get("topic") or "NoTopic",
            r.get("file_type") or "",
            _fmt_report_size(r.get("file_size")),
            _fmt_report_date(r.get("start_time")),
        ])
        ws.cell(row=i + 1, column=2).number_format = "@"

    for col, width in zip("ABCDEF", (6, 18, 50, 12, 14, 20)):
        ws.column_dimensions[col].width = width
    ws.freeze_panes = "A2"

    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def _build_email_html(task, target_date, rows, verified_ok, total_expected, missing_count, ok_meetings, total_meetings):
    status_bg = "#dcfce7" if missing_count == 0 else "#fee2e2"
    status_fg = "#166534" if missing_count == 0 else "#991b1b"
    status_label = (
        f"VERIFIED COMPLETE ({verified_ok}/{total_expected} files | {ok_meetings}/{total_meetings} meetings)"
        if missing_count == 0
        else f"INCOMPLETE ({verified_ok}/{total_expected} files | {ok_meetings}/{total_meetings} meetings, {missing_count} missing)"
    )

    tr_html = []
    for i, r in enumerate(rows, start=1):
        bg = "#ffffff" if i % 2 == 1 else "#f8fafc"
        st_badge = (
            '<span style="color:#16a34a;font-weight:700;">OK</span>'
            if r.get("_verified")
            else '<span style="color:#dc2626;font-weight:700;">MISSING</span>'
        )
        tr_html.append(
            f'<tr style="background:{bg};">'
            f'<td style="padding:7px 10px;border:1px solid #cbd5e1;text-align:right;">{i}</td>'
            f'<td style="padding:7px 10px;border:1px solid #cbd5e1;font-family:monospace;">{html.escape(str(r.get("meeting_id") or ""))}</td>'
            f'<td style="padding:7px 10px;border:1px solid #cbd5e1;">{html.escape(str(r.get("topic") or "NoTopic"))}</td>'
            f'<td style="padding:7px 10px;border:1px solid #cbd5e1;text-align:center;">{html.escape(str(r.get("file_type") or ""))}</td>'
            f'<td style="padding:7px 10px;border:1px solid #cbd5e1;text-align:right;">{html.escape(_fmt_report_size(r.get("file_size")))}</td>'
            f'<td style="padding:7px 10px;border:1px solid #cbd5e1;white-space:nowrap;">{html.escape(_fmt_report_date(r.get("start_time")))}</td>'
            f'<td style="padding:7px 10px;border:1px solid #cbd5e1;text-align:center;">{st_badge}</td>'
            f"</tr>"
        )

    if not tr_html:
        tr_html.append(
            '<tr><td colspan="7" style="padding:14px;border:1px solid #cbd5e1;text-align:center;color:#64748b;">'
            "Tidak ada file rekaman pada tanggal ini.</td></tr>"
        )

    return f"""
    <html>
      <body style="font-family:'Segoe UI',Arial,sans-serif;color:#1e293b;font-size:13px;">
        <h3 style="margin:0 0 6px;color:#1e3a8a;">ZRec ITDC - Daily Zoom Download Report</h3>
        <p style="margin:0 0 12px;color:#475569;">
          <b>Task:</b> {html.escape(task['name'])} &nbsp;|&nbsp;
          <b>Target Date:</b> {html.escape(target_date)} &nbsp;|&nbsp;
          <b>Destination:</b> <code>{html.escape(task['folder'])}</code>
        </p>
        <div style="display:inline-block;padding:6px 14px;border-radius:6px;background:{status_bg};color:{status_fg};font-weight:700;margin-bottom:14px;">
          {html.escape(status_label)}
        </div>
        <table style="border-collapse:collapse;width:100%;font-size:12.5px;">
          <thead>
            <tr style="background:#2563eb;color:#ffffff;">
              <th style="padding:8px 10px;border:1px solid #1d4ed8;text-align:right;">no</th>
              <th style="padding:8px 10px;border:1px solid #1d4ed8;text-align:left;">meeting id</th>
              <th style="padding:8px 10px;border:1px solid #1d4ed8;text-align:left;">name meeting</th>
              <th style="padding:8px 10px;border:1px solid #1d4ed8;text-align:center;">type</th>
              <th style="padding:8px 10px;border:1px solid #1d4ed8;text-align:right;">size</th>
              <th style="padding:8px 10px;border:1px solid #1d4ed8;text-align:left;">date</th>
              <th style="padding:8px 10px;border:1px solid #1d4ed8;text-align:center;">status</th>
            </tr>
          </thead>
          <tbody>
            {''.join(tr_html)}
          </tbody>
        </table>
        <p style="margin-top:12px;font-size:11.5px;color:#64748b;">
          File Excel (.xlsx) terlampir otomatis dari ZRec ITDC Task Scheduler pada {_stamp()} WITA.
        </p>
      </body>
    </html>
    """


def _send_report_email(task, target_date, rows, verified_ok, total_expected, missing_count):
    smtp_cfg = _deps.get("smtp") or {}
    if not smtp_cfg.get("enabled"):
        _log(task["id"], "INFO", "Email report skipped (SMTP disabled in config)")
        return

    raw_to = task.get("report_email") or smtp_cfg.get("default_to") or ""
    recipients = [addr.strip() for addr in raw_to.split(",") if addr.strip()]
    if not recipients:
        _log(task["id"], "WARN", "Email report skipped (no recipient email configured)")
        return

    ok_meetings, total_meetings = _count_meetings(rows)
    status_tag = "SUCCESS" if missing_count == 0 else "INCOMPLETE"
    subject = (
        f"[ZRec ITDC] {status_tag} - Zoom Recording Report ({target_date}) "
        f"[{verified_ok}/{total_expected} files | {ok_meetings}/{total_meetings} meetings]"
    )

    msg = MIMEMultipart("mixed")
    msg["Subject"] = subject
    msg["From"] = smtp_cfg.get("from_addr") or smtp_cfg.get("username")
    msg["To"] = ", ".join(recipients)

    html_body = _build_email_html(
        task, target_date, rows, verified_ok, total_expected, missing_count, ok_meetings, total_meetings
    )
    msg.attach(MIMEText(html_body, "html", "utf-8"))

    xlsx_bytes = _build_excel_bytes(rows)
    att = MIMEApplication(
        xlsx_bytes,
        _subtype="vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )
    att.add_header("Content-Disposition", "attachment", filename=f"zoom_report_{target_date}.xlsx")
    msg.attach(att)

    host = smtp_cfg.get("host", "smtp.gmail.com")
    port = int(smtp_cfg.get("port", 465))
    user = (smtp_cfg.get("username") or "").strip()
    pwd = (smtp_cfg.get("password") or "").replace(" ", "").strip()

    last_err = None
    for attempt in range(1, 4):
        try:
            if port == 465:
                server = smtplib.SMTP_SSL(host, port, timeout=30)
            else:
                server = smtplib.SMTP(host, port, timeout=30)
                server.ehlo()
                if port == 587:
                    server.starttls()
                    server.ehlo()

            with server:
                if user and pwd:
                    server.login(user, pwd)
                server.sendmail(msg["From"], recipients, msg.as_string())

            _log(task["id"], "INFO", f"Report email sent to {', '.join(recipients)} ({len(rows)} row(s))")
            return
        except Exception as e:
            last_err = e
            if attempt < 3:
                time.sleep(3 * attempt)

    _log(task["id"], "ERROR", f"Failed to send report email: {last_err}")


# ------------------------------------------------------------------ Download & Post-Check
def _download_single_item(task, f, token, range_dir):
    tid = task["id"]
    folder = _deps["make_folder"](range_dir, f["meeting_id"], f.get("topic"), f.get("start_time") or "")
    dest = os.path.join(folder, _build_filename(f))
    base, ext = os.path.splitext(dest)
    idx = 1
    while os.path.exists(dest):
        dest = f"{base}_{idx}{ext}"
        idx += 1

    size = int(f.get("file_size") or 0)
    ok, msg = _deps["download"](f["download_url"], token, dest, expected_size=size)
    if not ok and "401" in str(msg):
        token = _token()
        ok, msg = _deps["download"](f["download_url"], token, dest, expected_size=size)

    if ok:
        with _db() as c:
            c.execute(
                "INSERT OR REPLACE INTO task_downloads(task_id, dkey, path, downloaded_at) VALUES (?,?,?,?)",
                (tid, _dkey(f), dest, _stamp()),
            )
        _record_to_account_history(task, f)
        return True, dest, token

    try:
        if os.path.exists(dest) and size and os.path.getsize(dest) < size:
            os.remove(dest)
    except OSError:
        pass
    return False, msg, token


def _verify_and_heal_target(task, target_date, token, force):
    """
    Re-queries Zoom API for target_date after downloading, checks every file
    on disk (existence + byte size), and automatically re-downloads any missing/corrupt file.
    """
    tid = task["id"]
    d = date.fromisoformat(target_date)
    _log(tid, "INFO", f"[{target_date}] Running post-download verification check...")

    fresh_files = _fetch_strict(token, (d - timedelta(days=1)).isoformat(), (d + timedelta(days=1)).isoformat())
    wanted = [
        f for f in fresh_files
        if f.get("download_url")
        and f.get("file_type") in task["types"]
        and _local_date(f.get("start_time")) == target_date
    ]
    wanted.sort(key=lambda r: (str(r.get("start_time") or ""), str(r.get("meeting_id") or "")))

    with _db() as c:
        db_map = {
            r["dkey"]: r["path"]
            for r in c.execute("SELECT dkey, path FROM task_downloads WHERE task_id=?", (tid,))
        }

    range_dir = os.path.join(task["folder"], target_date)
    missing_items = []

    for f in wanted:
        dk = _dkey(f)
        saved_path = db_map.get(dk)
        expected_size = int(f.get("file_size") or 0)
        is_valid = (
            saved_path
            and os.path.isfile(saved_path)
            and (expected_size == 0 or os.path.getsize(saved_path) >= expected_size)
        )
        if is_valid:
            f["_verified"] = True
        else:
            f["_verified"] = False
            missing_items.append(f)

    if missing_items:
        _log(
            tid,
            "WARN",
            f"[{target_date}] Verification found {len(missing_items)} missing/incomplete file(s). Retrying...",
        )
        for idx, f in enumerate(missing_items, 1):
            _check_alive(tid, force)
            ok, info, token = _download_single_item(task, f, token, range_dir)
            if ok:
                f["_verified"] = True
                _log(tid, "INFO", f"[{target_date}] Verification heal [{idx}/{len(missing_items)}] Saved: {info}")
            else:
                _log(tid, "ERROR", f"[{target_date}] Verification heal [{idx}/{len(missing_items)}] Failed: {info}")

    verified_ok = sum(1 for f in wanted if f.get("_verified"))
    missing_count = len(wanted) - verified_ok
    return wanted, verified_ok, missing_count


def _check_alive(task_id, force):
    t = get_task(task_id)
    if not t or (not force and not t["enabled"]):
        raise _Stopped()


def _record_to_account_history(task, item):
    rec_fn = _deps.get("record_download")
    owner = task.get("owner")
    if not rec_fn or not owner:
        return
    try:
        rec_fn(
            owner,
            str(item.get("meeting_id") or ""),
            item.get("topic") or "NoTopic",
            item.get("file_type") or "",
            int(item.get("file_size") or 0),
            item.get("start_time") or "",
        )
    except Exception as e:
        print(f"[scheduler] failed to record account history ({owner}): {e}")


def _run_target(task, target_date, force):
    tid = task["id"]
    d = date.fromisoformat(target_date)
    token = _token()
    token_at = time.time()

    files = _fetch_strict(token, (d - timedelta(days=1)).isoformat(), (d + timedelta(days=1)).isoformat())
    wanted = [
        f for f in files
        if f.get("download_url")
        and f.get("file_type") in task["types"]
        and _local_date(f.get("start_time")) == target_date
    ]
    with _db() as c:
        done = {r["dkey"] for r in c.execute("SELECT dkey FROM task_downloads WHERE task_id=?", (tid,))}

    already_done_count = sum(1 for f in wanted if _dkey(f) in done)
    pending = [f for f in wanted if _dkey(f) not in done]
    total_expected = len(wanted)

    _log(
        tid,
        "INFO",
        f"[{target_date}] Target files: {total_expected} file(s) "
        f"({already_done_count} already downloaded, {len(pending)} new in queue)"
    )

    range_dir = os.path.join(task["folder"], target_date)
    saved_now = 0

    for i, f in enumerate(pending, 1):
        _check_alive(tid, force)
        if time.time() - token_at > TOKEN_MAX_AGE:
            token, token_at = _token(), time.time()

        ok, info, token = _download_single_item(task, f, token, range_dir)
        if ok:
            saved_now += 1
            _log(tid, "INFO", f"[{i}/{len(pending)}] Saved: {info}")
        else:
            err_detail = f"{f.get('topic') or f.get('meeting_id')} ({f.get('file_type')}): {info}"
            _log(tid, "ERROR", f"[{i}/{len(pending)}] Failed: {err_detail}")

    # Step 2: Re-check all files on Zoom vs Disk and auto-heal missing files
    verified_rows, verified_ok, missing_count = _verify_and_heal_target(task, target_date, token, force)

    # Step 3: Send Email Report (HTML table + Excel attachment)
    _send_report_email(task, target_date, verified_rows, verified_ok, len(verified_rows), missing_count)

    if missing_count > 0:
        raise RuntimeError(
            f"RESULT: {verified_ok}files/{len(verified_rows)}files ({missing_count} file(s) missing after verification)"
        )

    return verified_ok, len(verified_rows), saved_now


def _pending_targets(task):
    today = _today()
    yesterday = today - timedelta(days=1)
    last = date.fromisoformat(task["last_done_target"]) if task.get("last_done_target") else yesterday - timedelta(days=1)
    start = max(last + timedelta(days=1), yesterday - timedelta(days=MAX_CATCHUP_DAYS - 1))
    n = (yesterday - start).days + 1
    return [(start + timedelta(days=i)).isoformat() for i in range(max(n, 0))]


def run_task(task_id, force=False):
    with _running_lock:
        if task_id in _running:
            return False
        _running.add(task_id)
    try:
        task = get_task(task_id)
        if not task:
            return False
        if force:
            targets = [(_today() - timedelta(days=1)).isoformat()]
            _log(task_id, "INFO", "Manual run requested")
        else:
            targets = _pending_targets(task)

        for tgt in targets:
            _log(task_id, "INFO", f"Run started for {tgt}")
            try:
                total_ok, total_expected, saved_now = _run_target(task, tgt, force)
            except _Stopped:
                _log(task_id, "WARN", "Run stopped (task disabled or deleted)")
                return True
            except Exception as e:
                fail_summary = f"[{tgt}] FAILED - {e}"
                _log(task_id, "FAILED", fail_summary)
                _set_status(task_id, "error", f"{tgt}: {e}")
                if not force:
                    _retry_after[task_id] = _now() + timedelta(seconds=RETRY_DELAY)
                    _log(task_id, "INFO", f"Will retry automatically in {RETRY_DELAY // 60} minutes")
                return True

            _advance_cursor(task_id, tgt)
            if total_expected == 0:
                ok_summary = f"[{tgt}] SUCCESS - 0files/0files (no recordings found for this date)"
            else:
                ok_summary = (
                    f"[{tgt}] SUCCESS - {total_ok}files/{total_expected}files verified & downloaded "
                    f"(+{saved_now} new)"
                )
            _log(task_id, "SUCCESS", ok_summary)
            _set_status(task_id, "ok", ok_summary)

        _retry_after.pop(task_id, None)
        return True
    except Exception as e:
        traceback.print_exc()
        _log(task_id, "FAILED", f"Unexpected error: {e}")
        return True
    finally:
        with _running_lock:
            _running.discard(task_id)


def start_manual_run(task_id):
    if not get_task(task_id):
        raise LookupError("Task not found")
    if task_id in _running:
        raise ValueError("Task is already running")
    threading.Thread(target=run_task, args=(task_id, True), daemon=True, name=f"zrec-run-{task_id}").start()


# ------------------------------------------------------------------ engine
def _is_due(t):
    if not t["enabled"] or t["id"] in _running:
        return False
    now = _now()
    ra = _retry_after.get(t["id"])
    if ra and now < ra:
        return False
    if not _pending_targets(t):
        return False
    return (now.hour, now.minute) >= _hm(t["run_time"])


def _loop():
    while not _stop.is_set():
        try:
            for t in _list_raw():
                if _stop.is_set():
                    break
                if _is_due(t):
                    run_task(t["id"])
        except Exception:
            traceback.print_exc()
        _stop.wait(CHECK_INTERVAL)


def start_scheduler(*, creds, get_token, sanitize, download, make_folder, base_url, record_download=None, smtp=None):
    """Call once when the application starts (idempotent)."""
    global _started
    with _start_lock:
        if _started:
            return
        _deps.update(
            creds=creds,
            get_token=get_token,
            sanitize=sanitize,
            download=download,
            make_folder=make_folder,
            base_url=base_url,
            record_download=record_download,
            smtp=smtp or {},
        )
        init_scheduler_db()
        threading.Thread(target=_loop, daemon=True, name="zrec-scheduler").start()
        _started = True
        print("[scheduler] started")