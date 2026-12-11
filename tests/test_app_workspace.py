"""
Tests for the My Documents routes (/api/my-documents...) and for how /api/chat uses a user's or
guest's own documents, plus the admin's uploads to the main database through the shared
ingestion queue.

Accounts live in a temporary database; uploaded documents in a temporary folder with fake vectors
(tests/workspace_fakes.py). No models, real database or network are used, and the project's
data/ and user_data/ folders are never touched.

Run from the project root:
    python -m unittest discover -s tests -v
"""
import io
import os
import sys
import tempfile
import threading
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from test_app_auth import AppTestCase
from workspace_fakes import FakeProcessor, FakeVectorStore, default_limits, docx_bytes, pdf_bytes
import app as web_app
import link_download
import rag_engine
import web_auth
import workspaces
from ingest_queue import IngestQueue
from workspaces import MB


def files(*items):
    return {"file": [(io.BytesIO(data), name) for name, data in items]}


def post_files(client, path, *items):
    response = client.post(path, data=files(*items), content_type="multipart/form-data")
    # The test client writes a large body to a temporary file and leaves it open
    response.request.environ["wsgi.input"].close()
    return response


class WorkspaceRouteTestCase(AppTestCase):
    def setUp(self):
        super().setUp()
        limits = default_limits()
        limits.start()
        self.addCleanup(limits.stop)

    def upload(self, *items, client=None):
        return post_files(client or self.client, "/api/my-documents", *items)

    def overview(self, client=None):
        response = (client or self.client).get("/api/my-documents")
        self.assertEqual(response.status_code, 200)
        return response.get_json()

    def process(self):
        self.workspaces.queue.run_until_idle()

    def sign_in_user(self):
        self.login("user1", "user-pass-1")

    def guest_client(self):
        client = self.app.test_client()
        guest = self.login_guest(client=client).get_json()["user"]
        return client, guest


class PageTests(WorkspaceRouteTestCase):
    def test_only_users_and_guests_get_my_documents(self):
        self.sign_in_user()
        user_page = self.client.get("/").get_data(as_text=True)
        guest, _ = self.guest_client()
        guest_page = guest.get("/").get_data(as_text=True)
        admin = self.app.test_client()
        self.login("admin1", "admin-pass-1", client=admin)
        admin_page = admin.get("/").get_data(as_text=True)
        for page in (user_page, guest_page):
            for part in ('id="ws-btn"', 'id="ws-overlay"', 'accept=".pdf,.docx"', "/static/workspace.js"):
                self.assertIn(part, page)
        self.assertIn('data-i18n="ws_guest_note"', guest_page)
        self.assertNotIn('data-i18n="ws_guest_note"', user_page)
        for part in ('id="ws-btn"', 'id="ws-overlay"', "/static/workspace.js"):
            self.assertNotIn(part, admin_page)


