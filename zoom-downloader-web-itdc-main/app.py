# app.py
import os, re, json, uuid, time, threading, shutil, requests, certifi, tempfile
from werkzeug.security import check_password_hash
from db import (init_db, create_user, get_user, list_users, verify_user, 
               change_password, delete_user, record_download, get_user_downloads,
               clear_user_downloads)
from datetime import datetime, timedelta
from functools import wraps
from flask import (
    Flask, render_template, request, redirect, url_for, session, jsonify, send_file, url_for
)
from flask_session import Session
from flask_compress import Compress
from collections import defaultdict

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

# Zoom credentials that can be updated via admin panel
ZOOM_CREDENTIALS = {
    'account_id': 'mZznBuz6Qi2l9-v4PotEOg',
    'client_id': 'T3WVHh1bSWabnUlzevmvEA',
    'client_secret': 'f8XReTlyJNLrdeyDuuARagdIfAiTljJA'
}

# credential version (bump when admin changes credentials)
CRED_VERSION = str(int(time.time()))

app = Flask(__name__, static_folder="static", template_folder="templates")
app.secret_key = os.environ.get("FLASK_SECRET", "change-me-please")
app.config["SESSION_TYPE"] = "filesystem"
app.config["SESSION_FILE_DIR"] = os.path.join(os.getcwd(), ".flask_session")
Session(app)
Compress(app)  # Enable gzip compression for responses >1KB

# Global in-memory stores for recordings and progress keyed by session uid
RECORDINGS = {}
PROGRESS = {}
init_db()

# Add cache control headers and ETags to optimize bandwidth
@app.after_request
def add_cache_headers(response):
    # Static assets: cache for 30 days (browser won't re-request)
    if request.path.startswith('/static/'):
        response.cache_control.max_age = 2592000  # 30 days
        response.cache_control.public = True
    # API responses: cache for 5 minutes (balances freshness vs bandwidth)
    elif request.path.startswith('/api/'):
        response.cache_control.max_age = 300
        response.add_etag()  # Allow conditional requests (304 Not Modified)
    # HTML pages: cache for 1 minute
    elif response.content_type and 'text/html' in response.content_type:
        response.cache_control.max_age = 60
    return response

# --- Utilities ---
def login_required(f):
    @wraps(f)
    def inner(*args, **kwargs):
        # Require an application login (uid). Zoom credentials are provided by the server
        # (hardcoded above) and will be placed into the session on successful login.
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
    """Check current credentials (or posted credentials) by attempting to get an access token.
    Returns JSON {ok: bool, error: str, version: CRED_VERSION}
    """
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
    # NOTE: This endpoint ONLY checks credentials and returns the result.
    # Do NOT persist credentials from this quick-check POST because an
    # incidental client-side request (or an autofill) may send user login
    # values by mistake. Only the explicit admin form POST to
    # /admin/update_zoom_credentials will persist credentials and bump
    # the credential version.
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
    global ZOOM_CREDENTIALS
    global CRED_VERSION
    # Read from the admin form which uses distinct field names to avoid
    # browser autofill collisions with user credentials.
    account_id = request.form.get('zoom_account_id', '').strip()
    client_id = request.form.get('zoom_client_id', '').strip()
    client_secret = request.form.get('zoom_client_secret', '').strip()

    if not (account_id and client_id and client_secret):
        return redirect(url_for('admin_panel'))

    # Test the credentials before saving
    token, error = get_access_token_from_credentials(account_id, client_id, client_secret)
    if not token:
        return render_template('admin.html', 
                             users=list_users(None), 
                             zoom_creds=ZOOM_CREDENTIALS,
                             error=f"Invalid Zoom credentials: {error}")

    # Update global credentials if valid
    ZOOM_CREDENTIALS.update({
        'account_id': account_id,
        'client_id': client_id,
        'client_secret': client_secret
    })
    # bump credential version so clients know credentials changed
    CRED_VERSION = str(int(time.time()))
    # clear any cached recordings and progress so users will re-fetch with new creds
    RECORDINGS.clear()
    PROGRESS.clear()

    return render_template('admin.html', 
                         users=list_users(None), 
                         zoom_creds=ZOOM_CREDENTIALS,
                         success="Zoom credentials updated successfully")

