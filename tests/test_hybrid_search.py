"""
Tests for the hybrid retrieval logic in src/rag_engine.py.

The vector store, keyword index, reranker and LLM client are replaced with small fakes,
so these tests need no models, database or network access.

Run from the project root:
    python -m unittest discover -s tests -v
"""
import os
import re
import sys
import tempfile
import unittest
from unittest import mock
from types import SimpleNamespace

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src"))
import llm_providers
import rag_engine
import workspaces


def chunk(chunk_id):
    return {"source": f"{chunk_id}.pdf", "page": "1"}


class FakeStore:
    """Semantic search returns d1 (cosine 0.8) and d2 (cosine 0.6)."""
    def __init__(self, keyword_cosines=None):
        self.keyword_cosines = keyword_cosines or {}
        self.cosine_requests = []
        self.embedded_queries = []

    def embed_query(self, query):
        self.embedded_queries.append(query)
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

    def specific_terms(self, query):
        """Treats 'goreme' as a site name and numbers as years."""
        return [w for w in re.findall(r"\w+", query.lower()) if w == "goreme" or w.isdigit()]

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


class FakeStream:
    """Like Groq's stream: a first chunk without content, the answer pieces, then a usage-only chunk."""
    def __init__(self, pieces):
        self.pieces = pieces
        self.closed = False

    def __iter__(self):
        yield SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(content=None))])
        for piece in self.pieces:
            yield SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(content=piece))])
        yield SimpleNamespace(choices=[])

    def close(self):
        self.closed = True


class FakeGroq:
    """
    Answers the follow-up rewrite call with rewrite_reply (an Exception is raised) and the answer
    call with answer_pieces, streamed when stream=True.
    """
    def __init__(self, rewrite_reply="STANDALONE", answer_pieces=("ans", "wer")):
        self.rewrite_reply = rewrite_reply
        self.answer_pieces = list(answer_pieces)
        self.calls = []
        self.streams = []
        self.route_reply = "SEARCH"
        self.route_checks = []
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

    def _create(self, **kwargs):
        prompt, message = (m["content"] for m in kwargs["messages"])
        if prompt in (rag_engine.CHAT_CHECK_PROMPT, rag_engine.CATALOG_CHECK_PROMPT):  # not counted in calls
            self.route_checks.append((prompt, message))
            if isinstance(self.route_reply, Exception):
                raise self.route_reply
            return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=self.route_reply))])
        self.calls.append(kwargs)
        if kwargs["messages"][0]["content"] == rag_engine.REWRITE_PROMPT:
            if isinstance(self.rewrite_reply, Exception):
                raise self.rewrite_reply
            return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=self.rewrite_reply))])
        if kwargs.get("stream"):
            stream = FakeStream(self.answer_pieces)
            self.streams.append(stream)
            return stream
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content="".join(self.answer_pieces)))])

    def answer_prompt(self):
        return self.calls[-1]["messages"][1]["content"]

    def rewrite_calls(self):
        return [c for c in self.calls if c["messages"][0]["content"] == rag_engine.REWRITE_PROMPT]


SAVED_SETTINGS = ["USE_HYBRID", "HYBRID_ONLY_WITH_NAMES_OR_YEARS", "USE_RERANKER", "USE_CONVERSATION_MEMORY", "TOP_K", "INITIAL_TOP_K", "SCORE_THRESHOLD",
                  "KEYWORD_INDEX_PATH", "PROCESSED_FILES", "_store_instance", "_keyword_index", "_llm",
                  "_reranker_instance", "_keyword_index_warned"]


class RagEngineTestCase(unittest.TestCase):
    """Installs the fakes and test settings in rag_engine; holds no tests itself."""
    def setUp(self):
        self.saved = {name: getattr(rag_engine, name) for name in SAVED_SETTINGS}
        rag_engine.USE_HYBRID = True
        rag_engine.HYBRID_ONLY_WITH_NAMES_OR_YEARS = True
        rag_engine.USE_CONVERSATION_MEMORY = True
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
        # Groq only, both models (the provider fallback itself is tested in test_llm_providers.py)
        rag_engine._llm = llm_providers.LLMRouter(
            {"groq": llm_providers.make_groq_provider(self.groq)},
            [("groq", llm_providers.GPT_OSS_20B), ("groq", llm_providers.GPT_OSS_120B)])

    def tearDown(self):
        for name, value in self.saved.items():
            setattr(rag_engine, name, value)

    def context_ids(self, result):
        """Chunk IDs in the order they appear in the LLM context."""
        return [line.split(":")[1].strip().split(".pdf")[0]
                for line in result["context"].splitlines() if line.startswith("[Source")]


