"""
Tests for src/workspaces.py: the users' and guests' own document workspaces.

Most tests use the fakes in workspace_fakes.py (no Chroma, no embedding model, no real PDFs).
ChromaWorkspaceTests uses a real Chroma database in a temporary folder with a tiny fake embedding
model, to check the Chroma calls themselves.

Run from the project root:
    python -m unittest discover -s tests -v
"""
import io
import os
import sqlite3
import sys
import tempfile
import unittest
from contextlib import closing
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from workspace_fakes import default_limits, docx_bytes, make_manager, pdf_bytes
import workspaces
from workspaces import GB, MB, WorkspaceError, WorkspaceStore


def upload(name, data):
    return SimpleNamespace(filename=name, stream=io.BytesIO(data))


class HelperTests(unittest.TestCase):
    def test_document_names_are_cleaned(self):
        clean = workspaces.clean_document_name
        self.assertEqual(clean("C:\\Users\\x\\Rapor 2024.pdf"), "Rapor 2024.pdf")
        self.assertEqual(clean("../../secret.pdf"), "secret.pdf")
        self.assertEqual(clean("Çalışma\u202eraporu.pdf"), "Çalışmaraporu.pdf")  # invisible direction change
        self.assertEqual(clean("a\tb\n.pdf"), "a b.pdf")
        self.assertEqual(clean("x" * 300 + ".pdf"), "x" * 116 + ".pdf")
        self.assertEqual(clean(""), "document")

    def test_content_must_match_the_extension(self):
        good_pdf = io.BytesIO(pdf_bytes("text"))
        self.assertTrue(workspaces.looks_like(".pdf", good_pdf))
        self.assertEqual(good_pdf.tell(), 0)  # ready to be saved
        self.assertFalse(workspaces.looks_like(".pdf", io.BytesIO(b"<html>not a pdf</html>")))
        self.assertTrue(workspaces.looks_like(".docx", io.BytesIO(docx_bytes())))
        self.assertFalse(workspaces.looks_like(".docx", io.BytesIO(docx_bytes(main_part=False))))
        self.assertFalse(workspaces.looks_like(".docx", io.BytesIO(pdf_bytes("text"))))
        self.assertFalse(workspaces.looks_like(".doc", io.BytesIO(b"anything")))

    def test_sizes(self):
        self.assertEqual(workspaces.parse_size("5GB"), 5 * GB)
        self.assertEqual(workspaces.parse_size("1,5 gb"), int(1.5 * GB))
        self.assertEqual(workspaces.parse_size("500"), 500 * MB)
        for bad in ("", "abc", "-1GB", "0MB", "5TB"):
            with self.subTest(size=bad), self.assertRaises(ValueError):
                workspaces.parse_size(bad)
        self.assertEqual(workspaces.format_size(GB), "1 GB")
        self.assertEqual(workspaces.format_size(int(1.5 * GB)), "1.5 GB")
        self.assertEqual(workspaces.format_size(100 * MB), "100 MB")

    def test_default_limits(self):
        with default_limits():
            self.assertEqual(workspaces.default_quota("user"), workspaces.Quota(GB, 150_000, 50 * MB))
            self.assertEqual(workspaces.default_quota("guest"), workspaces.Quota(100 * MB, 15_000, 20 * MB))
        with default_limits(QUOTA_GUEST_MB=250, QUOTA_GUEST_CHUNKS="many"):
            quota = workspaces.default_quota("guest")
            self.assertEqual((quota.max_bytes, quota.max_chunks), (250 * MB, 15_000))  # a bad value is ignored


class StoreTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        self.path = os.path.join(tmp.name, "workspaces.db")
        self.store = WorkspaceStore(self.path)

    def add(self, owner, name, size=10, max_bytes=GB):
        docs, _ = self.store.add_documents(owner, [(name, os.path.splitext(name)[1], size)], max_bytes)
        return docs[0]

    def test_reading_writes_nothing(self):
        self.assertEqual(self.store.list("a"), [])
        self.assertEqual(self.store.usage("a"), workspaces.Usage(0, 0, 0))
        self.assertEqual(self.store.owners(), set())
        self.assertEqual(self.store.requeue_interrupted(), [])
        self.assertIsNone(self.store.get_quota("a"))
        self.assertFalse(os.path.exists(self.path))

    def test_space_limit_counts_every_document_of_the_account(self):
        doc = self.add("a", "x.pdf", size=60, max_bytes=100)
        with self.assertRaises(WorkspaceError) as caught:
            self.store.add_documents("a", [("y.pdf", ".pdf", 50)], 100)
        self.assertEqual(caught.exception.code, "quota_exceeded")
        self.assertEqual([d.name for d in self.store.list("a")], ["x.pdf"])  # nothing was added
        self.add("b", "y.pdf", size=50, max_bytes=100)  # other accounts have their own space
        self.store.mark_failed(doc.id, "no_text")  # a failed document no longer counts
        self.assertEqual(self.store.usage("a").bytes, 0)
        self.add("a", "y.pdf", size=50, max_bytes=100)

    def test_names_are_unique_per_account_ignoring_case(self):
        self.add("a", "x.pdf")
        docs, duplicates = self.store.add_documents("a", [("X.PDF", ".pdf", 1), ("y.pdf", ".pdf", 1)], GB)
        self.assertEqual([d.name for d in docs], ["y.pdf"])
        self.assertEqual(duplicates, ["X.PDF"])
        self.add("b", "x.pdf")

    def test_status_changes(self):
        doc = self.add("a", "x.pdf")
        self.assertTrue(self.store.start_processing(doc.id))
        self.assertTrue(self.store.mark_ready(doc.id, 7))
        self.assertFalse(self.store.mark_ready(doc.id, 7))       # only from processing
        self.assertFalse(self.store.start_processing(doc.id))    # a ready document is not processed again
        self.assertEqual((self.store.get(doc.id).status, self.store.usage("a").chunks), ("ready", 7))
        self.assertEqual(self.store.status_counts("a"), {"ready": 1})
        self.assertIsNone(self.store.get(doc.id, owner="b"))

    def test_interrupted_documents_wait_again(self):
        first = self.add("a", "1.pdf")
        second = self.add("b", "2.pdf")
        self.store.start_processing(first.id)
        self.assertEqual([d.id for d in self.store.requeue_interrupted()], [first.id, second.id])
        self.assertEqual(self.store.get(first.id).status, "queued")

    def test_limits_per_account_and_deleting_an_account(self):
        self.store.set_quota("a", 5 * GB, 750_000)
        self.store.set_quota("a", 2 * GB, 300_000)
        self.assertEqual(self.store.get_quota("a"), (2 * GB, 300_000))
        self.add("a", "x.pdf")
        self.add("b", "x.pdf")
        self.store.set_quota("c", GB, 1)
        self.assertEqual(self.store.owners(), {"a", "b", "c"})
        self.store.delete_owner("a")
        self.assertEqual(self.store.owners(), {"b", "c"})
        self.assertTrue(self.store.clear_quota("c"))
        self.assertFalse(self.store.clear_quota("c"))


class ManagerTestCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        self.dir = tmp.name
        limits = default_limits()
        limits.start()
        self.addCleanup(limits.stop)
        self.roles = {"u1": "user", "g1": "guest"}
        self.manager = make_manager(self.dir, self.roles.get)
        self.user = SimpleNamespace(id="u1", role="user")
        self.guest = SimpleNamespace(id="g1", role="guest")

    def upload(self, account, *files):
        return self.manager.upload(account, [upload(name, data) for name, data in files])

    def upload_one(self, account, name, *lines):
        saved, refused = self.upload(account, (name, pdf_bytes(*lines)))
        self.assertEqual(refused, [])
        return saved[0]

    def process(self):
        self.manager.queue.run_until_idle()

    def chunks(self, owner):
        store = self.manager.vectors.stores.get(owner)
        return store.chunks if store else {}


