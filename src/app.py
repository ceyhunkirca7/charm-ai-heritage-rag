"""
app.py — CHaRM-AI Flask web server
Exposes the RAG engine as an HTTP API and serves the user interface.
"""
import os
import sys
import csv
import io
import json
import logging
import logging.handlers
import shutil
import threading
import time
from flask import Flask, request, jsonify, render_template, Response, stream_with_context, send_from_directory, send_file
from types import SimpleNamespace
from waitress import serve
from werkzeug.utils import secure_filename

# Add the folder containing rag_engine.py to the import path
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

# ── Constants ─────────────────────────────────────────────────────────────────
BASE_DIR    = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))  # project root
DATA_DIR    = os.path.join(BASE_DIR, "data")
LOG_FILE    = os.path.join(BASE_DIR, "processed_files.log")
ALLOWED_EXT = {".pdf", ".docx", ".doc"}
MAX_MB      = 5000  # 5 GB limit

# Load .env early so settings such as APP_HOST are available before the RAG engine is imported
from dotenv import load_dotenv
load_dotenv(os.path.join(BASE_DIR, ".env"))

import auth
import ingest_queue
import link_download
import llm_providers
import web_auth
import workspaces
from web_auth import allow, SIGNED_IN

log = logging.getLogger("charm")  # shared by all modules; set up by setup_logging when the server starts


def setup_logging(folder):
    """
    Dated, one-line log entries on the console and in <folder>/charm.log. The file lies outside the
    container, so updates keep it; when it reaches 10 MB a new one is started and the last 4 are kept.
    The log must never contain questions or the names of users' documents (see the privacy notice).
    """
    os.makedirs(folder, exist_ok=True)
    logging.basicConfig(
        level=logging.WARNING,  # libraries: problems only
        format="%(asctime)s  %(levelname)-7s  %(module)-18s  %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
        handlers=[logging.StreamHandler(),
                  logging.handlers.RotatingFileHandler(os.path.join(folder, "charm.log"), maxBytes=10 * 1024 * 1024,
                                                       backupCount=4, encoding="utf-8")],
        force=True,
    )
    log.setLevel(logging.INFO)
    for name in ("pdfminer", "pypdf"):  # a warning for every small flaw in a PDF
        logging.getLogger(name).setLevel(logging.ERROR)


app = Flask(__name__)
app.config['SEND_FILE_MAX_AGE_DEFAULT'] = 0
app.config['MAX_CONTENT_LENGTH']        = MAX_MB * 1024 * 1024
# No CORS: the interface is served by this same app, so other websites get no access to the API.

# Accounts and sign-in (see web_auth.py): every route below says who may use it with @allow(...)
app.secret_key = auth.load_secret_key()
web_auth.init_app(app, auth.UserStore(auth.users_db_path()))

# Documents are turned into chunks by one background worker, one document at a time: the admin's
# uploads to the main database and the users' and guests' uploads take turns (see ingest_queue.py).
ingest = ingest_queue.IngestQueue()


def _account_role(account_id):
    user = app.config["USER_STORE"].get(account_id)
    return user.role if user else None


def workspace_manager():
    """Users' and guests' own documents (see workspaces.py); the tests swap in a temporary one."""
    return app.config["WORKSPACES"]


def _accounts_deleted(account_ids):
    for account_id in account_ids:
        workspace_manager().remove_owner(account_id)


app.config["WORKSPACES"] = workspaces.WorkspaceManager(auth.user_data_dir(), ingest, _account_role)
app.config["ON_ACCOUNTS_DELETED"] = _accounts_deleted

# Pages may load scripts, styles, fonts and images only from this site, and send requests only to it.
# Inline scripts are blocked (so injected HTML cannot run code); inline style attributes are allowed.
CONTENT_SECURITY_POLICY = ("default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
                           "img-src 'self'; font-src 'self'; connect-src 'self'; object-src 'none'; "
                           "base-uri 'none'; form-action 'self'; frame-ancestors 'none'")