def sanitize_filename(filename):
    # Replace common problematic characters
    filename = re.sub(r'[<>:"/\\|?*\x00-\x1F]', "_", filename)
    # Replace multiple spaces/underscores with single underscore
    filename = re.sub(r'[\s_]+', "_", filename)
    # Replace square brackets and other problematic characters
    filename = re.sub(r'[\[\]]', "", filename)
    # Remove any leading/trailing periods or spaces
    filename = filename.strip(". ")
    # Replace colons in timestamps with underscore
    filename = re.sub(r'(\d{2}):(\d{2}):(\d{2})', r'\1_\2_\3', filename)
    # Limit length while preserving extension
    name, ext = os.path.splitext(filename)
    if len(name) > 150:
        name = name[:150]
    return name + ext

def create_meeting_folder(base_path, meeting_id, topic, start_time):
    # Handle meeting_id, ensure it's clean
    meeting_id = str(meeting_id).strip()
    # Sanitize topic
    safe_topic = sanitize_filename(topic or "NoTopic")
    
    # Take only the first 30 chars of the topic to keep folder name manageable
    if len(safe_topic) > 30:
        safe_topic = safe_topic[:27] + "..."
    
    # Create folder name with sanitized components
    folder_name = f"{meeting_id}_{safe_topic}"
    
    # Add date at the end if provided
    if start_time:
        folder_name += f"_{start_time[:10]}"
    
    # Sanitize the entire folder name
    folder_name = sanitize_filename(folder_name)
    
    # Windows has a 260 character path limit, ensure the full path stays well under that
    max_folder_name_length = 80  # More conservative limit for folder name
    if len(folder_name) > max_folder_name_length:
        # Keep meeting_id and end part, truncate middle
        parts = folder_name.split('_')
        if len(parts) >= 3:
            # Keep meeting ID and date, shorten middle part
            folder_name = f"{parts[0]}_{parts[1][:20]}..._{parts[-1]}"
    
    folder_path = os.path.join(base_path, folder_name)
    # Ensure base path exists first
    os.makedirs(base_path, exist_ok=True)
    # Then create the meeting folder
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

def fetch_recordings_for_account(access_token, date_from, date_to, max_users_page=300):
    """
    Returns list of recording-files (flattened), each item is a dict with
    keys: meeting_id, topic, start_time, file_type, file_size, download_url, owner_email, owner_id
    """
    headers = {"Authorization": f"Bearer {access_token}"}
    all_files = []
    users_url = f"{BASE_URL}users"
    users_resp = requests.get(users_url, headers=headers, params={"page_size": max_users_page}, timeout=30)
    if users_resp.status_code != 200:
        raise Exception(f"Failed to list users: {users_resp.status_code} {users_resp.text}")

    users = users_resp.json().get("users", [])
    for u in users:
        uid = u.get("id")
        email = u.get("email")
        rec_url = f"{BASE_URL}users/{uid}/recordings"
        params = {"from": date_from, "to": date_to, "page_size": 50}
        resp = requests.get(rec_url, headers=headers, params=params, timeout=30)
        if resp.status_code != 200:
            # skip user but keep going
            continue
        meetings = resp.json().get("meetings", [])
        for m in meetings:
            meeting_id = m.get("id")
            topic = m.get("topic")
            start_time = m.get("start_time")
            for rf in m.get("recording_files", []):
                file_type = rf.get("file_type")
                fsize = int(rf.get("file_size", 0) or 0)
                durl = rf.get("download_url")
                # prefer Authorization header when downloading later
                entry = {
                    "meeting_id": meeting_id,
                    "topic": topic,
                    "start_time": start_time,
                    "file_type": file_type,
                    "file_size": fsize,
                    "download_url": durl,
                    "owner_email": email,
                    "owner_id": uid
                }
                all_files.append(entry)
    return all_files

