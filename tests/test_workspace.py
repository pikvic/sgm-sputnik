import io
import json
import os
import unittest
from unittest.mock import patch
from wsgiref.util import setup_testing_defaults

import app
import assistant
import settings as cfg
import storage


@unittest.skipUnless(os.getenv("SPUTNIK_TEST_DATABASE") == "1", "An isolated database is required")
class WorkspaceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        storage.initialize()

    def setUp(self):
        with storage.database() as db:
            db.execute("TRUNCATE sessions,daily_usage,ai_requests,events,oauth_states,geocode_cache,object_candidates")
        self.session, self.cookie = storage.get_session({}, create=True)
        self.params = {"product": "landsat", "bbox": "147.78,62.63,147.96,62.73", "start": "2001-09-22", "end": "2001-09-22"}
        self.item = {"id": "real-scene", "geometry": None, "date": "2001-09-22T00:00:00Z", "assets": ["red"], "cloud": 14}

    def invoke(self, path, body=None, cookie=None):
        environ = {}; setup_testing_defaults(environ)
        encoded = json.dumps(body or {}).encode()
        environ.update(PATH_INFO=path, HTTP_COOKIE=cookie or self.cookie, HTTP_ORIGIN=cfg.APP_URL,
                       REQUEST_METHOD="GET" if body is None else "POST", CONTENT_TYPE="application/json",
                       CONTENT_LENGTH=str(len(encoded)), **{"wsgi.input": io.BytesIO(encoded)})
        seen = {}
        def start(status, headers, exc_info=None):
            seen["status"] = int(status.split()[0])
        response = json.loads(b"".join(app.application(environ, start)))
        return seen["status"], response

    def search(self):
        with patch.object(app, "search", return_value={"items": [self.item], "next": None}):
            code, result = self.invoke("/api/workspace/search", {"params": self.params, "revision": 0})
        self.assertEqual(code, 200)
        return result

    def test_saved_search_is_restored_without_model_and_forged_item_is_rejected(self):
        with patch.object(assistant, "call_model") as model:
            saved = self.search()
        model.assert_not_called()
        _, restored = self.invoke("/api/workspace")
        self.assertEqual(restored["workspace"]["runs"][0]["items"][0]["id"], self.item["id"])
        code, _ = self.invoke("/api/workspace/material", {"revision": saved["revision"], "query_id": saved["result"]["query"]["id"], "item_id": "invented", "asset": "red"})
        self.assertEqual(code, 400)

    def test_stale_revision_does_not_overwrite_search(self):
        self.search()
        code, _ = self.invoke("/api/workspace/decision", {"revision": 0, "decision": "next"})
        self.assertEqual(code, 409)
        _, saved = self.invoke("/api/workspace")
        self.assertNotIn("decision", saved["workspace"])

    def test_clear_chat_preserves_context_evidence_and_quota(self):
        self.search()
        with storage.database() as db:
            db.execute("UPDATE sessions SET context=%s,messages=%s,tokens=17 WHERE id=%s", (json.dumps({"goal": "study"}), json.dumps([{"role": "user", "content": "question"}]), self.session["id"]))
        self.assertEqual(self.invoke("/api/assistant/reset", {})[0], 200)
        _, state = self.invoke("/api/assistant/session")
        self.assertEqual(state["context"]["goal"], "study")
        self.assertEqual(state["messages"], [])
        self.assertEqual(state["remaining_tokens"], cfg.AI_SESSION_TOKENS - 17)
        self.assertEqual(len(self.invoke("/api/workspace")[1]["workspace"]["runs"]), 1)

    def test_material_is_checked_against_provider_and_has_stable_provenance(self):
        saved = self.search()
        detail = {"files": [{"key": "red", "title": "Red", "size": None}], "source": "https://example.test/real-item"}
        with patch.object(app, "item_for", return_value=({}, detail["source"])), patch.object(app, "scene_detail", return_value=detail):
            code, result = self.invoke("/api/workspace/material", {"revision": saved["revision"], "query_id": saved["result"]["query"]["id"], "item_id": "real-scene", "asset": "red", "role": "До события"})
        self.assertEqual(code, 200)
        material = result["workspace"]["materials"][0]
        self.assertEqual(material["role"], "До события")
        self.assertEqual(material["download"], "not_confirmed")
        self.assertEqual(material["query"]["start"], self.params["start"])
        code, passport = self.invoke("/api/workspace/export")
        self.assertEqual(code, 200)
        self.assertEqual(passport["materials"][0]["item_id"], "real-scene")
        self.assertEqual(passport["materials"][0]["knowledge_version"], passport["knowledge_version"])
        self.assertNotIn("href", passport["materials"][0]["file"])

    def test_export_without_materials_is_explicit(self):
        self.assertEqual(self.invoke("/api/workspace/export")[0], 400)

    def test_snapshot_cannot_be_used_by_another_session(self):
        saved = self.search()
        _, cookie = storage.get_session({}, create=True)
        code, _ = self.invoke("/api/workspace/material", {"revision": 0, "query_id": saved["result"]["query"]["id"], "item_id": "real-scene", "asset": "red"}, cookie)
        self.assertEqual(code, 400)

    def test_two_epochs_are_distinct_roles_even_when_same_product_is_used(self):
        early = {"id": "before", "product": "landsat", "bbox": [147.78,62.63,147.96,62.73], "start": "2001-09-22", "end": "2001-09-22"}
        late = {**early, "id": "after", "start": "2021-09-12", "end": "2021-09-12"}
        with storage.database() as db:
            db.execute("UPDATE sessions SET catalog_context=%s WHERE id=%s", (json.dumps({"searches": [early, late]}), self.session["id"]))
        saved = self.search()
        detail = {"files": [{"key": "red"}], "source": "https://example.test/item"}
        with patch.object(app, "item_for", return_value=({}, detail["source"])), patch.object(app, "scene_detail", return_value=detail):
            code, selected = self.invoke("/api/workspace/material", {"revision": saved["revision"], "query_id": saved["result"]["query"]["id"], "item_id": "real-scene", "asset": "red"})
        self.assertEqual(code, 200)
        self.assertTrue(selected["search_roles"][0]["has_selected_files"])
        self.assertFalse(selected["search_roles"][1]["has_selected_files"])

    def test_new_catalogue_selection_clears_catalogue_but_preserves_usage(self):
        saved = self.search()
        with storage.database() as db:
            db.execute("UPDATE sessions SET tokens=19 WHERE id=%s", (self.session["id"],))
        code, _ = self.invoke("/api/workspace/reset", {"revision": saved["revision"], "mode": "catalog"})
        self.assertEqual(code, 200)
        cleared = self.invoke("/api/workspace")[1]["workspace"]
        self.assertFalse(cleared.get("runs"))
        self.assertFalse(cleared.get("materials"))
        self.assertEqual(self.invoke("/api/assistant/session")[1]["remaining_tokens"], cfg.AI_SESSION_TOKENS - 19)

    def test_legacy_assistant_explanation_does_not_read_saved_catalogue_evidence(self):
        self.search()
        with storage.database() as db:
            db.execute("UPDATE sessions SET consent=true,consent_scope=%s WHERE id=%s", (cfg.AI_CONSENT_SCOPE, self.session["id"]))
        session, _ = storage.get_session({"HTTP_COOKIE": self.cookie})
        model_reply = {"choices": [{"message": {"content": json.dumps({"reply": "Metadata only", "scene_recommendations": [{"ref": "scene_1", "reason": "Known date"}]})}}], "usage": {"prompt_tokens": 10, "completion_tokens": 10}}
        context = {"product": "landsat", "bbox": [147.78,62.63,147.96,62.73], "start": "2001-09-22", "end": "2001-09-22"}
        with patch.object(cfg, "AI_API_KEY", "test"), patch.object(cfg, "AI_MAX_PROMPT_BYTES", 100000), patch.object(assistant, "call_model", return_value=model_reply), patch.object(app, "search", return_value={"items": [self.item], "next": None}) as search:
            result = assistant.chat(session, {"mode": "scenes", "message": "Explain", "context": context}, "test")
        search.assert_called_once()
        self.assertEqual(result["evidence_source"], "new_search")
        self.assertEqual(result["scene_recommendations"][0]["id"], "real-scene")