class UploadRouteTests(WorkspaceRouteTestCase):
    def test_upload_list_and_open(self):
        self.sign_in_user()
        response = self.upload(("Göreme raporu.pdf", pdf_bytes("first page", "second page")),
                               ("notes.docx", docx_bytes()))
        self.assertEqual(response.status_code, 201, response.get_data(as_text=True))
        body = response.get_json()
        self.assertEqual([d["name"] for d in body["saved"]], ["Göreme raporu.pdf", "notes.docx"])
        self.assertEqual(body["refused"], [])

        overview = self.overview()
        self.assertEqual({d["status"] for d in overview["documents"]}, {"queued"})
        self.assertEqual(overview["quota"], {"bytes": 1024 * MB, "chunks": 150_000, "file_bytes": 50 * MB, "custom": False})
        self.assertGreater(overview["usage"]["bytes"], 0)

        with mock.patch.object(self.workspaces.processor, "extract_text",
                               side_effect=lambda path: FakeProcessor().extract_text(path) if path.endswith(".pdf") else
                               [{"text": "docx text", "metadata": {"page": 1}}]):
            self.process()
        documents = {d["name"]: d for d in self.overview()["documents"]}
        self.assertEqual(documents["Göreme raporu.pdf"]["status"], "ready")
        self.assertEqual(documents["Göreme raporu.pdf"]["chunks"], 2)

        pdf = self.client.get(f"/api/my-documents/{documents['Göreme raporu.pdf']['id']}/file")
        self.assertEqual(pdf.status_code, 200)
        self.assertEqual(pdf.mimetype, "application/pdf")
        self.assertTrue(pdf.headers["Content-Disposition"].startswith("inline"))
        self.assertEqual(pdf.get_data(), pdf_bytes("first page", "second page"))
        pdf.close()
        docx = self.client.get(f"/api/my-documents/{documents['notes.docx']['id']}/file")
        self.assertTrue(docx.headers["Content-Disposition"].startswith("attachment"))
        docx.close()

    def test_refused_uploads(self):
        self.sign_in_user()
        response = self.upload(("notes.txt", b"hello"), ("fake.pdf", b"<html></html>"))
        self.assertError(response, 400, "unsupported_type")
        self.assertEqual(response.get_json()["refused"], [{"name": "notes.txt", "code": "unsupported_type"},
                                                          {"name": "fake.pdf", "code": "invalid_file"}])
        self.assertError(self.client.post("/api/my-documents", data={}, content_type="multipart/form-data"),
                         400, "no_file")
        self.assertEqual(self.overview()["documents"], [])

    def test_good_files_are_kept_when_others_are_refused(self):
        self.sign_in_user()
        response = self.upload(("ok.pdf", pdf_bytes("text")), ("notes.txt", b"hello"))
        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.get_json()["refused"], [{"name": "notes.txt", "code": "unsupported_type"}])

    def test_space_limit(self):
        with default_limits(QUOTA_GUEST_MB=1):
            client, _ = self.guest_client()
            self.assertEqual(self.upload(("a.pdf", pdf_bytes("x" * 600_000)), client=client).status_code, 201)
            self.assertError(self.upload(("b.pdf", pdf_bytes("y" * 600_000)), client=client), 413, "quota_exceeded")
            # A request larger than the free space is refused before it is read
            self.assertError(self.upload(("c.pdf", pdf_bytes("z" * (2 * MB))), client=client), 413, "too_large")
            self.assertEqual([d["name"] for d in self.overview(client=client)["documents"]], ["a.pdf"])
            # Exactly the space that is left (a.pdf is 600,009 bytes; each test PDF has a 9-byte header)
            self.assertEqual(self.upload(("d.pdf", pdf_bytes("w" * (MB - 600_009 - 9))), client=client).status_code, 201)
            # Full: refused at once
            self.assertError(self.upload(("e.pdf", pdf_bytes("v")), client=client), 413, "quota_exceeded")

    def test_cross_site_uploads_are_refused(self):
        self.sign_in_user()
        response = self.client.post("/api/my-documents", data=files(("a.pdf", pdf_bytes("x"))),
                                    content_type="multipart/form-data", headers={"Origin": "https://evil.example"})
        self.assertError(response, 403, "bad_origin")
        self.assertEqual(self.overview()["documents"], [])