@app.after_request
def add_no_cache_headers(response):
    if request.path.startswith('/static/'):
        # Kept by the browser, but checked with the server on every use (unchanged: a short 304)
        response.headers['Cache-Control'] = 'no-cache'
    else:
        response.headers['Cache-Control'] = 'no-store, no-cache, must-revalidate, max-age=0'
        response.headers['Pragma']        = 'no-cache'
        response.headers['Expires']       = '0'
    if response.mimetype == 'text/html':  # pages only: a PDF must open in the browser's own viewer
        response.headers['Content-Security-Policy'] = CONTENT_SECURITY_POLICY
    # Other sites may not show these pages in a frame (clickjacking) or make the browser guess file types
    response.headers['X-Frame-Options']        = 'DENY'
    response.headers['X-Content-Type-Options'] = 'nosniff'
    response.headers['Referrer-Policy']        = 'same-origin'
    if app.config['SESSION_COOKIE_SECURE']:  # served over HTTPS: browsers must not fall back to HTTP
        response.headers['Strict-Transport-Security'] = 'max-age=31536000'
    return response


# ── Main database ingestion (admin uploads) ───────────────────────────────────
# Each uploaded file is one job of the shared ingestion worker. _ingest_status describes the
# admin's current batch of uploads for the progress bar; files uploaded while a batch is being
# processed join it.
MAIN_DB       = "main-database"  # owner of the admin's uploads in the ingestion queue (never an account id)
CHUNK_SIZE    = 1000
CHUNK_OVERLAP = 150
BATCH_SIZE    = 50

_ingest_lock   = threading.Lock()
_ingest_failed = []
_ingest_status = {
    "running":       False,
    "current":       0,
    "total":         0,
    "current_file":  "",
    "done":          False,
    "error":         None,
    "added":         0,
    "current_chunk": 0,
    "total_chunks":  0,
}


def queue_main_files(paths):
    """Queues uploaded files for the main database."""
    with _ingest_lock:
        if not _ingest_status["running"]:
            _ingest_status.update({"running": True, "done": False, "error": None, "current": 0, "total": 0,
                                   "current_file": "", "added": 0, "current_chunk": 0, "total_chunks": 0})
            _ingest_failed.clear()
        _ingest_status["total"] += len(paths)
        for path in paths:
            name = os.path.basename(path)
            ingest.submit(ingest_queue.Job(MAIN_DB, name, lambda job, path=path: _ingest_main_file(path), label=name))


def _ingest_main_file(path):
    """Ingestion job: splits one file into chunks and stores them in the main database."""
    fname = os.path.basename(path)
    with _ingest_lock:
        _ingest_status.update({"current": _ingest_status["current"] + 1, "current_file": fname,
                               "current_chunk": 0, "total_chunks": 0})
    stored = False
    try:
        from document_processor import DocumentProcessor
        import rag_engine

        processor = DocumentProcessor(chunk_size=CHUNK_SIZE, chunk_overlap=CHUNK_OVERLAP)
        pages = processor.extract_text(path)
        if not pages:
            log.warning("Main database: no text could be extracted from '%s'", fname)
        else:
            chunks = processor.split_documents(pages)
            with _ingest_lock:
                _ingest_status["total_chunks"] = len(chunks)
            store = rag_engine.get_main_store()  # shares the embedding model with the chat
            for batch_start in range(0, len(chunks), BATCH_SIZE):
                batch = chunks[batch_start: batch_start + BATCH_SIZE]
                store.add_chunks(batch, first_index=batch_start)  # IDs count across the whole file
                with _ingest_lock:
                    _ingest_status["current_chunk"] += len(batch)
            # Only stored files are written to the log, so a failed one is retried on the next ingest
            with open(LOG_FILE, "a", encoding="utf-8") as f:
                f.write(fname + "\n")
            stored = True
            log.info("Main database: '%s' added (%d chunks)", fname, len(chunks))
    except Exception:
        log.exception("Main database: could not add '%s'", fname)
    finally:
        with _ingest_lock:
            if stored:
                _ingest_status["added"] += 1
            else:
                _ingest_failed.append(fname)
            if ingest.pending(MAIN_DB) <= 1:  # this job is the last one: the batch is finished
                _ingest_status.update({"running": False, "done": True, "current_file": ""})
                if _ingest_failed:
                    # Shown in the UI's ingest status
                    _ingest_status["error"] = (f"{len(_ingest_failed)} file(s) could not be stored: "
                                               f"{', '.join(_ingest_failed)}")