def download_stream_to_path(download_url, access_token, dest_path, expected_size=0, cancel_event=None, progress_callback=None, max_retries=3):
    headers = {"Authorization": f"Bearer {access_token}"}
    attempt = 0
    while attempt < max_retries:
        try:
            with requests.get(download_url, headers=headers, stream=True, timeout=60) as r:
                if r.status_code != 200:
                    raise Exception(f"HTTP {r.status_code}")
                downloaded = 0
                tmp_path = dest_path + ".part"
                with open(tmp_path, "wb") as f:
                    for chunk in r.iter_content(chunk_size=8192):
                        if cancel_event and cancel_event.is_set():
                            try:
                                f.close()
                                if os.path.exists(tmp_path):
                                    os.remove(tmp_path)
                            except:
                                pass
                            return False, "canceled"
                        if chunk:
                            f.write(chunk)
                            downloaded += len(chunk)
                            if progress_callback:
                                progress_callback(downloaded, expected_size)
                os.replace(tmp_path, dest_path)
                # optional size check
                if expected_size and os.path.getsize(dest_path) < expected_size:
                    raise Exception("Incomplete file")
                return True, "ok"
        except Exception as e:
            attempt += 1
            time.sleep(1)
            if attempt >= max_retries:
                return False, str(e)
    return False, "failed after retries"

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
        # Application auth: check username+password against local user DB
        username = request.form.get("username", "").strip()
        password = request.form.get("password", "").strip()
        if not (username and password):
            err = "Enter username and password"
        else:
            row = get_user(username)
            if not row:
                err = "Invalid username or password"
            else:
                if not check_password_hash(row['password_hash'], password):
                    err = "Invalid username or password"
                else:
                    if not row['is_verified']:
                        err = "Waiting for admin to verify."
                    else:
                        # good to go: create session and fetch Zoom token using server creds
                        # Try to get an access token using server credentials.
                        # Do NOT block login if token fetch fails — user should be able to login
                        # even when server Zoom credentials are invalid. Store the server
                        # credential values in the session so future fetch attempts can
                        # refresh tokens using them.
                        token, extra = get_access_token_from_credentials(
                            ZOOM_CREDENTIALS.get('account_id'),
                            ZOOM_CREDENTIALS.get('client_id'),
                            ZOOM_CREDENTIALS.get('client_secret'))
                        uid = str(uuid.uuid4())
                        session["uid"] = uid
                        session["username"] = username
                        session["is_admin"] = bool(row['is_admin'])
                        # store server creds in session for later refresh attempts
                        session["ACCOUNT_ID"] = ZOOM_CREDENTIALS.get('account_id')
                        session["CLIENT_ID"] = ZOOM_CREDENTIALS.get('client_id')
                        session["CLIENT_SECRET"] = ZOOM_CREDENTIALS.get('client_secret')
                        if token:
                            session["access_token"] = token
                        else:
                            # no token now; leave access_token absent — fetch endpoints will try to refresh
                            session.pop("access_token", None)
                        # record credential version in session so we can detect changes
                        session["cred_version"] = CRED_VERSION
                        RECORDINGS[uid] = []
                        PROGRESS[uid] = {"status": "idle", "total": 0, "completed": 0, "current": "", "failed": []}
                        # allow login even if token fetch failed; surface a message instead
                        if not token:
                            err = f"Warning: Zoom token unavailable: {extra}"
                        return redirect(url_for("index"))
    return render_template("login.html", error=err)

@app.route("/logout")
def logout():
    uid = session.get("uid")
    if uid:
        RECORDINGS.pop(uid, None)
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
    # If server credentials changed since this session, refresh access token and clear recordings
    if session.get('cred_version') != CRED_VERSION:
        try:
            token, extra = get_access_token_from_credentials(ZOOM_CREDENTIALS['account_id'], ZOOM_CREDENTIALS['client_id'], ZOOM_CREDENTIALS['client_secret'])
            if token:
                session['access_token'] = token
                session['cred_version'] = CRED_VERSION
                # clear any per-user cached recordings so client will re-fetch
                RECORDINGS.pop(uid, None)
        except Exception:
            pass

    access_token = session.get("access_token")
    if not access_token:
        # try refresh once
        account_id = session.get("ACCOUNT_ID")
        client_id = session.get("CLIENT_ID")
        client_secret = session.get("CLIENT_SECRET")
        token, extra = get_access_token_from_credentials(account_id, client_id, client_secret)
        if not token:
            return jsonify({"ok": False, "error": "Failed to get access token: " + str(extra)}), 400
        session["access_token"] = token
        session["cred_version"] = CRED_VERSION
        access_token = token

    # Attempt fetch; if token expired (401), refresh once and retry
    try:
        files = fetch_recordings_for_account(access_token, date_from, date_to)
    except Exception as e:
        errstr = str(e)
        # If Zoom reports expired/unauthorized, refresh server-side token and retry once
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

    # build keys and store in global
    # Optimize payload: include only essential fields for list view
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
            # Omit owner_email and owner_id from list to reduce payload size
        })
    RECORDINGS[uid] = flattened
    PROGRESS[uid] = {"status": "idle", "total": 0, "completed": 0, "current": "", "failed": []}
    return jsonify({"ok": True, "count": len(flattened), "files": flattened})

