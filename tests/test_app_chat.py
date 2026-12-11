"""
Tests for the /api/chat endpoint (Server-Sent Events stream) in src/app.py.

rag_engine.ask_stream is replaced with a fake, so no models, database or network are used.
The requests come from a signed-in admin (accounts live in a temporary database).

Run from the project root:
    python -m unittest discover -s tests -v
"""
import os
import sys
import json
import tempfile
import unittest
from unittest import mock

from werkzeug.security import generate_password_hash

# A fixed key for the tests, set before the app is imported, so no key file is written
os.environ.setdefault("SECRET_KEY", "test-secret-key")

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src"))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import auth
import rag_engine
import app as web_app
from workspace_fakes import make_manager


def fake_result(pieces, sources=None):
    return {
        "answer_stream": iter(pieces),
        "sources": [],
        "structured_sources": sources or [],
        "context": "",
        "rewritten_query": None,
    }


class ChatStreamTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        saved = {key: web_app.app.config[key] for key in ("USER_STORE", "WORKSPACES")}
        self.addCleanup(web_app.app.config.update, saved)

        store = auth.UserStore(os.path.join(tmp.name, "users.db"))
        web_app.app.config["USER_STORE"] = store
        web_app.app.config["WORKSPACES"] = make_manager(os.path.join(tmp.name, "user_data"), lambda owner: None)
        with mock.patch.object(auth, "generate_password_hash",
                               lambda p: generate_password_hash(p, method="pbkdf2:sha256:1000")):
            admin = store.create_user("admin1", "admin-pass-1", role="admin")

        self.client = web_app.app.test_client()
        with self.client.session_transaction() as sess:
            sess["uid"] = admin.id
            sess["sv"] = admin.session_version
            sess["iat"] = store.clock()
        self.calls = []

    def post(self, result, **body):
        def fake_ask_stream(message, model=None, history=None, workspace=None):
            self.calls.append({"message": message, "model": model, "history": history})
            self.assertIsNone(workspace)  # an admin asks the main database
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
        # Pieces are forwarded exactly as the LLM wrote them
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
        self.assertEqual(events[1]["content"], "Groq connection lost")

    def test_empty_message_is_rejected(self):
        response, _ = self.post(fake_result(["unused"]), message="   ")
        self.assertEqual(response.status_code, 400)
        with mock.patch.object(rag_engine, "ask_stream", side_effect=AssertionError("must not run")):
            self.assertEqual(self.client.post("/api/chat", data="not json").status_code, 400)
        self.assertEqual(self.calls, [])


if __name__ == "__main__":
    unittest.main()