def _load_processed():
    if not os.path.exists(LOG_FILE):
        return set()
    with open(LOG_FILE, "r", encoding="utf-8") as f:
        return set(line.strip() for line in f if line.strip())


# ═══════════════════════════════════════════════════════════════════
# ROUTES
# ═══════════════════════════════════════════════════════════════════

@app.route("/")
@allow(*SIGNED_IN)
def index():
    user = web_auth.current_user()
    return render_template("index.html", user=user.public())


@app.route("/api/chat", methods=["POST"])
@allow(*SIGNED_IN)
def chat():
    user    = web_auth.current_user()
    data    = request.get_json(force=True, silent=True) or {}
    message = str(data.get("message") or "").strip()
    model   = data.get("model") or None  # Model selected in the UI
    history = data.get("history") or []  # Previous turns of this chat (validated in rag_engine)
    if not message:
        return jsonify({"error": "Message cannot be empty."}), 400

    # Admins ask the main database. Users and guests never do: they ask their own documents only.
    workspace = None
    if not user.is_admin:
        manager = workspace_manager()
        counts = manager.store.status_counts(user.id)
        if not counts.get("ready"):
            if counts.get("queued") or counts.get("processing"):
                return web_auth.error(409, "documents_processing",
                                      "Your documents are still being processed. Please ask again when they are ready.")
            return web_auth.error(409, "no_documents",
                                  "You have no documents yet. Upload a PDF or DOCX file in My Documents first.")
        workspace = manager.workspace(user.id)

    refused = web_auth.count_question(user)
    if refused:
        return refused

    # Admins' chats are kept on the server; the other visitors' chats stay in their browsers
    users = web_auth.store()
    chat_id = str(data.get("chat_id") or "")
    keep_chat = user.is_admin and auth.CHAT_ID_RE.match(chat_id)
    if keep_chat:
        users.add_chat_message(user.id, chat_id, "user", message)

    def generate():
        started = time.monotonic()
        first_word = None
        result = {}
        answer = ""

        def summary(outcome):
            """The log line of this question. It never contains the question itself."""
            waited = f" (first word after {first_word:.1f} s)" if first_word is not None else ""
            return (f"{outcome} after {time.monotonic() - started:.1f} s{waited} | {user.role} | "
                    f"{', '.join(result.get('answered_by') or ['no model'])} | "
                    f"sources: {len(result.get('structured_sources') or [])}")

        try:
            from rag_engine import ask_stream
            # Retrieval runs here; the answer is then forwarded piece by piece while the LLM writes it
            result = ask_stream(message, model=model, history=history, workspace=workspace)
            for piece in result["answer_stream"]:
                if first_word is None:
                    first_word = time.monotonic() - started
                answer += piece
                yield f"data: {json.dumps({'type': 'token', 'content': piece})}\n\n"

            # Send sources in a structured format (name + page)
            structured_sources = result.get("structured_sources", [])
            if keep_chat:
                users.add_chat_message(user.id, chat_id, "ai", answer, structured_sources)
            yield f"data: {json.dumps({'type': 'sources', 'content': structured_sources})}\n\n"
            yield f"data: {json.dumps({'type': 'done'})}\n\n"
            log.info(summary("Question answered"))
        except GeneratorExit:  # the page was closed or left
            log.info(summary("Question stopped by the visitor"))
            raise
        except llm_providers.AllProvidersFailed as e:  # written for the visitor, e.g. when to try again
            log.warning("%s: %s", summary("Question not answered"), e)
            yield f"data: {json.dumps({'type': 'error', 'content': str(e)})}\n\n"
        except Exception:
            log.exception(summary("Question failed"))  # the details are for the log, not for the visitor
            yield f"data: {json.dumps({'type': 'error', 'code': 'server_error', 'content': 'Something went wrong on the server.'})}\n\n"

    return Response(
        stream_with_context(generate()),
        mimetype="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"}
    )