# Open a native folder chooser (server side) and return chosen folder.
@app.route('/api/file', methods=['GET'])
@login_required
def api_file():
    """Proxy a single recording file for download to the client.
    Client should call /api/file?key=... and this will stream bytes from Zoom using
    the server-side access token so the browser can save to local disk.
    """
    key = request.args.get('key')
    if not key:
        return jsonify({'ok': False, 'error': 'Missing key'}), 400
    uid = session.get('uid')
    available = {r['key']: r for r in RECORDINGS.get(uid, [])}
    item = available.get(key)
    if not item:
        return jsonify({'ok': False, 'error': 'File not found'}), 404

    access_token = session.get('access_token')
    # If server credentials changed since this session, refresh access token and clear recordings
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
        # try refresh once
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
        resp = requests.get(item['download_url'], headers=headers, stream=True, timeout=60)
    except Exception as e:
        return jsonify({'ok': False, 'error': str(e)}), 502
    # If token expired (401), try refresh once and retry
    if resp.status_code == 401:
        try:
            token, extra = get_access_token_from_credentials(ZOOM_CREDENTIALS['account_id'], ZOOM_CREDENTIALS['client_id'], ZOOM_CREDENTIALS['client_secret'])
            if token:
                session['access_token'] = token
                headers = {'Authorization': f'Bearer {token}'}
                resp = requests.get(item['download_url'], headers=headers, stream=True, timeout=60)
        except Exception:
            pass

    if resp.status_code != 200:
        return jsonify({'ok': False, 'error': f'Failed to fetch file: {resp.status_code}'}), 502

    # build a filename in the format: ID_topic_date_filetype
    meeting_id = str(item.get('meeting_id') or 'unknown')
    topic = (item.get('topic') or 'NoTopic')
    # shorten topic only to keep names manageable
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
    # Ensure Content-Disposition filename is not excessively long for clients
    name, ext2 = os.path.splitext(filename)
    if len(name) > 100:
        name = name[:97] + '...'
    filename = name + ext2

    from flask import Response, stream_with_context

    # Build a Content-Disposition header that is safe for non-Latin-1 filenames.
    # Some servers/WSGI layers try to encode headers using latin-1 which fails
    # for characters like an en-dash. Use RFC5987 `filename*` with UTF-8 percent-encoding
    # and provide an ASCII fallback `filename` by replacing non-ascii characters.
    try:
        from urllib.parse import quote
    except Exception:
        from urllib import quote

    def build_content_disposition(fname):
        # ASCII fallback: replace non-ascii with underscore
        ascii_fallback = ''.join((ch if ord(ch) < 128 else '_') for ch in fname)
        # RFC5987 encoded filename
        try:
            encoded = quote(fname, safe='')
        except Exception:
            # fallback to simple percent-encoding of utf-8 bytes
            encoded = quote(fname.encode('utf-8'))
        return f"attachment; filename=\"{ascii_fallback}\"; filename*=UTF-8''{encoded}"

    def generate():
        downloaded = 0
        try:
            for chunk in resp.iter_content(chunk_size=8192):
                if chunk:
                    downloaded += len(chunk)
                    yield chunk
        finally:
            try:
                resp.close()
                if downloaded > 0:  # Only record if some data was downloaded
                    username = session.get('username')
                    record_download(username, item['meeting_id'], item['topic'], 
                                  item['file_type'], item['file_size'], item.get('start_time',''))
            except:
                pass

    cd_header = build_content_disposition(filename)
    return Response(stream_with_context(generate()),
                    content_type=resp.headers.get('Content-Type', 'application/octet-stream'),
                    headers={"Content-Disposition": cd_header})


@app.route('/api/delete_meeting', methods=['POST'])
@login_required
def api_delete_meeting():
    """Delete all recordings for the specified meeting id from Zoom storage.
    Expects JSON: { meeting_id: "12345" }
    Requires that the meeting id corresponds to a meeting that was downloaded and marked for deletion.
    """
    data = request.json or {}
    meeting_id = data.get('meeting_id')
    selected_keys = data.get('selected_keys') or []
    if not meeting_id:
        return jsonify({'ok': False, 'error': 'Missing meeting_id'}), 400

    # Verify that the user selected ALL files for this meeting before deleting
    uid = session.get('uid')
    if not uid:
        return jsonify({'ok': False, 'error': 'Not logged in'}), 401
    user_recordings = RECORDINGS.get(uid, [])
    meeting_keys = {r['key'] for r in user_recordings if r.get('meeting_id') == meeting_id}
    if not meeting_keys:
        return jsonify({'ok': False, 'error': 'No recordings found for this meeting in your session'}), 400
    # ensure selected_keys covers all meeting_keys
    if set(selected_keys) != meeting_keys:
        return jsonify({'ok': False, 'error': 'Deletion requires selecting all files for the meeting'}), 400

    # Use server credentials to delete
    token = session.get('access_token')
    if not token:
        # try refresh once using server credentials
        try:
            token, extra = get_access_token_from_credentials(ZOOM_CREDENTIALS['account_id'], ZOOM_CREDENTIALS['client_id'], ZOOM_CREDENTIALS['client_secret'])
            if token:
                session['access_token'] = token
            else:
                return jsonify({'ok': False, 'error': 'Failed to obtain access token: ' + str(extra)}), 400
        except Exception as e:
            return jsonify({'ok': False, 'error': str(e)}), 500

    headers = {'Authorization': f'Bearer {session.get("access_token")}', 'Content-Type': 'application/json'}
    url = f"{BASE_URL}meetings/{meeting_id}/recordings"
    try:
        resp = requests.delete(url, headers=headers, timeout=30)
    except Exception as e:
        return jsonify({'ok': False, 'error': str(e)}), 502
    if resp.status_code in (204, 200):
        return jsonify({'ok': True})
    return jsonify({'ok': False, 'error': f'{resp.status_code} {resp.text}'}), 400


