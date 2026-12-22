"""
workspaces.py — personal document workspaces for users and guests

Users and guests never search the main document database. Each account gets a workspace of its
own: the files it uploaded, a keyword index and a vector collection of those files, and its
questions are answered from that workspace only. Administrators work with the main database.

Storage (inside USER_DATA_DIR, see auth.user_data_dir):
  workspaces.db                                uploaded documents and per-account limits
  workspaces/<account id>/files/<doc id>.pdf   the uploaded files (never stored under their own name)
  workspaces/<account id>/keyword_index.sqlite3
  workspace_vectors/                           one Chroma database, one collection "ws_<account id>" per account

Two limits apply to each account and whichever is reached first counts:
  - storage: the total size of the uploaded files (what the user sees, e.g. "320 MB of 1 GB")
  - chunks:  the pieces the files are split into. Chunks are what cost CPU time to embed and memory
             to search, and two files of the same size can give very different numbers of chunks.
The defaults come from .env (QUOTA_*); an administrator can change them for one account with
scripts/manage_users.py set-quota.

Documents are processed by the single ingestion worker (ingest_queue.py), one at a time:
  queued -> processing -> ready, or failed (with an error code the web page translates).
"""
import logging
import os
import re
import secrets
import shutil
import sqlite3
import threading
import time
import unicodedata
import zipfile
from contextlib import closing, contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from ingest_queue import Job, JobCancelled
from keyword_index import KeywordIndex

log = logging.getLogger("charm")  # users' documents are logged by ID, never by name

MB = 1024 * 1024
GB = 1024 * MB

# Default limits per role; .env can change them, e.g. QUOTA_USER_MB=2048 or QUOTA_GUEST_CHUNKS=30000
DEFAULT_LIMITS = {
    "user":  {"MB": 1024, "CHUNKS": 150_000, "FILE_MB": 50},
    "guest": {"MB": 100,  "CHUNKS": 15_000,  "FILE_MB": 20},
}

ALLOWED_TYPES = {
    ".pdf":  "application/pdf",
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
}
MAX_DOCX_TEXT_BYTES = 200 * MB   # declared size of a DOCX's text part; more is likely a zip bomb
MAX_NAME_LENGTH = 120

CHUNK_SIZE = 1000                # same splitting as the main database
CHUNK_OVERLAP = 150
INGEST_BATCH_SIZE = 50           # chunks stored per step; a cancelled document stops after its current step

DELETE_JOB_KEY = "delete-workspace"
COLLECTION_PREFIX = "ws_"

_OWNER_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
_HNSW_FILES = {"data_level0.bin", "header.bin", "length.bin", "link_lists.bin", "index_metadata.pickle"}

# English messages for the error codes (the web page shows its own Turkish/English text by code)
MESSAGES = {
    "unsupported_type":     "Only PDF and DOCX files can be uploaded.",
    "invalid_file":         "The file is damaged or is not really a PDF/DOCX file.",
    "file_too_large":       "The file is larger than the limit for one file.",
    "duplicate_document":   "You already have a document with this name.",
    "quota_exceeded":       "There is not enough space left in your documents for these files.",
    "upload_failed":        "The file could not be saved.",
    "not_found":            "Document not found.",
    "no_text":              "No text could be read from the document (it may be a scanned image).",
    "chunk_quota_exceeded": "The document would go over your processing limit.",
    "processing_failed":    "The document could not be processed.",
}


class WorkspaceError(ValueError):
    """A request that cannot be done. `code` is a stable key the web page translates."""

    def __init__(self, code, message=None, status=400):
        super().__init__(message or MESSAGES.get(code, code))
        self.code = code
        self.status = status


# ── Limits ────────────────────────────────────────────────────────────────────
@dataclass(frozen=True)
class Quota:
    max_bytes: int
    max_chunks: int
    max_file_bytes: int
    custom: bool = False    # set for this account by an administrator

    def public(self):
        return {"bytes": self.max_bytes, "chunks": self.max_chunks,
                "file_bytes": self.max_file_bytes, "custom": self.custom}


