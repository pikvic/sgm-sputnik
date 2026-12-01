"""Server-only model continuation and shared HTTP integration on isolated PG."""
import io
import json
import os
import unittest
from unittest.mock import patch
from wsgiref.util import setup_testing_defaults

import app
import assistant
import guided
import settings as cfg
import storage


@unittest.skipUnless(os.getenv("SPUTNIK_TEST_DATABASE") == "1", "An isolated database is required")
class GuidedContinuationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        storage.initialize()

    def setUp(self):
        with storage.database() as db:
            db.execute("TRUNCATE sessions,daily_usage,ai_requests,events,oauth_states,geocode_cache,object_candidates,preparation_jobs")
        self.session, self.cookie = storage.get_session({}, create=True)
        with storage.database() as db:
            db.execute("UPDATE sessions SET consent=true,consent_scope=%s WHERE id=%s", (cfg.AI_CONSENT_SCOPE, self.session["id"]))
        self.session = guided.load(self.session["id"])

    def first(self, error=None):
        request = storage.reserve(self.session["id"], "fixture", 1, 0)
        storage.finish(request, usage={"prompt_tokens": 1, "completion_tokens": 1}, error=error)
        return request

    def test_continuation_bypasses_only_debounce_and_each_call_is_charged(self):
        first = self.first()
        with self.assertRaises(storage.LimitError):
            storage.reserve(self.session["id"], "fixture", 1, 0)
        second = storage.reserve(self.session["id"], "fixture", 1, 0, continuation_of=first)
        storage.finish(second, usage={"prompt_tokens": 1, "completion_tokens": 1})
        with storage.database() as db:
            session = db.execute("SELECT tokens,requests FROM sessions WHERE id=%s", (self.session["id"],)).fetchone()
            usage = db.execute("SELECT tokens FROM daily_usage").fetchone()
            chained = db.execute("SELECT continuation_of,chain_depth FROM ai_requests WHERE id=%s", (second,)).fetchone()
        self.assertEqual(session, {"tokens": 4, "requests": 2})
        self.assertEqual(usage["tokens"], 4)
        self.assertEqual(chained, {"continuation_of": first, "chain_depth": 1})

    def test_continuation_rejects_foreign_pending_reused_and_wrong_ip(self):
        first = self.first()
        other, _ = storage.get_session({}, create=True)
        with storage.database() as db:
            db.execute("UPDATE sessions SET consent=true,consent_scope=%s WHERE id=%s", (cfg.AI_CONSENT_SCOPE, other["id"]))
        with self.assertRaises(storage.LimitError):
            storage.reserve(other["id"], "fixture", 1, 0, continuation_of=first)
        with self.assertRaises(storage.LimitError):
            storage.reserve(self.session["id"], "another-ip", 1, 0, continuation_of=first)
        second = storage.reserve(self.session["id"], "fixture", 1, 0, continuation_of=first)
        with self.assertRaises(storage.LimitError):
            storage.reserve(self.session["id"], "fixture", 1, 0, continuation_of=second)
        storage.finish(second)
        with self.assertRaises(storage.LimitError):
            storage.reserve(self.session["id"], "fixture", 1, 0, continuation_of=first)

    def test_continuation_keeps_session_quota_consent_and_revision_checks(self):
        first = self.first()
        with patch.object(cfg, "AI_SESSION_REQUESTS", 1):
            with self.assertRaises(storage.LimitError):
                storage.reserve(self.session["id"], "fixture", 1, 0, continuation_of=first)
        with self.assertRaises(storage.LimitError):
            storage.reserve(self.session["id"], "fixture", 1, 10, continuation_of=first)
        with storage.database() as db:
            db.execute("UPDATE sessions SET consent=false WHERE id=%s", (self.session["id"],))
        with self.assertRaises(storage.LimitError):
            storage.reserve(self.session["id"], "fixture", 1, 0, continuation_of=first)

    def test_continuation_checks_total_deadline_and_depth(self):
        first = self.first(error="provider_or_format")
        with storage.database() as db:
            db.execute("UPDATE ai_requests SET chain_started=now()-interval '1 day' WHERE id=%s", (first,))
        with self.assertRaises(storage.LimitError):
            storage.reserve(self.session["id"], "fixture", 1, 0, continuation_of=first)
        with storage.database() as db:
            db.execute("UPDATE ai_requests SET chain_started=now(),chain_depth=6 WHERE id=%s", (first,))
        with self.assertRaises(storage.LimitError):
            storage.reserve(self.session["id"], "fixture", 1, 0, continuation_of=first)

    def test_stale_finish_marks_only_new_answer_and_preserves_context_without_key(self):
        history = [{"role": "user", "content": "Earlier"}, {"role": "assistant", "content": "Prior answer"}]
        with storage.database() as db:
            db.execute("UPDATE sessions SET context='{" + '"goal":"Original"' + "}',messages=%s WHERE id=%s",
                       (json.dumps(history), self.session["id"]))
        first = storage.reserve(self.session["id"], "fixture", 1, 0)
        with storage.database() as db:
            db.execute("UPDATE sessions SET workspace_revision=workspace_revision+1 WHERE id=%s", (self.session["id"],))
        storage.finish(first, result={"messages": history + [{"role": "user", "content": "Latest"},
                       {"role": "assistant", "content": "Late answer"}]})
        current = guided.load(self.session["id"])
        self.assertNotIn("stale", current["messages"][1])
        self.assertTrue(current["messages"][-1]["stale"])
        self.assertEqual(current["context"], {"goal": "Original"})

    def request(self, body, origin=None):
        env = {}; setup_testing_defaults(env)
        data = json.dumps(body).encode()
        env.update(PATH_INFO="/api/guided/chat", REQUEST_METHOD="POST", HTTP_COOKIE=self.cookie,
                   HTTP_ORIGIN=origin or cfg.APP_URL, CONTENT_TYPE="application/json", CONTENT_LENGTH=str(len(data)),
                   **{"wsgi.input": io.BytesIO(data)})
        seen = {}
        response = b"".join(app.application(env, lambda status, headers, exc_info=None: seen.update(status=int(status.split()[0]))))
        return seen["status"], json.loads(response)

    def test_chat_route_uses_shared_services_and_does_not_accept_http_continuation(self):
        with patch.object(assistant, "guided_chat", return_value={"reply": "Fixture", "state": {"revision": 0}, "events": []}) as chat:
            self.assertEqual(self.request({"message": "Hello", "revision": 0})[0], 200)
            args = chat.call_args.args
            self.assertEqual(args[0]["id"], self.session["id"])
            self.assertEqual(set(args[3]), {"search", "detail", "item", "sizes"})
        with patch.object(cfg, "AI_API_KEY", "fixture"):
            self.assertEqual(self.request({"message": "Hello", "revision": 0, "continuation_of": "forged"})[0], 400)
        self.assertEqual(self.request({"message": "Hello", "revision": 0}, "https://foreign.test")[0], 403)