@app.route('/api/my_downloads', methods=['GET'])
@login_required
def api_my_downloads():
    """Return a list of keys representing files the current user has previously downloaded.
    Keys are constructed the same way as /api/fetch (meeting_id_topic_start_time_file_type)
    """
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
    if not keys:
        return jsonify({"ok": False, "error": "No files selected"}), 400
    if not folder:
        return jsonify({"ok": False, "error": "No target folder specified"}), 400
    # prepare list of items from RECORDINGS
    available = {r["key"]: r for r in RECORDINGS.get(uid, [])}
    to_download = []
    for k in keys:
        if k in available:
            to_download.append(available[k])
    if not to_download:
        return jsonify({"ok": False, "error": "No matching files found"}), 400

    # cancel flag and progress reset
    cancel_event = threading.Event()
    PROGRESS[uid] = {"status": "running", "total": len(to_download), "completed": 0, "current": "", "failed": [], "percent": 0}
    # store cancel_event in PROGRESS so cancel endpoint can set it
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
            # Create filename as ID_topic_date_filetype (shorten topic only)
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
            # Ensure we don't overwrite an existing file with the same name.
            # If a file exists, append a numeric suffix before the extension.
            base, ext = os.path.splitext(dest_path)
            idx = 1
            while os.path.exists(dest_path):
                dest_path = f"{base}_{idx}{ext}"
                idx += 1
            PROGRESS[uid_local]["current"] = fname
            def progress_cb(downloaded, total):
                try:
                    if total:
                        pct = int((downloaded/total)*100)
                    else:
                        pct = 0
                    PROGRESS[uid_local]["percent"] = pct
                except:
                    PROGRESS[uid_local]["percent"] = 0
            success, msg = download_stream_to_path(item["download_url"], access_token, dest_path, expected_size=fsize, cancel_event=PROGRESS[uid_local]["cancel_event"], progress_callback=progress_cb)
            # If we got an auth error (401) from Zoom, refresh token and retry once
            if not success and isinstance(msg, str) and ('401' in msg or 'Unauthorized' in msg or 'HTTP 401' in msg):
                try:
                    new_token, extra = get_access_token_from_credentials(ZOOM_CREDENTIALS['account_id'], ZOOM_CREDENTIALS['client_id'], ZOOM_CREDENTIALS['client_secret'])
                    if new_token:
                        access_token = new_token
                        try:
                            session['access_token'] = new_token
                        except Exception:
                            pass
                        # retry download once with refreshed token
                        success, msg = download_stream_to_path(item["download_url"], access_token, dest_path, expected_size=fsize, cancel_event=PROGRESS[uid_local]["cancel_event"], progress_callback=progress_cb)
                except Exception:
                    pass
            if success:
                # Record successful download in history (include meeting start time)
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
    # remove objects not JSON serializable (like Event)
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
    # For demo, recent login activity is just current login time
    # Show time in GMT+8 (Bali)
    bali_time = datetime.utcnow() + timedelta(hours=8)
    recent_login = bali_time.strftime('%Y-%m-%d %H:%M:%S GMT+8')
    # Get download history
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
    # Prevent admin from deleting their own account
    user = get_user(username)
    if user and not user.get('is_admin'):
        delete_user(username)
        session.clear()
        return redirect(url_for('login'))
    # If admin, show error
    recent_login = datetime.utcnow().strftime('%Y-%m-%d %H:%M:%S UTC')
    return render_template('account.html', username=username, user=user, recent_login=recent_login, error="Admin accounts cannot be deleted.")

# Run server
# if __name__ == "__main__":
#     # dev server
#     app.run(debug=True, threaded=True)

if __name__ == "__main__":
    app.run(
        host="0.0.0.0",
        port=5000,
        debug=True,
        threaded=True,
        ssl_context="adhoc"
    )