class RoutingTests(RagEngineTestCase):
    """Small talk and questions about the collection itself are answered without searching."""
    def setUp(self):
        super().setUp()
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        rag_engine.PROCESSED_FILES = os.path.join(folder.name, "processed_files.log")
        with open(rag_engine.PROCESSED_FILES, "w", encoding="utf-8") as f:
            f.write("soc_goreme_national_park_1994.doc\nsoc_sp_goreme_national_park_2024.pdf\nmr_historic_centre_of_rome_2015_1.pdf\n"
                    "abe_goreme_national_park_icomos_1985.pdf\nvenice_charter_1964.pdf\nnotes.docx\nnotes.docx\n")

    def route(self, query, reply, history=None, workspace=None):
        self.groq.route_reply, self.groq.route_checks = reply, []
        return rag_engine.ask(query, history=history, workspace=workspace)

    def test_small_talk_is_answered_without_searching(self):
        result = self.route("selam nasılsın?", "CHAT", history=HISTORY)
        self.assertEqual((result["answer"], result["structured_sources"]), ("answer", []))
        self.assertEqual(self.store.embedded_queries, [])
        self.assertEqual(self.groq.calls[0]["messages"][0]["content"], rag_engine.CHAT_PROMPT)

    def test_everything_else_searches_the_documents(self):
        for query in ("Goreme threats", "threats in the reports"):
            for reply in ("SEARCH", "", "Göreme is a town in Turkey.", RuntimeError("limit")):
                with self.subTest(query=query, reply=reply), mock.patch.object(rag_engine, "log"):
                    self.store.embedded_queries.clear()
                    self.route(query, reply)
                    self.assertEqual(self.store.embedded_queries, [query])

    def test_which_messages_are_checked(self):
        chat, catalog = rag_engine.CHAT_CHECK_PROMPT, rag_engine.CATALOG_CHECK_PROMPT
        count = [{"question": "Kaç misyon raporu var?", "answer": "640"}]
        for query, history, prompts in (("Goreme 2015", None, []), ("threats " * 20, None, []), ("Goreme", None, [chat]),
                                        ("kaç rapor var?", None, [catalog]), ("reports since 2015", None, [catalog]),
                                        ("report " * 60, None, []), ("peki 2020?", count, [catalog]),
                                        ("listele", count, [chat, catalog]), ("how many sites?", None, [chat]), ("teşekkürler", count, [chat, catalog])):
            with self.subTest(query=query):
                self.route(query, "SEARCH", history=history)
                self.assertEqual([prompt for prompt, _ in self.groq.route_checks], prompts)

    def test_the_catalogue_is_counted_by_code(self):
        result = self.route("Göreme ile ilgili hangi belgeler var?", 'CATALOG: {"english_name": "Göreme", "from": 1990, "list": true}')
        facts = self.groq.answer_prompt()
        for fact in ("Documents in the database: 6", "2 koruma durumu raporu", "Years: 1964 to 2024", "about 2",
                     "'goreme' and year is from 1990 to today, both included): 2", "1994: 1, 2024: 1",
                     "koruma durumu raporu: soc_goreme_national_park_1994.doc, soc_sp_goreme_national_park_2024.pdf",
                     "(Answer in Turkish.)"):
            self.assertIn(fact, facts)
        self.assertEqual((result["answer"], result["sources"], self.store.embedded_queries), ("answer", [], []))

    def test_unusual_filters(self):
        for reply, fact in (('CATALOG: {"type": "mr", "from": 2015, "to": 2015}', "both included): 1"),
                            ('CATALOG: {"english_name": "atlantis"}', "may be listed under another name"),
                            ('CATALOG: {"other": "Turkey"}', "cannot filter by 'Turkey'"),
                            ('CATALOG: {"type": ["x"], "from": "2015"}', "in the database: 6"),
                            ("CATALOG: not json", "in the database: 6")):
            with self.subTest(reply=reply):
                self.route("how many reports?", reply)
                self.assertIn(fact, self.groq.answer_prompt())

    def test_users_only_hear_about_their_own_documents(self):
        workspace = FakeWorkspace(self.store, None)
        self.route("kaç belgem var?", 'CATALOG: {"type": "soc"}', workspace=workspace)
        facts = self.groq.answer_prompt()
        self.assertIn("(only these are searched): 2", facts)
        self.assertIn("tez.pdf, notlar.docx", facts)
        self.assertIn("1 MB used", facts)
        self.assertNotIn("goreme", facts)


