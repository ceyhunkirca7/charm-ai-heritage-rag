"""
Tests for VectorStore: scores for chunks found only by keyword search (cosine_similarities),
storing chunks (add_chunks), deleting a workspace document, and the embedding gate that lets
questions go before the batches of documents being stored.

ChromaDB and the embedding model are replaced with fakes; no database or model is loaded.

Run from the project root:
    python -m unittest discover -s tests -v
"""
import os
import sys
import threading
import time
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src"))
import vector_store
from vector_store import EmbeddingGate, VectorStore


class FakeCollection:
    """Like ChromaDB: asking for any ID that is not in the vector index fails the whole call."""
    def __init__(self, vectors):
        self.vectors = vectors
        self.calls = []

    def get(self, ids, include):
        self.calls.append(list(ids))
        if any(i not in self.vectors for i in ids):
            raise RuntimeError("Error executing plan: Internal error: Error finding id")
        return {"ids": list(ids), "embeddings": [self.vectors[i] for i in ids]}


class FakeEmbeddingModel:
    def __init__(self):
        self.embedded = []
        self.batches = []

    def embed_documents(self, texts):
        self.embedded.extend(texts)
        self.batches.append(len(texts))
        return [[0.0, 1.0] for _ in texts]


def make_store(vectors):
    store = VectorStore.__new__(VectorStore)  # skip __init__ (no ChromaDB, no model download)
    store.collection = FakeCollection(vectors)
    store.embedding_model = FakeEmbeddingModel()
    return store


class CosineSimilarityTests(unittest.TestCase):
    def test_uses_stored_embeddings(self):
        store = make_store({"a": [1.0, 0.0], "b": [0.6, 0.8]})
        result = store.cosine_similarities([1.0, 0.0], {"a": "text a", "b": "text b"})
        self.assertEqual(result, {"a": 1.0, "b": 0.6})
        self.assertEqual(store.collection.calls, [["a", "b"]])  # one batch call
        self.assertEqual(store.embedding_model.embedded, [])

    def test_chunk_missing_from_vector_index_is_embedded(self):
        store = make_store({"a": [1.0, 0.0]})
        result = store.cosine_similarities([1.0, 0.0], {"a": "text a", "gone": "text gone"})
        # The failed batch call must not lose the chunk that does have a stored embedding
        self.assertEqual(result["a"], 1.0)
        # The missing chunk is scored from its text instead of silently getting 0
        self.assertEqual(result["gone"], 0.0)
        self.assertEqual(store.embedding_model.embedded, ["text gone"])
        self.assertIn(["a"], store.collection.calls)

    def test_empty(self):
        self.assertEqual(make_store({}).cosine_similarities([1.0, 0.0], {}), {})


class WritableCollection:
    """Fake ChromaDB collection; 'drop_vectors' simulates the metadata being stored without vectors."""
    def __init__(self, drop_vectors=False, fail_upsert=False):
        self.drop_vectors = drop_vectors
        self.fail_upsert = fail_upsert
        self.metadata = {}
        self.vectors = {}
        self.deleted = []

    def upsert(self, documents, embeddings, metadatas, ids):
        if self.fail_upsert:
            raise RuntimeError("upsert failed")
        for chunk_id, doc, emb in zip(ids, documents, embeddings):
            self.metadata[chunk_id] = doc
            if not self.drop_vectors:
                self.vectors[chunk_id] = emb

    def get(self, ids, include):
        if any(i not in self.vectors for i in ids if i in self.metadata):
            raise RuntimeError("Error executing plan: Internal error: Error finding id")
        found = [i for i in ids if i in self.metadata]
        return {"ids": found, "embeddings": [self.vectors[i] for i in found]}

    def delete(self, ids):
        self.deleted.extend(ids)
        for i in ids:
            self.metadata.pop(i, None)
            self.vectors.pop(i, None)


class FakeKeywordIndex:
    def __init__(self):
        self.added = []
        self.deleted_prefixes = []

    def add_chunks(self, ids, texts, metadatas):
        self.added.extend(ids)

    def delete_chunk_prefix(self, prefix):
        self.deleted_prefixes.append(prefix)


def make_writable_store(collection):
    store = VectorStore.__new__(VectorStore)
    store.collection = collection
    store.embedding_model = FakeEmbeddingModel()
    store.keyword_index = FakeKeywordIndex()
    return store


CHUNKS = [{"text": "first", "metadata": {"source": "a.pdf", "page": 1}},
          {"text": "second", "metadata": {"source": "a.pdf", "page": 2}}]


