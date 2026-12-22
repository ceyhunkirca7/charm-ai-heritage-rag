"""
Tests for accounts (src/auth.py), attempt limits (src/web_auth.py) and the account
command-line script (scripts/manage_users.py).

Every test uses its own temporary database and a fake clock. Password hashing is switched
to a fast method here (one test checks the real one), so the suite stays quick.

Run from the project root:
    python -m unittest discover -s tests -v
"""
import io
import os
import sys
import sqlite3
import tempfile
import time
import unittest
import importlib.util
from contextlib import closing, redirect_stdout, redirect_stderr
from unittest import mock

from werkzeug.security import generate_password_hash as real_generate_password_hash

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "src"))
sys.path.insert(0, os.path.join(ROOT, "tests"))
import auth
import workspaces
from web_auth import SlidingWindowLimiter
from workspace_fakes import default_limits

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


class StoreTestCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        self.tmp = tmp.name
        patcher = mock.patch.object(auth, "generate_password_hash", fast_hash)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.clock = FakeClock()
        self.db_path = os.path.join(self.tmp, "users.db")
        self.store = auth.UserStore(self.db_path, clock=self.clock)

    def assertAuthError(self, code, func, *args, **kwargs):
        with self.assertRaises(auth.AuthError) as ctx:
            func(*args, **kwargs)
        self.assertEqual(ctx.exception.code, code)


