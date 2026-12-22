"""
Tests for sign-in, sign-up, guest sessions and access rules in the web app
(src/web_auth.py and the routes in src/app.py), and for the /api/chat answer stream
(rag_engine.ask_stream is replaced with a fake).

Each test uses its own temporary account database and a fake clock; no models, document
database or network are used.

Run from the project root:
    python -m unittest discover -s tests -v
"""
import csv
import io
import logging
import os
import re
import sys
import json
import tempfile
import unittest
from unittest import mock

from werkzeug.security import generate_password_hash as real_generate_password_hash

# A fixed key for the tests, set before the app is imported, so no key file is written
os.environ.setdefault("SECRET_KEY", "test-secret-key")

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src"))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import auth
import llm_providers
import rag_engine
import web_auth
import workspaces
import app as web_app
from workspace_fakes import FakeLinkDownloader, make_manager

STATIC_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src", "static")

DAY = 24 * 3600


class FakeClock:
    def __init__(self, now=1_800_000_000.0):
        self.now = now

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


def fast_hash(password):
    return real_generate_password_hash(password, method="pbkdf2:sha256:1000")


class AppTestCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        patcher = mock.patch.object(auth, "generate_password_hash", fast_hash)
        patcher.start()
        self.addCleanup(patcher.stop)

        self.app = web_app.app
        saved = {key: self.app.config[key] for key in ("USER_STORE", "ALLOW_REGISTRATION", "ALLOW_GUESTS", "WORKSPACES",
                                                       "LINK_DOWNLOADER")}
        self.addCleanup(self.app.config.update, saved)
        self.addCleanup(web_auth.reset_limits, self.app)

        self.clock = FakeClock()
        self.store = auth.UserStore(os.path.join(tmp.name, "users.db"), clock=self.clock)
        # Uploaded documents go to a temporary folder (never the project's user_data) and are only
        # processed when a test runs the queue
        self.workspaces = make_manager(os.path.join(tmp.name, "user_data"), self.account_role, clock=self.clock)
        # Links are "downloaded" from a fake that never opens a connection
        self.links = FakeLinkDownloader()
        self.app.config.update(USER_STORE=self.store, ALLOW_REGISTRATION=True, ALLOW_GUESTS=True,
                               WORKSPACES=self.workspaces, LINK_DOWNLOADER=self.links)
        web_auth.reset_limits(self.app, clock=self.clock)

        self.admin = self.store.create_user("admin1", "admin-pass-1", role="admin")
        self.user = self.store.create_user("user1", "user-pass-1", role="user")
        self.client = self.app.test_client()

    def account_role(self, account_id):
        user = self.store.get(account_id)
        return user.role if user else None

    def login(self, username, password, client=None):
        return (client or self.client).post("/api/auth/login", json={"username": username, "password": password})

    def login_guest(self, client=None):
        return (client or self.client).post("/api/auth/guest")

    def me(self, client=None):
        return (client or self.client).get("/api/auth/me")

    def assertError(self, response, status, code):
        self.assertEqual(response.status_code, status, response.get_data(as_text=True))
        self.assertEqual(response.get_json()["code"], code)


class AnonymousAccessTests(AppTestCase):
    def test_every_route_declares_who_may_use_it(self):
        for endpoint, view in self.app.view_functions.items():
            if endpoint == "static":
                continue
            with self.subTest(endpoint=endpoint):
                self.assertTrue(getattr(view, "allowed_roles", None), f"{endpoint} has no @allow(...)")

    def test_every_private_route_needs_sign_in(self):
        for rule in self.app.url_map.iter_rules():
            view = self.app.view_functions[rule.endpoint]
            if rule.endpoint == "static" or web_auth.ANYONE in view.allowed_roles:
                continue
            path = rule.rule.replace("<path:filename>", "report.pdf").replace("<doc_id>", "0123456789abcdef")
            for method in sorted(rule.methods - {"HEAD", "OPTIONS"}):
                with self.subTest(path=path, method=method):
                    response = self.client.open(path, method=method)
                    if path.startswith("/api/"):
                        self.assertError(response, 401, "login_required")
                    else:
                        self.assertEqual(response.status_code, 302)
                        self.assertTrue(response.headers["Location"].endswith("/login"))

    def test_sign_in_page_is_public_and_loads_no_outside_scripts(self):
        response = self.client.get("/login")
        self.assertEqual(response.status_code, 200)
        html = response.get_data(as_text=True)
        self.assertIn('id="login-form"', html)
        self.assertIn('id="register-form"', html)
        self.assertIn('id="guest-btn"', html)
        self.assertNotIn("unpkg.com", html)
        self.assertNotIn('<script src="http', html)

    def test_security_headers(self):
        response = self.client.get("/login")
        self.assertEqual(response.headers["X-Frame-Options"], "DENY")
        self.assertEqual(response.headers["X-Content-Type-Options"], "nosniff")
        self.assertEqual(response.headers["Content-Security-Policy"], web_app.CONTENT_SECURITY_POLICY)
        self.assertNotIn("Strict-Transport-Security", response.headers)  # plain HTTP while developing

    def test_static_files_are_checked_on_every_use(self):
        response = self.client.get("/static/vendor/lucide.min.js")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["Cache-Control"], "no-cache")
        self.assertNotIn("Content-Security-Policy", response.headers)  # pages only
        response.close()

    def test_privacy_notice_and_terms_are_public_in_both_languages(self):
        turkish = self.client.get("/legal")
        english = self.client.get("/legal?lang=en")
        self.assertEqual((turkish.status_code, english.status_code), (200, 200))
        turkish, english = turkish.get_data(as_text=True), english.get_data(as_text=True)
        self.assertIn("Aydınlatma Metni", turkish)
        self.assertIn("Kullanım Şartları", turkish)
        self.assertIn("Privacy Notice", english)
        self.assertIn("Terms of Use", english)
        for html in (turkish, english):
            self.assertIn('id="privacy"', html)
            self.assertIn('id="terms"', html)
            self.assertIn("Cloudflare", html)  # the providers that receive the questions are named
        self.assertIn('href="/legal#terms"', self.client.get("/login").get_data(as_text=True))

    def test_sites_served_over_https_keep_browsers_on_https(self):
        with mock.patch.dict(self.app.config, {"SESSION_COOKIE_SECURE": True}):
            response = self.client.get("/login")
        self.assertEqual(response.headers["Strict-Transport-Security"], "max-age=31536000")