def _env_number(name, default):
    value = (os.getenv(name) or "").strip()
    if not value:
        return default
    try:
        number = float(value)
    except ValueError:
        log.warning("Ignoring %s=%r: not a number", name, value)
        return default
    return number if number > 0 else default


def default_quota(role):
    """The .env limits (QUOTA_USER_* / QUOTA_GUEST_*) or the built-in defaults."""
    role = role if role in DEFAULT_LIMITS else "user"
    limits = DEFAULT_LIMITS[role]
    prefix = f"QUOTA_{role.upper()}_"
    return Quota(
        max_bytes=int(_env_number(prefix + "MB", limits["MB"]) * MB),
        max_chunks=int(_env_number(prefix + "CHUNKS", limits["CHUNKS"])),
        max_file_bytes=int(_env_number(prefix + "FILE_MB", limits["FILE_MB"]) * MB),
    )


def account_quota(store, owner, role):
    """The limits of one account: its role's defaults, or what an administrator set for it."""
    quota = default_quota(role)
    custom = store.get_quota(owner)
    if custom:
        max_bytes, max_chunks = custom
        # One file can never be larger than the whole space
        quota = Quota(max_bytes, max_chunks, min(quota.max_file_bytes, max_bytes), custom=True)
    return quota


def parse_size(text):
    """'5GB', '1.5 GB', '500MB', '500' (MB) -> bytes."""
    match = re.fullmatch(r"\s*(\d+(?:[.,]\d+)?)\s*(gb|g|mb|m)?\s*", str(text), re.IGNORECASE)
    if not match:
        raise ValueError(f"'{text}' is not a size. Use for example 500MB or 5GB.")
    number = float(match.group(1).replace(",", "."))
    unit = (match.group(2) or "mb").lower()
    size = int(number * (GB if unit.startswith("g") else MB))
    if size <= 0:
        raise ValueError("The size must be larger than zero.")
    return size


def format_size(size):
    if size >= GB:
        return f"{size / GB:.1f}".rstrip("0").rstrip(".") + " GB"
    if size >= MB:
        return f"{size / MB:.1f}".rstrip("0").rstrip(".") + " MB"
    return f"{max(1, round(size / 1024))} KB" if size else "0 MB"


# ── Uploaded files ────────────────────────────────────────────────────────────
def clean_document_name(filename):
    """The name shown for an uploaded file: no folders, control or invisible characters, at most
    MAX_NAME_LENGTH characters. The file itself is stored as <document id><extension>."""
    name = str(filename or "").replace("\\", "/").split("/")[-1]
    # Whitespace becomes a space; other control and format characters (e.g. an RTL override) go
    name = "".join(" " if ch.isspace() else ch for ch in unicodedata.normalize("NFC", name)
                   if ch.isspace() or unicodedata.category(ch)[0] != "C")
    name = re.sub(r" +", " ", name).strip(" .")
    stem, ext = os.path.splitext(name)
    if len(ext) > 10:  # not a real extension
        stem, ext = name, ""
    stem = stem.rstrip(" .")
    if len(stem) + len(ext) > MAX_NAME_LENGTH:
        stem = stem[:MAX_NAME_LENGTH - len(ext)].rstrip(" .")
    if not stem:
        stem = "document"
    return stem + ext


def stream_size(stream):
    stream.seek(0, os.SEEK_END)
    size = stream.tell()
    stream.seek(0)
    return size


def looks_like(ext, stream):
    """True if the content matches the extension: a PDF header, or a Word document inside a ZIP."""
    try:
        if ext == ".pdf":
            return b"%PDF-" in stream.read(1024)
        if ext == ".docx":
            with zipfile.ZipFile(stream) as archive:
                return archive.getinfo("word/document.xml").file_size <= MAX_DOCX_TEXT_BYTES
        return False
    except (KeyError, zipfile.BadZipFile, OSError, ValueError, EOFError):
        return False
    finally:
        stream.seek(0)


