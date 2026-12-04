"""Tạm nghỉ khi YouTube chặn bot, và nhớ video đã biết để không hỏi lại YouTube."""
import sqlite3
import threading
import time
from contextlib import closing
from pathlib import Path

from backend.config import DATA_DIR

COOLDOWN_SECONDS = 3600      # nghỉ 1 giờ sau khi bị chặn
GEO_TTL_SECONDS = 24 * 3600  # sau 24 giờ thử lại video bị chặn vùng

_DB_PATH = Path(DATA_DIR) / "yt_guard.db"
_lock = threading.Lock()
_blocked = {}                # {ip_key: (until, cookie_fingerprint)}
_schema_ready = False


class YouTubeCooldown(Exception):
    pass


def check_blocked(ip_key, cookie_fp=None):
    now = time.time()
    with _lock:
        until, blocked_fp = _blocked.get(ip_key, (0, None))
        # Cookie đăng nhập mới -> bỏ tạm nghỉ
        if cookie_fp and cookie_fp != blocked_fp:
            _blocked.pop(ip_key, None)
            return
        left = until - now
        if left <= 0 and ip_key in _blocked:
            _blocked.pop(ip_key, None)
    if left > 0:
        raise YouTubeCooldown(f"Đang tạm nghỉ do YouTube chặn bot, còn {int(left // 60) + 1} phút")


def mark_blocked(ip_key, cookie_fp=None):
    """Trả về True nếu đây là lúc bắt đầu một đợt tạm nghỉ mới (để ghi log một lần)."""
    now = time.time()
    with _lock:
        started = _blocked.get(ip_key, (0, None))[0] <= now
        _blocked[ip_key] = (now + COOLDOWN_SECONDS, cookie_fp)
    return started


def clear_blocked(ip_key=None):
    with _lock:
        if ip_key is None:
            _blocked.clear()
        else:
            _blocked.pop(ip_key, None)


def _connect():
    global _schema_ready
    with _lock:
        if not _schema_ready:
            _DB_PATH.parent.mkdir(parents=True, exist_ok=True)
            with closing(sqlite3.connect(_DB_PATH, timeout=30)) as conn:
                conn.execute("PRAGMA journal_mode=WAL")
                with conn:
                    conn.execute("CREATE TABLE IF NOT EXISTS duration (id TEXT PRIMARY KEY, seconds REAL)")
                    conn.execute("CREATE TABLE IF NOT EXISTS geo (id TEXT, ip_key TEXT, at REAL, PRIMARY KEY (id, ip_key))")
            _schema_ready = True
    return sqlite3.connect(_DB_PATH, timeout=30)


def remember_duration(video_id, seconds):
    if video_id and seconds:
        with closing(_connect()) as conn, conn:
            conn.execute("INSERT OR REPLACE INTO duration VALUES (?, ?)", (video_id, seconds))


def get_duration(video_id):
    with closing(_connect()) as conn:
        row = conn.execute("SELECT seconds FROM duration WHERE id = ?", (video_id,)).fetchone()
    return row[0] if row else None


def remember_geo(video_id, ip_key):
    if video_id:
        with closing(_connect()) as conn, conn:
            conn.execute("INSERT OR REPLACE INTO geo VALUES (?, ?, ?)", (video_id, ip_key, time.time()))


def is_geo_blocked(video_id, ip_key):
    with closing(_connect()) as conn:
        row = conn.execute("SELECT at FROM geo WHERE id = ? AND ip_key = ?", (video_id, ip_key)).fetchone()
    return bool(row) and time.time() - row[0] < GEO_TTL_SECONDS