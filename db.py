import os
import sqlite3
from datetime import datetime
from werkzeug.security import generate_password_hash

DB_PATH = os.path.join(os.getcwd(), "users.db")


def get_db_conn():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def recreate_database():
    """Recreate the database with proper schema. Only use this if database is corrupted."""
    # Backup the old database first
    if os.path.exists(DB_PATH):
        backup_path = DB_PATH + '.backup'
        try:
            os.rename(DB_PATH, backup_path)
        except:
            pass  # If backup fails, proceed anyway
    
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    
    # Create users table
    cur.execute('''CREATE TABLE IF NOT EXISTS users (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        username TEXT UNIQUE NOT NULL,
        password_hash TEXT NOT NULL,
        is_verified INTEGER NOT NULL DEFAULT 0,
        is_admin INTEGER NOT NULL DEFAULT 0,
        created_at TEXT NOT NULL
    )''')
    
    # Create download_history table
    cur.execute('''CREATE TABLE IF NOT EXISTS download_history (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        username TEXT NOT NULL,
        meeting_id TEXT NOT NULL,
        topic TEXT NOT NULL,
        start_time TEXT,
        file_type TEXT NOT NULL,
        file_type_code TEXT NOT NULL,
        file_size INTEGER NOT NULL,
        downloaded_at TEXT NOT NULL,
        FOREIGN KEY (username) REFERENCES users(username)
    )''')
    
    # Re-create the default admin user if it doesn't exist
    cur.execute('SELECT * FROM users WHERE username = ?', ("nusadua.office",))
    if not cur.fetchone():
        pwd_hash = generate_password_hash("Itdc@2025")
        cur.execute('INSERT INTO users (username, password_hash, is_verified, is_admin, created_at) VALUES (?,?,?,?,?)',
                    ("nusadua.office", pwd_hash, 1, 1, datetime.utcnow().isoformat()))
    
    conn.commit()
    conn.close()


def init_db():
    """Initialize database tables if they don't exist."""
    conn = get_db_conn()
    cur = conn.cursor()
    
    # Create users table
    cur.execute('''CREATE TABLE IF NOT EXISTS users (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        username TEXT UNIQUE NOT NULL,
        password_hash TEXT NOT NULL,
        is_verified INTEGER NOT NULL DEFAULT 0,
        is_admin INTEGER NOT NULL DEFAULT 0,
        created_at TEXT NOT NULL
    )''')
    
    # Create download_history table
    cur.execute('''CREATE TABLE IF NOT EXISTS download_history (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        username TEXT NOT NULL,
        meeting_id TEXT NOT NULL,
        topic TEXT NOT NULL,
        start_time TEXT,
        file_type TEXT NOT NULL,
        file_type_code TEXT NOT NULL,
        file_size INTEGER NOT NULL,
        downloaded_at TEXT NOT NULL,
        FOREIGN KEY (username) REFERENCES users(username)
    )''')
    conn.commit()
    # Migration: add start_time column if missing (for older DBs)
    try:
        cur.execute("PRAGMA table_info(download_history)")
        cols = [r[1] for r in cur.fetchall()]
        if 'start_time' not in cols:
            cur.execute('ALTER TABLE download_history ADD COLUMN start_time TEXT')
            conn.commit()
    except Exception:
        pass
    # ensure initial admin exists
    cur.execute('SELECT * FROM users WHERE username = ?', ("nusadua.office",))
    if not cur.fetchone():
        pwd_hash = generate_password_hash("Itdc@2025")
        cur.execute('INSERT INTO users (username, password_hash, is_verified, is_admin, created_at) VALUES (?,?,?,?,?)',
                    ("nusadua.office", pwd_hash, 1, 1, datetime.utcnow().isoformat()))
        conn.commit()
    conn.close()


def create_user(username: str, password: str, is_verified: bool = False, is_admin: bool = False) -> bool:
    conn = get_db_conn()
    cur = conn.cursor()
    try:
        pwd_hash = generate_password_hash(password)
        cur.execute('INSERT INTO users (username, password_hash, is_verified, is_admin, created_at) VALUES (?,?,?,?,?)',
                    (username, pwd_hash, int(is_verified), int(is_admin), datetime.utcnow().isoformat()))
        conn.commit()
        return True
    except sqlite3.IntegrityError:
        return False
    finally:
        conn.close()


def get_user(username: str):
    conn = get_db_conn()
    cur = conn.cursor()
    cur.execute('SELECT username, password_hash, is_verified, is_admin, created_at FROM users WHERE username = ?', (username,))
    row = cur.fetchone()
    conn.close()
    if not row:
        return None
    return dict(row)