class AddChunksTests(unittest.TestCase):
    def test_successful_insert_is_verified_and_mirrored(self):
        store = make_writable_store(WritableCollection())
        store.add_chunks(CHUNKS)
        self.assertEqual(len(store.collection.vectors), 2)
        self.assertEqual(len(store.keyword_index.added), 2)

    def test_missing_vectors_raise_and_roll_back(self):
        # The failure that left ~160k chunks without vectors: it must no longer pass silently
        store = make_writable_store(WritableCollection(drop_vectors=True))
        with self.assertRaises(RuntimeError):
            store.add_chunks(CHUNKS)
        self.assertEqual(store.collection.metadata, {})   # half-written batch removed
        self.assertEqual(store.keyword_index.added, [])    # not mirrored either

    def test_failed_upsert_raises(self):
        store = make_writable_store(WritableCollection(fail_upsert=True))
        with self.assertRaises(RuntimeError):
            store.add_chunks(CHUNKS)
        self.assertEqual(store.keyword_index.added, [])

    def test_given_ids_are_used(self):
        store = make_writable_store(WritableCollection())
        store.add_chunks(CHUNKS, ids=["abc:0", "abc:1"])
        self.assertEqual(sorted(store.collection.vectors), ["abc:0", "abc:1"])
        self.assertEqual(store.keyword_index.added, ["abc:0", "abc:1"])
        with self.assertRaises(ValueError):
            store.add_chunks(CHUNKS, ids=["only-one"])

    def test_batches_of_one_page_documents_do_not_overwrite_each_other(self):
        # A DOCX is a single "page": with positions counted per batch, every batch got the same IDs
        store = make_writable_store(WritableCollection())
        chunks = [{"text": f"part {i}", "metadata": {"source": "report.docx", "page": 1}} for i in range(120)]
        for start in range(0, len(chunks), 50):
            store.add_chunks(chunks[start:start + 50], first_index=start)
        self.assertEqual(len(store.collection.metadata), 120)
        self.assertEqual(store.collection.metadata["doc_0_report.docx_1"], "part 0")   # same ID as before the fix
        self.assertEqual(store.collection.metadata["doc_119_report.docx_1"], "part 119")

    def test_texts_are_embedded_a_few_at_a_time(self):
        store = make_writable_store(WritableCollection())
        chunks = [{"text": f"text {i}", "metadata": {"source": "a.pdf", "page": i}} for i in range(20)]
        store.add_chunks(chunks, ids=[f"abc:{i}" for i in range(20)])
        size = vector_store.EMBED_BATCH_SIZE
        self.assertEqual(store.embedding_model.batches, [size, size, 20 - 2 * size])


class DeleteDocumentTests(unittest.TestCase):
    def test_removes_the_documents_chunks_from_both_indexes(self):
        deleted = []
        store = make_writable_store(WritableCollection())
        store.collection.delete = lambda **kwargs: deleted.append(kwargs)
        store.delete_document("0123456789abcdef")
        self.assertEqual(deleted, [{"where": {"doc_id": "0123456789abcdef"}}])
        self.assertEqual(store.keyword_index.deleted_prefixes, ["0123456789abcdef:"])


class EmbeddingGateTests(unittest.TestCase):
    def test_waiting_question_goes_before_the_next_batch(self):
        gate = EmbeddingGate()
        order = []
        first_running, finish_first = threading.Event(), threading.Event()

        def first_batch():
            with gate.background():
                first_running.set()
                finish_first.wait(5)
                order.append("batch 1")

        def second_batch():
            with gate.background():
                order.append("batch 2")

        def question():
            with gate.question():
                order.append("question")

        threads = [threading.Thread(target=first_batch)]
        threads[0].start()
        self.assertTrue(first_running.wait(5))
        threads += [threading.Thread(target=second_batch), threading.Thread(target=question)]
        for thread in threads[1:]:
            thread.start()
        deadline = time.time() + 5
        while gate._questions_waiting == 0 and time.time() < deadline:  # the question is waiting
            time.sleep(0.01)
        finish_first.set()
        for thread in threads:
            thread.join(5)
        # The batch that waited first still comes after the question
        self.assertEqual(order, ["batch 1", "question", "batch 2"])

    def test_released_after_an_error(self):
        gate = EmbeddingGate()
        with self.assertRaises(RuntimeError):
            with gate.background():
                raise RuntimeError("embedding failed")
        with gate.question():  # would wait forever if the gate were still taken
            pass


if __name__ == "__main__":
    unittest.main()