class UserStoreTests(StoreTestCase):
    def test_nothing_is_written_before_first_use(self):
        self.assertFalse(os.path.exists(self.db_path))
        self.store.list_users()
        self.assertTrue(os.path.exists(self.db_path))

    def test_sign_in_with_the_right_password(self):
        created = self.store.create_user("ceyhun", "correct-horse", role="user")
        self.clock.advance(60)
        user = self.store.authenticate("ceyhun", "correct-horse")
        self.assertEqual(user.id, created.id)
        self.assertEqual(user.role, "user")
        self.assertEqual(user.last_login_at, self.clock.now)

    def test_wrong_password_and_unknown_user_look_the_same(self):
        self.store.create_user("ceyhun", "correct-horse")
        self.assertIsNone(self.store.authenticate("ceyhun", "wrong-horse"))
        self.assertIsNone(self.store.authenticate("nobody", "correct-horse"))
        self.assertIsNone(self.store.authenticate("ceyhun", "x" * 1000))
        self.assertIsNone(self.store.authenticate(None, None))

    def test_usernames_ignore_case(self):
        self.store.create_user("Ceyhun", "correct-horse")
        self.assertIsNotNone(self.store.authenticate("CEYHUN", "correct-horse"))
        self.assertAuthError("username_taken", self.store.create_user, "ceyhun", "another-pass")

    def test_passwords_are_stored_as_salted_hashes(self):
        self.store.create_user("first", "same-password")
        self.store.create_user("second", "same-password")
        with closing(sqlite3.connect(self.db_path)) as conn:
            hashes = [row[0] for row in conn.execute("SELECT password_hash FROM users")]
        self.assertNotIn("same-password", "".join(hashes))
        self.assertNotEqual(hashes[0], hashes[1])  # different salt for each account

    def test_real_hash_method_is_scrypt(self):
        with mock.patch.object(auth, "generate_password_hash", real_generate_password_hash):
            self.store.create_user("ceyhun", "correct-horse")
            self.assertIsNotNone(self.store.authenticate("ceyhun", "correct-horse"))
        with closing(sqlite3.connect(self.db_path)) as conn:
            (password_hash,) = conn.execute("SELECT password_hash FROM users").fetchone()
        self.assertTrue(password_hash.startswith("scrypt:"))

    def test_invalid_usernames_are_refused(self):
        for name in ["ab", "a" * 33, "has space", "türkçe", "x/y", "", None, "../admin"]:
            with self.subTest(name=name):
                self.assertAuthError("invalid_username", self.store.create_user, name, "long-enough")
        for name in ["guest-abc", "Guest-abc"]:
            with self.subTest(name=name):
                self.assertAuthError("reserved_username", self.store.create_user, name, "long-enough")

    def test_weak_passwords_are_refused(self):
        self.assertAuthError("weak_password", self.store.create_user, "ceyhun", "short")
        self.assertAuthError("weak_password", self.store.create_user, "ceyhun123", "CEYHUN123")
        self.assertAuthError("password_too_long", self.store.create_user, "ceyhun", "x" * 257)
        self.assertEqual(self.store.list_users(), [])

    def test_only_admin_and_user_accounts_have_passwords(self):
        self.assertAuthError("invalid_role", self.store.create_user, "ceyhun", "long-enough", role="guest")
        self.assertAuthError("invalid_role", self.store.create_user, "ceyhun", "long-enough", role="root")

    def test_guest_account(self):
        guest = self.store.create_guest()
        self.assertEqual(guest.role, "guest")
        self.assertTrue(guest.username.startswith(auth.GUEST_PREFIX))
        self.assertEqual(guest.expires_at, self.clock.now + auth.GUEST_LIFETIME)
        # A guest has no password, so nobody can sign in as one
        self.assertIsNone(self.store.authenticate(guest.username, ""))
        self.assertIsNone(self.store.authenticate(guest.username, "anything-at-all"))

    def test_only_expired_guests_are_purged(self):
        old_guest = self.store.create_guest()
        self.clock.advance(DAY / 2)
        new_guest = self.store.create_guest()
        user = self.store.create_user("ceyhun", "correct-horse")
        self.clock.advance(DAY / 2)
        self.assertEqual(self.store.purge_expired_guests(), [old_guest.id])
        self.assertIsNone(self.store.get(old_guest.id))
        self.assertIsNotNone(self.store.get(new_guest.id))
        self.assertIsNotNone(self.store.get(user.id))

    def test_password_change_ends_old_sessions(self):
        before = self.store.create_user("ceyhun", "correct-horse")
        after = self.store.set_password("CEYHUN", "battery-staple")
        self.assertEqual(after.session_version, before.session_version + 1)
        self.assertIsNone(self.store.authenticate("ceyhun", "correct-horse"))
        self.assertIsNotNone(self.store.authenticate("ceyhun", "battery-staple"))
        self.assertAuthError("unknown_user", self.store.set_password, "nobody", "battery-staple")
        guest = self.store.create_guest()
        self.assertAuthError("guest_account", self.store.set_password, guest.username, "battery-staple")

    def test_role_change_ends_old_sessions(self):
        before = self.store.create_user("ceyhun", "correct-horse")
        promoted = self.store.set_role("ceyhun", "admin")
        self.assertEqual(promoted.role, "admin")
        self.assertEqual(promoted.session_version, before.session_version + 1)
        unchanged = self.store.set_role("ceyhun", "admin")
        self.assertEqual(unchanged.session_version, promoted.session_version)
        self.assertAuthError("invalid_role", self.store.set_role, "ceyhun", "guest")
        guest = self.store.create_guest()
        self.assertAuthError("guest_account", self.store.set_role, guest.username, "admin")

    def test_delete_user(self):
        user = self.store.create_user("ceyhun", "correct-horse")
        self.assertTrue(self.store.delete_user(user.id))
        self.assertFalse(self.store.delete_user(user.id))
        self.assertIsNone(self.store.authenticate("ceyhun", "correct-horse"))

    def test_daily_backup_is_a_full_copy_and_old_ones_are_deleted(self):
        user = self.store.create_user("ceyhun", "correct-horse", role="admin")
        self.store.add_chat_message(user.id, "1", "user", "question")
        first = self.store.back_up()
        self.assertIsNone(self.store.back_up())  # once a day
        self.store.delete_chats(user.id)
        copy = auth.UserStore(first)
        self.assertEqual(copy.authenticate("ceyhun", "correct-horse").id, user.id)
        self.assertEqual(copy.chat_messages(user.id, "1")[0]["content"], "question")

        folder, start = os.path.dirname(first), self.store.clock()
        with open(os.path.join(folder, "my-own-copy.db"), "w"):
            pass
        for day in range(1, 21):
            self.store.clock = lambda: start + day * 24 * 3600
            self.assertTrue(self.store.back_up())
        names = sorted(os.listdir(folder))
        self.assertEqual(names.pop(0), "my-own-copy.db")  # other files are left alone
        dates = [time.strftime("users-%Y-%m-%d.db", time.localtime(start + day * 24 * 3600)) for day in range(6, 21)]
        self.assertEqual(names, dates)

    def test_list_users_admins_first(self):
        self.store.create_guest()
        self.store.create_user("zeynep", "correct-horse", role="user")
        self.store.create_user("ali", "correct-horse", role="admin")
        self.assertEqual([u.role for u in self.store.list_users()], ["admin", "user", "guest"])
        self.assertEqual(self.store.count_admins(), 1)

    def test_ids_are_random_and_public_data_has_no_secrets(self):
        first = self.store.create_user("first", "correct-horse")
        second = self.store.create_user("second", "correct-horse")
        self.assertNotEqual(first.id, second.id)
        self.assertRegex(first.id, r"^[0-9a-f]{16}$")
        self.assertEqual(set(first.public()), {"id", "username", "role", "expires_at"})


class SecretKeyTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        self.tmp = tmp.name

    def test_key_from_env_wins(self):
        with mock.patch.dict(os.environ, {"SECRET_KEY": "from-env"}):
            self.assertEqual(auth.load_secret_key(self.tmp), "from-env")
        self.assertFalse(os.path.exists(os.path.join(self.tmp, ".secret_key")))

    def test_key_is_created_once_and_reused(self):
        with mock.patch.dict(os.environ, {"SECRET_KEY": ""}):
            first = auth.load_secret_key(self.tmp)
            second = auth.load_secret_key(self.tmp)
        self.assertEqual(first, second)
        self.assertGreaterEqual(len(first), 64)
        with open(os.path.join(self.tmp, ".secret_key"), encoding="utf-8") as f:
            self.assertEqual(f.read(), first)

    def test_empty_key_file_is_replaced(self):
        open(os.path.join(self.tmp, ".secret_key"), "w").close()
        with mock.patch.dict(os.environ, {"SECRET_KEY": ""}):
            key = auth.load_secret_key(self.tmp)
        self.assertGreaterEqual(len(key), 64)


class LimiterTests(unittest.TestCase):
    def setUp(self):
        self.clock = FakeClock()
        self.limiter = SlidingWindowLimiter(3, 60, clock=self.clock)

    def test_blocks_after_limit_until_window_passes(self):
        for _ in range(3):
            self.assertEqual(self.limiter.retry_after("ip"), 0)
            self.limiter.hit("ip")
            self.clock.advance(10)
        self.assertEqual(self.limiter.retry_after("ip"), 30)  # first event at t=0, now t=30
        self.clock.advance(30)
        self.assertEqual(self.limiter.retry_after("ip"), 0)

    def test_keys_are_independent_and_reset_clears(self):
        for _ in range(3):
            self.limiter.hit("a")
        self.assertGreater(self.limiter.retry_after("a"), 0)
        self.assertEqual(self.limiter.retry_after("b"), 0)
        self.limiter.reset("a")
        self.assertEqual(self.limiter.retry_after("a"), 0)


