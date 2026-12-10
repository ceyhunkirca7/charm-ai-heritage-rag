"""
build_keyword_index.py — Builds the keyword (BM25) index used by hybrid search
from the chunks already stored in ChromaDB. No re-embedding is needed.

Usage (from the project root):
    python scripts/build_keyword_index.py

Reads chroma_db/chroma.sqlite3 (read-only) and writes keyword_index/keyword_index.sqlite3.
The index is built in a temporary file and only replaces the existing index at the end,
so a running app never sees a half-built index.
"""
import os
import sys
import time
import sqlite3
from contextlib import closing

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(PROJECT_ROOT, "src"))
from keyword_index import DEFAULT_INDEX_PATH, TABLES_SQL, TRIGGERS_SQL

CHROMA_SQLITE   = os.path.join(PROJECT_ROOT, "chroma_db", "chroma.sqlite3")
COLLECTION_NAME = "architecture_docs"
BATCH_SIZE      = 20000

# ChromaDB keeps each chunk's text and metadata as key/value rows in embedding_metadata
READ_BATCH_SQL = """
SELECT e.embedding_id,
       MAX(CASE WHEN m.key = 'source' THEN m.string_value END),
       MAX(CASE WHEN m.key = 'page' THEN COALESCE(m.string_value, CAST(m.int_value AS TEXT)) END),
       MAX(CASE WHEN m.key = 'chroma:document' THEN m.string_value END)
FROM embeddings AS e
JOIN embedding_metadata AS m ON m.id = e.id
WHERE e.segment_id = ? AND e.id BETWEEN ? AND ?
GROUP BY e.id
"""


def find_metadata_segment(chroma: sqlite3.Connection) -> str:
    row = chroma.execute(
        """SELECT s.id FROM segments AS s JOIN collections AS c ON s.collection = c.id
           WHERE c.name = ? AND s.scope = 'METADATA'""",
        (COLLECTION_NAME,),
    ).fetchone()
    if not row:
        sys.exit(f"Collection '{COLLECTION_NAME}' not found in {CHROMA_SQLITE}")
    return row[0]


def remove_file(path: str):
    for suffix in ("", "-journal", "-wal", "-shm"):
        if os.path.exists(path + suffix):
            os.remove(path + suffix)


def main():
    if not os.path.exists(CHROMA_SQLITE):
        sys.exit(f"ChromaDB not found: {CHROMA_SQLITE}")

    start_time = time.time()
    tmp_path = DEFAULT_INDEX_PATH + ".building"
    os.makedirs(os.path.dirname(DEFAULT_INDEX_PATH), exist_ok=True)
    remove_file(tmp_path)

    chroma = sqlite3.connect(f"file:{CHROMA_SQLITE}?mode=ro", uri=True)
    segment_id = find_metadata_segment(chroma)
    min_id, max_id, total = chroma.execute(
        "SELECT MIN(id), MAX(id), COUNT(*) FROM embeddings WHERE segment_id = ?", (segment_id,)
    ).fetchone()
    print(f"Chunks in ChromaDB: {total:,}", flush=True)

    with closing(sqlite3.connect(tmp_path)) as out:
        # This file is rebuildable, so durability is traded for speed while building
        out.execute("PRAGMA journal_mode=OFF")
        out.execute("PRAGMA synchronous=OFF")
        out.execute("PRAGMA cache_size=-200000")  # ~200 MB
        out.executescript(TABLES_SQL)             # triggers are added after the bulk load

        # 1. Copy the chunks
        copied = 0
        for batch_start in range(min_id, max_id + 1, BATCH_SIZE):
            batch_end = batch_start + BATCH_SIZE - 1
            rows = chroma.execute(READ_BATCH_SQL, (segment_id, batch_start, batch_end)).fetchall()
            rows = [r for r in rows if r[3]]  # skip chunks without text
            out.executemany("INSERT INTO chunks (chunk_id, source, page, text) VALUES (?, ?, ?, ?)", rows)
            out.commit()
            copied += len(rows)
            elapsed = time.time() - start_time
            print(f"  [1/3] Copied {copied:,}/{total:,} chunks ({elapsed / 60:.1f} min)", flush=True)
        chroma.close()

        # 2. Build the full-text index in one pass (much faster than indexing row by row)
        print("  [2/3] Building the full-text index...", flush=True)
        out.execute("INSERT INTO chunks_fts(chunks_fts) VALUES('rebuild')")
        out.commit()

        # 3. Merge index segments for faster queries
        print(f"  [3/3] Optimizing ({(time.time() - start_time) / 60:.1f} min so far)...", flush=True)
        out.execute("INSERT INTO chunks_fts(chunks_fts) VALUES('optimize')")
        out.commit()

        out.executescript(TRIGGERS_SQL)
        out.execute("PRAGMA journal_mode=WAL")

    # Swap the finished index in place of the old one
    remove_file(DEFAULT_INDEX_PATH)
    os.replace(tmp_path, DEFAULT_INDEX_PATH)

    size_gb = os.path.getsize(DEFAULT_INDEX_PATH) / 1024 ** 3
    print(f"Done: {copied:,} chunks indexed in {(time.time() - start_time) / 60:.1f} min "
          f"({size_gb:.2f} GB) -> {DEFAULT_INDEX_PATH}", flush=True)


if __name__ == "__main__":
    main()
