# app.py
import os, re, json, uuid, time, threading, shutil, requests, certifi, tempfile, ctypes, io
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry
from werkzeug.security import check_password_hash
from db import (init_db, create_user, get_user, list_users, verify_user, 
               change_password, delete_user, record_download, get_user_downloads,
               clear_user_downloads)
from datetime import datetime, timedelta, timezone
from functools import wraps
from flask import (
    Flask, render_template, request, redirect, url_for, session, jsonify, send_file, Response, stream_with_context
)
from flask_session import Session
from flask_compress import Compress
from collections import defaultdict
from openpyxl import Workbook
from openpyxl.styles import Font, Alignment, PatternFill
import scheduler as task_scheduler

# === Prevent Windows Sleep While Server is Active ===
ES_CONTINUOUS = 0x80000000
ES_SYSTEM_REQUIRED = 0x00000001

def keep_windows_awake():
    """Prevent Windows CPU from entering Sleep mode while the server is running."""
    try:
        if os.name == 'nt':
            ctypes.windll.kernel32.SetThreadExecutionState(
                ES_CONTINUOUS | ES_SYSTEM_REQUIRED
            )
            print("[INFO] Windows Execution State set to System Required (Prevent Sleep).")
    except Exception as e:
        print(f"[WARNING] Failed to set Windows Execution State: {e}")

keep_windows_awake()

# === Monkey-patch requests to always use certifi bundle ===
_old_request = requests.Session.request
def _patched_request(self, method, url, **kwargs):
    if "verify" not in kwargs:
        kwargs["verify"] = certifi.where()
    return _old_request(self, method, url, **kwargs)
requests.Session.request = _patched_request
# === end patch ===

# === Configuration ===
BASE_URL = "https://api.zoom.us/v2/"

ZOOM_CREDENTIALS = {
    'account_id': 'mZznBuz6Qi2l9-v4PotEOg',
    'client_id': 'T3WVHh1bSWabnUlzevmvEA',
    'client_secret': 'f8XReTlyJNLrdeyDuuARagdIfAiTljJA'
}

SMTP_CONFIG = {
    "enabled": True,
    "host": os.environ.get("SMTP_HOST", "smtp.gmail.com"),
    "port": int(os.environ.get("SMTP_PORT", "587")),
    "username": os.environ.get("SMTP_USER", "email_pengirim@gmail.com"),
    "password": os.environ.get("SMTP_PASS", "xxxx_xxxx_xxxx_xxxx"),
    "from_addr": os.environ.get("SMTP_FROM", "ZRec ITDC <email_pengirim@gmail.com>"),
    "default_to": os.environ.get("SMTP_DEFAULT_TO", "email_penerima@gmail.com"),
}

CRED_VERSION = str(int(time.time()))

# === Oldest recording date lookup ===
OLDEST_LOOKBACK_DAYS = 365
OLDEST_CACHE_TTL = 3600
_OLDEST_CACHE = {"value": None, "ts": 0, "ver": None}

app = Flask(__name__, static_folder="static", template_folder="templates")
app.secret_key = os.environ.get("FLASK_SECRET", "change-me-please")
app.config["SESSION_TYPE"] = "filesystem"
app.config["SESSION_FILE_DIR"] = os.path.join(os.getcwd(), ".flask_session")
Session(app)
Compress(app)

RECORDINGS = {}
RECORDINGS_META = {}
PROGRESS = {}
init_db()

@app.after_request
def add_cache_headers(response):
    if request.path.startswith('/api/tasks'):
        response.headers['Cache-Control'] = 'no-store'
    elif request.path.startswith('/static/'):
        response.cache_control.max_age = 2592000
        response.cache_control.public = True
    elif request.path.startswith('/api/'):
        response.cache_control.max_age = 300
        response.add_etag()
    elif response.content_type and 'text/html' in response.content_type:
        response.cache_control.max_age = 60
    return response

# --- Utilities ---
def login_required(f):
    @wraps(f)
    def inner(*args, **kwargs):
        if "uid" not in session:
            return redirect(url_for("login"))
        return f(*args, **kwargs)
    return inner

def admin_required(f):
    @wraps(f)
    def inner(*args, **kwargs):
        if "uid" not in session or not session.get("is_admin"):
            return redirect(url_for("index"))
        return f(*args, **kwargs)
    return inner

@app.route('/register', methods=['GET', 'POST'])
def register():
    err = None
    success = None
    if request.method == 'POST':
        username = request.form.get('username', '').strip()
        password = request.form.get('password', '').strip()
        if not username or not password:
            err = 'Provide username and password'
        else:
            ok = create_user(username, password, is_verified=False, is_admin=False)
            if ok:
                success = 'Account created. Waiting for admin to verify.'
            else:
                err = 'Username already taken'
    return render_template('register.html', error=err, success=success)

@app.route('/admin', methods=['GET'])
@login_required
@admin_required
def admin_panel():
    q = request.args.get('q', '').strip()
    users = list_users(q or None)
    return render_template('admin.html', users=users, zoom_creds=ZOOM_CREDENTIALS, cred_version=CRED_VERSION)