class SignInTests(AppTestCase):
    def test_sign_in_sets_a_protected_cookie(self):
        response = self.login("admin1", "admin-pass-1")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["user"]["role"], "admin")
        cookie = response.headers["Set-Cookie"]
        self.assertIn("charm_session=", cookie)
        self.assertIn("HttpOnly", cookie)
        self.assertIn("SameSite=Lax", cookie)
        self.assertEqual(self.me().get_json()["user"]["username"], "admin1")

    def test_username_ignores_case(self):
        self.assertEqual(self.login("ADMIN1", "admin-pass-1").status_code, 200)

    def test_wrong_password_and_unknown_user_get_the_same_answer(self):
        wrong_password = self.login("admin1", "not-the-password")
        unknown_user = self.login("nobody", "not-the-password")
        self.assertError(wrong_password, 401, "invalid_credentials")
        self.assertEqual(wrong_password.get_json(), unknown_user.get_json())
        self.assertEqual(self.me().status_code, 401)

    def test_missing_fields(self):
        self.assertError(self.client.post("/api/auth/login", json={"username": "admin1"}), 400, "missing_fields")
        self.assertError(self.client.post("/api/auth/login", data="not json"), 400, "missing_fields")

    def test_guests_cannot_sign_in_with_a_password(self):
        guest = self.store.create_guest()
        self.assertError(self.login(guest.username, "anything-at-all"), 401, "invalid_credentials")

    def test_too_many_wrong_passwords_block_for_15_minutes(self):
        for _ in range(5):
            self.assertError(self.login("admin1", "wrong-guess"), 401, "invalid_credentials")
        blocked = self.login("admin1", "admin-pass-1")  # even the right password waits
        self.assertError(blocked, 429, "too_many_attempts")
        self.assertEqual(blocked.headers["Retry-After"], str(15 * 60))
        self.clock.advance(15 * 60)
        self.assertEqual(self.login("admin1", "admin-pass-1").status_code, 200)

    def test_successful_sign_in_resets_the_count(self):
        for _ in range(4):
            self.login("admin1", "wrong-guess")
        self.assertEqual(self.login("admin1", "admin-pass-1").status_code, 200)
        for _ in range(4):
            self.login("admin1", "wrong-guess")
        self.assertEqual(self.login("admin1", "admin-pass-1").status_code, 200)

    def test_too_many_failures_from_one_address(self):
        for i in range(20):
            self.login(f"nobody{i}", "wrong-guess")
        self.assertError(self.login("user1", "user-pass-1"), 429, "too_many_attempts")

    def test_signed_in_visitor_skips_the_sign_in_page(self):
        self.login("user1", "user-pass-1")
        response = self.client.get("/login")
        self.assertEqual(response.status_code, 302)
        self.assertTrue(response.headers["Location"].endswith("/"))