@app.route("/api/chats", methods=["GET", "POST", "PATCH", "DELETE"])
@app.route("/api/chats/<chat_id>", methods=["GET", "PATCH", "DELETE"])
@allow("admin")
def admin_chats(chat_id=None):
    """The signed-in admin's own chats, the same on every device: one of them, or all without chat_id."""
    users, owner = web_auth.store(), web_auth.current_user().id
    data = request.get_json(silent=True) or {}
    if request.method == "GET":
        if chat_id:
            return jsonify(users.chat_messages(owner, chat_id))
        chats = users.list_chats(owner)
        if "messages" in request.args:  # for the export
            for chat in chats:
                chat["messages"] = users.chat_messages(owner, chat["id"])
        return jsonify(chats)
    if request.method == "POST":  # chats the browser kept before they were stored here
        users.import_chats(owner, data.get("chats") or [])
    elif request.method == "PATCH":
        users.archive_chats(owner, bool(data.get("archived")), chat_id)
    else:
        users.delete_chats(owner, chat_id)
    return jsonify({"ok": True})


@app.route("/api/feedback", methods=["POST"])
@allow(*SIGNED_IN)
def rate_answer():
    """Like or dislike of an answer; rating null takes it back."""
    user = web_auth.current_user()
    data = request.get_json(silent=True) or {}
    question, answer, sources = (str(data.get(key) or "") for key in ("question", "answer", "sources"))
    rating = data.get("rating")
    if (rating not in ("like", "dislike", None) or not question or not answer
            or len(question) + len(answer) + len(sources) > 100_000):
        return web_auth.error(400, "invalid_feedback", "Invalid rating.")
    refused = web_auth.count_rating(user.id)
    if refused:
        return refused
    web_auth.store().set_feedback(user, question, answer, sources, rating)
    return jsonify({"ok": True})


@app.route("/api/feedback", methods=["GET"])
@allow("admin")
def download_feedback():
    """All ratings as a table for Excel (its Turkish version expects semicolons)."""
    def cell(text):  # text starting with one of these would run as a formula in Excel
        return "'" + text if text.startswith(("=", "+", "-", "@", "\t", "\r")) else text

    out = io.StringIO()
    table = csv.writer(out, delimiter=";")
    table.writerow(["date", "rating", "account type", "question", "answer", "sources"])
    for row in web_auth.store().list_feedback():
        table.writerow([time.strftime("%Y-%m-%d %H:%M", time.localtime(row["created_at"])), row["rating"], row["role"],
                        cell(row["question"]), cell(row["answer"]), cell(row["sources"])])
    return Response("\ufeff" + out.getvalue(), mimetype="text/csv",
                    headers={"Content-Disposition": f"attachment; filename=charm-ai-feedback-{time.strftime('%Y-%m-%d')}.csv"})


@app.route("/api/serve-doc/<path:filename>")
@allow("admin")
def serve_document(filename):
    """Serves uploaded PDF/DOCX files to the browser (used by source links).

    The file may live in a subfolder (e.g. mission_reports/file.pdf),
    so DATA_DIR is searched recursively.
    """
    # Path traversal protection: do not allow escaping DATA_DIR
    requested_path = os.path.normpath(os.path.join(DATA_DIR, filename))
    if not requested_path.startswith(os.path.normpath(DATA_DIR)):
        return jsonify({"error": "Invalid file path."}), 400

    # 1. Try the full path (subfolder support)
    if os.path.isfile(requested_path):
        rel_dir  = os.path.dirname(os.path.relpath(requested_path, DATA_DIR))
        rel_dir  = rel_dir if rel_dir != '.' else ''
        base     = os.path.basename(requested_path)
        serve_dir = os.path.join(DATA_DIR, rel_dir) if rel_dir else DATA_DIR
        return send_from_directory(serve_dir, base, as_attachment=False)

    # 2. Search DATA_DIR recursively by file name only (when no folder info is given)
    target_name = os.path.basename(filename)
    for dirpath, _, filenames in os.walk(DATA_DIR):
        if target_name in filenames:
            return send_from_directory(dirpath, target_name, as_attachment=False)

    return jsonify({"error": "File not found."}), 404