@app.route('/api/zoom_check', methods=['GET', 'POST'])
@login_required
def api_zoom_check():
    global CRED_VERSION, ZOOM_CREDENTIALS
    data = request.json if request.method == 'POST' else None
    if data:
        account_id = data.get('account_id', '').strip()
        client_id = data.get('client_id', '').strip()
        client_secret = data.get('client_secret', '').strip()
    else:
        account_id = ZOOM_CREDENTIALS.get('account_id')
        client_id = ZOOM_CREDENTIALS.get('client_id')
        client_secret = ZOOM_CREDENTIALS.get('client_secret')

    token, extra = get_access_token_from_credentials(account_id, client_id, client_secret)
    if token:
        return jsonify({'ok': True, 'version': CRED_VERSION})
    return jsonify({'ok': False, 'error': extra or 'Unknown error', 'version': CRED_VERSION}), 400

@app.route('/admin/verify', methods=['POST'])
@login_required
@admin_required
def admin_verify_user():
    username = request.form.get('username')
    if not username:
        return redirect(url_for('admin_panel'))
    verify_user(username)
    return redirect(url_for('admin_panel'))

@app.route('/admin/change_password', methods=['POST'])
@login_required
@admin_required
def admin_change_password():
    username = request.form.get('username')
    new_password = request.form.get('new_password')
    if not username or not new_password:
        return redirect(url_for('admin_panel'))
    change_password(username, new_password)
    return redirect(url_for('admin_panel'))

@app.route('/admin/delete', methods=['POST'])
@login_required
@admin_required
def admin_delete_user():
    username = request.form.get('username')
    if not username:
        return redirect(url_for('admin_panel'))
    delete_user(username)
    return redirect(url_for('admin_panel'))

@app.route('/admin/update_zoom_credentials', methods=['POST'])
@login_required
@admin_required
def admin_update_zoom_credentials():
    global ZOOM_CREDENTIALS, CRED_VERSION
    account_id = request.form.get('zoom_account_id', '').strip()
    client_id = request.form.get('zoom_client_id', '').strip()
    client_secret = request.form.get('zoom_client_secret', '').strip()

    if not (account_id and client_id and client_secret):
        return redirect(url_for('admin_panel'))

    token, error = get_access_token_from_credentials(account_id, client_id, client_secret)
    if not token:
        return render_template('admin.html', 
                             users=list_users(None), 
                             zoom_creds=ZOOM_CREDENTIALS,
                             error=f"Invalid Zoom credentials: {error}")

    ZOOM_CREDENTIALS.update({
        'account_id': account_id,
        'client_id': client_id,
        'client_secret': client_secret
    })
    CRED_VERSION = str(int(time.time()))
    RECORDINGS.clear()
    RECORDINGS_META.clear()
    PROGRESS.clear()

    return render_template('admin.html', 
                         users=list_users(None), 
                         zoom_creds=ZOOM_CREDENTIALS,
                         success="Zoom credentials updated successfully")

def sanitize_filename(filename):
    filename = re.sub(r'[<>:"/\\|?*\x00-\x1F]', "_", filename)
    filename = re.sub(r'[\s_]+', "_", filename)
    filename = re.sub(r'[\[\]]', "", filename)
    filename = filename.strip(". ")
    filename = re.sub(r'(\d{2}):(\d{2}):(\d{2})', r'\1_\2_\3', filename)
    name, ext = os.path.splitext(filename)
    if len(name) > 150:
        name = name[:150]
    return name + ext

def create_meeting_folder(base_path, meeting_id, topic, start_time):
    meeting_id = str(meeting_id).strip()
    safe_topic = sanitize_filename(topic or "NoTopic")
    
    if len(safe_topic) > 30:
        safe_topic = safe_topic[:27] + "..."
    
    folder_name = f"{meeting_id}_{safe_topic}"
    if start_time:
        folder_name += f"_{start_time[:10]}"
    
    folder_name = sanitize_filename(folder_name)
    max_folder_name_length = 80
    if len(folder_name) > max_folder_name_length:
        parts = folder_name.split('_')
        if len(parts) >= 3:
            folder_name = f"{parts[0]}_{parts[1][:20]}..._{parts[-1]}"
    
    folder_path = os.path.join(base_path, folder_name)
    os.makedirs(base_path, exist_ok=True)
    os.makedirs(folder_path, exist_ok=True)
    return folder_path

def get_access_token_from_credentials(account_id, client_id, client_secret):
    url = "https://zoom.us/oauth/token"
    headers = {"Content-Type": "application/x-www-form-urlencoded"}
    payload = {"grant_type": "account_credentials", "account_id": account_id}
    try:
        resp = requests.post(url, headers=headers, auth=(client_id, client_secret), data=payload, timeout=30)
        if resp.status_code == 200:
            j = resp.json()
            return j.get("access_token"), j.get("expires_in")
        else:
            return None, f"{resp.status_code} {resp.text}"
    except Exception as e:
        return None, str(e)