class HybridSearchTests(RagEngineTestCase):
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

    def test_general_question_skips_keyword_search(self):
        result = rag_engine.ask("climate change impacts on heritage")
        self.assertEqual(self.keyword_index.queries, [])
        self.assertEqual(self.context_ids(result), ["d1", "d2"])  # semantic results, unchanged order

    def test_keyword_search_can_run_for_every_question(self):
        rag_engine.HYBRID_ONLY_WITH_NAMES_OR_YEARS = False
        rag_engine.ask("climate change impacts on heritage")
        self.assertEqual(self.keyword_index.queries, ["climate change impacts on heritage"])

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
            self.assertEqual(call["reasoning_effort"], llm_providers.REASONING_EFFORT)
            self.assertFalse(call["include_reasoning"])


class FakeWorkspace:
    """A user's own documents, as rag_engine sees them (workspaces.Workspace)."""
    source_url = staticmethod(workspaces.Workspace.source_url)

    def __init__(self, store, keyword_index):
        self.store = store
        self.index = keyword_index

    def vector_store(self):
        return self.store

    def keyword_index(self):
        return self.index

    def document_names(self):
        return ["tez.pdf", "notlar.docx"]

    def space(self):
        return "Storage: 1 MB used of 100 MB"


class WorkspaceSearchTests(RagEngineTestCase):
    """Questions of users and guests: only their own documents are searched."""

    def setUp(self):
        super().setUp()
        self.ws_store = FakeStore(keyword_cosines={"k1": 0.7})
        self.ws_index = FakeKeywordIndex("workspace-index")
        self.workspace = FakeWorkspace(self.ws_store, self.ws_index)

    def test_the_main_database_is_never_searched(self):
        result = rag_engine.ask("climate change impacts", workspace=self.workspace)
        self.assertEqual((self.store.embedded_queries, self.keyword_index.queries), ([], []))
        self.assertEqual(self.ws_store.embedded_queries, ["climate change impacts"])
        # In a workspace the keyword search runs for every question, not only for names and years
        self.assertEqual(self.ws_index.queries, ["climate change impacts"])
        self.assertEqual(self.context_ids(result), ["d2", "d1", "k1"])

    def test_workspace_without_keyword_index(self):
        result = rag_engine.ask("climate change impacts", workspace=FakeWorkspace(self.ws_store, None))
        self.assertEqual(self.context_ids(result), ["d1", "d2"])

    def test_no_relevant_passage_in_the_users_documents(self):
        rag_engine.SCORE_THRESHOLD = 0.99
        result = rag_engine.ask_stream("climate change impacts", workspace=self.workspace)
        self.assertEqual(list(result["answer_stream"]), [rag_engine.NO_WORKSPACE_CONTEXT_ANSWER[1]])
        self.assertEqual(self.groq.calls, [])

    def test_sources_link_to_the_uploaded_file(self):
        results = [("text", {"source": "Rapor 2024.pdf", "page": "3", "doc_id": "0123456789abcdef"}, 0.9)]
        _, _, structured = rag_engine.build_context(results, source_url=workspaces.Workspace.source_url)
        self.assertEqual(structured, [{"name": "Rapor 2024.pdf", "page": "3",
                                       "url": "/api/my-documents/0123456789abcdef/file#page=3"}])
        _, _, structured = rag_engine.build_context(results)
        self.assertEqual(structured[0]["url"], "/api/serve-doc/Rapor 2024.pdf#page=3")