@app.route("/api/documents", methods=["GET"])
@allow("admin")
def list_documents():
    """Returns the processed files in the database, paginated."""
    page     = int(request.args.get("page", 1))
    per_page = int(request.args.get("per_page", 50))
    query    = request.args.get("q", "").lower().strip()

    docs = sorted(_load_processed())

    if query:
        docs = [d for d in docs if query in d.lower()]

    total     = len(docs)
    start     = (page - 1) * per_page
    paginated = docs[start: start + per_page]

    return jsonify({
        "total":    total,
        "page":     page,
        "per_page": per_page,
        "pages":    (total + per_page - 1) // per_page,
        "docs":     paginated,
    })

@app.route("/api/documents/<path:filename>", methods=["DELETE"])
@allow("admin")
def delete_document(filename):
    """Deletes the given file from disk, ChromaDB and the processed-files log."""
    import chromadb

    # 1. Security: path traversal protection
    safe_name = os.path.basename(filename)
    if not safe_name:
        return jsonify({"error": "Invalid file name."}), 400

    # 2. Find the file on disk and delete it (including subfolders)
    deleted_file = False
    for dirpath, _, filenames in os.walk(DATA_DIR):
        if safe_name in filenames:
            try:
                os.remove(os.path.join(dirpath, safe_name))
                deleted_file = True
            except OSError as e:
                return jsonify({"error": f"Could not delete file: {e}"}), 500
            break

    # 3. Delete the related chunks from ChromaDB
    try:
        chroma_path = os.path.join(BASE_DIR, "chroma_db")
        client      = chromadb.PersistentClient(path=chroma_path)
        collection  = client.get_or_create_collection(name="architecture_docs")
        results     = collection.get(where={"source": safe_name})
        if results["ids"]:
            collection.delete(ids=results["ids"])
    except Exception as e:
        # Even if ChromaDB fails, remove the entry from the log and continue
        pass

    # 4. Delete the related chunks from the keyword (BM25) index used by hybrid search
    try:
        from keyword_index import KeywordIndex
        KeywordIndex().delete_source(safe_name)
    except Exception as e:
        log.warning("Could not delete '%s' from the keyword index: %s", safe_name, e)

    # 5. Remove the line from the log file
    if os.path.exists(LOG_FILE):
        with open(LOG_FILE, "r", encoding="utf-8") as f:
            lines = f.readlines()
        with open(LOG_FILE, "w", encoding="utf-8") as f:
            for line in lines:
                if line.strip() != safe_name:
                    f.write(line)

    return jsonify({"ok": True, "deleted": safe_name})



@app.route("/api/upload", methods=["POST"])
@allow("admin")
def upload_file():
    """Uploads PDF/DOCX files and triggers ingestion."""
    if "file" not in request.files:
        return jsonify({"error": "No file provided."}), 400

    files   = request.files.getlist("file")
    saved   = []
    skipped = []

    os.makedirs(DATA_DIR, exist_ok=True)

    for f in files:
        ext = os.path.splitext(f.filename)[1].lower()
        if ext not in ALLOWED_EXT:
            skipped.append(f.filename)
            continue
        safe_name = secure_filename(f.filename)
        dest = os.path.join(DATA_DIR, safe_name)
        f.save(dest)
        saved.append(safe_name)

    if not saved:
        return jsonify({"error": "No valid files could be saved.", "skipped": skipped}), 400

    queue_main_files([os.path.join(DATA_DIR, name) for name in saved])

    return jsonify({
        "message": f"{len(saved)} file(s) uploaded, processing started.",
        "saved":   saved,
        "skipped": skipped,
    })

# ── Documents from links (see link_download.py) ──
# The server itself connects to the link, so link_download refuses local and private network
# addresses (SSRF). A download keeps its request waiting, so only a few run at once.
LINK_DOWNLOADS_AT_ONCE = 3
ADMIN_LINK_MAX_BYTES = 500 * 1024 * 1024
ADMIN_LINK_DEADLINE = 10 * 60
_link_slots = threading.BoundedSemaphore(LINK_DOWNLOADS_AT_ONCE)
app.config["LINK_DOWNLOADER"] = link_download.LinkDownloader()  # the tests swap in a fake one