# ── Documents and limits database ─────────────────────────────────────────────
_SCHEMA = """
CREATE TABLE IF NOT EXISTS documents (
    id         TEXT PRIMARY KEY,
    owner      TEXT NOT NULL,
    name       TEXT NOT NULL,
    ext        TEXT NOT NULL,
    size       INTEGER NOT NULL,
    chunks     INTEGER NOT NULL DEFAULT 0,
    status     TEXT NOT NULL CHECK (status IN ('queued', 'processing', 'ready', 'failed')),
    error      TEXT,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    UNIQUE (owner, name COLLATE NOCASE)
);
CREATE INDEX IF NOT EXISTS documents_status ON documents (status);
CREATE TABLE IF NOT EXISTS quotas (
    owner      TEXT PRIMARY KEY,
    max_bytes  INTEGER NOT NULL,
    max_chunks INTEGER NOT NULL
);
"""

_DOC_COLUMNS = "id, owner, name, ext, size, chunks, status, error, created_at, updated_at"


@dataclass(frozen=True)
class Document:
    id: str
    owner: str
    name: str
    ext: str
    size: int
    chunks: int
    status: str
    error: Optional[str]
    created_at: float
    updated_at: float

    def public(self):
        return {"id": self.id, "name": self.name, "size": self.size, "chunks": self.chunks,
                "status": self.status, "error": self.error, "created_at": self.created_at}


@dataclass(frozen=True)
class Usage:
    bytes: int
    chunks: int
    documents: int


def _to_document(row):
    return Document(**{key: row[key] for key in row.keys()}) if row is not None else None


