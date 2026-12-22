"""
auth.py — CHaRM-AI accounts: administrators, registered users and guests

Accounts are kept in a small SQLite database (user_data/users.db by default):
  - admin: works with the main document database. Admin accounts are created only from the
           command line (scripts/manage_users.py), never from the web page.
  - user:  signs up on the sign-in page with a username and password and keeps the account
           until they or an administrator delete it.
  - guest: one click, no password. The account is deleted GUEST_LIFETIME after it was
           created, or when the guest logs out.

The admins' chats are kept here too, so that an account shows the same chats on every device.

Passwords are stored only as salted scrypt hashes (werkzeug.security), never as text.
This module has no Flask code, so the command-line script uses it directly.
"""
import json
import os
import re
import secrets
import sqlite3
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Optional

from werkzeug.security import check_password_hash, generate_password_hash

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))  # project root

ACCOUNT_ROLES = ("admin", "user")   # roles that have a password

GUEST_LIFETIME = 24 * 3600          # seconds a guest account lives
SESSION_LIFETIME = {                 # seconds a sign-in lasts before the password is asked again
    "admin": 24 * 3600,
    "user":  30 * 24 * 3600,
    "guest": GUEST_LIFETIME,
}

USERNAME_RE = re.compile(r"^[A-Za-z0-9._-]{3,32}$")
BACKUP_DAYS = 14                    # how long the daily copies of the database are kept
CHAT_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
GUEST_PREFIX = "guest-"             # reserved for generated guest names
MIN_PASSWORD_LENGTH = 8
MAX_PASSWORD_LENGTH = 256

_SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id              TEXT PRIMARY KEY,
    username        TEXT NOT NULL UNIQUE COLLATE NOCASE,
    password_hash   TEXT,
    role            TEXT NOT NULL CHECK (role IN ('admin', 'user', 'guest')),
    created_at      REAL NOT NULL,
    expires_at      REAL,
    last_login_at   REAL,
    session_version INTEGER NOT NULL DEFAULT 1
);
CREATE INDEX IF NOT EXISTS users_expires_at ON users (expires_at);
CREATE TABLE IF NOT EXISTS chats (
    owner      TEXT NOT NULL,
    id         TEXT NOT NULL,
    title      TEXT NOT NULL,
    created_at REAL NOT NULL,
    archived   INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (owner, id)
);
CREATE TABLE IF NOT EXISTS chat_messages (
    number     INTEGER PRIMARY KEY,
    owner      TEXT NOT NULL,
    chat_id    TEXT NOT NULL,
    role       TEXT NOT NULL,
    content    TEXT NOT NULL,
    sources    TEXT NOT NULL,
    created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS chat_messages_chat ON chat_messages (owner, chat_id);
CREATE TABLE IF NOT EXISTS feedback (
    owner      TEXT NOT NULL,
    role       TEXT NOT NULL,
    question   TEXT NOT NULL,
    answer     TEXT NOT NULL,
    sources    TEXT NOT NULL,
    rating     TEXT NOT NULL CHECK (rating IN ('like', 'dislike')),
    created_at REAL NOT NULL,
    PRIMARY KEY (owner, question, answer)
);
CREATE TABLE IF NOT EXISTS settings (
    name  TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""

# password_hash is read only where the password is checked
_USER_COLUMNS = "id, username, role, created_at, expires_at, last_login_at, session_version"


def user_data_dir():
    """Folder for accounts and the session key; USER_DATA_DIR in .env moves it
    (a relative path is taken from the project root)."""
    path = os.getenv("USER_DATA_DIR")
    if not path:
        return os.path.join(BASE_DIR, "user_data")
    return path if os.path.isabs(path) else os.path.join(BASE_DIR, path)


def users_db_path():
    return os.path.join(user_data_dir(), "users.db")


class AuthError(ValueError):
    """A request that cannot be done. `code` is a stable key the web page translates."""

    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class User:
    id: str
    username: str
    role: str
    created_at: float
    expires_at: Optional[float]
    last_login_at: Optional[float]
    session_version: int

    @property
    def is_admin(self):
        return self.role == "admin"

    def is_expired(self, now):
        return self.expires_at is not None and now >= self.expires_at

    def public(self):
        """What the browser may know about the account."""
        return {"id": self.id, "username": self.username, "role": self.role, "expires_at": self.expires_at}


def validate_username(username):
    if not isinstance(username, str) or not USERNAME_RE.match(username):
        raise AuthError("invalid_username",
                        "Username must be 3-32 characters: letters, digits, '.', '_' or '-'.")
    if username.lower().startswith(GUEST_PREFIX):
        raise AuthError("reserved_username", f"Usernames starting with '{GUEST_PREFIX}' are reserved.")
    return username


def validate_password(password, username=None):
    if not isinstance(password, str) or len(password) < MIN_PASSWORD_LENGTH:
        raise AuthError("weak_password", f"Password must be at least {MIN_PASSWORD_LENGTH} characters.")
    if len(password) > MAX_PASSWORD_LENGTH:
        raise AuthError("password_too_long", f"Password must be at most {MAX_PASSWORD_LENGTH} characters.")
    if username and password.lower() == username.lower():
        raise AuthError("weak_password", "Password must not be the same as the username.")
    return password


_dummy_hash = None
_dummy_lock = threading.Lock()


def _dummy_password_check(password):
    """Takes as long as a real check, so response times do not reveal which usernames exist."""
    global _dummy_hash
    if _dummy_hash is None:
        with _dummy_lock:
            if _dummy_hash is None:
                _dummy_hash = generate_password_hash(secrets.token_hex(16))
    check_password_hash(_dummy_hash, password)


def _to_user(row):
    if row is None:
        return None
    return User(
        id=row["id"],
        username=row["username"],
        role=row["role"],
        created_at=row["created_at"],
        expires_at=row["expires_at"],
        last_login_at=row["last_login_at"],
        session_version=row["session_version"],
    )


class UserStore:
    """The account database. Nothing touches the disk until the first call."""

    def __init__(self, path, clock=time.time):
        self.path = path
        self.clock = clock
        self._ready = False
        self._init_lock = threading.Lock()

    @contextmanager
    def _db(self):
        """One connection per call (safe across the web server's threads); commits on success."""
        if not self._ready:
            with self._init_lock:
                if not self._ready:
                    os.makedirs(os.path.dirname(os.path.abspath(self.path)), exist_ok=True)
                    conn = sqlite3.connect(self.path, timeout=10)
                    try:
                        conn.executescript(_SCHEMA)
                    finally:
                        conn.close()
                    self._ready = True
        conn = sqlite3.connect(self.path, timeout=10)
        conn.row_factory = sqlite3.Row
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    def back_up(self):
        """Copies the database to backups/users-<date>.db next to it, once a day, and deletes copies older
        than BACKUP_DAYS. Returns the new copy's path, or None if today's copy already exists."""
        folder = os.path.join(os.path.dirname(os.path.abspath(self.path)), "backups")
        today = date.fromtimestamp(self.clock())
        path = os.path.join(folder, f"users-{today}.db")
        if os.path.exists(path):
            return None
        os.makedirs(folder, exist_ok=True)
        with self._db() as conn:
            copy = sqlite3.connect(path + ".tmp")
            try:
                conn.backup(copy)  # safe while the site is in use
            finally:
                copy.close()
        os.replace(path + ".tmp", path)  # a half-written copy never looks like a finished one
        oldest = f"users-{today - timedelta(days=BACKUP_DAYS)}.db"
        for name in os.listdir(folder):
            if re.fullmatch(r"users-\d{4}-\d\d-\d\d\.db", name) and name < oldest:
                os.remove(os.path.join(folder, name))
        return path

    # ── Reading ─────────────────────────────────────────────────────────────
    def get(self, user_id):
        if not isinstance(user_id, str):
            return None
        with self._db() as conn:
            row = conn.execute(f"SELECT {_USER_COLUMNS} FROM users WHERE id = ?", (user_id,)).fetchone()
        return _to_user(row)

    def get_by_username(self, username):
        if not isinstance(username, str):
            return None
        with self._db() as conn:
            row = conn.execute(f"SELECT {_USER_COLUMNS} FROM users WHERE username = ?", (username,)).fetchone()
        return _to_user(row)

    def list_users(self):
        with self._db() as conn:
            rows = conn.execute(
                f"SELECT {_USER_COLUMNS} FROM users "
                "ORDER BY CASE role WHEN 'admin' THEN 0 WHEN 'user' THEN 1 ELSE 2 END, username"
            ).fetchall()
        return [_to_user(row) for row in rows]

    def count_admins(self):
        with self._db() as conn:
            return conn.execute("SELECT COUNT(*) FROM users WHERE role = 'admin'").fetchone()[0]

    # ── Signing in ──────────────────────────────────────────────────────────
    def authenticate(self, username, password):
        """The account for this username and password, or None.

        Unknown usernames and wrong passwords get the same answer and take the same time.
        Guests have no password, so they can never sign in this way.
        """
        if not isinstance(username, str) or not isinstance(password, str) or len(password) > MAX_PASSWORD_LENGTH:
            return None
        with self._db() as conn:
            row = conn.execute(f"SELECT {_USER_COLUMNS}, password_hash FROM users WHERE username = ?",
                               (username,)).fetchone()
        if row is None or not row["password_hash"]:
            _dummy_password_check(password)
            return None
        if not check_password_hash(row["password_hash"], password):
            return None
        with self._db() as conn:
            conn.execute("UPDATE users SET last_login_at = ? WHERE id = ?", (self.clock(), row["id"]))
        return self.get(row["id"])

    # ── Creating ────────────────────────────────────────────────────────────
    def create_user(self, username, password, role="user"):
        if role not in ACCOUNT_ROLES:
            raise AuthError("invalid_role", "Role must be 'admin' or 'user'.")
        validate_username(username)
        validate_password(password, username)
        password_hash = generate_password_hash(password)  # slow on purpose, so outside the transaction
        user_id = secrets.token_hex(8)
        try:
            with self._db() as conn:
                conn.execute(
                    "INSERT INTO users (id, username, password_hash, role, created_at) VALUES (?, ?, ?, ?, ?)",
                    (user_id, username, password_hash, role, self.clock()),
                )
        except sqlite3.IntegrityError:
            raise AuthError("username_taken", "This username is already taken.") from None
        return self.get(user_id)

    def create_guest(self):
        now = self.clock()
        for _ in range(5):
            user_id = secrets.token_hex(8)
            username = GUEST_PREFIX + secrets.token_hex(3)
            try:
                with self._db() as conn:
                    conn.execute(
                        "INSERT INTO users (id, username, role, created_at, expires_at) VALUES (?, ?, 'guest', ?, ?)",
                        (user_id, username, now, now + GUEST_LIFETIME),
                    )
                return self.get(user_id)
            except sqlite3.IntegrityError:
                continue  # the random name is taken, try another one
        raise AuthError("guest_failed", "Could not start a guest session. Please try again.")

    # ── Changing ────────────────────────────────────────────────────────────
    def _require(self, username):
        user = self.get_by_username(username)
        if user is None:
            raise AuthError("unknown_user", f"There is no account named '{username}'.")
        return user

    def set_password(self, username, password):
        """Changes the password and signs the account out everywhere."""
        user = self._require(username)
        if user.role == "guest":
            raise AuthError("guest_account", "Guest accounts have no password.")
        validate_password(password, user.username)
        password_hash = generate_password_hash(password)
        with self._db() as conn:
            conn.execute("UPDATE users SET password_hash = ?, session_version = session_version + 1 WHERE id = ?",
                         (password_hash, user.id))
        return self.get(user.id)

    def set_role(self, username, role):
        """Makes an account admin or user and signs it out everywhere."""
        if role not in ACCOUNT_ROLES:
            raise AuthError("invalid_role", "Role must be 'admin' or 'user'.")
        user = self._require(username)
        if user.role == "guest":
            raise AuthError("guest_account", "Guest accounts cannot change role.")
        if user.role != role:
            with self._db() as conn:
                conn.execute("UPDATE users SET role = ?, session_version = session_version + 1 WHERE id = ?",
                             (role, user.id))
        return self.get(user.id)

    def delete_user(self, user_id):
        """Deletes the account and its chats; returns False if it did not exist."""
        self.delete_chats(user_id)
        with self._db() as conn:
            cursor = conn.execute("DELETE FROM users WHERE id = ?", (user_id,))
        return cursor.rowcount > 0

    def purge_expired_guests(self):
        """Deletes guest accounts whose time is up; returns their ids."""
        with self._db() as conn:
            ids = [row["id"] for row in conn.execute(
                "SELECT id FROM users WHERE role = 'guest' AND expires_at <= ?", (self.clock(),))]
            conn.executemany("DELETE FROM users WHERE id = ?", [(user_id,) for user_id in ids])
        return ids

    # ── Settings of the site ────────────────────────────────────────────────
    def get_setting(self, name):
        with self._db() as conn:
            row = conn.execute("SELECT value FROM settings WHERE name = ?", (name,)).fetchone()
        return json.loads(row["value"]) if row else None

    def set_setting(self, name, value):
        with self._db() as conn:
            conn.execute("INSERT OR REPLACE INTO settings (name, value) VALUES (?, ?)", (name, json.dumps(value)))

    # ── Feedback ────────────────────────────────────────────────────────────
    # Likes and dislikes of all accounts. They stay when the account is deleted (guests last a day only).
    def set_feedback(self, user, question, answer, sources, rating):
        """Keeps one rating ('like' or 'dislike') per answer; None takes it back."""
        with self._db() as conn:
            if rating is None:
                conn.execute("DELETE FROM feedback WHERE owner = ? AND question = ? AND answer = ?",
                             (user.id, question, answer))
            else:
                conn.execute("INSERT OR REPLACE INTO feedback (owner, role, question, answer, sources, rating, created_at) "
                             "VALUES (?, ?, ?, ?, ?, ?, ?)",
                             (user.id, user.role, question, answer, sources, rating, self.clock()))

    def list_feedback(self):
        with self._db() as conn:
            return [dict(row) for row in conn.execute("SELECT * FROM feedback ORDER BY created_at DESC")]

    # ── Chats ───────────────────────────────────────────────────────────────
    # Used for admins only: users' and guests' chats stay in their browsers. Every call works on the
    # chats of one owner, so an account can never reach another account's chats. Times are in
    # milliseconds and the field names are the ones the web page uses.
    def list_chats(self, owner):
        """The owner's chats without their messages, newest first."""
        with self._db() as conn:
            rows = conn.execute(
                "SELECT id, title, created_at, archived, (SELECT COUNT(*) FROM chat_messages m "
                "WHERE m.owner = chats.owner AND m.chat_id = chats.id) AS count "
                "FROM chats WHERE owner = ? ORDER BY created_at DESC", (owner,)).fetchall()
        return [{"id": row["id"], "title": row["title"], "createdAt": row["created_at"],
                 "archived": bool(row["archived"]), "count": row["count"]} for row in rows]

    def chat_messages(self, owner, chat_id):
        with self._db() as conn:
            rows = conn.execute("SELECT role, content, sources, created_at FROM chat_messages "
                                "WHERE owner = ? AND chat_id = ? ORDER BY number", (owner, chat_id)).fetchall()
            ratings = {(row["question"], row["answer"]): row["rating"] for row in conn.execute(
                "SELECT question, answer, rating FROM feedback WHERE owner = ?", (owner,))}
        messages, question = [], None
        for row in rows:
            message = {"role": row["role"], "content": row["content"], "sources": json.loads(row["sources"]),
                       "ts": row["created_at"]}
            if row["role"] == "user":
                question = row["content"]
            elif (question, row["content"]) in ratings:
                message["feedback"] = ratings[question, row["content"]]
            messages.append(message)
        return messages

    def add_chat_message(self, owner, chat_id, role, content, sources=()):
        """A question ('user') starts the chat if it is new. An answer ('ai') to a chat that was deleted
        in the meantime is dropped."""
        now = self.clock() * 1000
        with self._db() as conn:
            if role == "user":
                title = content if len(content) <= 35 else content[:35] + "…"
                conn.execute("INSERT OR IGNORE INTO chats (owner, id, title, created_at) VALUES (?, ?, ?, ?)",
                             (owner, chat_id, title, now))
            conn.execute("INSERT INTO chat_messages (owner, chat_id, role, content, sources, created_at) "
                         "SELECT owner, id, ?, ?, ?, ? FROM chats WHERE owner = ? AND id = ?",
                         (role, content, json.dumps(list(sources)), now, owner, chat_id))

    def import_chats(self, owner, chats):
        """Takes over chats a browser kept until now; the ones already here are left as they are."""
        now = self.clock() * 1000
        with self._db() as conn:
            for chat in chats:
                chat_id, messages = str(chat.get("id")), chat.get("messages")
                if not messages or not CHAT_ID_RE.match(chat_id):
                    continue
                added = conn.execute(
                    "INSERT OR IGNORE INTO chats (owner, id, title, created_at, archived) VALUES (?, ?, ?, ?, ?)",
                    (owner, chat_id, str(chat.get("title") or "…"), chat.get("createdAt") or now,
                     bool(chat.get("archived")))).rowcount
                if added:
                    conn.executemany(
                        "INSERT INTO chat_messages (owner, chat_id, role, content, sources, created_at) "
                        "VALUES (?, ?, ?, ?, ?, ?)",
                        [(owner, chat_id, "user" if message.get("role") == "user" else "ai",
                          str(message.get("content") or ""), json.dumps(message.get("sources") or []),
                          message.get("ts") or now) for message in messages])

    def archive_chats(self, owner, archived, chat_id=None):
        """Archives or restores one chat, or all of them when no chat_id is given."""
        with self._db() as conn:
            conn.execute("UPDATE chats SET archived = ? WHERE owner = ? AND id = COALESCE(?, id)",
                         (archived, owner, chat_id))

    def delete_chats(self, owner, chat_id=None):
        """Deletes one chat, or all of them when no chat_id is given."""
        with self._db() as conn:
            conn.execute("DELETE FROM chat_messages WHERE owner = ? AND chat_id = COALESCE(?, chat_id)",
                         (owner, chat_id))
            conn.execute("DELETE FROM chats WHERE owner = ? AND id = COALESCE(?, id)", (owner, chat_id))


def load_secret_key(data_dir=None):
    """Key that signs the session cookie.

    SECRET_KEY from .env wins. Otherwise a random key is created once and saved in
    user_data/.secret_key, so sign-ins survive restarts. Anyone with this key could forge
    a session, so the file must never be shared or committed.
    """
    key = os.getenv("SECRET_KEY")
    if key:
        return key
    path = os.path.join(data_dir or user_data_dir(), ".secret_key")
    try:
        with open(path, encoding="utf-8") as f:
            key = f.read().strip()
        if key:
            return key
    except FileNotFoundError:
        pass
    os.makedirs(os.path.dirname(path), exist_ok=True)
    flags = os.O_WRONLY | os.O_CREAT
    if not os.path.exists(path):
        flags |= os.O_EXCL  # if two processes start at once, the second one reads the first one's key
    try:
        fd = os.open(path, flags | os.O_TRUNC, 0o600)
    except FileExistsError:
        with open(path, encoding="utf-8") as f:
            return f.read().strip()
    key = secrets.token_hex(32)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(key)
    return key