class SignUpTests(AppTestCase):
    def register(self, username, password, **extra):
        body = {"username": username, "password": password, "accept_terms": True, **extra}
        return self.client.post("/api/auth/register", json=body)

    def test_sign_up_needs_the_terms_accepted(self):
        for accepted in (False, "yes", None):
            with self.subTest(accept_terms=accepted):
                self.assertError(self.register("zeynep", "zeynep-pass-1", accept_terms=accepted), 400, "terms_not_accepted")
        response = self.client.post("/api/auth/register", json={"username": "zeynep", "password": "zeynep-pass-1"})
        self.assertError(response, 400, "terms_not_accepted")
        self.assertIsNone(self.store.get_by_username("zeynep"))

    def test_sign_up_creates_a_user_and_signs_in(self):
        response = self.register("zeynep", "zeynep-pass-1")
        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.get_json()["user"]["role"], "user")
        self.assertEqual(self.me().get_json()["user"]["username"], "zeynep")

    def test_sign_up_cannot_create_an_admin(self):
        response = self.register("zeynep", "zeynep-pass-1", role="admin")
        self.assertEqual(response.get_json()["user"]["role"], "user")
        self.assertEqual(self.store.get_by_username("zeynep").role, "user")

    def test_refused_sign_ups(self):
        self.assertError(self.register("USER1", "other-pass-1"), 409, "username_taken")
        self.assertError(self.register("a b", "zeynep-pass-1"), 400, "invalid_username")
        self.assertError(self.register("guest-x1", "zeynep-pass-1"), 400, "reserved_username")
        self.assertError(self.register("zeynep", "short"), 400, "weak_password")
        self.assertIsNone(self.store.get_by_username("zeynep"))

    def test_sign_up_can_be_closed(self):
        self.app.config["ALLOW_REGISTRATION"] = False
        self.assertError(self.register("zeynep", "zeynep-pass-1"), 403, "registration_closed")
        html = self.client.get("/login").get_data(as_text=True)
        self.assertNotIn('id="register-form"', html)
        self.assertIn('id="login-form"', html)

    def test_sign_ups_per_address_are_limited(self):
        for i in range(5):
            self.assertEqual(self.register(f"person{i}", "person-pass-1").status_code, 201)
        self.assertError(self.register("person5", "person-pass-1"), 429, "too_many_attempts")


class GuestTests(AppTestCase):
    def test_guest_session(self):
        response = self.login_guest()
        self.assertEqual(response.status_code, 201)
        user = response.get_json()["user"]
        self.assertEqual(user["role"], "guest")
        self.assertEqual(user["expires_at"], self.clock.now + auth.GUEST_LIFETIME)
        self.assertEqual(self.me().get_json()["user"]["id"], user["id"])

    def test_guest_logout_deletes_the_guest(self):
        guest_id = self.login_guest().get_json()["user"]["id"]
        self.assertEqual(self.client.post("/api/auth/logout").status_code, 200)
        self.assertIsNone(self.store.get(guest_id))
        self.assertError(self.me(), 401, "login_required")
        # ... and their documents with it, in the background
        self.assertIn(workspaces.DELETE_JOB_KEY, self.workspaces.queue.jobs(guest_id))

    def test_expired_guests_lose_their_documents(self):
        guest_id = self.login_guest().get_json()["user"]["id"]
        self.clock.advance(auth.GUEST_LIFETIME)
        self.client = self.app.test_client()
        self.login_guest()  # a new guest session purges the expired ones
        self.assertIn(workspaces.DELETE_JOB_KEY, self.workspaces.queue.jobs(guest_id))

    def test_guest_is_deleted_after_24_hours(self):
        guest_id = self.login_guest().get_json()["user"]["id"]
        self.clock.advance(auth.GUEST_LIFETIME - 60)
        self.assertEqual(self.me().status_code, 200)
        self.clock.advance(60)
        self.assertError(self.me(), 401, "session_expired")
        self.assertIsNone(self.store.get(guest_id))

    def test_guests_can_be_turned_off(self):
        self.app.config["ALLOW_GUESTS"] = False
        self.assertError(self.login_guest(), 403, "guests_closed")
        self.assertNotIn('id="guest-btn"', self.client.get("/login").get_data(as_text=True))

    def test_guest_sessions_per_address_are_limited(self):
        for _ in range(20):
            self.assertEqual(self.login_guest().status_code, 201)
        self.assertError(self.login_guest(), 429, "too_many_attempts")


