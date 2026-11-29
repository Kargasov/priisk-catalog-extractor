"""Работа с базой данных SQLite: заявки, история, пользователи (модераторы и поставщики), сессии.

SQLite — это один файл (по умолчанию data/priisk.db), отдельный сервер не нужен.
Модуль использует только стандартную библиотеку Python (sqlite3).
Каждая операция открывает своё соединение: так безопасно вызывать функции
из разных потоков FastAPI, а для SQLite это дёшево.
"""
import json
import sqlite3
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

STATUSES = ("new", "review", "approved", "rejected", "withdrawn")
MODES = ("implementation", "new_solution")
ROLES = ("moderator", "supplier")
SCHEMA_VERSION = 3   # 3: таблица email_codes (коды подтверждения почты)

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    email         TEXT NOT NULL UNIQUE COLLATE NOCASE,
    name          TEXT NOT NULL DEFAULT '',
    password_hash TEXT NOT NULL,
    role          TEXT NOT NULL DEFAULT 'moderator' CHECK (role IN ('moderator', 'supplier')),
    is_active     INTEGER NOT NULL DEFAULT 1,
    created_at    TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS sessions (
    token_hash TEXT PRIMARY KEY,               -- в базе только хеш токена, не сам токен
    user_id    INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    created_at TEXT NOT NULL,
    expires_at REAL NOT NULL                   -- unix-время окончания
);

CREATE TABLE IF NOT EXISTS requests (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at    TEXT NOT NULL,
    updated_at    TEXT NOT NULL,
    supplier_id   INTEGER REFERENCES users(id) ON DELETE SET NULL,   -- владелец заявки
    resubmit_of   INTEGER REFERENCES requests(id) ON DELETE SET NULL, -- повторная к отклонённой
    mode          TEXT NOT NULL CHECK (mode IN ('implementation', 'new_solution')),
    status        TEXT NOT NULL DEFAULT 'new'
                  CHECK (status IN ('new', 'review', 'approved', 'rejected', 'withdrawn')),
    url           TEXT NOT NULL,
    -- продукт поставщика (реализация)
    product       TEXT NOT NULL,
    vendor        TEXT NOT NULL DEFAULT '',
    result        TEXT NOT NULL DEFAULT '',
    ugt           INTEGER,
    -- куда добавить: решение каталога (mode = implementation) ...
    solution_id   TEXT,
    solution_name TEXT,
    score         REAL,
    -- ... или новое решение (mode = new_solution), поля в JSON
    new_solution  TEXT,
    matches       TEXT,                        -- JSON: найденные решения [{id, name, score}]
    duplicates    TEXT,                        -- JSON: возможные дубли
    reply         TEXT NOT NULL DEFAULT '',    -- ответ модератора, его видит поставщик
    internal_note TEXT NOT NULL DEFAULT '',    -- заметка для модераторов, поставщик не видит
    review_at     TEXT,                        -- когда взяли на проверку
    decided_by    INTEGER REFERENCES users(id) ON DELETE SET NULL,
    decided_at    TEXT
);
CREATE INDEX IF NOT EXISTS idx_requests_status ON requests(status, created_at);
CREATE INDEX IF NOT EXISTS idx_requests_supplier ON requests(supplier_id, created_at);

