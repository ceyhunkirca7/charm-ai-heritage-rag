"""
app.py — CHaRM-AI Flask web server
Exposes the RAG engine as an HTTP API and serves the user interface.
"""
import os
import sys
import json
import threading
from flask import Flask, request, jsonify, render_template, Response, stream_with_context, send_from_directory
from flask_cors import CORS
from werkzeug.utils import secure_filename
import requests
import re
from urllib.parse import urlparse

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

app = Flask(__name__)
app.config['SEND_FILE_MAX_AGE_DEFAULT'] = 0
app.config['MAX_CONTENT_LENGTH']        = MAX_MB * 1024 * 1024
CORS(app)

@app.after_request
def add_no_cache_headers(response):
    response.headers['Cache-Control'] = 'no-store, no-cache, must-revalidate, max-age=0'
    response.headers['Pragma']        = 'no-cache'
    response.headers['Expires']       = '0'
    return response


# ── Ingestion status tracking ─────────────────────────────────────────────────
_ingest_lock   = threading.Lock()
_ingest_status = {
    "running":      False,
    "current":      0,
    "total":        0,
    "current_file": "",
    "done":         False,
    "error":        None,
    "added":        0,
}


def run_ingest_background(specific_files=None):
    """Runs the ingestion logic in the background. If specific_files is given, only those files are processed."""
    global _ingest_status

    with _ingest_lock:
        _ingest_status.update({
            "running": True, "done": False, "error": None,
            "current": 0, "total": 0, "current_file": "", "added": 0,
            "current_chunk": 0, "total_chunks": 0
        })

    try:
        from document_processor import DocumentProcessor
        from vector_store import VectorStore

        CHUNK_SIZE    = 1000
        CHUNK_OVERLAP = 150
        BATCH_SIZE    = 50
        COLL_NAME     = "architecture_docs"
        DB_PATH       = os.path.join(BASE_DIR, "chroma_db")

        if specific_files is not None:
            new_docs = specific_files
        else:
            all_docs  = _find_all_docs(DATA_DIR)
            processed = _load_processed()
            new_docs  = [p for p in all_docs if os.path.basename(p) not in processed]

        with _ingest_lock:
            _ingest_status["total"] = len(new_docs)

        if not new_docs:
            with _ingest_lock:
                _ingest_status.update({"running": False, "done": True})
            return

        processor = DocumentProcessor(chunk_size=CHUNK_SIZE, chunk_overlap=CHUNK_OVERLAP)
        store     = VectorStore(db_path=DB_PATH, collection_name=COLL_NAME)

        for idx, file_path in enumerate(new_docs, 1):
            fname = os.path.basename(file_path)
            with _ingest_lock:
                _ingest_status["current"]      = idx
                _ingest_status["current_file"] = fname
                _ingest_status["current_chunk"] = 0
                _ingest_status["total_chunks"] = 0

            pages = processor.extract_text(file_path)
            if not pages:
                continue

            chunks = processor.split_documents(pages)

            with _ingest_lock:
                _ingest_status["total_chunks"] = len(chunks)
                _ingest_status["current_chunk"] = 0

            for batch_start in range(0, len(chunks), BATCH_SIZE):
                batch = chunks[batch_start: batch_start + BATCH_SIZE]
                store.add_chunks(batch)

                with _ingest_lock:
                    _ingest_status["current_chunk"] += len(batch)

            with open(LOG_FILE, "a", encoding="utf-8") as f:
                f.write(fname + "\n")

            with _ingest_lock:
                _ingest_status["added"] += 1

    except Exception as e:
        with _ingest_lock:
            _ingest_status["error"] = str(e)
    finally:
        with _ingest_lock:
            _ingest_status["running"]      = False
            _ingest_status["done"]         = True
            _ingest_status["current_file"] = ""


def _find_all_docs(root_dir):
    files = []
    for dirpath, _, filenames in os.walk(root_dir):
        for fname in filenames:
            if os.path.splitext(fname)[1].lower() in ALLOWED_EXT:
                files.append(os.path.join(dirpath, fname))
    return sorted(files)


def _load_processed():
    if not os.path.exists(LOG_FILE):
        return set()
    with open(LOG_FILE, "r", encoding="utf-8") as f:
        return set(line.strip() for line in f if line.strip())


# ── RAG engine ────────────────────────────────────────────────────────────────
_rag_ready = False

def init_rag():
    global _rag_ready
    if not _rag_ready:
        from rag_engine import ask
        _rag_ready = True


# ═══════════════════════════════════════════════════════════════════
# ROUTES
# ═══════════════════════════════════════════════════════════════════

@app.route("/")
def index():
    return render_template("index.html")