class LinkRouteTests(WorkspaceRouteTestCase):
    """Documents from links (the downloader is a fake: no connection is opened)."""
    LINK = "https://whc.example.org/document/12345"

    def add_link(self, url=LINK, client=None):
        return (client or self.client).post("/api/my-documents/link", json={"url": url})

    def test_user_adds_a_document_from_a_link(self):
        self.links.pages[self.LINK] = ("Göreme Yönetim Planı.pdf", pdf_bytes("plan page"))
        self.sign_in_user()
        response = self.add_link()
        self.assertEqual(response.status_code, 201, response.get_data(as_text=True))
        self.assertEqual([d["name"] for d in response.get_json()["saved"]], ["Göreme Yönetim Planı.pdf"])
        # The limit given to the download is the smaller of the per-file limit and the free space
        self.assertEqual(self.links.calls, [(self.LINK, 50 * MB, link_download.DEADLINE)])
        self.process()
        documents = self.overview()["documents"]
        self.assertEqual([(d["name"], d["status"]) for d in documents], [("Göreme Yönetim Planı.pdf", "ready")])
        stored = self.client.get(f"/api/my-documents/{documents[0]['id']}/file")
        self.assertEqual(stored.get_data(), pdf_bytes("plan page"))
        stored.close()

    def test_guest_adds_a_docx(self):
        self.links.pages[self.LINK] = ("notes.docx", docx_bytes())
        client, _ = self.guest_client()
        self.assertEqual(self.add_link(client=client).status_code, 201)
        self.assertEqual(self.links.calls[0][1], 20 * MB)
        self.assertEqual([d["name"] for d in self.overview(client=client)["documents"]], ["notes.docx"])

    def test_admins_use_the_main_database_link_upload(self):
        self.login("admin1", "admin-pass-1")
        self.assertError(self.add_link(), 403, "forbidden")
        self.assertEqual(self.links.calls, [])

    def test_download_errors_are_passed_on(self):
        self.sign_in_user()
        self.links.pages[self.LINK] = link_download.DownloadError("blocked_url")
        self.assertError(self.add_link(), 400, "blocked_url")
        self.links.pages[self.LINK] = ("page.pdf", b"<!DOCTYPE html><html></html>")
        self.assertError(self.add_link(), 400, "not_a_document")
        self.assertError(self.add_link("https://unknown.example.org/a.pdf"), 502, "download_failed")
        self.assertEqual(self.overview()["documents"], [])

    def test_links_that_are_not_text(self):
        self.sign_in_user()
        for body in ({}, {"url": ""}, {"url": "   "}, {"url": 42}, {"url": ["a"]}):
            with self.subTest(body=body):
                self.assertError(self.client.post("/api/my-documents/link", json=body), 400, "invalid_url")
        self.assertError(self.client.post("/api/my-documents/link", data="not json"), 400, "invalid_url")
        self.assertEqual(self.links.calls, [])

    def test_downloaded_file_gets_the_same_checks_as_an_upload(self):
        self.sign_in_user()
        self.links.pages[self.LINK] = ("archive.docx", docx_bytes(main_part=False))  # a ZIP, not a Word file
        response = self.add_link()
        self.assertError(response, 400, "invalid_file")
        self.assertEqual(response.get_json()["refused"], [{"name": "archive.docx", "code": "invalid_file"}])
        self.links.pages[self.LINK] = ("same.pdf", pdf_bytes("one"))
        self.assertEqual(self.add_link().status_code, 201)
        self.assertError(self.add_link(), 400, "duplicate_document")

    def test_space_limit(self):
        with default_limits(QUOTA_GUEST_MB=1):
            client, _ = self.guest_client()
            self.assertEqual(self.upload(("a.pdf", pdf_bytes("x" * 600_000)), client=client).status_code, 201)
            free = MB - 600_009
            self.links.pages[self.LINK] = ("b.pdf", pdf_bytes("y" * 600_000))
            self.assertError(self.add_link(client=client), 413, "quota_exceeded")
            self.assertEqual(self.links.calls[-1][1], free)  # the download stops at the free space
            self.assertEqual(self.upload(("c.pdf", pdf_bytes("w" * (free - 9))), client=client).status_code, 201)
            calls = len(self.links.calls)
            self.assertError(self.add_link(client=client), 413, "quota_exceeded")  # full: nothing is downloaded
            self.assertEqual(len(self.links.calls), calls)

    def test_links_per_hour_are_limited(self):
        self.sign_in_user()
        for _ in range(web_auth.LINK_DOWNLOADS_PER_HOUR):
            self.assertError(self.add_link(), 502, "download_failed")  # failed links count too
        self.assertError(self.add_link(), 429, "too_many_attempts")
        self.assertEqual(len(self.links.calls), web_auth.LINK_DOWNLOADS_PER_HOUR)
        # Another account is not affected; after an hour the account may add links again
        client, _ = self.guest_client()
        self.assertError(self.add_link(client=client), 502, "download_failed")
        self.clock.now += 3601
        self.assertError(self.add_link(), 502, "download_failed")

    def test_only_a_few_downloads_run_at_once(self):
        self.sign_in_user()
        with mock.patch.object(web_app, "_link_slots", threading.BoundedSemaphore(1)) as slots:
            slots.acquire()  # another download is running
            self.assertError(self.add_link(), 503, "downloads_busy")
            slots.release()
        self.assertEqual(self.links.calls, [])

    def test_cross_site_requests_are_refused(self):
        self.sign_in_user()
        response = self.client.post("/api/my-documents/link", json={"url": self.LINK},
                                    headers={"Origin": "https://evil.example"})
        self.assertError(response, 403, "bad_origin")
        self.assertEqual(self.links.calls, [])