class WorkspaceStore:
    """Uploaded documents and per-account limits (SQLite). Nothing touches the disk until the
    first write; reading a database that does not exist yet finds nothing."""

    def __init__(self, path, clock=time.time):
        self.path = path
        self.clock = clock
        self._ready = False
        self._init_lock = threading.Lock()

    def exists(self):
        return self._ready or os.path.exists(self.path)

    def _connect(self):
        if not self._ready:
            with self._init_lock:
                if not self._ready:
                    os.makedirs(os.path.dirname(os.path.abspath(self.path)), exist_ok=True)
                    with closing(sqlite3.connect(self.path, timeout=10)) as conn:
                        conn.executescript(_SCHEMA)
                    self._ready = True
        # Autocommit: the transactions are opened explicitly in _write()
        conn = sqlite3.connect(self.path, timeout=10, isolation_level=None)
        conn.row_factory = sqlite3.Row
        return conn

    @contextmanager
    def _read(self):
        conn = self._connect()
        try:
            yield conn
        finally:
            conn.close()

    @contextmanager
    def _write(self):
        """One transaction. IMMEDIATE takes the write lock at once, so what is read inside it
        (e.g. the space already used) cannot change before it commits."""
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            try:
                yield conn
            except BaseException:
                conn.execute("ROLLBACK")
                raise
            conn.execute("COMMIT")
        finally:
            conn.close()

    # ── Documents ───────────────────────────────────────────────────────────
    def add_documents(self, owner, files, max_bytes):
        """files: [(name, ext, size)]. Adds them as 'queued' if they fit in max_bytes together with
        the owner's other documents; names the owner already has are left out.
        Returns (new documents, left-out names). Raises WorkspaceError('quota_exceeded')."""
        now = self.clock()
        with self._write() as conn:
            taken = {row["name"].casefold()
                     for row in conn.execute("SELECT name FROM documents WHERE owner = ?", (owner,))}
            new, duplicates = [], []
            for name, ext, size in files:
                if name.casefold() in taken:
                    duplicates.append(name)
                else:
                    taken.add(name.casefold())
                    new.append((name, ext, size))
            used = conn.execute("SELECT COALESCE(SUM(size), 0) FROM documents WHERE owner = ?",
                                (owner,)).fetchone()[0]
            if new and used + sum(size for _, _, size in new) > max_bytes:
                raise WorkspaceError("quota_exceeded", status=413)
            docs = []
            for name, ext, size in new:
                doc = Document(secrets.token_hex(8), owner, name, ext, size, 0, "queued", None, now, now)
                conn.execute(f"INSERT INTO documents ({_DOC_COLUMNS}) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                             (doc.id, doc.owner, doc.name, doc.ext, doc.size, doc.chunks, doc.status,
                              doc.error, doc.created_at, doc.updated_at))
                docs.append(doc)
        return docs, duplicates

    def get(self, doc_id, owner=None):
        if not isinstance(doc_id, str) or not self.exists():
            return None
        query, params = f"SELECT {_DOC_COLUMNS} FROM documents WHERE id = ?", [doc_id]
        if owner is not None:
            query += " AND owner = ?"
            params.append(owner)
        with self._read() as conn:
            return _to_document(conn.execute(query, params).fetchone())

    def list(self, owner):
        if not self.exists():
            return []
        with self._read() as conn:
            rows = conn.execute(f"SELECT {_DOC_COLUMNS} FROM documents WHERE owner = ? "
                                "ORDER BY created_at DESC, rowid DESC", (owner,)).fetchall()
        return [_to_document(row) for row in rows]

    def usage(self, owner):
        """Space and chunks the owner uses. Waiting documents count with their size; their
        chunks are only known, and counted, once they are ready. Failed documents count as 0."""
        if not self.exists():
            return Usage(0, 0, 0)
        with self._read() as conn:
            size, chunks, count = conn.execute(
                "SELECT COALESCE(SUM(size), 0), COALESCE(SUM(chunks), 0), COUNT(*) FROM documents WHERE owner = ?",
                (owner,)).fetchone()
        return Usage(size, chunks, count)

    def status_counts(self, owner):
        if not self.exists():
            return {}
        with self._read() as conn:
            return {row["status"]: row["n"] for row in conn.execute(
                "SELECT status, COUNT(*) AS n FROM documents WHERE owner = ? GROUP BY status", (owner,))}

    def _update(self, sql, params):
        with self._write() as conn:
            return conn.execute(sql, params).rowcount > 0

    def start_processing(self, doc_id):
        return self._update("UPDATE documents SET status = 'processing', updated_at = ? "
                            "WHERE id = ? AND status IN ('queued', 'processing')", (self.clock(), doc_id))

    def mark_ready(self, doc_id, chunks):
        return self._update("UPDATE documents SET status = 'ready', chunks = ?, error = NULL, updated_at = ? "
                            "WHERE id = ? AND status = 'processing'", (chunks, self.clock(), doc_id))

    def mark_failed(self, doc_id, code):
        """A failed document keeps its name and reason in the list; its file is gone, so it no
        longer counts towards the limits."""
        return self._update("UPDATE documents SET status = 'failed', error = ?, size = 0, chunks = 0, "
                            "updated_at = ? WHERE id = ?", (code, self.clock(), doc_id))

    def requeue_interrupted(self):
        """When the app starts: documents being processed when it stopped wait again, and every
        waiting document is returned, oldest first, so it can be queued."""
        if not self.exists():
            return []
        with self._write() as conn:
            conn.execute("UPDATE documents SET status = 'queued' WHERE status = 'processing'")
            rows = conn.execute(f"SELECT {_DOC_COLUMNS} FROM documents WHERE status = 'queued' "
                                "ORDER BY created_at, rowid").fetchall()
        return [_to_document(row) for row in rows]

    def delete(self, doc_id):
        return self._update("DELETE FROM documents WHERE id = ?", (doc_id,))

    # ── Accounts ────────────────────────────────────────────────────────────
    def owners(self):
        if not self.exists():
            return set()
        with self._read() as conn:
            return {row[0] for row in conn.execute("SELECT owner FROM documents UNION SELECT owner FROM quotas")}

    def delete_owner(self, owner):
        if not self.exists():
            return
        with self._write() as conn:
            conn.execute("DELETE FROM documents WHERE owner = ?", (owner,))
            conn.execute("DELETE FROM quotas WHERE owner = ?", (owner,))

    def get_quota(self, owner):
        """(max_bytes, max_chunks) set for this account by an administrator, or None."""
        if not self.exists():
            return None
        with self._read() as conn:
            row = conn.execute("SELECT max_bytes, max_chunks FROM quotas WHERE owner = ?", (owner,)).fetchone()
        return (row["max_bytes"], row["max_chunks"]) if row else None

    def set_quota(self, owner, max_bytes, max_chunks):
        with self._write() as conn:
            conn.execute("INSERT INTO quotas (owner, max_bytes, max_chunks) VALUES (?, ?, ?) "
                         "ON CONFLICT(owner) DO UPDATE SET max_bytes = excluded.max_bytes, "
                         "max_chunks = excluded.max_chunks", (owner, int(max_bytes), int(max_chunks)))

    def clear_quota(self, owner):
        if not self.exists():
            return False
        return self._update("DELETE FROM quotas WHERE owner = ?", (owner,))