class RoleAccessTests(AppTestCase):
    ADMIN_ONLY = [
        ("GET", "/api/chats"),
        ("GET", "/api/chats/1"),
        ("POST", "/api/chats"),
        ("DELETE", "/api/chats"),
        ("GET", "/api/documents"),
        ("DELETE", "/api/documents/report.pdf"),
        ("POST", "/api/upload"),
        ("POST", "/api/upload-url"),
        ("GET", "/api/ingest-status"),
        ("GET", "/api/rag-config"),
        ("POST", "/api/rag-config"),
        ("GET", "/api/serve-doc/report.pdf"),
    ]

    def test_users_and_guests_cannot_use_admin_routes(self):
        for label, sign_in in (("user", lambda: self.login("user1", "user-pass-1")), ("guest", self.login_guest)):
            client = self.app.test_client()
            self.client = client
            sign_in()
            for method, path in self.ADMIN_ONLY:
                with self.subTest(role=label, method=method, path=path):
                    response = client.open(path, method=method, json={"top_k": 3, "url": "https://example.org/a.pdf"})
                    self.assertError(response, 403, "forbidden")

    def test_refused_settings_change_changes_nothing(self):
        before = rag_engine.TOP_K
        self.login("user1", "user-pass-1")
        self.client.post("/api/rag-config", json={"top_k": before + 1})
        self.assertEqual(rag_engine.TOP_K, before)

    def test_admin_can_use_admin_routes(self):
        self.login("admin1", "admin-pass-1")
        self.assertEqual(self.client.get("/api/rag-config").status_code, 200)
        self.assertEqual(self.client.get("/api/ingest-status").status_code, 200)

    def test_admins_have_no_personal_workspace(self):
        self.login("admin1", "admin-pass-1")
        for method, path in (("GET", "/api/my-documents"), ("POST", "/api/my-documents"),
                             ("DELETE", "/api/my-documents/0123456789abcdef"),
                             ("GET", "/api/my-documents/0123456789abcdef/file")):
            with self.subTest(method=method, path=path):
                self.assertError(self.client.open(path, method=method), 403, "forbidden")

    def test_users_and_guests_do_not_search_the_main_database(self):
        def must_not_run(*args, **kwargs):
            raise AssertionError("the main database was searched")
        with mock.patch.object(rag_engine, "ask_stream", must_not_run):
            self.login("user1", "user-pass-1")
            self.assertError(self.client.post("/api/chat", json={"message": "threats?"}), 409, "no_documents")
            self.client = self.app.test_client()
            self.login_guest()
            self.assertError(self.client.post("/api/chat", json={"message": "threats?"}), 409, "no_documents")

    def test_pages_run_only_scripts_of_this_site(self):
        """The Content-Security-Policy blocks inline scripts and other sites' files: pages must need neither."""
        pages = {"login": self.client.get("/login"), "legal": self.client.get("/legal")}
        for name, (username, password) in {"admin": ("admin1", "admin-pass-1"), "user": ("user1", "user-pass-1")}.items():
            client = self.app.test_client()
            self.login(username, password, client=client)
            pages[name] = client.get("/")
        guest = self.app.test_client()
        self.login_guest(client=guest)
        pages["guest"] = guest.get("/")
        for name, response in pages.items():
            html = response.get_data(as_text=True)
            with self.subTest(page=name):
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.headers["Content-Security-Policy"], web_app.CONTENT_SECURITY_POLICY)
                for tag in re.findall(r"<script\b[^>]*>", html):
                    self.assertTrue("src=\"/static/" in tag or 'type="application/json"' in tag, tag)
                self.assertIsNone(re.search(r"\son[a-z]+=", html))  # no onclick="..." and the like
                self.assertIsNone(re.search(r"src=\"(https?:)?//|<link[^>]*href=\"(https?:)?//", html))
        for path in sorted(os.listdir(STATIC_DIR)):
            if path.endswith((".js", ".css")):
                with open(os.path.join(STATIC_DIR, path), encoding="utf-8", errors="replace") as f:
                    text = f.read()
                with self.subTest(file=path):
                    self.assertIsNone(re.search(r"\son[a-z]+=[\"']", text))
                    self.assertNotIn("googleapis", text)
                    self.assertNotIn("unpkg.com", text)

    def test_small_screens_can_open_the_side_menu(self):
        """The menu holds the chats, My Documents and Settings; the page once came without its button."""
        for username, password in (("admin1", "admin-pass-1"), ("user1", "user-pass-1")):
            client = self.app.test_client()
            self.login(username, password, client=client)
            html = client.get("/").get_data(as_text=True)
            with self.subTest(username=username):
                for element in ("sidebar", "sidebar-backdrop", "hamburger"):
                    self.assertEqual(html.count(f'id="{element}"'), 1, element)

    def test_only_admins_see_the_subtitle(self):
        pages = {"login": (self.client.get("/login"), 0)}
        for name, (username, password, expected) in {"admin": ("admin1", "admin-pass-1", 2),
                                                     "user": ("user1", "user-pass-1", 0)}.items():
            client = self.app.test_client()
            self.login(username, password, client=client)
            pages[name] = (client.get("/"), expected)
        guest = self.app.test_client()
        self.login_guest(client=guest)
        pages["guest"] = (guest.get("/"), 0)
        for name, (response, expected) in pages.items():
            html = response.get_data(as_text=True)
            with self.subTest(page=name):
                self.assertEqual(html.count('class="charm-subtitle"'), expected)
                self.assertNotIn("<title>CHaRM-AI — Cultural", html)

    def test_main_page_knows_the_role_and_holds_no_secrets(self):
        for username, password, role in (("admin1", "admin-pass-1", "admin"), ("user1", "user-pass-1", "user")):
            client = self.app.test_client()
            self.login(username, password, client=client)
            html = client.get("/").get_data(as_text=True)
            with self.subTest(role=role):
                self.assertIn(f'class="role-{role}"', html)
                start = html.index('id="charm-user" type="application/json">') + len('id="charm-user" type="application/json">')
                data = json.loads(html[start:html.index("</script>", start)])
                self.assertEqual(data["username"], username)
                self.assertNotIn("pbkdf2", html)
                self.assertNotIn("scrypt", html)
                self.assertNotIn(password, html)