class UploadTests(ManagerTestCase):
    def test_upload_stores_the_file_and_queues_it(self):
        doc = self.upload_one(self.user, "Rapor 2024.pdf", "one", "two")
        self.assertEqual((doc.name, doc.status), ("Rapor 2024.pdf", "queued"))
        path = self.manager.file_path(doc)
        self.assertEqual(os.path.basename(path), doc.id + ".pdf")  # never stored under the uploaded name
        with open(path, "rb") as f:
            self.assertEqual(f.read(), pdf_bytes("one", "two"))
        self.assertEqual(self.manager.queue.pending("u1"), 1)

    def test_bad_files_are_refused_one_by_one(self):
        saved, refused = self.upload(self.user, ("notes.txt", b"hello"), ("fake.pdf", b"<html></html>"),
                                     ("empty.pdf", b""), ("ok.pdf", pdf_bytes("x")), ("OK.pdf", pdf_bytes("y")),
                                     ("letter.docx", docx_bytes()))
        self.assertEqual([d.name for d in saved], ["ok.pdf", "letter.docx"])
        self.assertEqual(refused, [{"name": "notes.txt", "code": "unsupported_type"},
                                   {"name": "fake.pdf", "code": "invalid_file"},
                                   {"name": "empty.pdf", "code": "invalid_file"},
                                   {"name": "OK.pdf", "code": "duplicate_document"}])
        _, refused = self.upload(self.user, ("ok.pdf", pdf_bytes("again")))
        self.assertEqual(refused, [{"name": "ok.pdf", "code": "duplicate_document"}])

    def test_size_limit_per_file_depends_on_the_role(self):
        with default_limits(QUOTA_GUEST_FILE_MB=1):
            big = pdf_bytes("x" * (MB + 10))
            self.assertEqual(self.upload(self.guest, ("big.pdf", big))[1], [{"name": "big.pdf", "code": "file_too_large"}])
            self.assertEqual(len(self.upload(self.user, ("big.pdf", big))[0]), 1)

    def test_space_limit(self):
        with default_limits(QUOTA_GUEST_MB=1):
            self.upload_one(self.guest, "a.pdf", "x" * 600_000)
            with self.assertRaises(WorkspaceError) as caught:
                self.upload(self.guest, ("b.pdf", pdf_bytes("y" * 600_000)))
            self.assertEqual(caught.exception.code, "quota_exceeded")
            self.assertEqual(len(os.listdir(self.manager.files_dir("g1"))), 1)  # nothing saved for b.pdf

    def test_custom_limit_set_by_an_administrator(self):
        self.manager.store.set_quota("g1", 5 * GB, 750_000)
        quota = self.manager.quota_for("g1", "guest")
        self.assertEqual((quota.max_bytes, quota.max_chunks, quota.max_file_bytes, quota.custom),
                         (5 * GB, 750_000, 20 * MB, True))
        self.manager.store.set_quota("g1", 5 * MB, 1000)
        self.assertEqual(self.manager.quota_for("g1", "guest").max_file_bytes, 5 * MB)