# ── Vectors ───────────────────────────────────────────────────────────────────
class ChromaVectors:
    """The workspaces' vectors: one Chroma database, one collection per account."""

    def __init__(self, path):
        self.path = path

    def _client(self, create):
        if not create and not os.path.exists(os.path.join(self.path, "chroma.sqlite3")):
            return None
        import chromadb
        return chromadb.PersistentClient(path=self.path)

    def open(self, owner, keyword_index_path, create=True):
        """A VectorStore for the account's collection, or None if it does not exist and create is False."""
        if self._client(create) is None:
            return None
        from chromadb.errors import NotFoundError
        from vector_store import VectorStore
        try:
            return VectorStore(db_path=self.path, collection_name=COLLECTION_PREFIX + owner,
                               keyword_index_path=keyword_index_path, create=create)
        except (NotFoundError, ValueError):
            return None

    def drop(self, owner):
        client = self._client(False)
        if client is None:
            return False
        from chromadb.errors import NotFoundError
        try:
            client.delete_collection(COLLECTION_PREFIX + owner)
            return True
        except (NotFoundError, ValueError):
            return False

    def owners(self):
        client = self._client(False)
        if client is None:
            return set()
        names = [getattr(c, "name", c) for c in client.list_collections()]
        return {name[len(COLLECTION_PREFIX):] for name in names if name.startswith(COLLECTION_PREFIX)}

    def remove_unused_folders(self):
        """
        Chroma keeps the vector folder of a deleted collection on disk (seen with chromadb 1.5 on
        Windows), so the space of deleted workspaces would never be freed. Run when the app starts,
        before any collection is opened: removes the folders no collection uses any more.
        Only folders named like Chroma's (UUIDs) holding only vector index files are touched.
        """
        db = os.path.join(self.path, "chroma.sqlite3")
        if not os.path.exists(db):
            return 0
        try:
            with closing(sqlite3.connect(Path(db).resolve().as_uri() + "?mode=ro", uri=True)) as conn:
                in_use = {row[0] for row in conn.execute("SELECT id FROM segments")}
        except sqlite3.Error as e:
            log.warning("Could not read the vector database, unused folders were kept: %s", e)
            return 0
        removed = 0
        for name in os.listdir(self.path):
            folder = os.path.join(self.path, name)
            if name in in_use or not _UUID_RE.match(name) or not os.path.isdir(folder):
                continue
            if not set(os.listdir(folder)) <= _HNSW_FILES:
                continue
            shutil.rmtree(folder, ignore_errors=True)
            removed += not os.path.exists(folder)
        return removed