def date_windows(date_from, date_to, span_days=30):
    """Split date range into chunks <= span_days (Zoom API limit: ~1 month per request)."""
    start = datetime.strptime(date_from, "%Y-%m-%d").date()
    end = datetime.strptime(date_to, "%Y-%m-%d").date()
    cur = start
    while cur <= end:
        win_end = min(cur + timedelta(days=span_days - 1), end)
        yield cur.isoformat(), win_end.isoformat()
        cur = win_end + timedelta(days=1)

def list_zoom_users(headers, max_users_page=300):
    try:
        r = requests.get(f"{BASE_URL}users", headers=headers,
                         params={"page_size": max_users_page}, timeout=30)
        users = r.json().get("users", []) if r.status_code == 200 else []
    except Exception:
        users = []
    if not users:
        users = [{"id": "me", "email": "me"}]
    return users

def fetch_user_meetings(headers, uid, date_from, date_to):
    """Fetch all recorded meetings for a user within a date chunk (with pagination)."""
    meetings = []
    params = {"from": date_from, "to": date_to, "page_size": 300}
    while True:
        try:
            resp = requests.get(f"{BASE_URL}users/{uid}/recordings",
                                headers=headers, params=params, timeout=30)
        except Exception:
            break
        if resp.status_code != 200:
            break
        j = resp.json()
        meetings.extend(j.get("meetings", []))
        token = j.get("next_page_token")
        if not token:
            break
        params["next_page_token"] = token
    return meetings

def fetch_recordings_for_account(access_token, date_from, date_to, max_users_page=300):
    """
    Returns list of recording-files (flattened), each item is a dict with
    keys: meeting_id, topic, start_time, file_type, file_size, download_url, owner_email, owner_id
    """
    headers = {"Authorization": f"Bearer {access_token}"}
    all_files = []
    users = list_zoom_users(headers, max_users_page)

    for u in users:
        uid = u.get("id")
        user_email = u.get("email") or f"{u.get('first_name', '')} {u.get('last_name', '')}".strip() or uid

        for win_from, win_to in date_windows(date_from, date_to):
            for m in fetch_user_meetings(headers, uid, win_from, win_to):
                meeting_id = m.get("id")
                topic = m.get("topic")
                start_time = m.get("start_time")
                meeting_owner = m.get("host_email") or user_email or "-"

                for rf in m.get("recording_files", []):
                    all_files.append({
                        "meeting_id": meeting_id,
                        "topic": topic,
                        "start_time": start_time,
                        "file_type": rf.get("file_type"),
                        "file_size": int(rf.get("file_size", 0) or 0),
                        "download_url": rf.get("download_url"),
                        "owner_email": meeting_owner,
                        "owner_id": uid
                    })

    return all_files

def download_stream_to_path(download_url, access_token, dest_path, expected_size=0, cancel_event=None, progress_callback=None, max_retries=5):
    """
    Resilient file downloader using requests.Session + urllib3 Retry (backoff_factor=2)
    and timeout=(15, 120) [2 minutes read timeout] to prevent Read timed out & SSL EOF drops.
    """
    headers = {
        "Authorization": f"Bearer {access_token}",
        "Connection": "keep-alive",
    }

    session = requests.Session()
    retry_strategy = Retry(
        total=max_retries,
        connect=max_retries,
        read=max_retries,
        backoff_factor=2,
        status_forcelist=[429, 500, 502, 503, 504],
        allowed_methods=["GET"],
        raise_on_status=False,
    )
    adapter = HTTPAdapter(max_retries=retry_strategy)
    session.mount("https://", adapter)
    session.mount("http://", adapter)

    attempt = 0
    last_err = "failed after retries"

    try:
        while attempt < max_retries:
            tmp_path = dest_path + ".part"
            try:
                # connect_timeout=15s, read_timeout=120s (2 minutes)
                with session.get(download_url, headers=headers, stream=True, timeout=(15, 120)) as r:
                    if r.status_code != 200:
                        raise Exception(f"HTTP {r.status_code}")

                    downloaded = 0
                    with open(tmp_path, "wb") as f:
                        for chunk in r.iter_content(chunk_size=65536):
                            if cancel_event and cancel_event.is_set():
                                f.close()
                                if os.path.exists(tmp_path):
                                    os.remove(tmp_path)
                                return False, "canceled"
                            if chunk:
                                f.write(chunk)
                                downloaded += len(chunk)
                                if progress_callback:
                                    progress_callback(downloaded, expected_size)

                    os.replace(tmp_path, dest_path)
                    if expected_size and os.path.getsize(dest_path) < expected_size:
                        raise Exception(f"Incomplete file ({os.path.getsize(dest_path)}/{expected_size} bytes)")
                    return True, "ok"

            except Exception as e:
                last_err = str(e)
                attempt += 1
                try:
                    if os.path.exists(tmp_path):
                        os.remove(tmp_path)
                except OSError:
                    pass

                if attempt >= max_retries:
                    break
                time.sleep(min(2 ** attempt, 20))
    finally:
        session.close()

    return False, last_err

# --- Flask routes ---
@app.route("/")
def root():
    if "uid" in session and "ACCOUNT_ID" in session:
        return redirect(url_for("index"))
    return redirect(url_for("login"))