def load_manage_users():
    spec = importlib.util.spec_from_file_location(
        "manage_users", os.path.join(ROOT, "scripts", "manage_users.py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class ManageUsersCliTests(StoreTestCase):
    @classmethod
    def setUpClass(cls):
        cls.cli = load_manage_users()

    def setUp(self):
        super().setUp()
        self.workspace_store = workspaces.WorkspaceStore(os.path.join(self.tmp, "workspaces.db"))
        limits = default_limits()  # the built-in limits, whatever .env says
        limits.start()
        self.addCleanup(limits.stop)

    def run_cli(self, *argv, stdin=""):
        out, err = io.StringIO(), io.StringIO()
        with mock.patch("sys.stdin", io.StringIO(stdin)), redirect_stdout(out), redirect_stderr(err):
            code = self.cli.main(list(argv), store=self.store, workspace_store=self.workspace_store)
        return code, out.getvalue(), err.getvalue()

    def test_add_admin(self):
        code, out, _ = self.run_cli("add-admin", "ceyhun", "--password-stdin", stdin="correct-horse\n")
        self.assertEqual(code, 0)
        self.assertIn("Created admin account 'ceyhun'", out)
        self.assertEqual(self.store.authenticate("ceyhun", "correct-horse").role, "admin")

    def test_bad_username_fails_before_asking_for_a_password(self):
        with mock.patch.object(self.cli, "read_password", side_effect=AssertionError("asked")):
            code, _, err = self.run_cli("add-admin", "guest-1")
        self.assertEqual(code, 1)
        self.assertIn("reserved", err)

    def test_list_set_password_set_role(self):
        self.store.create_user("ceyhun", "correct-horse")
        code, out, _ = self.run_cli("list")
        self.assertEqual(code, 0)
        self.assertIn("ceyhun", out)

        code, _, _ = self.run_cli("set-password", "ceyhun", "--password-stdin", stdin="battery-staple\n")
        self.assertEqual(code, 0)
        self.assertIsNotNone(self.store.authenticate("ceyhun", "battery-staple"))

        code, out, _ = self.run_cli("set-role", "ceyhun", "admin")
        self.assertEqual(code, 0)
        self.assertIn("now admin", out)
        code, out, _ = self.run_cli("set-role", "ceyhun", "admin")
        self.assertIn("already admin", out)

    def test_delete_asks_first(self):
        self.store.create_user("ceyhun", "correct-horse")
        with mock.patch("builtins.input", return_value="n"):
            self.run_cli("delete", "ceyhun")
        self.assertIsNotNone(self.store.get_by_username("ceyhun"))
        code, out, _ = self.run_cli("delete", "ceyhun", "--yes")
        self.assertEqual(code, 0)
        self.assertIsNone(self.store.get_by_username("ceyhun"))

    def test_unknown_account_is_an_error(self):
        code, _, err = self.run_cli("delete", "nobody", "--yes")
        self.assertEqual(code, 1)
        self.assertIn("nobody", err)

    def test_purge_guests(self):
        self.store.create_guest()
        self.clock.advance(DAY + 1)
        code, out, _ = self.run_cli("purge-guests")
        self.assertEqual(code, 0)
        self.assertIn("Deleted 1", out)

    def test_set_quota(self):
        user = self.store.create_user("zeynep", "correct-horse")
        code, out, _ = self.run_cli("set-quota", "zeynep", "5GB")
        self.assertEqual(code, 0, out)
        # 1 GB and 150,000 chunks by default, so 5 GB brings 750,000 chunks
        self.assertEqual(self.workspace_store.get_quota(user.id), (5 * workspaces.GB, 750_000))
        self.assertIn("5 GB of files, 750,000 chunks, at most 50 MB per file", out)
        _, out, _ = self.run_cli("list")
        self.assertIn("0 MB / 5 GB *", out)

        self.run_cli("set-quota", "zeynep", "2gb", "--chunks", "1000")
        self.assertEqual(self.workspace_store.get_quota(user.id), (2 * workspaces.GB, 1000))
        code, out, _ = self.run_cli("set-quota", "zeynep", "default")
        self.assertEqual(code, 0)
        self.assertIsNone(self.workspace_store.get_quota(user.id))
        self.assertIn("1 GB of files and 150,000 chunks", out)
        _, out, _ = self.run_cli("list")
        self.assertIn("0 MB / 1 GB", out)
        self.assertNotIn("*", out)

    def test_set_quota_for_a_guest_keeps_the_guest_ratio(self):
        guest = self.store.create_guest()
        self.run_cli("set-quota", guest.username, "1GB")
        self.assertEqual(self.workspace_store.get_quota(guest.id), (workspaces.GB, 153_600))

    def test_refused_quotas(self):
        self.store.create_user("ceyhun", "correct-horse", role="admin")
        self.store.create_user("zeynep", "correct-horse")
        for argv, message in ((("ceyhun", "5GB"), "Admins have no document limit"),
                              (("zeynep", "5TB"), "not a size"),
                              (("zeynep", "5GB", "--chunks", "0"), "at least 1"),
                              (("nobody", "5GB"), "nobody")):
            with self.subTest(argv=argv):
                code, _, err = self.run_cli("set-quota", *argv)
                self.assertEqual(code, 1)
                self.assertIn(message, err)
        self.assertEqual(self.workspace_store.owners(), set())

    def test_deleting_an_account_says_its_documents_go_too(self):
        user = self.store.create_user("zeynep", "correct-horse")
        self.workspace_store.add_documents(user.id, [("a.pdf", ".pdf", 10)], workspaces.GB)
        code, out, _ = self.run_cli("delete", "zeynep", "--yes")
        self.assertEqual(code, 0)
        self.assertIn("Their 1 uploaded document(s) are deleted by the web app", out)


if __name__ == "__main__":
    unittest.main()