# ── Workspaces ────────────────────────────────────────────────────────────────
class Workspace:
    """One account's documents, as the question-answering engine (rag_engine.ask_stream) uses them."""

    def __init__(self, manager, owner):
        self.manager = manager
        self.owner = owner

    def vector_store(self):
        return self.manager.vector_store(self.owner)

    def keyword_index(self):
        """A fresh KeywordIndex per question (its term counts are cached per object), or None."""
        index = KeywordIndex(self.manager.keyword_index_path(self.owner))
        return index if index.exists() else None

    def document_names(self):
        return [doc.name for doc in self.manager.store.list(self.owner) if doc.status == "ready"]

    def space(self):
        """The account's storage limits in words, for questions about them."""
        quota = self.manager.quota_for(self.owner, self.manager.account_role(self.owner))
        used = self.manager.store.usage(self.owner).bytes
        return (f"Storage: {used / MB:.1f} MB used of {quota.max_bytes / MB:.0f} MB; "
                f"one file may be up to {quota.max_file_bytes / MB:.0f} MB")

    @staticmethod
    def source_url(source, page, metadata):
        return f"/api/my-documents/{metadata.get('doc_id', '')}/file#page={page}"


class WorkspaceManager:
    """
    Everything the web app does with workspaces: uploads, the processing job run by the ingestion
    worker, deleting documents and whole workspaces, and cleaning up after deleted accounts.

    account_role(owner) returns the role of an account ('user', 'guest', 'admin') or None if
    there is no such account (any more).
    """

    def __init__(self, data_dir, queue, account_role, store=None, vectors=None, processor=None,
                 clock=time.time):
        self.root = os.path.join(data_dir, "workspaces")
        self.store = store or WorkspaceStore(os.path.join(data_dir, "workspaces.db"), clock)
        self.vectors = vectors or ChromaVectors(os.path.join(data_dir, "workspace_vectors"))
        self.queue = queue
        self.account_role = account_role
        self._processor = processor
        self._vector_stores = {}
        self._lock = threading.Lock()

    # ── Paths ───────────────────────────────────────────────────────────────
    def folder(self, owner):
        if not isinstance(owner, str) or not _OWNER_RE.match(owner):
            raise ValueError(f"invalid workspace owner {owner!r}")
        return os.path.join(self.root, owner)

    def files_dir(self, owner):
        return os.path.join(self.folder(owner), "files")

    def file_path(self, doc):
        return os.path.join(self.files_dir(doc.owner), doc.id + doc.ext)

    def keyword_index_path(self, owner):
        return os.path.join(self.folder(owner), "keyword_index.sqlite3")

    # ── Parts ───────────────────────────────────────────────────────────────
    @property
    def processor(self):
        if self._processor is None:
            from document_processor import DocumentProcessor
            self._processor = DocumentProcessor(chunk_size=CHUNK_SIZE, chunk_overlap=CHUNK_OVERLAP)
        return self._processor

    def vector_store(self, owner, create=True):
        with self._lock:
            store = self._vector_stores.get(owner)
            if store is None:
                store = self.vectors.open(owner, self.keyword_index_path(owner), create=create)
                if store is not None:
                    self._vector_stores[owner] = store
            return store

    def workspace(self, owner):
        return Workspace(self, owner)

    def quota_for(self, owner, role):
        return account_quota(self.store, owner, role)

    # ── What the web page shows ─────────────────────────────────────────────
    def overview(self, user):
        quota = self.quota_for(user.id, user.role)
        usage = self.store.usage(user.id)
        jobs = self.queue.jobs(user.id)
        documents = []
        for doc in self.store.list(user.id):
            item = doc.public()
            job = jobs.get(doc.id)
            if doc.status == "processing" and job is not None and job.total:
                item["progress"] = {"done": job.done, "total": job.total}
            documents.append(item)
        return {"documents": documents,
                "usage": {"bytes": usage.bytes, "chunks": usage.chunks},
                "quota": quota.public()}

    # ── Uploading ───────────────────────────────────────────────────────────
    def upload(self, user, files):
        """files: uploaded files (werkzeug FileStorage: .filename, .stream). Checks each one, stores
        the good ones and queues them for processing. Returns (new documents, refused files as
        {"name", "code"}). Raises WorkspaceError('quota_exceeded') if the good ones do not fit."""
        quota = self.quota_for(user.id, user.role)
        candidates, refused, seen = [], [], set()
        for upload in files:
            name = clean_document_name(upload.filename)
            ext = os.path.splitext(name)[1].lower()
            size = stream_size(upload.stream)
            if ext not in ALLOWED_TYPES:
                code = "unsupported_type"
            elif size > quota.max_file_bytes:
                code = "file_too_large"
            elif size == 0 or not looks_like(ext, upload.stream):
                code = "invalid_file"
            elif name.casefold() in seen:
                code = "duplicate_document"
            else:
                code = None
                seen.add(name.casefold())
                candidates.append((upload, name, ext, size))
            if code:
                refused.append({"name": name, "code": code})
        if not candidates:
            return [], refused

        docs, duplicates = self.store.add_documents(
            user.id, [(name, ext, size) for _, name, ext, size in candidates], quota.max_bytes)
        refused += [{"name": name, "code": "duplicate_document"} for name in duplicates]
        streams = {name.casefold(): upload.stream for upload, name, _, _ in candidates}
        saved = []
        for doc in docs:
            try:
                self._save(streams[doc.name.casefold()], self.file_path(doc))
            except OSError as e:
                log.error("Could not save document %s: %s", doc.id, e)
                self.store.delete(doc.id)
                refused.append({"name": doc.name, "code": "upload_failed"})
                continue
            saved.append(doc)
            self._enqueue(doc)
        return saved, refused

    @staticmethod
    def _save(stream, path):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        partial = path + ".part"
        try:
            with open(partial, "wb") as out:
                shutil.copyfileobj(stream, out, 1024 * 1024)
            os.replace(partial, path)
        except OSError:
            if os.path.exists(partial):
                os.remove(partial)
            raise

    def _enqueue(self, doc):
        self.queue.submit(Job(doc.owner, doc.id, self._process, label=f"document {doc.id}"))

    # ── Processing (runs in the ingestion worker) ───────────────────────────
    def _process(self, job):
        doc = self.store.get(job.key)
        if doc is None or not self.store.start_processing(doc.id):
            return  # deleted, or already processed, while it was waiting
        vectors = None
        try:
            role = self.account_role(doc.owner)
            if role is None:
                raise JobCancelled()  # the account is gone; its workspace is deleted next
            vectors = self.vector_store(doc.owner)
            vectors.delete_document(doc.id)  # leftovers if the app stopped while this document was processed

            pages = self.processor.extract_text(self.file_path(doc))
            job.check()
            for page in pages:  # show the uploaded name in answers, not the stored file name
                page["metadata"] = {"source": doc.name, "page": page["metadata"].get("page", 1), "doc_id": doc.id}
            chunks = self.processor.split_documents(pages) if pages else []
            if not chunks:
                raise _Failed("no_text")

            quota = self.quota_for(doc.owner, role)
            if self.store.usage(doc.owner).chunks + len(chunks) > quota.max_chunks:
                raise _Failed("chunk_quota_exceeded")

            job.total = len(chunks)
            for start in range(0, len(chunks), INGEST_BATCH_SIZE):
                job.check()
                batch = chunks[start:start + INGEST_BATCH_SIZE]
                vectors.add_chunks(batch, ids=[f"{doc.id}:{start + i}" for i in range(len(batch))])
                job.done = start + len(batch)
            job.check()
            if not self.store.mark_ready(doc.id, len(chunks)):
                raise JobCancelled()  # deleted while its last chunks were stored
            log.info("Document %s of a %s is ready (%d chunks)", doc.id, role, len(chunks))
        except JobCancelled:
            self._discard(doc, vectors)
        except _Failed as e:
            self._discard(doc, vectors)
            self.store.mark_failed(doc.id, e.code)
            log.warning("Document %s failed: %s", doc.id, e.code)
        except Exception:
            log.exception("Could not process document %s", doc.id)
            self._discard(doc, vectors)
            self.store.mark_failed(doc.id, "processing_failed")

    def _discard(self, doc, vectors):
        """Removes a document's chunks and file (each step is safe to repeat)."""
        if vectors is not None:
            try:
                vectors.delete_document(doc.id)
            except Exception as e:
                log.warning("Could not remove the chunks of document %s: %s", doc.id, e)
        try:
            os.remove(self.file_path(doc))
        except FileNotFoundError:
            pass
        except OSError as e:  # e.g. still open on Windows; the processing job removes it when it stops
            log.warning("Could not remove the file of document %s yet: %s", doc.id, e)

    # ── Deleting ────────────────────────────────────────────────────────────
    def delete_document(self, user, doc_id):
        doc = self.store.get(doc_id, owner=user.id)
        if doc is None:
            raise WorkspaceError("not_found", status=404)
        self.queue.cancel(user.id, doc.id)  # a job processing it stops and cleans up after itself too
        self.store.delete(doc.id)
        self._discard(doc, self.vector_store(user.id, create=False))
        return doc

    def remove_owner(self, owner):
        """The account is gone: stops its work and deletes its workspace in the background."""
        self.queue.cancel(owner)
        self.queue.submit(Job(owner, DELETE_JOB_KEY, lambda job: self.delete_workspace_now(job.owner),
                              label=f"delete workspace {owner}"), urgent=True)

    def delete_workspace_now(self, owner):
        """Deletes all of one workspace: vectors, files, keyword index, documents and limits."""
        with self._lock:
            self._vector_stores.pop(owner, None)
        try:
            self.vectors.drop(owner)
        except Exception as e:  # tried again by the next clean-up, since the collection is still listed
            log.warning("Could not delete the vectors of workspace %s: %s", owner, e)
        shutil.rmtree(self.folder(owner), ignore_errors=True)
        self.store.delete_owner(owner)

    # ── Housekeeping ────────────────────────────────────────────────────────
    def known_owners(self):
        """Every account that has something stored: documents, limits, a folder or vectors."""
        owners = set(self.store.owners())
        if os.path.isdir(self.root):
            owners.update(name for name in os.listdir(self.root)
                          if _OWNER_RE.match(name) and os.path.isdir(os.path.join(self.root, name)))
        try:
            owners.update(self.vectors.owners())
        except Exception as e:
            log.warning("Could not list the vector collections: %s", e)
        return owners

    def start(self):
        """Run once when the app starts, before requests are served: deletes the workspaces of
        accounts that no longer exist, frees the disk space of deleted vector collections and
        queues the documents that were waiting or being processed when the app stopped."""
        removed = 0
        for owner in self.known_owners():
            if self.account_role(owner) is None:
                self.delete_workspace_now(owner)
                removed += 1
        freed = self.vectors.remove_unused_folders()
        resumed = self.store.requeue_interrupted()
        for doc in resumed:
            self._enqueue(doc)
        return {"removed": removed, "freed_folders": freed, "resumed": len(resumed)}

    def collect_garbage(self):
        """Run now and then: deletes, in the background, the workspaces of accounts deleted from
        the command line or expired. Returns their ids."""
        gone = sorted(owner for owner in self.known_owners() if self.account_role(owner) is None)
        for owner in gone:
            self.remove_owner(owner)
        return gone


class _Failed(Exception):
    def __init__(self, code):
        super().__init__(code)
        self.code = code