@app.route("/login", methods=["GET", "POST"])
def login():
    err = None
    if request.method == "POST":
        username = request.form.get("username", "").strip()
        password = request.form.get("password", "").strip()
        if not (username and password):
            err = "Enter username and password"
        else:
            row = get_user(username)
            if not row or not check_password_hash(row['password_hash'], password):
                err = "Invalid username or password"
            elif not row['is_verified']:
                err = "Waiting for admin to verify."
            else:
                token, extra = get_access_token_from_credentials(
                    ZOOM_CREDENTIALS.get('account_id'),
                    ZOOM_CREDENTIALS.get('client_id'),
                    ZOOM_CREDENTIALS.get('client_secret'))
                uid = str(uuid.uuid4())
                session["uid"] = uid
                session["username"] = username
                session["is_admin"] = bool(row['is_admin'])
                session["ACCOUNT_ID"] = ZOOM_CREDENTIALS.get('account_id')
                session["CLIENT_ID"] = ZOOM_CREDENTIALS.get('client_id')
                session["CLIENT_SECRET"] = ZOOM_CREDENTIALS.get('client_secret')
                if token:
                    session["access_token"] = token
                else:
                    session.pop("access_token", None)
                session["cred_version"] = CRED_VERSION
                RECORDINGS[uid] = []
                RECORDINGS_META.pop(uid, None)
                PROGRESS[uid] = {"status": "idle", "total": 0, "completed": 0, "current": "", "failed": []}
                if not token:
                    err = f"Warning: Zoom token unavailable: {extra}"
                return redirect(url_for("index"))
    return render_template("login.html", error=err)

@app.route("/logout")
def logout():
    uid = session.get("uid")
    if uid:
        RECORDINGS.pop(uid, None)
        RECORDINGS_META.pop(uid, None)
        PROGRESS.pop(uid, None)
    session.clear()
    return redirect(url_for("login"))

@app.route("/index")
@login_required
def index():
    return render_template("index.html")

@app.route("/api/fetch", methods=["POST"])
@login_required
def api_fetch():
    uid = session["uid"]
    date_from = request.json.get("date_from")
    date_to = request.json.get("date_to")
    if session.get('cred_version') != CRED_VERSION:
        try:
            token, extra = get_access_token_from_credentials(ZOOM_CREDENTIALS['account_id'], ZOOM_CREDENTIALS['client_id'], ZOOM_CREDENTIALS['client_secret'])
            if token:
                session['access_token'] = token
                session['cred_version'] = CRED_VERSION
                RECORDINGS.pop(uid, None)
        except Exception:
            pass

    access_token = session.get("access_token")
    if not access_token:
        account_id = session.get("ACCOUNT_ID")
        client_id = session.get("CLIENT_ID")
        client_secret = session.get("CLIENT_SECRET")
        token, extra = get_access_token_from_credentials(account_id, client_id, client_secret)
        if not token:
            return jsonify({"ok": False, "error": "Failed to get access token: " + str(extra)}), 400
        session["access_token"] = token
        session["cred_version"] = CRED_VERSION
        access_token = token

    try:
        files = fetch_recordings_for_account(access_token, date_from, date_to)
    except Exception as e:
        errstr = str(e)
        if '401' in errstr or 'Access token is expired' in errstr or 'Unauthorized' in errstr:
            try:
                token, extra = get_access_token_from_credentials(ZOOM_CREDENTIALS['account_id'], ZOOM_CREDENTIALS['client_id'], ZOOM_CREDENTIALS['client_secret'])
                if token:
                    session['access_token'] = token
                    session['cred_version'] = CRED_VERSION
                    access_token = token
                    try:
                        files = fetch_recordings_for_account(access_token, date_from, date_to)
                    except Exception as e2:
                        return jsonify({"ok": False, "error": str(e2)}), 500
                else:
                    return jsonify({"ok": False, "error": "Failed to get access token: " + str(extra)}), 400
            except Exception as re:
                return jsonify({"ok": False, "error": str(re)}), 500
        else:
            return jsonify({"ok": False, "error": errstr}), 500

    flattened = []
    for f in files:
        key = f"{f['meeting_id']}_{(f['topic'] or 'NoTopic')}_{(f['start_time'] or '')}_{f['file_type']}"
        flattened.append({
            "key": key,
            "meeting_id": f['meeting_id'],
            "topic": f['topic'],
            "start_time": f['start_time'],
            "file_type": f['file_type'],
            "file_size": f['file_size'],
            "download_url": f['download_url'],
            "owner_email": f.get('owner_email') or '-'
        })
    RECORDINGS[uid] = flattened
    RECORDINGS_META[uid] = {"date_from": date_from, "date_to": date_to}
    PROGRESS[uid] = {"status": "idle", "total": 0, "completed": 0, "current": "", "failed": []}
    return jsonify({"ok": True, "count": len(flattened), "files": flattened})

@app.route('/api/state', methods=['GET'])
@login_required
def api_state():
    """Cached recording data, used when returning from Account / Admin Panel pages."""
    uid = session["uid"]
    files = RECORDINGS.get(uid) or []
    meta = RECORDINGS_META.get(uid)
    if not files or not meta:
        return jsonify({'ok': True, 'has_data': False})
    return jsonify({'ok': True, 'has_data': True, 'files': files,
                    'date_from': meta['date_from'], 'date_to': meta['date_to']})