def download_link(url, max_bytes, deadline=link_download.DEADLINE):
    """Downloads a PDF/DOCX from url (link_download.Download); raises link_download.DownloadError."""
    if not isinstance(url, str) or not url.strip():
        raise link_download.DownloadError("invalid_url")
    if not _link_slots.acquire(blocking=False):
        raise link_download.DownloadError("downloads_busy", status=503)
    try:
        return app.config["LINK_DOWNLOADER"].download(url, max_bytes, deadline)
    finally:
        _link_slots.release()


@app.route("/api/upload-url", methods=["POST"])
@allow("admin")
def upload_url():
    """Downloads a PDF/DOCX from a link into the main database's folder and queues it."""
    data = request.get_json(force=True, silent=True) or {}
    try:
        download = download_link(data.get("url"), ADMIN_LINK_MAX_BYTES, ADMIN_LINK_DEADLINE)
    except link_download.DownloadError as e:
        return web_auth.error(e.status, e.code, str(e))

    with download:
        safe_name = secure_filename(download.name)
        if not safe_name.lower().endswith(download.ext):  # e.g. a name without Latin letters
            safe_name = "downloaded_document" + download.ext
        os.makedirs(DATA_DIR, exist_ok=True)
        dest = os.path.join(DATA_DIR, safe_name)
        with open(dest, "wb") as out:
            shutil.copyfileobj(download.file, out, 1024 * 1024)

    queue_main_files([dest])
    return jsonify({"ok": True, "saved": [safe_name]})


@app.route("/api/ingest-status", methods=["GET"])
@allow("admin")
def ingest_status_route():
    """Current ingestion status (polled by the frontend)."""
    with _ingest_lock:
        return jsonify(dict(_ingest_status))


# ── My Documents: each user's and guest's own workspace (see workspaces.py) ──
# Every route works on the signed-in account's own documents only; a document id of another
# account is simply not found.
UPLOAD_OVERHEAD = 1024 * 1024  # room for the multipart headers around the uploaded files


@app.route("/api/my-documents", methods=["GET"])
@allow("user", "guest")
def my_documents():
    """The account's documents with their processing state, the space used and the limits."""
    return jsonify(workspace_manager().overview(web_auth.current_user()))


@app.route("/api/my-documents", methods=["POST"])
@allow("user", "guest")
def upload_my_documents():
    """Uploads PDF/DOCX files ("file" fields) and queues them for processing."""
    user = web_auth.current_user()
    manager = workspace_manager()
    free = manager.quota_for(user.id, user.role).max_bytes - manager.store.usage(user.id).bytes
    if free <= 0:
        return web_auth.error(413, "quota_exceeded", workspaces.MESSAGES["quota_exceeded"])
    # A body larger than the free space could never be stored, so it is refused before it is read
    request.max_content_length = free + UPLOAD_OVERHEAD

    files = [f for f in request.files.getlist("file") if f and f.filename]
    if not files:
        return web_auth.error(400, "no_file", "No file was sent.")
    try:
        saved, refused = manager.upload(user, files)
    except workspaces.WorkspaceError as e:
        return web_auth.error(e.status, e.code, str(e))
    if not saved:
        code = refused[0]["code"] if refused else "no_file"
        return jsonify({"error": workspaces.MESSAGES.get(code, code), "code": code, "refused": refused}), 400
    return jsonify({"saved": [doc.public() for doc in saved], "refused": refused}), 201