class ProcessingTests(ManagerTestCase):
    def test_document_becomes_ready_with_its_chunks(self):
        doc = self.upload_one(self.user, "Rapor.pdf", "first page", "second page", "third page")
        self.process()
        self.assertEqual((self.manager.store.get(doc.id).status, self.manager.store.get(doc.id).chunks), ("ready", 3))
        chunks = self.chunks("u1")
        self.assertEqual(sorted(chunks), [f"{doc.id}:0", f"{doc.id}:1", f"{doc.id}:2"])
        text, metadata = chunks[f"{doc.id}:1"]
        self.assertEqual((text, metadata), ("second page", {"source": "Rapor.pdf", "page": "2", "doc_id": doc.id}))
        overview = self.manager.overview(self.user)
        self.assertEqual(overview["documents"][0]["status"], "ready")
        self.assertEqual(overview["usage"], {"bytes": doc.size, "chunks": 3})
        self.assertEqual(overview["quota"]["chunks"], 150_000)

    def test_document_without_text_fails_and_frees_its_space(self):
        doc = self.upload_one(self.user, "scan.pdf")
        self.process()
        stored = self.manager.store.get(doc.id)
        self.assertEqual((stored.status, stored.error, stored.size), ("failed", "no_text", 0))
        self.assertFalse(os.path.exists(self.manager.file_path(doc)))

    def test_chunk_limit(self):
        with default_limits(QUOTA_USER_CHUNKS=4):
            first = self.upload_one(self.user, "a.pdf", "1", "2", "3")
            second = self.upload_one(self.user, "b.pdf", "4", "5")
            self.process()
        self.assertEqual(self.manager.store.get(first.id).status, "ready")
        self.assertEqual(self.manager.store.get(second.id).error, "chunk_quota_exceeded")
        self.assertFalse(any(c.startswith(second.id) for c in self.chunks("u1")))

    def test_unexpected_error(self):
        doc = self.upload_one(self.user, "a.pdf", "text")
        with mock.patch.object(self.manager.processor, "extract_text", side_effect=RuntimeError("broken")):
            self.process()
        self.assertEqual(self.manager.store.get(doc.id).error, "processing_failed")
        self.assertFalse(os.path.exists(self.manager.file_path(doc)))

    def test_document_deleted_while_it_is_processed(self):
        doc = self.upload_one(self.user, "long.pdf", *[f"line {i}" for i in range(120)])  # three batches
        vectors = self.manager.vector_store("u1")
        vectors.before_add = lambda ids: ids[0].endswith(":0") and self.manager.delete_document(self.user, doc.id)
        self.process()
        self.assertIsNone(self.manager.store.get(doc.id))
        self.assertEqual(self.chunks("u1"), {})  # the batch stored after the delete was removed again
        self.assertFalse(os.path.exists(self.manager.file_path(doc)))

    def test_document_deleted_while_waiting_is_never_processed(self):
        doc = self.upload_one(self.user, "a.pdf", "text")
        self.manager.delete_document(self.user, doc.id)
        self.assertEqual(self.manager.queue.pending("u1"), 0)
        self.process()
        self.assertEqual(self.manager.processor.read, [])
        self.assertFalse(os.path.exists(self.manager.file_path(doc)))

    def test_ready_document_is_deleted_with_its_chunks_and_file(self):
        keep = self.upload_one(self.user, "keep.pdf", "a")
        doc = self.upload_one(self.user, "gone.pdf", "b", "c")
        self.process()
        self.manager.delete_document(self.user, doc.id)
        self.assertEqual(list(self.chunks("u1")), [f"{keep.id}:0"])
        self.assertFalse(os.path.exists(self.manager.file_path(doc)))
        self.assertEqual([d.id for d in self.manager.store.list("u1")], [keep.id])

    def test_documents_of_other_accounts_are_not_found(self):
        doc = self.upload_one(self.user, "a.pdf", "text")
        with self.assertRaises(WorkspaceError) as caught:
            self.manager.delete_document(self.guest, doc.id)
        self.assertEqual((caught.exception.code, caught.exception.status), ("not_found", 404))
        self.assertIsNotNone(self.manager.store.get(doc.id))

    def test_processing_interrupted_by_a_restart_starts_over(self):
        doc = self.upload_one(self.user, "a.pdf", "one", "two")
        self.manager.store.start_processing(doc.id)  # the app stopped while this document was processed
        self.manager.vector_store("u1").add_chunks([{"text": "half", "metadata": {}}], ids=[f"{doc.id}:99"])
        restarted = make_manager(self.dir, self.roles.get)
        restarted.vectors = self.manager.vectors  # the stored vectors survive the restart
        self.assertEqual(restarted.start()["resumed"], 1)
        restarted.queue.run_until_idle()
        self.assertEqual(restarted.store.get(doc.id).status, "ready")
        self.assertEqual(sorted(self.chunks("u1")), [f"{doc.id}:0", f"{doc.id}:1"])


class HousekeepingTests(ManagerTestCase):
    def setUp(self):
        super().setUp()
        self.user_doc = self.upload_one(self.user, "u.pdf", "user text")
        self.guest_doc = self.upload_one(self.guest, "g.pdf", "guest text")
        self.process()

    def assertWorkspaceGone(self, owner):
        self.assertEqual(self.manager.store.list(owner), [])
        self.assertFalse(os.path.exists(self.manager.folder(owner)))
        self.assertNotIn(owner, self.manager.vectors.stores)

    def test_removing_an_account_deletes_its_workspace_in_the_background(self):
        self.manager.remove_owner("g1")
        self.assertEqual(self.manager.store.get(self.guest_doc.id).status, "ready")  # not yet
        self.process()
        self.assertWorkspaceGone("g1")
        self.assertEqual(self.manager.store.get(self.user_doc.id).status, "ready")
        self.assertIn("u1", self.manager.vectors.stores)

    def test_start_deletes_workspaces_of_accounts_that_are_gone(self):
        self.manager.store.set_quota("0123456789abcdef", GB, 1000)  # an account deleted long ago
        del self.roles["g1"]
        summary = self.manager.start()
        self.assertEqual(summary["removed"], 2)
        self.assertWorkspaceGone("g1")
        self.assertEqual(self.manager.store.owners(), {"u1"})

    def test_garbage_collection_queues_the_deletion(self):
        del self.roles["g1"]  # e.g. deleted with manage_users.py while the app runs
        self.assertEqual(self.manager.collect_garbage(), ["g1"])
        self.process()
        self.assertWorkspaceGone("g1")
        self.assertEqual(self.manager.collect_garbage(), [])

    def test_owner_names_cannot_leave_the_workspaces_folder(self):
        for bad in ("..", "a/b", "", None):
            with self.subTest(owner=bad), self.assertRaises(ValueError):
                self.manager.folder(bad)