@app.route('/api/oldest_date', methods=['GET'])
@login_required
def api_oldest_date():
    now = time.time()
    if (_OLDEST_CACHE["ver"] == CRED_VERSION and _OLDEST_CACHE["ts"]
            and now - _OLDEST_CACHE["ts"] < OLDEST_CACHE_TTL):
        return jsonify({'ok': True, 'oldest': _OLDEST_CACHE["value"], 'cached': True})

    token, extra = get_access_token_from_credentials(
        ZOOM_CREDENTIALS['account_id'], ZOOM_CREDENTIALS['client_id'], ZOOM_CREDENTIALS['client_secret'])
    if not token:
        return jsonify({'ok': False, 'error': 'Failed to get access token: ' + str(extra)}), 400
    session['access_token'] = token
    headers = {'Authorization': f'Bearer {token}'}

    users = list_zoom_users(headers)
    today = datetime.utcnow().date()
    limit = today - timedelta(days=OLDEST_LOOKBACK_DAYS)
    oldest = None
    empty_streak = 0
    win_end = today

    while win_end >= limit:
        win_start = win_end - timedelta(days=29)
        found = None
        for u in users:
            for m in fetch_user_meetings(headers, u.get("id"), win_start.isoformat(), win_end.isoformat()):
                st = (m.get("start_time") or "")[:10]
                if st and (found is None or st < found):
                    found = st
        if found:
            if oldest is None or found < oldest:
                oldest = found
            empty_streak = 0
        elif oldest is not None:
            empty_streak += 1
            if empty_streak >= 3:
                break
        win_end = win_start - timedelta(days=1)

    _OLDEST_CACHE.update({"value": oldest, "ts": time.time(), "ver": CRED_VERSION})
    return jsonify({'ok': True, 'oldest': oldest, 'cached': False})

@app.route('/api/file', methods=['GET'])
@login_required
def api_file():
    key = request.args.get('key')
    if not key:
        return jsonify({'ok': False, 'error': 'Missing key'}), 400
    uid = session.get('uid')
    available = {r['key']: r for r in RECORDINGS.get(uid, [])}
    item = available.get(key)
    if not item:
        return jsonify({'ok': False, 'error': 'File not found'}), 404

    access_token = session.get('access_token')
    if session.get('cred_version') != CRED_VERSION:
        try:
            token, extra = get_access_token_from_credentials(ZOOM_CREDENTIALS['account_id'], ZOOM_CREDENTIALS['client_id'], ZOOM_CREDENTIALS['client_secret'])
            if token:
                session['access_token'] = token
                session['cred_version'] = CRED_VERSION
                RECORDINGS.pop(uid, None)
        except Exception:
            pass

    if not access_token:
        account_id = session.get('ACCOUNT_ID')
        client_id = session.get('CLIENT_ID')
        client_secret = session.get('CLIENT_SECRET')
        token, extra = get_access_token_from_credentials(account_id, client_id, client_secret)
        if not token:
            return jsonify({'ok': False, 'error': 'Failed to get access token: ' + str(extra)}), 400
        session['access_token'] = token
        access_token = token

    headers = {'Authorization': f'Bearer {access_token}'}
    try:
        resp = requests.get(item['download_url'], headers=headers, stream=True, timeout=(15, 120))
    except Exception as e:
        return jsonify({'ok': False, 'error': str(e)}), 502

    if resp.status_code == 401:
        try:
            token, extra = get_access_token_from_credentials(ZOOM_CREDENTIALS['account_id'], ZOOM_CREDENTIALS['client_id'], ZOOM_CREDENTIALS['client_secret'])
            if token:
                session['access_token'] = token
                headers = {'Authorization': f'Bearer {token}'}
                resp = requests.get(item['download_url'], headers=headers, stream=True, timeout=(15, 120))
        except Exception:
            pass

    if resp.status_code != 200:
        return jsonify({'ok': False, 'error': f'Failed to fetch file: {resp.status_code}'}), 502

    meeting_id = str(item.get('meeting_id') or 'unknown')
    topic = (item.get('topic') or 'NoTopic')
    topic_safe = sanitize_filename(topic)
    if len(topic_safe) > 50:
        topic_safe = topic_safe[:47] + '...'
    stime = item.get('start_time') or ''
    date_part = stime[:10] if stime else ''
    ftype = item.get('file_type')
    if ftype == 'MP4':
        filename = f"{meeting_id}_{topic_safe}_{date_part}.mp4"
    elif ftype == 'M4A':
        filename = f"{meeting_id}_{topic_safe}_{date_part}.m4a"
    elif ftype == 'CHAT':
        filename = f"{meeting_id}_{topic_safe}_{date_part}_chat.txt"
    elif ftype == 'TRANSCRIPT':
        filename = f"{meeting_id}_{topic_safe}_{date_part}_transcript.txt"
    else:
        filename = f"{meeting_id}_{topic_safe}_{date_part}_{ftype}"
    filename = sanitize_filename(filename)
    name, ext2 = os.path.splitext(filename)
    if len(name) > 100:
        name = name[:97] + '...'
    filename = name + ext2

    try:
        from urllib.parse import quote
    except Exception:
        from urllib import quote

    def build_content_disposition(fname):
        ascii_fallback = ''.join((ch if ord(ch) < 128 else '_') for ch in fname)
        try:
            encoded = quote(fname, safe='')
        except Exception:
            encoded = quote(fname.encode('utf-8'))
        return f"attachment; filename=\"{ascii_fallback}\"; filename*=UTF-8''{encoded}"

    def generate():
        downloaded = 0
        try:
            for chunk in resp.iter_content(chunk_size=65536):
                if chunk:
                    downloaded += len(chunk)
                    yield chunk
        finally:
            try:
                resp.close()
                if downloaded > 0:
                    username = session.get('username')
                    record_download(username, item['meeting_id'], item['topic'], 
                                  item['file_type'], item['file_size'], item.get('start_time',''))
            except:
                pass

    cd_header = build_content_disposition(filename)
    
    response_headers = {
        "Content-Disposition": cd_header,
        "Accept-Ranges": "bytes"
    }
    
    return Response(stream_with_context(generate()),
                    content_type=resp.headers.get('Content-Type', 'application/octet-stream'),
                    headers=response_headers)

