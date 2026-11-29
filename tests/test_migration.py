"""Перевод базы версии 1 (до кабинета поставщика) на версию 2 без потери данных."""
import sqlite3

from app.auth import hash_password
from app.db import SCHEMA_VERSION, Database

V1_SCHEMA = """
CREATE TABLE users (id INTEGER PRIMARY KEY AUTOINCREMENT, email TEXT NOT NULL UNIQUE COLLATE NOCASE,
    name TEXT NOT NULL DEFAULT '', password_hash TEXT NOT NULL, is_active INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL);
CREATE TABLE sessions (token_hash TEXT PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    created_at TEXT NOT NULL, expires_at REAL NOT NULL);
CREATE TABLE requests (id INTEGER PRIMARY KEY AUTOINCREMENT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
    mode TEXT NOT NULL CHECK (mode IN ('implementation', 'new_solution')),
    status TEXT NOT NULL DEFAULT 'new' CHECK (status IN ('new', 'review', 'approved', 'rejected')),
    url TEXT NOT NULL, product TEXT NOT NULL, vendor TEXT NOT NULL DEFAULT '', result TEXT NOT NULL DEFAULT '',
    ugt INTEGER, solution_id TEXT, solution_name TEXT, score REAL, new_solution TEXT, matches TEXT, duplicates TEXT,
    comment TEXT NOT NULL DEFAULT '', decided_by INTEGER REFERENCES users(id) ON DELETE SET NULL, decided_at TEXT);
CREATE TABLE request_events (id INTEGER PRIMARY KEY AUTOINCREMENT,
    request_id INTEGER NOT NULL REFERENCES requests(id) ON DELETE CASCADE,
    user_id INTEGER REFERENCES users(id) ON DELETE SET NULL, action TEXT NOT NULL,
    details TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL);
"""


def test_v1_database_is_migrated(tmp_path):
    path = tmp_path / "old.db"
    conn = sqlite3.connect(path)
    conn.executescript(V1_SCHEMA)
    conn.execute("INSERT INTO users (email, password_hash, created_at) VALUES ('mod@priisk.pro', ?, 't')",
                 (hash_password("password123", iterations=1000),))
    conn.execute("""INSERT INTO requests (created_at, updated_at, mode, status, url, product, ugt,
                    solution_id, solution_name, comment, decided_by, decided_at)
                    VALUES ('t', 't', 'implementation', 'rejected', 'https://q.ru', 'Q', 8,
                    'qmonitoring-ai', 'ИИ-мониторинг', 'Вне профиля', 1, 't')""")
    conn.execute("INSERT INTO request_events (request_id, user_id, action, details, created_at) VALUES (1, 1, 'status', 'rejected', 't')")
    conn.commit()
    conn.close()

    db = Database(path)
    db.init()
    req = db.get_request(1)
    assert req["product"] == "Q" and req["status"] == "rejected"
    assert req["reply"] == "Вне профиля"              # бывший comment
    assert req["internal_note"] == "" and req["supplier_id"] is None
    assert db.get_user_by_email("mod@priisk.pro")["role"] == "moderator"
    assert [e["action"] for e in db.events(1)] == ["status"]   # история не потерялась

    # новый статус теперь разрешён схемой
    db.set_status(1, "withdrawn", "", None)
    assert db.get_request(1)["status"] == "withdrawn"

    db.init()   # повторный запуск ничего не ломает
    assert db.get_request(1)["product"] == "Q"
    with sqlite3.connect(path) as c:
        assert c.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
