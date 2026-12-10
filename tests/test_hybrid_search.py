"""
Tests for the hybrid retrieval logic in src/rag_engine.py.

The vector store, keyword index, reranker and Groq client are replaced with small fakes,
so these tests need no models, database or network access.

Run from the project root:
    python -m unittest discover -s tests -v
"""
import os
import sys
import unittest
from types import SimpleNamespace

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src"))
os.environ.setdefault("GROQ_API_KEY", "test-key")
import rag_engine


def chunk(chunk_id):
    return {"source": f"{chunk_id}.pdf", "page": "1"}


class FakeStore:
    """Semantic search returns d1 (cosine 0.8) and d2 (cosine 0.6)."""
    def __init__(self, keyword_cosines=None):
        self.keyword_cosines = keyword_cosines or {}
        self.cosine_requests = []

    def embed_query(self, query):
        return [1.0, 0.0]

    def search_by_embedding(self, query_embedding, top_k=5):
        ids = ["d1", "d2"][:top_k]
        cosines = {"d1": 0.8, "d2": 0.6}
        return {
            "ids": [ids],
            "documents": [[f"text of {i}" for i in ids]],
            "metadatas": [[chunk(i) for i in ids]],
            "distances": [[2 * (1 - cosines[i]) for i in ids]],  # squared L2 of normalized vectors
        }

    def cosine_similarities(self, query_embedding, ids):
        self.cosine_requests.append(list(ids))
        return {i: self.keyword_cosines[i] for i in ids if i in self.keyword_cosines}


class FakeKeywordIndex:
    """Keyword search returns k1 (keyword-only hit) and d2 (also found by semantic search)."""
    def __init__(self, db_path):
        self.db_path = db_path
        self.queries = []

    def search(self, query, k=20):
        self.queries.append(query)
        return [{"id": i, "text": f"text of {i}", "metadata": chunk(i)} for i in ["k1", "d2"][:k]]


class FakeReranker:
    def __init__(self, scores):
        self.scores = scores
        self.pairs = []

    def predict(self, pairs):
        self.pairs = pairs
        return [self.scores[doc.replace("text of ", "")] for _, doc in pairs]


class FakeGroq:
    def __init__(self):
        self.calls = []
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

    def _create(self, **kwargs):
        self.calls.append(kwargs)
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content="answer"))])


SAVED_SETTINGS = ["USE_HYBRID", "USE_RERANKER", "TOP_K", "INITIAL_TOP_K", "SCORE_THRESHOLD",
                  "KEYWORD_INDEX_PATH", "_store_instance", "_keyword_index", "_groq_client",
                  "_reranker_instance", "_keyword_index_warned"]


class HybridSearchTests(unittest.TestCase):
    def setUp(self):
        self.saved = {name: getattr(rag_engine, name) for name in SAVED_SETTINGS}
        rag_engine.USE_HYBRID = True
        rag_engine.USE_RERANKER = False
        rag_engine.TOP_K = 3
        rag_engine.INITIAL_TOP_K = 3
        rag_engine.SCORE_THRESHOLD = 0.50
        rag_engine.KEYWORD_INDEX_PATH = "fake-index"
        self.store = FakeStore(keyword_cosines={"k1": 0.7})
        self.keyword_index = FakeKeywordIndex("fake-index")
        self.groq = FakeGroq()
        rag_engine._store_instance = self.store
        rag_engine._keyword_index = self.keyword_index
        rag_engine._groq_client = self.groq

    def tearDown(self):
        for name, value in self.saved.items():
            setattr(rag_engine, name, value)

    def context_ids(self, result):
        """Chunk IDs in the order they appear in the LLM context."""
        return [line.split(":")[1].strip().split(".pdf")[0]
                for line in result["context"].splitlines() if line.startswith("[Source")]

    def test_rrf_puts_items_found_by_both_searches_first(self):
        fused = rag_engine._reciprocal_rank_fusion([["d1", "d2"], ["k1", "d2"]])
        self.assertEqual(fused, ["d2", "d1", "k1"])

    def test_hybrid_adds_keyword_only_hits(self):
        result = rag_engine.ask("Goreme 2015")
        self.assertEqual(self.context_ids(result), ["d2", "d1", "k1"])
        # Only the keyword-only hit needs its cosine similarity computed
        self.assertEqual(self.store.cosine_requests, [["k1"]])
        self.assertIn("Similarity: 0.700", result["context"])

    def test_keyword_only_hit_below_threshold_is_dropped(self):
        self.store.keyword_cosines = {"k1": 0.3}
        result = rag_engine.ask("Goreme 2015")
        self.assertEqual(self.context_ids(result), ["d2", "d1"])

    def test_hybrid_off_uses_semantic_search_only(self):
        rag_engine.USE_HYBRID = False
        result = rag_engine.ask("Goreme 2015")
        self.assertEqual(self.context_ids(result), ["d1", "d2"])
        self.assertEqual(self.keyword_index.queries, [])

    def test_missing_keyword_index_falls_back_to_semantic(self):
        rag_engine._keyword_index = None
        rag_engine.KEYWORD_INDEX_PATH = os.path.join(os.path.dirname(__file__), "no_such_index.sqlite3")
        result = rag_engine.ask("Goreme 2015")
        self.assertEqual(self.context_ids(result), ["d1", "d2"])

    def test_reranker_scores_all_fused_candidates(self):
        rag_engine.USE_RERANKER = True
        rag_engine.SCORE_THRESHOLD = -2.0
        reranker = FakeReranker({"d1": -5.0, "d2": 1.0, "k1": 3.0})
        rag_engine._reranker_instance = reranker
        result = rag_engine.ask("Goreme 2015")
        self.assertEqual(len(reranker.pairs), 3)
        # Sorted by reranker score; d1 is below the logit threshold
        self.assertEqual(self.context_ids(result), ["k1", "d2"])
        self.assertEqual(self.store.cosine_requests, [])  # not needed when the reranker scores everything

    def test_unknown_model_falls_back_to_default_with_reasoning_settings(self):
        rag_engine.ask("Goreme 2015", model="llama-3.1-8b-instant")
        call = self.groq.calls[-1]
        self.assertEqual(call["model"], rag_engine.LLM_MODEL)
        if rag_engine.LLM_MODEL.startswith("openai/gpt-oss"):
            self.assertEqual(call["reasoning_effort"], rag_engine.REASONING_EFFORT)
            self.assertFalse(call["include_reasoning"])


if __name__ == "__main__":
    unittest.main()
