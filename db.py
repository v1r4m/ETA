"""SQLite 영속 저장소 — 계정(users)과 기기 소유(devices)만 보관.

실시간 상태(트립/last_seen)는 trips.TripStore(인메모리)에 그대로 두고, 여기는
'누가 어떤 Traccar 기기를 소유하는가'만 다룬다. device_id는 전역 UNIQUE라서
한 기기는 한 계정에만 묶인다(남이 가로채지 못함).

스레드 안전: 호출마다 짧게 연결을 열고 닫는다(SocketIO threading 모드 대응).
"""
import os
import sqlite3
import time

from werkzeug.security import check_password_hash, generate_password_hash

DB_PATH = os.environ.get("DB_PATH", "eta.db")


def _conn():
    # 볼륨이 안 붙어 /data 가 없어도 기동은 되게 (단, 그땐 재배포 시 데이터 날아감)
    os.makedirs(os.path.dirname(DB_PATH) or ".", exist_ok=True)
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")   # 동시 읽기/쓰기 내성
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def init_db():
    with _conn() as c:
        c.executescript(
            """
            CREATE TABLE IF NOT EXISTS users(
                id            INTEGER PRIMARY KEY AUTOINCREMENT,
                username      TEXT UNIQUE NOT NULL,
                password_hash TEXT NOT NULL,
                created_at    REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS devices(
                id         INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id    INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                device_id  TEXT UNIQUE NOT NULL,   -- 전역 유일: 한 기기는 한 계정만
                label      TEXT,
                created_at REAL NOT NULL
            );
            """
        )


# ---- 계정 ------------------------------------------------------------------
class UsernameTaken(Exception):
    pass


def create_user(username, password):
    """성공 시 user id 반환. 아이디 중복이면 UsernameTaken."""
    try:
        with _conn() as c:
            cur = c.execute(
                "INSERT INTO users(username, password_hash, created_at) VALUES(?,?,?)",
                (username, generate_password_hash(password), time.time()))
            return cur.lastrowid
    except sqlite3.IntegrityError:
        raise UsernameTaken(username)


def verify_user(username, password):
    """자격증명 맞으면 user id, 아니면 None."""
    with _conn() as c:
        row = c.execute("SELECT id, password_hash FROM users WHERE username=?",
                        (username,)).fetchone()
    if row and check_password_hash(row["password_hash"], password):
        return row["id"]
    return None


# ---- 기기 ------------------------------------------------------------------
class DeviceTaken(Exception):
    pass


def list_devices(user_id):
    with _conn() as c:
        rows = c.execute(
            "SELECT device_id, label FROM devices WHERE user_id=? ORDER BY created_at",
            (user_id,)).fetchall()
    return [{"device_id": r["device_id"], "label": r["label"]} for r in rows]


def add_device(user_id, device_id, label=""):
    """이미 다른(또는 같은) 계정이 등록한 device_id면 DeviceTaken."""
    try:
        with _conn() as c:
            c.execute(
                "INSERT INTO devices(user_id, device_id, label, created_at) VALUES(?,?,?,?)",
                (user_id, device_id, label, time.time()))
    except sqlite3.IntegrityError:
        raise DeviceTaken(device_id)


def remove_device(user_id, device_id):
    with _conn() as c:
        c.execute("DELETE FROM devices WHERE user_id=? AND device_id=?",
                  (user_id, device_id))


def user_owns_device(user_id, device_id):
    with _conn() as c:
        row = c.execute(
            "SELECT 1 FROM devices WHERE user_id=? AND device_id=?",
            (user_id, device_id)).fetchone()
    return row is not None
