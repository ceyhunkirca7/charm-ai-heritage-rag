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
import logging
import os
import re
import sqlite3
from contextlib import closing
from typing import Any, Dict, List

log = logging.getLogger("charm")

PROJECT_ROOT       = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEFAULT_INDEX_PATH = os.path.join(PROJECT_ROOT, "keyword_index", "keyword_index.sqlite3")

# BM25 column weights. The source file name usually contains the site name and year
# (e.g. abe_aachen_cathedral_1978.pdf), so it is indexed too, with a lower weight than the text.
TEXT_WEIGHT     = 1.0
SOURCE_WEIGHT   = 0.5
MAX_QUERY_TERMS = 12

# Terms that appear in more than this share of all chunks (e.g. 'heritage', 'national', 'park')
# are dropped from the keyword query: they barely change BM25 ranking, but scanning their huge
# posting lists makes a query take seconds instead of milliseconds. The semantic search still
# covers their meaning. Years and the rarest terms are always kept.
MAX_TERM_DOC_SHARE = 0.10
MIN_KEPT_TERMS     = 2

# Keyword search only helps questions with exact names or years in them (see specific_terms).
# A word counts as a name if it is rare in the texts AND appears in at least one document file
# name, since files are named after their site (pr_goreme_national_park_..._2014.pdf). Rarity alone
# is not enough: the texts are mostly English, so Turkish words such as 'deprem' are rare as well.
SPECIFIC_TERM_DOC_SHARE = 0.005  # at most 0.5% of the chunks: istanbul 0.28%, but climate 3%, tourism 6%
SMALL_INDEX_CHUNKS      = 1000   # below this size, shares are meaningless and only the file name check applies
_YEAR_RE = re.compile(r"^(1\d|20)\d\d$")  # 1000-2099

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
dokümanlarda var yok midir mıdır mudur müdür peki acaba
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
        self._total_chunks = None  # cached for the term filters
        self._term_stats_cache = {}  # term -> (chunks containing it, chunks whose file name contains it)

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

    def delete_chunk_prefix(self, prefix: str) -> int:
        """Removes every chunk whose ID starts with prefix (a workspace document's chunks are
        '<document id>:<n>'). Returns the number of removed chunks."""
        if not prefix or not self.exists():
            return 0
        with closing(self._connect()) as conn:
            with conn:
                return conn.execute("DELETE FROM chunks WHERE substr(chunk_id, 1, ?) = ?",
                                    (len(prefix), prefix)).rowcount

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
                terms = self._drop_common_terms(conn, terms)
                rows = conn.execute(
                    SEARCH_SQL, (build_match_expression(terms), rank_function, k)
                ).fetchall()
        except sqlite3.Error as e:
            # Keyword search is an extra signal: never let it break the chat
            log.warning("Keyword search failed: %s", e)
            return []
        return [
            {"id": chunk_id, "text": text, "metadata": {"source": source, "page": page}}
            for chunk_id, source, page, text in rows
        ]

    def specific_terms(self, query: str) -> List[str]:
        """
        The terms of the question that make a keyword search worthwhile: years, and names of
        sites, places or documents ('Göreme', 'Burra', 'Istanbul'). Returns [] for questions with
        only general words ('climate change impacts on heritage'), or if the index does not exist.
        """
        terms = extract_terms(query)
        if not terms or not self.exists():
            return []
        years = {t for t in terms if _YEAR_RE.match(t)}
        words = [t for t in terms if t not in years]
        try:
            with closing(self._connect()) as conn:
                total = self._total(conn)
                stats = self._term_stats(conn, words)
        except sqlite3.Error as e:
            log.warning("Keyword term lookup failed: %s", e)
            return sorted(years, key=terms.index)
        limit = SPECIFIC_TERM_DOC_SHARE * total
        return [t for t in terms if t in years or (
            stats[t][1] > 0 and (total < SMALL_INDEX_CHUNKS or stats[t][0] <= limit))]

    def _total(self, conn: sqlite3.Connection) -> int:
        if self._total_chunks is None:
            self._total_chunks = conn.execute("SELECT COUNT(*) FROM chunks").fetchone()[0]
        return self._total_chunks

    def _term_stats(self, conn: sqlite3.Connection, terms: List[str]) -> Dict[str, tuple]:
        """Per term: (number of chunks containing it, number of chunks whose file name contains it)."""
        result = {t: s for t in terms if (s := self._term_stats_cache.get(t)) is not None}
        todo = [t for t in terms if t not in result]
        if todo:
            # The index stores stemmed, diacritic-free tokens ('conservation' -> 'conserv'), so each
            # term is passed through the same tokenizer in a throwaway table before looking it up.
            conn.execute("CREATE VIRTUAL TABLE IF NOT EXISTS temp.term_vocab USING fts5vocab(main, chunks_fts, 'row')")
            conn.execute("CREATE VIRTUAL TABLE IF NOT EXISTS temp.term_column_vocab USING fts5vocab(main, chunks_fts, 'col')")
            conn.execute("CREATE VIRTUAL TABLE IF NOT EXISTS temp.tokenizer USING fts5(t, tokenize='porter unicode61 remove_diacritics 2')")
            conn.execute("CREATE VIRTUAL TABLE IF NOT EXISTS temp.tokenizer_vocab USING fts5vocab(temp, tokenizer, 'instance')")
            if len(self._term_stats_cache) > 10000:
                self._term_stats_cache.clear()  # keep memory bounded; counts are cheap to look up again
            for term in todo:
                conn.execute("DELETE FROM temp.tokenizer")
                conn.execute("INSERT INTO temp.tokenizer(t) VALUES (?)", (term,))
                tokens = [row[0] for row in conn.execute("SELECT term FROM temp.tokenizer_vocab")]
                in_chunks, in_file_names = 0, 0
                for token in tokens:
                    row = conn.execute("SELECT doc FROM temp.term_vocab WHERE term = ?", (token,)).fetchone()
                    in_chunks = max(in_chunks, row[0] if row else 0)
                    row = conn.execute("SELECT doc FROM temp.term_column_vocab WHERE term = ? AND col = 'source'",
                                       (token,)).fetchone()
                    in_file_names = max(in_file_names, row[0] if row else 0)
                result[term] = self._term_stats_cache[term] = (in_chunks, in_file_names)
        return result

    def _drop_common_terms(self, conn: sqlite3.Connection, terms: List[str]) -> List[str]:
        """Removes terms found in more than MAX_TERM_DOC_SHARE of the chunks (see the constant above)."""
        total = self._total(conn)
        if total < SMALL_INDEX_CHUNKS:  # small index: every query is fast anyway
            return terms
        doc_counts = {t: stats[0] for t, stats in self._term_stats(conn, terms).items()}

        limit = MAX_TERM_DOC_SHARE * total
        kept = [t for t in terms if doc_counts[t] <= limit or _YEAR_RE.match(t)]  # keep years
        if len(kept) < MIN_KEPT_TERMS:
            rarest = sorted(terms, key=doc_counts.get)[:MIN_KEPT_TERMS]
            kept = [t for t in terms if t in kept or t in rarest]  # keep the original order
        return kept
