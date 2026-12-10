"""
keyword_index.py — Keyword (BM25) index for hybrid search.

Dense embeddings capture meaning well but are weak at exact tokens such as
site names, years and codes. This module keeps an SQLite FTS5 full-text index
of the same chunks that are stored in ChromaDB and ranks matches with BM25.
rag_engine.py fuses the keyword results with the semantic search results.

The index is a single SQLite file (no extra service or dependency):
  chunks      regular table holding chunk_id, source, page and text
  chunks_fts  FTS5 index over chunks.text and chunks.source (external content)

Build it once from the existing ChromaDB data with:
    python scripts/build_keyword_index.py
After that, VectorStore keeps it in sync when documents are added.
"""
import os
import re
import sqlite3
from contextlib import closing
from typing import Any, Dict, List

PROJECT_ROOT       = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEFAULT_INDEX_PATH = os.path.join(PROJECT_ROOT, "keyword_index", "keyword_index.sqlite3")

# BM25 column weights. The source file name usually contains the site name and year
# (e.g. abe_aachen_cathedral_1978.pdf), so it is indexed too, with a lower weight than the text.
TEXT_WEIGHT     = 1.0
SOURCE_WEIGHT   = 0.5
MAX_QUERY_TERMS = 12

# 'porter' stems English words (threats -> threat); 'remove_diacritics 2' makes
# Göreme / Goreme and Çatalhöyük / Catalhoyuk match each other.
TABLES_SQL = """
CREATE TABLE IF NOT EXISTS chunks (
    id       INTEGER PRIMARY KEY,
    chunk_id TEXT NOT NULL UNIQUE,
    source   TEXT,
    page     TEXT,
    text     TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_chunks_source ON chunks(source);
CREATE VIRTUAL TABLE IF NOT EXISTS chunks_fts USING fts5(
    text, source,
    content='chunks', content_rowid='id',
    tokenize='porter unicode61 remove_diacritics 2'
);
"""

# Keep the full-text index in sync with the chunks table
TRIGGERS_SQL = """
CREATE TRIGGER IF NOT EXISTS chunks_after_insert AFTER INSERT ON chunks BEGIN
    INSERT INTO chunks_fts(rowid, text, source) VALUES (new.id, new.text, new.source);
END;
CREATE TRIGGER IF NOT EXISTS chunks_after_delete AFTER DELETE ON chunks BEGIN
    INSERT INTO chunks_fts(chunks_fts, rowid, text, source) VALUES ('delete', old.id, old.text, old.source);
END;
CREATE TRIGGER IF NOT EXISTS chunks_after_update AFTER UPDATE ON chunks BEGIN
    INSERT INTO chunks_fts(chunks_fts, rowid, text, source) VALUES ('delete', old.id, old.text, old.source);
    INSERT INTO chunks_fts(rowid, text, source) VALUES (new.id, new.text, new.source);
END;
"""

# ON CONFLICT ... DO UPDATE (not INSERT OR REPLACE) so that the update trigger fires
UPSERT_SQL = """
INSERT INTO chunks (chunk_id, source, page, text) VALUES (?, ?, ?, ?)
ON CONFLICT(chunk_id) DO UPDATE SET
    source = excluded.source, page = excluded.page, text = excluded.text
"""

SEARCH_SQL = """
SELECT c.chunk_id, c.source, c.page, c.text
FROM (
    SELECT rowid, rank FROM chunks_fts
    WHERE chunks_fts MATCH ? AND rank MATCH ?
    ORDER BY rank
    LIMIT ?
) AS hits
JOIN chunks AS c ON c.id = hits.rowid
ORDER BY hits.rank
"""

# Words that carry no search value (question phrasing). English + Turkish, since users ask in both.
STOPWORDS = frozenset("""
a about above after again against all also am an and any are as at be because been before being
below between both but by can could did do does doing done down during each few for from further
had has have having he her here hers him his how i if in into is it its itself just me more most my
no nor not now of off on once only or other our ours out over own same she should so some such than
that the their theirs them then there these they this those through to too under until up very was
we were what when where which while who whom whose why will with would you your yours
please tell explain describe list give show mention mentioned according regarding document documents
text texts information info pdf doc docx
ve veya ile bir bu şu da de mi mı mu mü ne neler nedir nelerdir nasıl neden niçin hangi hangisi
hangileri kim kimdir nerede nereden nereye için gibi kadar daha en çok az olan olarak oldu olduğu
ise ama fakat ancak her hem ki göre hakkında belge belgeler belgelerde belgede doküman dokümanlar
dokümanlarda var yok midir mıdır mudur müdür
""".split())