class PrivacyTests(WorkspaceRouteTestCase):
    def test_documents_are_private_to_their_account(self):
        self.sign_in_user()
        doc = self.upload(("private.pdf", pdf_bytes("secret"))).get_json()["saved"][0]
        guest, _ = self.guest_client()
        self.assertEqual(self.overview(client=guest)["documents"], [])
        self.assertError(guest.get(f"/api/my-documents/{doc['id']}/file"), 404, "not_found")
        self.assertError(guest.delete(f"/api/my-documents/{doc['id']}"), 404, "not_found")
        self.assertEqual(len(self.overview()["documents"]), 1)

    def test_delete(self):
        self.sign_in_user()
        doc = self.upload(("a.pdf", pdf_bytes("text"))).get_json()["saved"][0]
        self.process()
        response = self.client.delete(f"/api/my-documents/{doc['id']}")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.overview()["documents"], [])
        self.assertError(self.client.get(f"/api/my-documents/{doc['id']}/file"), 404, "not_found")
        self.assertError(self.client.delete(f"/api/my-documents/{doc['id']}"), 404, "not_found")

    def test_guest_documents_are_deleted_when_the_guest_signs_out(self):
        client, guest = self.guest_client()
        self.upload(("a.pdf", pdf_bytes("text")), client=client)
        self.process()
        folder = self.workspaces.folder(guest["id"])
        self.assertTrue(os.path.isdir(folder))
        client.post("/api/auth/logout")
        self.process()
        self.assertFalse(os.path.exists(folder))
        self.assertEqual(self.workspaces.store.list(guest["id"]), [])


class ChatTests(WorkspaceRouteTestCase):
    def ask(self, client=None):
        calls = []

        def fake_ask_stream(message, model=None, history=None, workspace=None):
            calls.append(workspace)
            return {"answer_stream": iter(["ok"]), "structured_sources": []}
        with mock.patch.object(rag_engine, "ask_stream", fake_ask_stream):
            response = (client or self.client).post("/api/chat", json={"message": "what is in my file?"})
            response.get_data()
        return response, calls

    def test_questions_use_only_the_users_own_documents(self):
        self.sign_in_user()
        self.upload(("a.pdf", pdf_bytes("text")))
        response, calls = self.ask()
        self.assertError(response, 409, "documents_processing")
        self.process()
        response, calls = self.ask()
        self.assertEqual(response.status_code, 200)
        self.assertEqual([workspace.owner for workspace in calls], [self.user.id])

    def test_failed_documents_do_not_count(self):
        self.sign_in_user()
        self.upload(("scan.pdf", pdf_bytes()))
        self.process()
        response, _ = self.ask()
        self.assertError(response, 409, "no_documents")

    def test_admins_ask_the_main_database(self):
        self.login("admin1", "admin-pass-1")
        response, calls = self.ask()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(calls, [None])