@app.route('/api/delete_meeting', methods=['POST'])
@login_required
def api_delete_meeting():
    return jsonify({"ok": False, "error": "Deleting Zoom recordings is disabled"}), 403

@app.route('/api/my_downloads', methods=['GET'])
@login_required
def api_my_downloads():
    username = session.get('username')
    if not username:
        return jsonify({'ok': False, 'error': 'Not logged in'}), 401
    try:
        rows = get_user_downloads(username, limit=1000)
        keys = []
        for r in rows:
            meeting_id = r.get('meeting_id') or ''
            topic = r.get('topic') or 'NoTopic'
            start_time = r.get('start_time') or ''
            file_type = r.get('file_type') or ''
            key = f"{meeting_id}_{topic}_{start_time}_{file_type}"
            keys.append(key)
        return jsonify({'ok': True, 'keys': keys})
    except Exception as e:
        return jsonify({'ok': False, 'error': str(e)}), 500

@app.route("/api/download", methods=["POST"])
@login_required
def api_download():
    uid = session["uid"]
    data = request.json
    keys = data.get("keys", []) 
    folder = data.get("folder")
    if not keys or not folder:
        return jsonify({"ok": False, "error": "Missing parameters"}), 400
    
    available = {r["key"]: r for r in RECORDINGS.get(uid, [])}
    to_download = [available[k] for k in keys if k in available]
    if not to_download:
        return jsonify({"ok": False, "error": "No matching files found"}), 400

    cancel_event = threading.Event()
    PROGRESS[uid] = {"status": "running", "total": len(to_download), "completed": 0, "current": "", "failed": [], "percent": 0}
    PROGRESS[uid]["cancel_event"] = cancel_event

    from flask import copy_current_request_context
    @copy_current_request_context
    def worker(download_list, target_folder, access_token, uid_local, username):
        for item in download_list:
            if PROGRESS[uid_local]["cancel_event"].is_set():
                PROGRESS[uid_local]["status"] = "canceled"
                break
            mid = item["meeting_id"]
            topic = item["topic"] or "NoTopic"
            stime = item["start_time"] or ""
            ftype = item["file_type"]
            fsize = int(item.get("file_size", 0) or 0)
            meeting_folder = create_meeting_folder(target_folder, str(mid), topic, stime)
            
            meeting_id = str(mid)
            topic_safe = sanitize_filename(topic)
            if len(topic_safe) > 50:
                topic_safe = topic_safe[:47] + '...'
            date_part = stime[:10] if stime else ''
            if ftype == "MP4":
                fname = f"{meeting_id}_{topic_safe}_{date_part}.mp4"
            elif ftype == "M4A":
                fname = f"{meeting_id}_{topic_safe}_{date_part}.m4a"
            elif ftype == "CHAT":
                fname = f"{meeting_id}_{topic_safe}_{date_part}_chat.txt"
            elif ftype == "TRANSCRIPT":
                fname = f"{meeting_id}_{topic_safe}_{date_part}_transcript.txt"
            else:
                fname = f"{meeting_id}_{topic_safe}_{date_part}_{ftype}"
            fname = sanitize_filename(fname)
            dest_path = os.path.join(meeting_folder, fname)
            
            base, ext = os.path.splitext(dest_path)
            idx = 1
            while os.path.exists(dest_path):
                dest_path = f"{base}_{idx}{ext}"
                idx += 1
            PROGRESS[uid_local]["current"] = fname
            def progress_cb(downloaded, total):
                try:
                    pct = int((downloaded/total)*100) if total else 0
                    PROGRESS[uid_local]["percent"] = pct
                except:
                    PROGRESS[uid_local]["percent"] = 0
            success, msg = download_stream_to_path(item["download_url"], access_token, dest_path, expected_size=fsize, cancel_event=PROGRESS[uid_local]["cancel_event"], progress_callback=progress_cb)
            if not success and isinstance(msg, str) and ('401' in msg or 'Unauthorized' in msg or 'HTTP 401' in msg):
                try:
                    new_token, extra = get_access_token_from_credentials(ZOOM_CREDENTIALS['account_id'], ZOOM_CREDENTIALS['client_id'], ZOOM_CREDENTIALS['client_secret'])
                    if new_token:
                        access_token = new_token
                        success, msg = download_stream_to_path(item["download_url"], access_token, dest_path, expected_size=fsize, cancel_event=PROGRESS[uid_local]["cancel_event"], progress_callback=progress_cb)
                except Exception:
                    pass
            if success:
                record_download(username, meeting_id, topic, ftype, fsize, stime)
                PROGRESS[uid_local]["completed"] += 1
            else:
                PROGRESS[uid_local]["failed"].append({"file": fname, "error": msg})
            try:
                PROGRESS[uid_local]["percent_overall"] = int((PROGRESS[uid_local]["completed"]/PROGRESS[uid_local]["total"])*100)
            except:
                PROGRESS[uid_local]["percent_overall"] = 0
        if PROGRESS[uid_local]["cancel_event"].is_set():
            PROGRESS[uid_local]["status"] = "canceled"
        else:
            PROGRESS[uid_local]["status"] = "done"
        PROGRESS[uid_local].pop("cancel_event", None)

    username = session.get('username')
    t = threading.Thread(target=worker, args=(to_download, folder, session.get("access_token"), uid, username), daemon=True)
    t.start()
    return jsonify({"ok": True, "message": f"Started download of {len(to_download)} files"})