class SourceNumberTests(RagEngineTestCase):
    def test_the_model_and_the_source_list_count_the_same_way(self):
        """A cited "Source N" is linked to the Nth listed source: repeated pages and skipped chunks must not shift it."""
        low = rag_engine.SCORE_THRESHOLD - 0.1
        chunks = [("A.pdf", 1, 0.9), ("A.pdf", 1, 0.8), ("low.pdf", 2, low), ("B.pdf", 5, 0.7), ("A.pdf", 1, 0.7), ("A.pdf", 2, 0.6)]
        context, _, structured = rag_engine.build_context(
            [("text", {"source": source, "page": page}, score) for source, page, score in chunks])
        headers = re.findall(r"\[Source (\d+): (\S+), Page (\d+)", context)
        self.assertEqual([int(number) for number, _, _ in headers], [1, 1, 2, 1, 3])
        for number, source, page in headers:
            listed = structured[int(number) - 1]
            self.assertEqual((listed["name"], str(listed["page"])), (source, page))


HISTORY = [{"question": "What are the threats to Goreme National Park?", "answer": "Erosion and tourism [Source 1, Page 4]."}]


class ConversationMemoryTests(RagEngineTestCase):
    """Follow-up rewriting."""

    def test_no_history_means_no_rewrite_call(self):
        rag_engine.ask("peki 2014?")
        self.assertEqual(self.groq.rewrite_calls(), [])
        self.assertEqual(self.store.embedded_queries, ["peki 2014?"])

    def test_standalone_question_is_not_changed(self):
        self.groq.rewrite_reply = "STANDALONE"
        result = rag_engine.ask("What is the Burra Charter?", history=HISTORY)
        self.assertEqual(len(self.groq.rewrite_calls()), 1)
        self.assertIsNone(result["rewritten_query"])
        self.assertEqual(self.store.embedded_queries, ["What is the Burra Charter?"])  # single search
        self.assertTrue(self.groq.answer_prompt().endswith("Question: What is the Burra Charter?"))

    def test_follow_up_is_rewritten_and_both_wordings_are_searched(self):
        self.groq.rewrite_reply = "REWRITE: What does the 2014 report say about threats to Goreme?"
        result = rag_engine.ask("what about 2014?", history=HISTORY)
        rewritten = "What does the 2014 report say about threats to Goreme?"
        self.assertEqual(result["rewritten_query"], rewritten)
        self.assertEqual(self.store.embedded_queries, [rewritten, "what about 2014?"])
        self.assertEqual(self.keyword_index.queries, [rewritten, "what about 2014?"])
        # The answer model gets the standalone question, so it needs no history
        self.assertTrue(self.groq.answer_prompt().endswith("Question: " + rewritten))
        self.assertIn("Erosion and tourism", self.groq.rewrite_calls()[0]["messages"][1]["content"])

    def test_keyword_search_uses_the_name_brought_back_by_the_rewrite(self):
        self.groq.rewrite_reply = "REWRITE: What is the management plan for Goreme?"
        rag_engine.ask("and the management plan?", history=HISTORY)
        # The rewritten question names the site; the original wording has no name or year
        self.assertEqual(self.keyword_index.queries, ["What is the management plan for Goreme?"])

    def test_bad_rewrites_fall_back_to_the_original_question(self):
        for reply in ["Sure! Here is the question: ...",          # not the strict format
                      "REWRITE: ",                                 # empty
                      "REWRITE: line one\nline two",              # multi-line
                      "REWRITE: " + "very long answer " * 30,     # an answer, not a question
                      "REWRITE: what about the 2014?",            # only filler words added
                      "REWRITE: what about 2014?"]:                # unchanged
            with self.subTest(reply=reply[:30]):
                self.groq.rewrite_reply = reply
                self.store.embedded_queries.clear()
                result = rag_engine.ask("what about 2014?", history=HISTORY)
                self.assertIsNone(result["rewritten_query"])
                self.assertEqual(self.store.embedded_queries, ["what about 2014?"])

    def test_rewrite_error_does_not_break_the_chat(self):
        self.groq.rewrite_reply = RuntimeError("rate limit")
        result = rag_engine.ask("what about 2014?", history=HISTORY)
        self.assertEqual(result["answer"], "answer")
        self.assertIsNone(result["rewritten_query"])

    def test_memory_can_be_switched_off(self):
        rag_engine.USE_CONVERSATION_MEMORY = False
        rag_engine.ask("what about 2014?", history=HISTORY)
        self.assertEqual(self.groq.rewrite_calls(), [])

    def test_history_is_validated_and_shortened(self):
        history = ["bad", {"answer": "no question"}] + [
            {"question": f"q{i}", "answer": "x" * 1000} for i in range(5)]
        turns = rag_engine._clean_history(history)
        self.assertEqual([t["question"] for t in turns], ["q2", "q3", "q4"])  # last 3 turns
        self.assertEqual(len(turns[0]["answer"]), rag_engine.MEMORY_ANSWER_CHARS + 3)
        self.assertEqual(rag_engine._clean_history("not a list"), [])
        self.assertEqual(rag_engine._clean_history(None), [])

    def test_weighted_rrf_prefers_the_main_query(self):
        fused = rag_engine._reciprocal_rank_fusion([["a"], ["b"]], weights=[1.0, 0.5])
        self.assertEqual(fused, ["a", "b"])