class MainDatabaseUploadTests(AppTestCase):
    """The admin's uploads go through the shared ingestion queue (data/ and the log are temporary)."""

    def setUp(self):
        super().setUp()
        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        self.queue = IngestQueue(autostart=False)
        self.main_store = FakeVectorStore()
        self.log_file = os.path.join(tmp.name, "processed_files.log")
        import document_processor
        for patch in (mock.patch.object(web_app, "DATA_DIR", os.path.join(tmp.name, "data")),
                      mock.patch.object(web_app, "LOG_FILE", self.log_file),
                      mock.patch.object(web_app, "ingest", self.queue),
                      mock.patch.object(rag_engine, "get_main_store", lambda: self.main_store),
                      mock.patch.object(document_processor, "DocumentProcessor",
                                        lambda chunk_size, chunk_overlap: FakeProcessor()),
                      mock.patch.dict(web_app._ingest_status, {"running": False})):
            patch.start()
            self.addCleanup(patch.stop)
        self.login("admin1", "admin-pass-1")

    def upload(self, *items):
        return post_files(self.client, "/api/upload", *items)

    def status(self):
        return self.client.get("/api/ingest-status").get_json()

    def test_uploads_are_processed_in_one_batch(self):
        self.assertEqual(self.upload(("a.pdf", pdf_bytes("one", "two"))).status_code, 200)
        self.assertEqual(self.upload(("empty.pdf", pdf_bytes())).status_code, 200)  # joins the batch
        status = self.status()
        self.assertEqual((status["running"], status["total"], status["done"]), (True, 2, False))

        self.queue.run_until_idle()
        status = self.status()
        self.assertEqual((status["running"], status["done"], status["added"], status["current"]), (False, True, 1, 2))
        self.assertIn("empty.pdf", status["error"])
        self.assertEqual(len(self.main_store.chunks), 2)
        with open(self.log_file, encoding="utf-8") as f:
            self.assertEqual(f.read().split(), ["a.pdf"])

        self.upload(("b.pdf", pdf_bytes("three")))  # a new batch starts from zero
        status = self.status()
        self.assertEqual((status["running"], status["total"], status["added"], status["error"]), (True, 1, 0, None))

    def test_document_from_a_link(self):
        link = "https://whc.example.org/document/12345"
        self.links.pages[link] = ("Göreme özet.pdf", pdf_bytes("one", "two"))
        response = self.client.post("/api/upload-url", json={"url": link})
        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
        self.assertEqual(response.get_json()["saved"], ["Goreme_ozet.pdf"])
        self.assertEqual(self.links.calls, [(link, web_app.ADMIN_LINK_MAX_BYTES, web_app.ADMIN_LINK_DEADLINE)])
        with open(os.path.join(web_app.DATA_DIR, "Goreme_ozet.pdf"), "rb") as f:
            self.assertEqual(f.read(), pdf_bytes("one", "two"))
        self.queue.run_until_idle()
        self.assertEqual(len(self.main_store.chunks), 2)

    def test_link_safety_applies_to_the_admin_too(self):
        self.links.pages["http://127.0.0.1:5000/api/documents"] = link_download.DownloadError("blocked_url")
        self.assertError(self.client.post("/api/upload-url", json={"url": "http://127.0.0.1:5000/api/documents"}),
                         400, "blocked_url")
        self.assertError(self.client.post("/api/upload-url", json={}), 400, "invalid_url")
        self.assertFalse(os.path.exists(web_app.DATA_DIR) and os.listdir(web_app.DATA_DIR))

    def test_name_without_latin_letters(self):
        self.links.pages["https://a.example.org/x"] = ("وثيقة.pdf", pdf_bytes("one"))
        response = self.client.post("/api/upload-url", json={"url": "https://a.example.org/x"})
        self.assertEqual(response.get_json()["saved"], ["downloaded_document.pdf"])

    def test_chunk_ids_count_across_the_whole_file(self):
        self.upload(("long.pdf", pdf_bytes(*[f"line {i}" for i in range(120)])))
        self.queue.run_until_idle()
        self.assertEqual(self.main_store.first_indexes, [0, 50, 100])
        self.assertEqual(len(self.main_store.chunks), 120)  # no batch overwrote another
        self.assertEqual(self.status()["current_chunk"], 120)


if __name__ == "__main__":
    unittest.main()