class SessionTests(AppTestCase):
    def test_logout(self):
        self.login("admin1", "admin-pass-1")
        self.client.post("/api/auth/logout")
        self.assertError(self.me(), 401, "login_required")
        self.assertIsNotNone(self.store.get(self.admin.id))  # only guests are deleted on logout

    def test_password_change_signs_out(self):
        self.login("user1", "user-pass-1")
        self.store.set_password("user1", "brand-new-pass")
        self.assertError(self.me(), 401, "session_expired")

    def test_role_change_signs_out(self):
        self.login("user1", "user-pass-1")
        self.store.set_role("user1", "admin")
        self.assertError(self.me(), 401, "session_expired")
        self.login("user1", "user-pass-1")
        self.assertEqual(self.client.get("/api/rag-config").status_code, 200)

    def test_deleted_account_signs_out(self):
        self.login("user1", "user-pass-1")
        self.store.delete_user(self.user.id)
        self.assertError(self.me(), 401, "session_expired")

    def test_admin_signs_in_again_after_a_day(self):
        self.login("admin1", "admin-pass-1")
        self.clock.advance(DAY - 60)
        self.assertEqual(self.me().status_code, 200)
        self.clock.advance(61)
        response = self.client.get("/")
        self.assertEqual(response.status_code, 302)
        self.assertTrue(response.headers["Location"].endswith("/login?expired=1"))
        self.assertError(self.me(), 401, "login_required")  # the expired cookie was removed

    def test_user_stays_signed_in_for_30_days(self):
        self.login("user1", "user-pass-1")
        self.clock.advance(29 * DAY)
        self.assertEqual(self.me().status_code, 200)
        self.clock.advance(DAY + 1)
        self.assertError(self.me(), 401, "session_expired")

    def test_forged_cookie_is_ignored(self):
        self.client.set_cookie("charm_session", "eyJ1aWQiOiJ4In0.forged.signature")
        self.assertError(self.me(), 401, "login_required")


class CrossSiteTests(AppTestCase):
    def test_other_sites_cannot_send_changes(self):
        self.login("admin1", "admin-pass-1")
        response = self.client.post("/api/rag-config", json={"top_k": 3}, headers={"Origin": "https://evil.example"})
        self.assertError(response, 403, "bad_origin")
        response = self.client.post("/api/auth/logout", headers={"Sec-Fetch-Site": "cross-site"})
        self.assertError(response, 403, "bad_origin")
        self.assertEqual(self.me().status_code, 200)  # still signed in

    def test_same_site_requests_work(self):
        response = self.client.post("/api/auth/login", json={"username": "admin1", "password": "admin-pass-1"},
                                    headers={"Origin": "http://localhost", "Sec-Fetch-Site": "same-origin"})
        self.assertEqual(response.status_code, 200)


def fake_result(pieces, sources=None):
    return {"answer_stream": iter(pieces), "sources": [], "structured_sources": sources or [],
            "context": "", "rewritten_query": None}