@app.route("/api/cancel", methods=["POST"])
@login_required
def api_cancel():
    uid = session["uid"]
    p = PROGRESS.get(uid)
    if not p or p.get("status") != "running":
        return jsonify({"ok": False, "error": "No running download"}), 400
    ev = p.get("cancel_event")
    if ev:
        ev.set()
        return jsonify({"ok": True, "message": "Cancel requested"})
    return jsonify({"ok": False, "error": "No cancel handle"}), 400 

@app.route("/api/progress", methods=["GET"])
@login_required
def api_progress():
    uid = session["uid"]
    p = PROGRESS.get(uid, {"status": "idle", "total": 0, "completed": 0})
    safe = {k:v for k,v in p.items() if k != "cancel_event"}
    return jsonify({"ok": True, "progress": safe})

@app.route('/api/clear_history', methods=['POST'])
@login_required
def api_clear_history():
    username = session.get('username')
    if not username:
        return jsonify({'ok': False, 'error': 'Not logged in'}), 401
    try:
        deleted = clear_user_downloads(username)
        return jsonify({'ok': True, 'deleted': deleted})
    except Exception as e:
        return jsonify({'ok': False, 'error': str(e)}), 500

# --- Account page ---
@app.route('/account', methods=['GET'])
@login_required
def account():
    username = session.get('username')
    user = get_user(username)
    bali_time = datetime.utcnow() + timedelta(hours=8)
    recent_login = bali_time.strftime('%Y-%m-%d %H:%M:%S GMT+8')
    downloads = get_user_downloads(username)
    return render_template('account.html', username=username, user=user, 
                         recent_login=recent_login, downloads=downloads)

@app.route('/account/change_password', methods=['POST'])
@login_required
def account_change_password():
    username = session.get('username')
    user = get_user(username)
    recent_login = datetime.utcnow().strftime('%Y-%m-%d %H:%M:%S UTC')
    new_pw = request.form.get('new_password')
    if not new_pw or len(new_pw) < 4:
        return render_template('account.html', username=username, user=user, recent_login=recent_login, error="Password too short.")
    change_password(username, new_pw)
    return render_template('account.html', username=username, user=user, recent_login=recent_login, success="Password changed.")

@app.route('/account/delete', methods=['POST'])
@login_required
def account_delete():
    username = session.get('username')
    user = get_user(username)
    if user and not user.get('is_admin'):
        delete_user(username)
        session.clear()
        return redirect(url_for('login'))
    recent_login = datetime.utcnow().strftime('%Y-%m-%d %H:%M:%S UTC')
    return render_template('account.html', username=username, user=user, recent_login=recent_login, error="Admin accounts cannot be deleted.")