def list_users(q: str = None):
    conn = get_db_conn()
    cur = conn.cursor()
    if q:
        cur.execute("SELECT username, is_verified, is_admin, created_at FROM users WHERE username LIKE ? ORDER BY created_at DESC", ('%'+q+'%',))
    else:
        cur.execute("SELECT username, is_verified, is_admin, created_at FROM users ORDER BY created_at DESC")
    rows = [dict(r) for r in cur.fetchall()]
    conn.close()
    return rows


def verify_user(username: str):
    conn = get_db_conn()
    cur = conn.cursor()
    cur.execute('UPDATE users SET is_verified = 1 WHERE username = ?', (username,))
    conn.commit()
    conn.close()


def change_password(username: str, new_password: str):
    conn = get_db_conn()
    cur = conn.cursor()
    pwd_hash = generate_password_hash(new_password)
    cur.execute('UPDATE users SET password_hash = ? WHERE username = ?', (pwd_hash, username))
    conn.commit()
    conn.close()


def delete_user(username: str):
    conn = get_db_conn()
    cur = conn.cursor()
    # Delete user's download history first due to foreign key constraint
    cur.execute('DELETE FROM download_history WHERE username = ?', (username,))
    cur.execute('DELETE FROM users WHERE username = ?', (username,))
    conn.commit()
    conn.close()

def get_file_type_code(file_type: str, meeting_id: str) -> str:
    """Generate a unique code for file types. Format: XX where:
    First digit: file type (01=mp4, 02=transcript, 03=m4a, 04=chat, etc)
    Second digit: occurrence number (0-9 for duplicates)"""
    conn = get_db_conn()
    cur = conn.cursor()
    
    # Map file types to base codes
    type_codes = {
        'mp4': '0',
        'transcript': '1',
        'm4a': '2',
        'chat': '3',
        'cc': '4',
        'timeline': '5'
    }
    
    base_code = type_codes.get(file_type.lower(), '9')  # 9 for unknown types
    
    # Count existing files of this type for this meeting
    cur.execute('''
        SELECT COUNT(*) FROM download_history 
        WHERE meeting_id = ? AND file_type = ?
    ''', (meeting_id, file_type))
    count = cur.fetchone()[0]
    conn.close()
    
    return f"{base_code}{count}"

def record_download(username: str, meeting_id: str, topic: str, file_type: str, file_size: int, start_time: str = ''):
    # Create a new connection for thread safety
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    
    try:
        # Get type code - we need to do this in the same connection
        cur.execute('''
            SELECT COUNT(*) FROM download_history 
            WHERE meeting_id = ? AND file_type = ?
        ''', (meeting_id, file_type))
        count = cur.fetchone()[0]
        
        # Map file types to base codes
        type_codes = {
            'mp4': '0',
            'transcript': '1',
            'm4a': '2',
            'chat': '3',
            'cc': '4',
            'timeline': '5'
        }
        base_code = type_codes.get(file_type.lower(), '9')
        type_code = f"{base_code}{count}"
        
        # Insert the record (include meeting start_time if provided)
        cur.execute('''
            INSERT INTO download_history 
            (username, meeting_id, topic, start_time, file_type, file_type_code, file_size, downloaded_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        ''', (username, meeting_id, topic, start_time, file_type, type_code, 
              file_size, datetime.utcnow().isoformat()))
        conn.commit()
    except Exception as e:
        print(f"Error recording download: {e}")
        conn.rollback()
    finally:
        conn.close()

def get_user_downloads(username: str, limit: int = 100):
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row  # This allows us to get results as dictionaries
    cur = conn.cursor()
    try:
        cur.execute('''
            SELECT * FROM download_history 
            WHERE username = ? 
            ORDER BY downloaded_at DESC
            LIMIT ?
        ''', (username, limit))
        downloads = [dict(row) for row in cur.fetchall()]
        return downloads
    except Exception as e:
        print(f"Error getting downloads: {e}")
        return []
    finally:
        conn.close()


def clear_user_downloads(username: str) -> int:
    """Delete all download_history rows for the given username. Returns number of rows deleted."""
    conn = get_db_conn()
    cur = conn.cursor()
    cur.execute('SELECT COUNT(*) AS c FROM download_history WHERE username = ?', (username,))
    row = cur.fetchone()
    before = int(row['c']) if row and row['c'] is not None else 0
    # Actually perform delete
    cur.execute('DELETE FROM download_history WHERE username = ?', (username,))
    conn.commit()
    deleted = before
    conn.close()
    return deleted