class ChatStreamTests(AppTestCase):
    """/api/chat sends the answer as Server-Sent Events; here an admin asks the main database."""

    def setUp(self):
        super().setUp()
        self.login("admin1", "admin-pass-1")
        self.calls = []

    def post(self, result, **body):
        def fake_ask_stream(message, model=None, history=None, workspace=None):
            self.calls.append({"message": message, "model": model, "history": history})
            self.assertIsNone(workspace)
            return result
        with mock.patch.object(rag_engine, "ask_stream", fake_ask_stream):
            response = self.client.post("/api/chat", json=body)
            events = [json.loads(line[len("data: "):])
                      for line in response.get_data(as_text=True).splitlines() if line.startswith("data: ")]
        return response, events

    def test_tokens_then_sources_then_done(self):
        sources = [{"name": "goreme_2014.pdf", "page": "4"}]
        response, events = self.post(fake_result(["The main", " threats", " are"], sources), message="threats?")
        self.assertEqual(response.mimetype, "text/event-stream")
        self.assertEqual([e["type"] for e in events], ["token", "token", "token", "sources", "done"])
        self.assertEqual("".join(e["content"] for e in events if e["type"] == "token"), "The main threats are")
        self.assertEqual(events[3]["content"], sources)

    def test_model_and_history_are_passed_on(self):
        history = [{"question": "q1", "answer": "a1"}]
        self.post(fake_result(["ok"]), message="  follow-up?  ", model="openai/gpt-oss-120b", history=history)
        self.assertEqual(self.calls, [{"message": "follow-up?", "model": "openai/gpt-oss-120b", "history": history}])

    def test_error_in_the_middle_of_the_answer(self):
        def broken_stream():
            yield "partial"
            raise RuntimeError("Groq connection lost")
        result = fake_result([])
        result["answer_stream"] = broken_stream()
        _, events = self.post(result, message="threats?")
        self.assertEqual([e["type"] for e in events], ["token", "error"])
        self.assertEqual(events[1]["code"], "server_error")
        self.assertNotIn("Groq", events[1]["content"])  # the details go to the log only

    def test_every_question_gets_one_log_line_without_its_text(self):
        def broken_stream():
            raise RuntimeError("Groq connection lost")
            yield
        answered = {**fake_result(["ok"], [{"name": "a.pdf", "page": 1}]), "answered_by": ["groq/gpt-oss-20b"]}
        for result, level, expected in (
                (answered, "INFO", r"Question answered after \d+\.\d s \(first word after \d+\.\d s\) \| admin \| groq/gpt-oss-20b \| sources: 1$"),
                ({**answered, "answer_stream": broken_stream()}, "ERROR", r"Question failed after \d+\.\d s \| admin ")):
            with self.subTest(level=level), self.assertLogs("charm", "INFO") as logs:
                self.post(result, message="secret question")
            self.assertEqual([record.levelname for record in logs.records], [level])
            self.assertRegex(logs.records[0].getMessage(), expected)
            self.assertNotIn("secret", "".join(logs.output))
        self.assertIn("Groq connection lost", logs.output[0])

    def test_usage_limit_message_reaches_the_visitor(self):
        def over_limit():
            raise llm_providers.AllProvidersFailed("Please try again in about 5 min.")
            yield
        with self.assertLogs("charm", "WARNING"):
            _, events = self.post({**fake_result([]), "answer_stream": over_limit()}, message="threats?")
        self.assertEqual(events, [{"type": "error", "content": "Please try again in about 5 min."}])

    def test_empty_message_is_rejected(self):
        response, _ = self.post(fake_result(["unused"]), message="   ")
        self.assertEqual(response.status_code, 400)
        with mock.patch.object(rag_engine, "ask_stream", side_effect=AssertionError("must not run")):
            self.assertEqual(self.client.post("/api/chat", data="not json").status_code, 400)
        self.assertEqual(self.calls, [])


class AdminChatTests(AppTestCase):
    """An admin account has the same chats on every device; other accounts never see them."""
    SOURCES = [{"name": "goreme_2014.pdf", "page": 4}]

    def setUp(self):
        super().setUp()
        self.store.create_user("admin2", "admin-pass-2", role="admin")
        self.computer, self.phone, self.other_admin = (self.app.test_client() for _ in range(3))
        self.login("admin1", "admin-pass-1", self.computer)
        self.login("admin1", "admin-pass-1", self.phone)
        self.login("admin2", "admin-pass-2", self.other_admin)

    def ask(self, client, message, chat_id="1", pieces=("The ", "answer")):
        with mock.patch.object(rag_engine, "ask_stream", lambda *a, **k: fake_result(pieces, self.SOURCES)):
            return client.post("/api/chat", json={"message": message, "chat_id": chat_id}).get_data()

    def messages(self, client, chat_id="1"):
        return [(m["role"], m["content"]) for m in client.get(f"/api/chats/{chat_id}").get_json()]

    def ids(self, client):
        return [chat["id"] for chat in client.get("/api/chats").get_json()]

    def test_every_device_of_the_account_shows_the_same_chat(self):
        self.ask(self.computer, "What are the main threats to Göreme?")
        self.clock.advance(60)
        self.ask(self.phone, "And in 2014?")
        for client in (self.computer, self.phone):
            chat, = client.get("/api/chats").get_json()
            self.assertEqual((chat["title"], chat["count"], chat["archived"]),
                             ("What are the main threats to Göreme?"[:35] + "…", 4, False))
            self.assertEqual(self.messages(client), [("user", "What are the main threats to Göreme?"), ("ai", "The answer"),
                                                     ("user", "And in 2014?"), ("ai", "The answer")])
        self.assertEqual(self.phone.get("/api/chats/1").get_json()[1]["sources"], self.SOURCES)

    def test_another_admin_cannot_see_or_change_them(self):
        self.ask(self.computer, "mine")
        self.assertEqual(self.ids(self.other_admin), [])
        self.assertEqual(self.messages(self.other_admin), [])
        self.other_admin.patch("/api/chats/1", json={"archived": True})
        self.other_admin.delete("/api/chats/1")
        self.other_admin.delete("/api/chats")
        self.ask(self.other_admin, "theirs")  # the same chat id in another account is another chat
        self.assertEqual(self.messages(self.computer), [("user", "mine"), ("ai", "The answer")])
        self.assertFalse(self.computer.get("/api/chats").get_json()[0]["archived"])

    def test_archive_and_delete(self):
        for chat_id in "123":
            self.ask(self.computer, "question", chat_id)
            self.clock.advance(1)
        self.assertEqual(self.ids(self.phone), ["3", "2", "1"])
        self.phone.patch("/api/chats/2", json={"archived": True})
        self.assertEqual([c["archived"] for c in self.computer.get("/api/chats").get_json()], [False, True, False])
        self.phone.patch("/api/chats", json={"archived": True})
        self.phone.patch("/api/chats/2", json={"archived": False})
        self.assertEqual([c["archived"] for c in self.computer.get("/api/chats").get_json()], [True, False, True])
        self.phone.delete("/api/chats/2")
        self.assertEqual(self.ids(self.computer), ["3", "1"])
        self.assertEqual(self.messages(self.computer, "2"), [])
        self.phone.delete("/api/chats")
        self.assertEqual(self.ids(self.computer), [])

    def test_answer_to_a_chat_deleted_meanwhile_is_dropped(self):
        def pieces():
            yield "late "
            self.phone.delete("/api/chats/1")
            yield "answer"
        self.ask(self.computer, "question", pieces=pieces())
        self.assertEqual(self.ids(self.computer), [])
        self.assertEqual(self.messages(self.computer), [])

    def test_chats_from_a_browser_are_taken_over_once(self):
        old = {"id": "7", "title": "Old chat", "createdAt": 1700000000000, "archived": True, "messages": [
            {"role": "user", "content": "q", "sources": [], "ts": 1700000000001},
            {"role": "ai", "content": "a", "sources": self.SOURCES, "ts": 1700000000002}]}
        for _ in range(2):
            self.assertEqual(self.computer.post("/api/chats", json={"chats": [old, {"id": "<b>", "messages": [{}]}]})
                             .status_code, 200)
        exported = self.phone.get("/api/chats?messages").get_json()
        self.assertEqual(exported, [{**old, "count": 2}])

    def test_users_chats_are_not_stored(self):
        self.login("user1", "user-pass-1")
        with mock.patch.object(web_app, "workspace_manager") as manager:
            manager.return_value.store.status_counts.return_value = {"ready": 1}
            self.assertIn(b"answer", self.ask(self.client, "private question"))
        self.assertEqual(self.store.list_chats(self.user.id), [])
        self.assertEqual(self.store.chat_messages(self.user.id, "1"), [])

    def test_deleting_the_account_deletes_its_chats(self):
        self.ask(self.computer, "question")
        self.ask(self.other_admin, "question")
        self.store.delete_user(self.admin.id)
        self.assertEqual(self.store.list_chats(self.admin.id), [])
        self.assertEqual(self.store.chat_messages(self.admin.id, "1"), [])
        self.assertEqual(self.ids(self.other_admin), ["1"])