class StreamingTests(RagEngineTestCase):
    """Streamed answers (ask_stream) and the complete-answer wrapper (ask)."""

    def test_answer_is_streamed_piece_by_piece(self):
        result = rag_engine.ask_stream("Goreme 2015")
        self.assertNotIn("answer", result)
        self.assertEqual(self.context_ids(result), ["d2", "d1", "k1"])  # retrieval is already done
        # Chunks without content (first chunk, usage-only last chunk) are skipped
        self.assertEqual(list(result["answer_stream"]), ["ans", "wer"])
        self.assertTrue(self.groq.calls[-1]["stream"])
        self.assertTrue(self.groq.streams[-1].closed)

    def test_llm_request_starts_when_the_stream_is_read(self):
        result = rag_engine.ask_stream("Goreme 2015")
        self.assertEqual(self.groq.calls, [])
        next(result["answer_stream"])
        self.assertEqual(len(self.groq.calls), 1)

    def test_ask_returns_the_joined_answer(self):
        result = rag_engine.ask("Goreme 2015")
        self.assertEqual(result["answer"], "answer")
        self.assertNotIn("answer_stream", result)
        self.assertEqual(set(result), {"answer", "sources", "structured_sources", "context", "rewritten_query", "answered_by"})

    def test_language_of_the_question(self):
        for question in ("Göreme için hangi tehditler var?", "Riskler nelerdir", "İstanbul depremi", "Pamukkale hakkında bilgi ver",
                         "KAÇ ALAN VAR?", "selam", "sen kimsin", "Hangi raporlar the State of Conservation içeriyor, neden?"):
            self.assertTrue(rag_engine._is_turkish(question), question)
        for question in ("What are the main threats to Göreme?", "Is Çatalhöyük at risk?", "Goreme 2015", "flood risk", "",
                         "Tell me about Pamukkale", "threats in Göreme"):
            self.assertFalse(rag_engine._is_turkish(question), question)

    def test_no_relevant_documents_skips_the_llm(self):
        rag_engine.SCORE_THRESHOLD = 0.99  # nothing passes
        result = rag_engine.ask_stream("Goreme 2015")
        self.assertEqual(list(result["answer_stream"]), [rag_engine.NO_CONTEXT_ANSWER[1]])
        result = rag_engine.ask_stream("Göreme için riskler nelerdir?")
        self.assertEqual(list(result["answer_stream"]), [rag_engine.NO_CONTEXT_ANSWER[0]])
        self.assertEqual((result["sources"], result["structured_sources"], result["context"]), ([], [], ""))
        self.assertEqual(self.groq.calls, [])

    def test_empty_answer_raises(self):
        self.groq.answer_pieces = []
        with self.assertRaises(RuntimeError):
            rag_engine.ask("Goreme 2015")

    def test_stream_is_closed_when_reading_stops_early(self):
        self.groq.answer_pieces = ["a", "b", "c"]
        stream = rag_engine.ask_stream("Goreme 2015")["answer_stream"]
        self.assertEqual(next(stream), "a")
        stream.close()  # e.g. the user closed the page
        self.assertTrue(self.groq.streams[-1].closed)


if __name__ == "__main__":
    unittest.main()