# --- Export download history to Excel ---
@app.route('/account/export_excel', methods=['GET'])
@login_required
def account_export_excel():
    username = session.get('username')
    try:
        rows = get_user_downloads(username, limit=100000)
    except TypeError:
        rows = get_user_downloads(username)
    rows = [dict(r) for r in rows]

    wib = timezone(timedelta(hours=7))

    def fmt_date(s):
        if not s:
            return ""
        try:
            dt = datetime.fromisoformat(str(s).replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.astimezone(wib).strftime("%Y-%m-%d %H:%M")
        except Exception:
            return str(s)[:16].replace("T", " ")

    def fmt_size(b):
        try:
            b = float(b or 0)
        except Exception:
            return ""
        if b >= 1024 ** 3:
            return f"{b / 1024 ** 3:.2f} GB"
        if b >= 1024 ** 2:
            return f"{b / 1024 ** 2:.2f} MB"
        return f"{b / 1024:.0f} KB"

    rows.sort(key=lambda r: (str(r.get('start_time') or ''), str(r.get('meeting_id') or '')))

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
            str(r.get('meeting_id') or ''),
            r.get('topic') or '',
            r.get('file_type') or '',
            fmt_size(r.get('file_size')),
            fmt_date(r.get('start_time')),
        ])
        ws.cell(row=i + 1, column=2).number_format = "@"

    for col, width in zip("ABCDEF", (6, 18, 50, 12, 14, 20)):
        ws.column_dimensions[col].width = width
    ws.freeze_panes = "A2"

    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    fname = f"download_history_{username}_{datetime.now(wib).strftime('%Y%m%d_%H%M')}.xlsx"
    return send_file(
        buf,
        as_attachment=True,
        download_name=fname,
        mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )

# --- Per-user Task Scheduler (persisted on server, owned by username) ---
def api_user_required(f):
    @wraps(f)
    def inner(*args, **kwargs):
        if "uid" not in session:
            return jsonify({"ok": False, "error": "Not logged in"}), 401
        return f(*args, **kwargs)
    return inner

def _task_error(e):
    if isinstance(e, LookupError):
        return jsonify({"ok": False, "error": str(e).strip("'\"")}), 404
    if isinstance(e, ValueError):
        return jsonify({"ok": False, "error": str(e)}), 400
    return jsonify({"ok": False, "error": str(e)}), 500

def _own_task(task_id):
    t = task_scheduler.get_task(task_id)
    if not t:
        return None
    if session.get("is_admin") or t.get("owner") == session.get("username"):
        return t
    return None

def _check_user_folder(data):
    """Validate that folder path is not empty."""
    if "folder" in data:
        f = str(data.get("folder") or "").strip().strip('"').strip("'")
        if not f:
            raise ValueError("Download folder path is required.")

@app.route("/api/tasks", methods=["GET"])
@api_user_required
def api_tasks_list():
    owner = None if session.get("is_admin") else session.get("username")
    return jsonify({"ok": True, "tasks": task_scheduler.list_tasks(owner)})

@app.route("/api/tasks", methods=["POST"])
@api_user_required
def api_tasks_create():
    try:
        data = request.get_json(silent=True) or {}
        _check_user_folder(data)
        return jsonify({"ok": True, "task": task_scheduler.create_task(data, owner=session.get("username"))}), 201
    except Exception as e:
        return _task_error(e)

@app.route("/api/tasks/<int:task_id>", methods=["PUT"])
@api_user_required
def api_tasks_update(task_id):
    if not _own_task(task_id):
        return jsonify({"ok": False, "error": "Task not found"}), 404
    try:
        data = request.get_json(silent=True) or {}
        _check_user_folder(data)
        return jsonify({"ok": True, "task": task_scheduler.update_task(task_id, data)})
    except Exception as e:
        return _task_error(e)

@app.route("/api/tasks/<int:task_id>", methods=["DELETE"])
@api_user_required
def api_tasks_delete(task_id):
    if not _own_task(task_id):
        return jsonify({"ok": False, "error": "Task not found"}), 404
    try:
        task_scheduler.delete_task(task_id)
        return jsonify({"ok": True})
    except Exception as e:
        return _task_error(e)

@app.route("/api/tasks/<int:task_id>/run", methods=["POST"])
@api_user_required
def api_tasks_run(task_id):
    if not _own_task(task_id):
        return jsonify({"ok": False, "error": "Task not found"}), 404
    try:
        task_scheduler.start_manual_run(task_id)
        return jsonify({"ok": True})
    except Exception as e:
        return _task_error(e)
 
@app.route("/api/tasks/<int:task_id>/logs", methods=["GET"])
@api_user_required
def api_tasks_logs(task_id):
    if not _own_task(task_id):
        return jsonify({"ok": False, "error": "Task not found"}), 404
    status_filter = request.args.get("status", "all").strip().lower()
    if status_filter not in ("all", "success", "failed"):
        status_filter = "all"
    return jsonify({
        "ok": True,
        "logs": task_scheduler.get_logs(task_id, status_filter=status_filter),
        "counts": task_scheduler.get_log_counts(task_id),
    })

def start_task_scheduler():
    task_scheduler.start_scheduler(
        creds=ZOOM_CREDENTIALS,
        get_token=get_access_token_from_credentials,
        sanitize=sanitize_filename,
        download=download_stream_to_path,
        make_folder=create_meeting_folder,
        base_url=BASE_URL,
        record_download=record_download,
        smtp=SMTP_CONFIG,
    )

DEBUG = False

if __name__ == "__main__":
    if not DEBUG or os.environ.get("WERKZEUG_RUN_MAIN") == "true":
        start_task_scheduler()
    app.run(
        host="0.0.0.0",
        port=443,
        debug=DEBUG,
        threaded=True,
        ssl_context="adhoc"
    )