_TOKEN_RE = re.compile(r"\w+", re.UNICODE)


def extract_terms(query: str, max_terms: int = MAX_QUERY_TERMS) -> List[str]:
    """Turns a natural-language question into a list of search terms (stopwords removed, years kept)."""
    # Turkish capital İ would lowercase to 'i' + a combining dot and split the word; map it to a plain 'i'
    text = query.replace("İ", "i").lower()
    terms: List[str] = []
    for token in _TOKEN_RE.findall(text):
        token = token.strip("_")
        if not token or token in STOPWORDS:
            continue
        if len(token) < 2 and not token.isdigit():
            continue
        if token not in terms:
            terms.append(token)
    return terms[:max_terms]


def build_match_expression(terms: List[str]) -> str:
    """FTS5 query: every term quoted (so it is never parsed as an operator), joined with OR."""
    return " OR ".join('"' + term.replace('"', '""') + '"' for term in terms)


class KeywordIndex:
    """SQLite FTS5 (BM25) index of the chunks stored in ChromaDB."""

    def __init__(self, db_path: str = DEFAULT_INDEX_PATH):
        self.db_path = db_path

    def exists(self) -> bool:
        return os.path.exists(self.db_path)

    def _connect(self) -> sqlite3.Connection:
        # A new short-lived connection per call: safe across Flask's request threads
        return sqlite3.connect(self.db_path, timeout=30)

    def create_schema(self):
        """Creates the tables and triggers (no-op if they already exist)."""
        os.makedirs(os.path.dirname(os.path.abspath(self.db_path)), exist_ok=True)
        with closing(self._connect()) as conn:
            conn.execute("PRAGMA journal_mode=WAL")  # readers are not blocked while documents are added
            conn.executescript(TABLES_SQL + TRIGGERS_SQL)

    def add_chunks(self, ids: List[str], texts: List[str], metadatas: List[Dict[str, Any]]):
        """Adds or updates chunks (same IDs as in ChromaDB)."""
        if not ids:
            return
        if not self.exists():
            self.create_schema()
        rows = [
            (chunk_id, str(meta.get("source", "")), str(meta.get("page", "")), text)
            for chunk_id, text, meta in zip(ids, texts, metadatas)
        ]
        with closing(self._connect()) as conn:
            with conn:  # one transaction
                conn.executemany(UPSERT_SQL, rows)

    def delete_source(self, source: str) -> int:
        """Removes every chunk of the given source file. Returns the number of removed chunks."""
        if not self.exists():
            return 0
        with closing(self._connect()) as conn:
            with conn:
                return conn.execute("DELETE FROM chunks WHERE source = ?", (source,)).rowcount

    def count(self) -> int:
        if not self.exists():
            return 0
        with closing(self._connect()) as conn:
            return conn.execute("SELECT COUNT(*) FROM chunks").fetchone()[0]

    def search(self, query: str, k: int = 20) -> List[Dict[str, Any]]:
        """
        Returns up to k chunks ranked by BM25, best first:
        [{"id": chunk_id, "text": ..., "metadata": {"source": ..., "page": ...}}, ...]
        Returns an empty list if the index does not exist or the query has no usable terms.
        """
        terms = extract_terms(query)
        if not terms or not self.exists():
            return []
        rank_function = f"bm25({TEXT_WEIGHT}, {SOURCE_WEIGHT})"
        try:
            with closing(self._connect()) as conn:
                rows = conn.execute(
                    SEARCH_SQL, (build_match_expression(terms), rank_function, k)
                ).fetchall()
        except sqlite3.Error as e:
            # Keyword search is an extra signal: never let it break the chat
            print(f"[keyword_index] Search failed: {e}")
            return []
        return [
            {"id": chunk_id, "text": text, "metadata": {"source": source, "page": page}}
            for chunk_id, source, page, text in rows
        ]