@app.route("/api/my-documents/link", methods=["POST"])
@allow("user", "guest")
def add_my_document_from_link():
    """Downloads a PDF/DOCX from a link ({"url": ...}) and queues it like an uploaded file."""
    user = web_auth.current_user()
    data = request.get_json(force=True, silent=True) or {}
    url = data.get("url")
    if not isinstance(url, str) or not url.strip():
        return web_auth.error(400, "invalid_url", link_download.MESSAGES["invalid_url"])
    manager = workspace_manager()
    quota = manager.quota_for(user.id, user.role)
    free = quota.max_bytes - manager.store.usage(user.id).bytes
    if free <= 0:
        return web_auth.error(413, "quota_exceeded", workspaces.MESSAGES["quota_exceeded"])
    too_many = web_auth.count_link_download(user.id)
    if too_many:
        return too_many

    try:
        download = download_link(url, min(quota.max_file_bytes, free))
    except link_download.DownloadError as e:
        if e.code == "file_too_large" and free < quota.max_file_bytes:
            return web_auth.error(413, "quota_exceeded", workspaces.MESSAGES["quota_exceeded"])
        return web_auth.error(e.status, e.code, str(e))
    with download:
        try:
            saved, refused = manager.upload(user, [SimpleNamespace(filename=download.name, stream=download.file)])
        except workspaces.WorkspaceError as e:
            return web_auth.error(e.status, e.code, str(e))
    if not saved:
        code = refused[0]["code"] if refused else "upload_failed"
        return jsonify({"error": workspaces.MESSAGES.get(code, code), "code": code, "refused": refused}), 400
    return jsonify({"saved": [doc.public() for doc in saved], "refused": refused}), 201


@app.route("/api/my-documents/<doc_id>", methods=["DELETE"])
@allow("user", "guest")
def delete_my_document(doc_id):
    try:
        doc = workspace_manager().delete_document(web_auth.current_user(), doc_id)
    except workspaces.WorkspaceError as e:
        return web_auth.error(e.status, e.code, str(e))
    return jsonify({"ok": True, "deleted": doc.id})


@app.route("/api/my-documents/<doc_id>/file")
@allow("user", "guest")
def my_document_file(doc_id):
    """Opens an uploaded document (the links under answers point here, with #page=N)."""
    manager = workspace_manager()
    doc = manager.store.get(doc_id, owner=web_auth.current_user().id)
    path = manager.file_path(doc) if doc is not None and doc.status != "failed" else None
    if path is None or not os.path.isfile(path):
        return web_auth.error(404, "not_found", workspaces.MESSAGES["not_found"])
    return send_file(path, mimetype=workspaces.ALLOWED_TYPES[doc.ext], as_attachment=doc.ext != ".pdf",
                     download_name=doc.name, max_age=0)


@app.errorhandler(413)
def request_too_large(error):
    if request.path.startswith("/api/"):
        return web_auth.error(413, "too_large", "The upload is too large.")
    return error


@app.route("/api/rag-config", methods=["GET"])
@allow("admin")
def get_rag_config():
    return jsonify(_rag_config())


def _rag_config():
    """The current RAG configuration; it applies to the questions of all accounts."""
    import rag_engine
    return {
        "use_reranker":    rag_engine.USE_RERANKER,
        "use_hybrid":      rag_engine.USE_HYBRID,
        "reranker_model":  rag_engine.RERANKER_MODEL,
        "initial_top_k":  rag_engine.INITIAL_TOP_K,
        "top_k":          rag_engine.TOP_K,
        "temperature":    rag_engine.TEMPERATURE,
        "score_threshold": rag_engine.SCORE_THRESHOLD,
    }


@app.route("/api/rag-config", methods=["POST"])
@allow("admin")
def set_rag_config():
    """Updates RAG parameters at runtime and saves them for the next start."""
    _apply_rag_config(request.get_json(force=True))
    web_auth.store().set_setting("rag_config", _rag_config())
    return jsonify({"ok": True})


def _load_rag_config():
    """Run once when the server starts: restores the parameters an admin saved."""
    try:
        saved = app.config["USER_STORE"].get_setting("rag_config")
        if saved:
            _apply_rag_config(saved)
            log.info("Search settings restored: %s", ", ".join(f"{name}={value}" for name, value in _rag_config().items()))
    except Exception:
        log.exception("Could not restore the search settings, using the defaults")