class SearchSettingsTests(AppTestCase):
    def setUp(self):
        super().setUp()
        self.addCleanup(web_app._apply_rag_config, web_app._rag_config())
        self.login("admin1", "admin-pass-1")

    def test_settings_survive_a_restart(self):
        defaults = web_app._rag_config()
        changed = {"use_reranker": True, "use_hybrid": False, "reranker_model": "BAAI/bge-reranker-base", "initial_top_k": 30,
                   "top_k": 7, "temperature": 0.3, "score_threshold": -1.0}
        self.assertEqual(self.client.post("/api/rag-config", json=changed).status_code, 200)
        web_app._apply_rag_config(defaults)  # what a restart does
        with self.assertLogs("charm", "INFO"):
            web_app._load_rag_config()
        self.assertEqual(self.client.get("/api/rag-config").get_json(), changed)

    def test_start_without_or_with_damaged_settings_uses_the_defaults(self):
        defaults = web_app._rag_config()
        web_app._load_rag_config()
        self.store.set_setting("rag_config", {"top_k": "many"})
        with self.assertLogs("charm", "ERROR"):
            web_app._load_rag_config()
        self.assertEqual(web_app._rag_config(), defaults)


class FeedbackTests(AppTestCase):
    def rate(self, rating, client=None, **changes):
        body = {"question": "q", "answer": "a", "sources": "[1] x.pdf, 4", "rating": rating, **changes}
        return (client or self.client).post("/api/feedback", json=body)

    def ratings(self):
        return [(row["role"], row["question"], row["rating"]) for row in self.store.list_feedback()]

    def test_every_account_can_rate_change_and_take_back(self):
        for role, sign_in in (("admin", lambda: self.login("admin1", "admin-pass-1")),
                              ("user", lambda: self.login("user1", "user-pass-1")), ("guest", self.login_guest)):
            with self.subTest(role=role):
                sign_in()
                self.assertEqual(self.rate("like").status_code, 200)
                self.rate("dislike")
                self.assertEqual(self.ratings(), [(role, "q", "dislike")])
                self.rate(None)
                self.assertEqual(self.ratings(), [])

    def test_ratings_survive_the_account(self):
        self.login_guest()
        self.rate("dislike")
        self.client.post("/api/auth/logout")
        self.assertEqual(self.ratings(), [("guest", "q", "dislike")])

    def test_only_admins_can_download_them(self):
        self.login("user1", "user-pass-1")
        self.rate("dislike", question="=1+1", answer="çok; satırlı\ncevap")
        self.assertError(self.client.get("/api/feedback"), 403, "forbidden")
        self.login("admin1", "admin-pass-1")
        response = self.client.get("/api/feedback")
        self.assertIn("attachment", response.headers["Content-Disposition"])
        rows = list(csv.reader(io.StringIO(response.data.decode("utf-8-sig"), newline=""), delimiter=";"))
        self.assertEqual(rows[1][1:], ["dislike", "user", "'=1+1", "çok; satırlı\ncevap", "[1] x.pdf, 4"])

    def test_an_admins_rating_is_shown_on_every_device(self):
        self.login("admin1", "admin-pass-1")
        for question in ("q", "other"):
            self.store.add_chat_message(self.admin.id, "1", "user", question)
            self.store.add_chat_message(self.admin.id, "1", "ai", "a")
        self.rate("like")
        self.assertEqual([m.get("feedback") for m in self.client.get("/api/chats/1").get_json()],
                         [None, "like", None, None])

    def test_invalid_and_too_many_ratings_are_refused(self):
        self.login("user1", "user-pass-1")
        for changes in ({"rating": "great"}, {"question": ""}, {"answer": ""}, {"answer": "a" * 100_001}):
            self.assertError(self.rate(**{"rating": "like", **changes}), 400, "invalid_feedback")
        for _ in range(web_auth.RATINGS_PER_HOUR):
            self.rate("like")
        self.assertError(self.rate("like"), 429, "too_many_attempts")