CREATE TABLE IF NOT EXISTS request_events (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    request_id INTEGER NOT NULL REFERENCES requests(id) ON DELETE CASCADE,
    user_id    INTEGER REFERENCES users(id) ON DELETE SET NULL,
    action     TEXT NOT NULL,                  -- created | edited | status | note (только для модераторов)
    details    TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_events_request ON request_events(request_id, id);

-- Одноразовые коды из письма: подтверждение почты при регистрации и смена пароля.
-- Пока почта не подтверждена, пользователя в users нет — данные ждут здесь.
CREATE TABLE IF NOT EXISTS email_codes (
    email         TEXT NOT NULL COLLATE NOCASE,
    purpose       TEXT NOT NULL CHECK (purpose IN ('register', 'reset')),
    code_hash     TEXT NOT NULL,               -- в базе только хеш кода
    password_hash TEXT,                        -- для регистрации: пароль, заданный в форме
    attempts      INTEGER NOT NULL DEFAULT 0,  -- неверные вводы; после лимита код сгорает
    sent_at       REAL NOT NULL,               -- когда отправлен (для паузы перед повтором)
    expires_at    REAL NOT NULL,
    PRIMARY KEY (email, purpose)
);
"""

# Колонки requests в новой схеме и откуда их брать из старой (версия 1)
_V1_TO_V2 = {
    "id": "id", "created_at": "created_at", "updated_at": "updated_at", "mode": "mode", "status": "status",
    "url": "url", "product": "product", "vendor": "vendor", "result": "result", "ugt": "ugt",
    "solution_id": "solution_id", "solution_name": "solution_name", "score": "score",
    "new_solution": "new_solution", "matches": "matches", "duplicates": "duplicates",
    "reply": "comment", "decided_by": "decided_by", "decided_at": "decided_at",
}

_JSON_FIELDS = ("new_solution", "matches", "duplicates")
# Названия полей для истории изменений
FIELD_NAMES = {"product": "название", "vendor": "компания", "result": "описание", "ugt": "УГТ",
               "solution_id": "решение каталога", "solution_name": "решение каталога",
               "new_solution": "новое решение", "mode": "вид заявки"}
# Поля заявки, которые модератор может править
EDITABLE = ("product", "vendor", "result", "ugt", "solution_id", "solution_name", "new_solution", "mode",
            "internal_note")


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _row(row: sqlite3.Row | None) -> dict | None:
    if row is None:
        return None
    data = dict(row)
    for key in _JSON_FIELDS:
        if key in data:
            data[key] = json.loads(data[key]) if data[key] else None
    return data


class Database:
    def __init__(self, path: str | Path):
        self.path = Path(path)

    @contextmanager
    def connect(self):
        conn = sqlite3.connect(self.path, timeout=10)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        # Встроенный LOWER() в SQLite понимает только латиницу — берём lower() из Python
        conn.create_function("py_lower", 1, lambda s: s.lower() if isinstance(s, str) else s,
                             deterministic=True)
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def init(self) -> None:
        """Создаёт таблицы. Базу старой версии переводит на новую схему без потери данных."""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as conn:
            conn.execute("PRAGMA journal_mode = WAL")  # чтение не блокирует запись
            tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
            version = conn.execute("PRAGMA user_version").fetchone()[0]
        if "requests" in tables and version < 2:
            self._migrate_v1_to_v2()
        with self.connect() as conn:
            conn.executescript(SCHEMA)
            conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")

    def _migrate_v1_to_v2(self) -> None:
        """Версия 1 → 2: роли пользователей, владелец заявки, ответ и заметка, статус «отозвана».

        SQLite не умеет менять CHECK у существующей таблицы, поэтому requests
        пересоздаётся по рекомендованной схеме: новая таблица → копия данных →
        удаление старой → переименование. Всё в одной транзакции.
        """
        conn = sqlite3.connect(self.path, timeout=10)
        try:
            conn.execute("PRAGMA foreign_keys = OFF")   # вне транзакции, иначе не действует
            conn.execute("BEGIN")
            user_cols = {r[1] for r in conn.execute("PRAGMA table_info(users)")}
            if "role" not in user_cols:
                conn.execute("ALTER TABLE users ADD COLUMN role TEXT NOT NULL DEFAULT 'moderator' "
                             "CHECK (role IN ('moderator', 'supplier'))")
            old_cols = {r[1] for r in conn.execute("PRAGMA table_info(requests)")}
            create = SCHEMA[SCHEMA.index("CREATE TABLE IF NOT EXISTS requests"):]
            create = create[:create.index(");") + 2].replace(
                "CREATE TABLE IF NOT EXISTS requests", "CREATE TABLE requests_v2")
            conn.execute(create)
            pairs = [(new, old) for new, old in _V1_TO_V2.items() if old in old_cols]
            conn.execute(f"INSERT INTO requests_v2 ({', '.join(n for n, _ in pairs)}) "
                         f"SELECT {', '.join(o for _, o in pairs)} FROM requests")
            conn.execute("DROP TABLE requests")
            conn.execute("ALTER TABLE requests_v2 RENAME TO requests")
            problems = conn.execute("PRAGMA foreign_key_check").fetchall()
            if problems:
                raise sqlite3.IntegrityError(f"Миграция нарушила внешние ключи: {problems[:3]}")
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
        finally:
            conn.execute("PRAGMA foreign_keys = ON")
            conn.close()

    # ------------------------------------------------------------ модераторы

    def create_user(self, email: str, password_hash: str, name: str = "", role: str = "moderator") -> int:
        if role not in ROLES:
            raise ValueError(f"Неизвестная роль: {role}")
        with self.connect() as conn:
            cur = conn.execute(
                "INSERT INTO users (email, name, password_hash, role, created_at) VALUES (?, ?, ?, ?, ?)",
                (email.strip(), name.strip(), password_hash, role, now_iso()),
            )
            return cur.lastrowid

    def set_password(self, email: str, password_hash: str) -> bool:
        with self.connect() as conn:
            cur = conn.execute("UPDATE users SET password_hash = ? WHERE email = ?", (password_hash, email))
            conn.execute("DELETE FROM sessions WHERE user_id IN (SELECT id FROM users WHERE email = ?)", (email,))
            return cur.rowcount > 0

    def set_active(self, email: str, active: bool) -> bool:
        with self.connect() as conn:
            cur = conn.execute("UPDATE users SET is_active = ? WHERE email = ?", (int(active), email))
            if not active:
                conn.execute("DELETE FROM sessions WHERE user_id IN (SELECT id FROM users WHERE email = ?)", (email,))
            return cur.rowcount > 0

    def get_user_by_email(self, email: str) -> dict | None:
        with self.connect() as conn:
            return _row(conn.execute("SELECT * FROM users WHERE email = ?", (email.strip(),)).fetchone())

    def list_users(self) -> list[dict]:
        with self.connect() as conn:
            rows = conn.execute("SELECT id, email, name, role, is_active, created_at FROM users ORDER BY id").fetchall()
            return [dict(r) for r in rows]

    def count_users(self, role: str = "moderator") -> int:
        with self.connect() as conn:
            return conn.execute("SELECT COUNT(*) FROM users WHERE role = ?", (role,)).fetchone()[0]

    # ------------------------------------------------------------ сессии

    def create_session(self, token_hash: str, user_id: int, ttl_sec: int) -> None:
        with self.connect() as conn:
            conn.execute("DELETE FROM sessions WHERE expires_at < ?", (time.time(),))  # чистим старые
            conn.execute(
                "INSERT INTO sessions (token_hash, user_id, created_at, expires_at) VALUES (?, ?, ?, ?)",
                (token_hash, user_id, now_iso(), time.time() + ttl_sec),
            )

    def session_user(self, token_hash: str) -> dict | None:
        with self.connect() as conn:
            row = conn.execute(
                """SELECT u.id, u.email, u.name, u.role FROM sessions s JOIN users u ON u.id = s.user_id
                   WHERE s.token_hash = ? AND s.expires_at > ? AND u.is_active = 1""",
                (token_hash, time.time()),
            ).fetchone()
            return dict(row) if row else None

    def delete_session(self, token_hash: str) -> None:
        with self.connect() as conn:
            conn.execute("DELETE FROM sessions WHERE token_hash = ?", (token_hash,))

    # ------------------------------------------------------------ коды из письма

    def save_code(self, email: str, purpose: str, code_hash: str, ttl_sec: int,
                  password_hash: str | None = None) -> None:
        """Новый код заменяет прежний для этой почты и цели."""
        now = time.time()
        with self.connect() as conn:
            # чистим давно устаревшие коды (сутки после срока), чтобы таблица не росла
            conn.execute("DELETE FROM email_codes WHERE expires_at < ?", (now - 86400,))
            conn.execute(
                """INSERT INTO email_codes (email, purpose, code_hash, password_hash, attempts, sent_at, expires_at)
                   VALUES (?, ?, ?, ?, 0, ?, ?)
                   ON CONFLICT(email, purpose) DO UPDATE SET code_hash = excluded.code_hash,
                       password_hash = COALESCE(excluded.password_hash, email_codes.password_hash),
                       attempts = 0, sent_at = excluded.sent_at, expires_at = excluded.expires_at""",
                (email, purpose, code_hash, password_hash, now, now + ttl_sec),
            )

    def get_code(self, email: str, purpose: str) -> dict | None:
        with self.connect() as conn:
            return _row(conn.execute("SELECT * FROM email_codes WHERE email = ? AND purpose = ?",
                                     (email, purpose)).fetchone())

    def code_failed(self, email: str, purpose: str) -> int:
        """Отметить неверный ввод. Возвращает число неверных попыток."""
        with self.connect() as conn:
            conn.execute("UPDATE email_codes SET attempts = attempts + 1 WHERE email = ? AND purpose = ?",
                         (email, purpose))
            row = conn.execute("SELECT attempts FROM email_codes WHERE email = ? AND purpose = ?",
                               (email, purpose)).fetchone()
            return row[0] if row else 0

    def expire_code(self, email: str, purpose: str) -> None:
        """Код сгорает, но данные регистрации остаются — можно запросить новый код."""
        with self.connect() as conn:
            conn.execute("UPDATE email_codes SET expires_at = ? WHERE email = ? AND purpose = ?",
                         (time.time() - 1, email, purpose))

    def delete_code(self, email: str, purpose: str) -> None:
        with self.connect() as conn:
            conn.execute("DELETE FROM email_codes WHERE email = ? AND purpose = ?", (email, purpose))

    # ------------------------------------------------------------ заявки

    def add_request(self, sub: dict, supplier_id: int | None = None, resubmit_of: int | None = None) -> int:
        """Сохраняет заявку из /submit. sub — тот же словарь, что уходит в письмо."""
        impl, sol = sub["implementation"], sub.get("solution") or {}
        is_impl = sub["mode"] == "implementation"
        ts = now_iso()
        with self.connect() as conn:
            cur = conn.execute(
                """INSERT INTO requests (created_at, updated_at, supplier_id, resubmit_of, mode, url, product,
                       vendor, result, ugt, solution_id, solution_name, score, new_solution, matches, duplicates)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (ts, ts, supplier_id, resubmit_of, sub["mode"], sub["url"], impl["name"], impl.get("vendor", ""),
                 impl.get("result", ""), impl.get("ugt"),
                 sol.get("id") if is_impl else None, sol.get("name") if is_impl else None,
                 sub.get("score"),
                 None if is_impl else json.dumps(sol, ensure_ascii=False),
                 json.dumps(sub.get("matches") or [], ensure_ascii=False),
                 json.dumps(sub.get("duplicates") or [], ensure_ascii=False)),
            )
            request_id = cur.lastrowid
            conn.execute(
                "INSERT INTO request_events (request_id, action, details, created_at) VALUES (?, 'created', ?, ?)",
                (request_id, f"Повторная к №{resubmit_of}" if resubmit_of else "Заявка от поставщика", ts),
            )
            return request_id

    def list_requests(self, status: str | None = None, query: str | None = None,
                      supplier_id: int | None = None) -> list[dict]:
        """Список заявок. С supplier_id — только заявки этого поставщика."""
        sql = """SELECT r.*, u.email AS supplier_email FROM requests r
                 LEFT JOIN users u ON u.id = r.supplier_id WHERE 1 = 1"""
        args: list = []
        if supplier_id is not None:
            sql += " AND r.supplier_id = ?"
            args.append(supplier_id)
        if status:
            sql += " AND r.status = ?"
            args.append(status)
        if query:
            like = "%" + query.strip().lower().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
            cols = ("r.product", "r.vendor", "r.solution_name", "r.new_solution", "u.email")
            sql += " AND (" + " OR ".join(f"py_lower({c}) LIKE ? ESCAPE '\\'" for c in cols) + ")"
            args += [like] * len(cols)
        sql += " ORDER BY r.created_at DESC, r.id DESC"
        with self.connect() as conn:
            return [_row(r) for r in conn.execute(sql, args).fetchall()]

    def counts(self, supplier_id: int | None = None) -> dict[str, int]:
        sql, args = "SELECT status, COUNT(*) FROM requests", []
        if supplier_id is not None:
            sql, args = sql + " WHERE supplier_id = ?", [supplier_id]
        with self.connect() as conn:
            rows = conn.execute(sql + " GROUP BY status", args).fetchall()
        result = {s: 0 for s in STATUSES}
        result.update({r[0]: r[1] for r in rows})
        return result

    def get_request(self, request_id: int) -> dict | None:
        with self.connect() as conn:
            row = conn.execute(
                """SELECT r.*, u.email AS decided_by_email, s.email AS supplier_email FROM requests r
                   LEFT JOIN users u ON u.id = r.decided_by
                   LEFT JOIN users s ON s.id = r.supplier_id WHERE r.id = ?""",
                (request_id,),
            ).fetchone()
            return _row(row)

    def update_request(self, request_id: int, fields: dict, user_id: int | None) -> bool:
        """Сохраняет правки модератора. В историю пишутся только реально изменённые поля."""
        current = self.get_request(request_id)
        if current is None:
            return False
        changes = {k: v for k, v in fields.items() if k in EDITABLE and current.get(k) != v}
        if not changes:
            return False
        names = sorted({FIELD_NAMES.get(k, k) for k in changes if k != "internal_note"})
        if changes.get("new_solution") is not None:
            changes["new_solution"] = json.dumps(changes["new_solution"], ensure_ascii=False)
        sets = ", ".join(f"{k} = ?" for k in changes)
        ts = now_iso()
        with self.connect() as conn:
            cur = conn.execute(f"UPDATE requests SET {sets}, updated_at = ? WHERE id = ?",
                               [*changes.values(), ts, request_id])
            if cur.rowcount and names:
                conn.execute(
                    "INSERT INTO request_events (request_id, user_id, action, details, created_at) VALUES (?, ?, 'edited', ?, ?)",
                    (request_id, user_id, "Изменено: " + ", ".join(names), ts),
                )
            if cur.rowcount and "internal_note" in changes:
                conn.execute(
                    "INSERT INTO request_events (request_id, user_id, action, details, created_at) VALUES (?, ?, 'note', ?, ?)",
                    (request_id, user_id, "Обновлена внутренняя заметка", ts),
                )
            return cur.rowcount > 0

    def set_status(self, request_id: int, status: str, reply: str, user_id: int | None) -> bool:
        """Меняет статус. reply — ответ модератора, его увидит поставщик."""
        if status not in STATUSES:
            raise ValueError(f"Неизвестный статус: {status}")
        ts = now_iso()
        decided = status in ("approved", "rejected")
        with self.connect() as conn:
            cur = conn.execute(
                """UPDATE requests SET status = ?, reply = ?, updated_at = ?,
                       review_at = CASE WHEN ? = 'review' THEN COALESCE(review_at, ?) ELSE review_at END,
                       decided_by = ?, decided_at = ? WHERE id = ?""",
                (status, reply, ts, status, ts, user_id if decided else None, ts if decided else None, request_id),
            )
            if cur.rowcount:
                conn.execute(
                    "INSERT INTO request_events (request_id, user_id, action, details, created_at) VALUES (?, ?, 'status', ?, ?)",
                    (request_id, user_id, status + (f": {reply}" if reply else ""), ts),
                )
            return cur.rowcount > 0

    def withdraw(self, request_id: int, supplier_id: int) -> bool:
        """Поставщик отзывает свою заявку. Только пока модератор её не взял (статус «новая»)."""
        ts = now_iso()
        with self.connect() as conn:
            cur = conn.execute(
                "UPDATE requests SET status = 'withdrawn', updated_at = ? WHERE id = ? AND supplier_id = ? AND status = 'new'",
                (ts, request_id, supplier_id),
            )
            if cur.rowcount:
                conn.execute(
                    "INSERT INTO request_events (request_id, user_id, action, details, created_at) VALUES (?, ?, 'status', 'withdrawn', ?)",
                    (request_id, supplier_id, ts),
                )
            return cur.rowcount > 0

    def approved_requests(self) -> list[dict]:
        with self.connect() as conn:
            rows = conn.execute("SELECT * FROM requests WHERE status = 'approved' ORDER BY decided_at, id").fetchall()
            return [_row(r) for r in rows]

    def events(self, request_id: int, public: bool = False) -> list[dict]:
        """История заявки. public=True — для поставщика: без внутренних заметок."""
        sql = """SELECT e.action, e.details, e.created_at, u.email AS user_email, u.role AS user_role
                 FROM request_events e LEFT JOIN users u ON u.id = e.user_id WHERE e.request_id = ?"""
        if public:
            sql += " AND e.action != 'note'"
        with self.connect() as conn:
            rows = conn.execute(sql + " ORDER BY e.id", (request_id,)).fetchall()
            return [dict(r) for r in rows]