@app.route("/api/chat", methods=["POST"])
def chat():
    data    = request.get_json(force=True)
    message = (data.get("message") or "").strip()
    model   = data.get("model") or None  # Model selected in the UI
    if not message:
        return jsonify({"error": "Message cannot be empty."}), 400

    def generate():
        try:
            from rag_engine import ask
            result  = ask(message, model=model)
            answer  = result.get("answer", "")
            sources = result.get("sources", [])

            words = answer.split(" ")
            for i, word in enumerate(words):
                chunk   = word if i == 0 else " " + word
                payload = json.dumps({"type": "token", "content": chunk})
                yield f"data: {payload}\n\n"

            # Send sources in a structured format (name + page)
            structured_sources = result.get("structured_sources", [])
            yield f"data: {json.dumps({'type': 'sources', 'content': structured_sources})}\n\n"
            yield f"data: {json.dumps({'type': 'done'})}\n\n"
        except Exception as e:
            yield f"data: {json.dumps({'type': 'error', 'content': str(e)})}\n\n"

    return Response(
        stream_with_context(generate()),
        mimetype="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"}
    )


@app.route("/api/serve-doc/<path:filename>")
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
        print(f"Warning: could not delete '{safe_name}' from the keyword index: {e}")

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

    if not _ingest_status["running"]:
        full_paths = [os.path.join(DATA_DIR, name) for name in saved]
        t = threading.Thread(target=run_ingest_background, args=(full_paths,), daemon=True)
        t.start()

    return jsonify({
        "message": f"{len(saved)} file(s) uploaded, processing started.",
        "saved":   saved,
        "skipped": skipped,
    })

@app.route("/api/upload-url", methods=["POST"])
def upload_url():
    """Downloads a PDF from the given URL and triggers ingestion."""
    data = request.get_json(force=True)
    if not data or "url" not in data:
        return jsonify({"error": "URL not provided."}), 400

    url = data["url"].strip()
    if not url.startswith("http"):
        url = "https://" + url

    try:
        headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
        }
        r = requests.get(url, stream=True, timeout=30, headers=headers)
        r.raise_for_status()

        content_type = r.headers.get("Content-Type", "")
        # UNESCO documents usually return "application/pdf"
        if "pdf" not in content_type.lower() and "document" not in content_type.lower():
            return jsonify({"error": f"Invalid file type ({content_type}). Only PDF/DOCX are supported."}), 400

        # Determine the file name
        filename = None
        cd = r.headers.get("Content-Disposition")
        if cd:
            match = re.search(r'filename="?([^"]+)"?', cd)
            if match:
                filename = match.group(1)

        if not filename:
            parsed = urlparse(url)
            basename = os.path.basename(parsed.path)
            if basename:
                filename = basename
                if not filename.lower().endswith(".pdf"):
                    filename += ".pdf"
            else:
                filename = "downloaded_document.pdf"

        safe_name = secure_filename(filename)
        if not safe_name:
            safe_name = "downloaded_document.pdf"

        os.makedirs(DATA_DIR, exist_ok=True)
        dest = os.path.join(DATA_DIR, safe_name)

        with open(dest, 'wb') as f:
            for chunk in r.iter_content(chunk_size=8192):
                if chunk:
                    f.write(chunk)

        # Start ingestion
        if not _ingest_status["running"]:
            t = threading.Thread(target=run_ingest_background, args=([dest],), daemon=True)
            t.start()

        return jsonify({"ok": True, "saved": [safe_name]})

    except Exception as e:
        return jsonify({"error": f"Download error: {str(e)}"}), 500


@app.route("/api/ingest-status", methods=["GET"])
def ingest_status_route():
    """Current ingestion status (polled by the frontend)."""
    with _ingest_lock:
        return jsonify(dict(_ingest_status))


@app.route("/api/rag-config", methods=["GET"])
def get_rag_config():
    """Returns the current RAG configuration."""
    import rag_engine
    return jsonify({
        "use_reranker":    rag_engine.USE_RERANKER,
        "use_hybrid":      rag_engine.USE_HYBRID,
        "reranker_model":  rag_engine.RERANKER_MODEL,
        "initial_top_k":  rag_engine.INITIAL_TOP_K,
        "top_k":          rag_engine.TOP_K,
        "temperature":    rag_engine.TEMPERATURE,
        "score_threshold": rag_engine.SCORE_THRESHOLD,
    })


@app.route("/api/rag-config", methods=["POST"])
def set_rag_config():
    """Updates RAG parameters at runtime."""
    import rag_engine
    data = request.get_json(force=True)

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

    return jsonify({"ok": True})


# ── Entry Point ───────────────────────────────────────────────────────────────

if __name__ == "__main__":
    print("=" * 60)
    print("  Starting the CHaRM-AI web interface...")
    print("  Open http://localhost:5000 in your browser")
    print("  (AI models will be loaded when the first question is asked)")
    print("=" * 60)
    # Listen on localhost only by default: the API has no authentication yet,
    # so it must not be reachable from the network. Override with APP_HOST=0.0.0.0 in .env if needed.
    host = os.getenv("APP_HOST", "127.0.0.1")
    app.run(debug=False, host=host, port=5000, threaded=True)