class QuestionLimitTests(AppTestCase):
    def setUp(self):
        super().setUp()
        manager = mock.patch.object(web_app, "workspace_manager").start()
        self.addCleanup(mock.patch.stopall)
        manager.return_value.store.status_counts.return_value = {"ready": 1}
        mock.patch.object(rag_engine, "ask_stream", lambda *a, **k: fake_result(["ok"])).start()

    def ask(self, times=1, client=None):
        for _ in range(times):
            response = (client or self.client).post("/api/chat", json={"message": "question"})
            response.get_data()
        return response

    def test_each_role_has_its_own_limit_for_an_hour(self):
        for role, sign_in in (("guest", self.login_guest), ("user", lambda: self.login("user1", "user-pass-1"))):
            with self.subTest(role=role):
                web_auth.reset_limits(self.app, clock=self.clock)
                sign_in()
                self.assertEqual(self.ask(web_auth.QUESTIONS_PER_HOUR[role]).status_code, 200)
                refused = self.ask()
                self.assertError(refused, 429, "too_many_questions")
                self.assertEqual(refused.get_json()["retry_after"], 3600)
                self.clock.advance(3601)
                self.assertEqual(self.ask().status_code, 200)

    def test_new_guest_sessions_do_not_get_around_the_limit(self):
        guests = [self.app.test_client() for _ in range(5)]
        for guest in guests:
            self.login_guest(guest)
        for guest in guests[:4]:
            self.assertEqual(self.ask(web_auth.QUESTIONS_PER_HOUR["address"] // 4, guest).status_code, 200)
        self.assertError(self.ask(client=guests[4]), 429, "too_many_questions")

    def test_admins_have_no_limit(self):
        self.login("admin1", "admin-pass-1")
        self.assertEqual(self.ask(web_auth.QUESTIONS_PER_HOUR["address"] + 1).status_code, 200)


class BackupTests(AppTestCase):
    def test_a_failed_backup_is_logged_and_stops_nothing(self):
        with self.assertLogs("charm", "INFO") as logs:
            web_app._back_up_accounts()
            with mock.patch.object(self.store, "back_up", side_effect=OSError("disk full")):
                web_app._back_up_accounts()
        self.assertEqual([record.levelname for record in logs.records], ["INFO", "ERROR"])
        self.assertIn("disk full", logs.output[1])


class LogFileTests(unittest.TestCase):
    def test_lines_have_a_date_a_level_and_a_module(self):
        root, log = logging.getLogger(), logging.getLogger("charm")
        saved = root.handlers[:], root.level, log.level
        with tempfile.TemporaryDirectory() as folder:
            root.handlers = []
            try:
                web_app.setup_logging(folder)
                root.handlers[0].setStream(io.StringIO())  # keep the test output clean
                log.info("Türkçe satır")
                logging.getLogger("some.library").info("not interesting")
            finally:
                for handler in root.handlers:
                    handler.close()
                root.handlers, root.level = saved[:2]
                log.setLevel(saved[2])
            with open(os.path.join(folder, "charm.log"), encoding="utf-8") as f:
                lines = f.read().splitlines()
        self.assertEqual(len(lines), 1)
        self.assertRegex(lines[0], r"^\d{4}-\d\d-\d\d \d\d:\d\d:\d\d  INFO     test_app_auth +Türkçe satır$")


if __name__ == "__main__":
    unittest.main()