class UnusedVectorFolderTests(unittest.TestCase):
    USED = "11111111-1111-1111-1111-111111111111"
    UNUSED = "22222222-2222-2222-2222-222222222222"
    FOREIGN = "33333333-3333-3333-3333-333333333333"

    def test_only_folders_no_collection_uses_are_removed(self):
        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        root = os.path.join(tmp.name, "workspace_vectors")
        vectors = workspaces.ChromaVectors(root)
        self.assertEqual(vectors.remove_unused_folders(), 0)  # no database yet
        layout = {self.USED: ["header.bin"], self.UNUSED: ["data_level0.bin", "header.bin", "length.bin", "link_lists.bin"],
                  self.FOREIGN: ["notes.txt"], "backup": ["header.bin"]}
        for folder, files in layout.items():
            os.makedirs(os.path.join(root, folder))
            for name in files:
                open(os.path.join(root, folder, name), "wb").close()
        with closing(sqlite3.connect(os.path.join(root, "chroma.sqlite3"))) as conn:
            conn.execute("CREATE TABLE segments (id TEXT)")
            conn.execute("INSERT INTO segments VALUES (?)", (self.USED,))
            conn.commit()
        self.assertEqual(vectors.remove_unused_folders(), 1)
        self.assertEqual(sorted(os.listdir(root)), sorted([self.USED, self.FOREIGN, "backup", "chroma.sqlite3"]))


class TinyEmbeddings:
    def embed_documents(self, texts):
        return [[1.0 + len(text) % 5, 1.0, 0.5] for text in texts]

    def embed_query(self, text):
        return [1.0, 0.0, 0.0]


class ChromaWorkspaceTests(unittest.TestCase):
    """The real Chroma calls of the workspaces, in a temporary folder."""

    def test_one_collection_per_account(self):
        from chromadb.api.shared_system_client import SharedSystemClient
        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        self.addCleanup(SharedSystemClient.clear_system_cache)
        vectors = workspaces.ChromaVectors(os.path.join(tmp.name, "workspace_vectors"))
        keywords = os.path.join(tmp.name, "u1", "keyword_index.sqlite3")

        self.assertIsNone(vectors.open("u1", keywords, create=False))
        self.assertFalse(os.path.exists(vectors.path))  # looking created nothing
        store = vectors.open("u1", keywords)
        store.embedding_model = TinyEmbeddings()
        meta = lambda doc_id, page: {"source": f"{doc_id}.pdf", "page": page, "doc_id": doc_id}
        store.add_chunks([{"text": "Göreme fairy chimneys", "metadata": meta("d1", 1)},
                          {"text": "rock-cut churches", "metadata": meta("d1", 2)}], ids=["d1:0", "d1:1"])
        store.add_chunks([{"text": "Venice lagoon", "metadata": meta("d2", 1)}], ids=["d2:0"])

        found = store.search_by_embedding(store.embed_query("Göreme"), top_k=15)  # more than stored
        self.assertEqual(sorted(found["ids"][0]), ["d1:0", "d1:1", "d2:0"])
        self.assertEqual(store.keyword_index.count(), 3)

        store.delete_document("d1")
        self.assertEqual(store.collection.get()["ids"], ["d2:0"])
        self.assertEqual(store.keyword_index.count(), 1)

        self.assertEqual(vectors.owners(), {"u1"})
        self.assertIsNotNone(vectors.open("u1", keywords, create=False))
        self.assertTrue(vectors.drop("u1"))
        self.assertFalse(vectors.drop("u1"))
        self.assertEqual(vectors.owners(), set())
        self.assertIsNone(vectors.open("u1", keywords, create=False))


if __name__ == "__main__":
    unittest.main()