def _apply_rag_config(data):
    import rag_engine

    if "use_reranker" in data:
        val = bool(data["use_reranker"])
        rag_engine.USE_RERANKER = val
        # Update the threshold when the reranker setting changes
        rag_engine.SCORE_THRESHOLD = -2.0 if val else 0.50

    if "use_hybrid" in data:
        rag_engine.USE_HYBRID = bool(data["use_hybrid"])

    if "reranker_model" in data:
        new_model = str(data["reranker_model"])
        if new_model != rag_engine.RERANKER_MODEL:
            rag_engine.RERANKER_MODEL = new_model
            rag_engine._reranker_instance = None # Drop the model from memory so the new one is loaded next time

    if "initial_top_k" in data:
        v = int(data["initial_top_k"])
        if 5 <= v <= 200:
            rag_engine.INITIAL_TOP_K = v

    if "top_k" in data:
        v = int(data["top_k"])
        if 1 <= v <= 50:
            rag_engine.TOP_K = v

    if "temperature" in data:
        v = float(data["temperature"])
        if 0.0 <= v <= 2.0:
            rag_engine.TEMPERATURE = v

    if "score_threshold" in data:
        v = float(data["score_threshold"])
        rag_engine.SCORE_THRESHOLD = v


# ── Background clean-up ───────────────────────────────────────────────────────
CLEANUP_INTERVAL = 15 * 60  # seconds between clean-ups while the app runs


def _back_up_accounts():
    """The daily copy of the accounts and the admins' chats; a failure must not stop anything else."""
    try:
        path = app.config["USER_STORE"].back_up()
        if path:
            log.info("Accounts and chats backed up to %s", os.path.basename(path))
    except Exception:
        log.exception("Could not back up the accounts and chats")


def start_background_work():
    """Run once when the server starts, before it serves requests."""
    _back_up_accounts()
    users = app.config["USER_STORE"]
    expired = users.purge_expired_guests()
    if expired:
        log.info("Deleted %d expired guest account(s)", len(expired))
    # Deletes the workspaces of accounts that are gone (including the guests above), frees the
    # space of deleted vector collections and continues documents left unfinished at the last stop
    summary = workspace_manager().start()
    if summary["removed"] or summary["resumed"]:
        log.info("Workspaces: deleted %d of removed accounts, continuing %d unfinished document(s)",
                 summary["removed"], summary["resumed"])
    threading.Thread(target=_clean_up_regularly, name="clean-up", daemon=True).start()


def _clean_up_regularly():
    """Makes the daily backup and deletes expired guests and the workspaces of deleted accounts
    (e.g. from manage_users.py)."""
    while True:
        time.sleep(CLEANUP_INTERVAL)
        _back_up_accounts()
        try:
            app.config["USER_STORE"].purge_expired_guests()
            workspace_manager().collect_garbage()
        except Exception:
            log.exception("Clean-up failed")


# ── Entry Point ───────────────────────────────────────────────────────────────

if __name__ == "__main__":
    setup_logging(os.path.join(auth.user_data_dir(), "logs"))
    # DOMAIN is set on the server (Docker behind Caddy), where the site is reached by its domain name
    log.info("CHaRM-AI started: open %s (the AI models are loaded with the first question)",
             "https://" + os.environ["DOMAIN"] if os.getenv("DOMAIN") else "http://localhost:5000")

    _load_rag_config()
    start_background_work()
    users = app.config["USER_STORE"]
    if users.count_admins() == 0:
        log.warning("No admin account yet. Create one with: python scripts/manage_users.py add-admin <name> "
                    "(in Docker: docker compose exec app python scripts/manage_users.py add-admin <name>)")

    # Listen on localhost only by default. On the server the app runs in Docker behind Caddy,
    # which serves it over HTTPS (see README, Deployment), and APP_HOST=0.0.0.0 is set there.
    host = os.getenv("APP_HOST", "127.0.0.1")
    # waitress, a production web server (Flask's own one is for development only). One process
    # with threads: the upload queue and Chroma must not be shared by several processes.
    # Proxy headers are left to ProxyFix (TRUSTED_PROXY_COUNT): by default waitress removes them,
    # and every visitor would seem to come from the proxy, sharing one set of sign-in limits.
    serve(app, host=host, port=5000, threads=16,
          max_request_body_size=app.config["MAX_CONTENT_LENGTH"],
          clear_untrusted_proxy_headers=False)
