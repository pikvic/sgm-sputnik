"""Independent catalogue/assistant state in one real PostgreSQL session.

Provider and model calls are fixtures; neither local user data nor live quotas
are touched. The database must explicitly opt in to destructive fixtures.
"""
from copy import deepcopy
import io
import json
import os
import unittest
from unittest.mock import patch
from wsgiref.util import setup_testing_defaults

from psycopg.types.json import Jsonb

import app
import assistant
import guided
import settings as cfg
import storage
import workspace
from search_query import ApiError, rectangle


@unittest.skipUnless(os.getenv("SPUTNIK_TEST_DATABASE") == "1", "An isolated database is required")
class ModeIsolationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        storage.initialize()

    def setUp(self):
        with storage.database() as db:
            db.execute("TRUNCATE sessions,daily_usage,ai_requests,events,oauth_states,geocode_cache,object_candidates,preparation_jobs")
        self.session, self.cookie = storage.get_session({}, create=True)
        self.params = {"product": "sentinel-2", "bbox": "132,43,133,44", "start": "2025-07-01", "end": "2025-07-15"}
        self.item = {"id": "fixture-scene", "date": "2025-07-04T00:00:00Z", "geometry": rectangle([132, 43, 133, 44])}
        self.detail = {"source": "https://example.test/fixture-scene", "files": [
            {"key": key, "title": key, "media": "image/tiff", "size": 100} for key in ("B02", "B03", "B04", "SCL")]}
        self.services = {"search": lambda params: {"items": [self.item], "next": None}, "detail": lambda params: self.detail}

    def request(self, path, body=None, cookie=None):
        environment = {}; setup_testing_defaults(environment)
        encoded = json.dumps(body or {}).encode()
        environment.update(PATH_INFO=path, HTTP_COOKIE=cookie or self.cookie, HTTP_ORIGIN=cfg.APP_URL,
                           REQUEST_METHOD="GET" if body is None else "POST", CONTENT_TYPE="application/json",
                           CONTENT_LENGTH=str(len(encoded)), **{"wsgi.input": io.BytesIO(encoded)})
        observed = {}
        def start(status, headers, exc_info=None):
            observed["status"] = int(status.split()[0])
        result = json.loads(b"".join(app.application(environment, start)))
        return observed["status"], result

    def current(self):
        return guided.load(self.session["id"])

    def assistant_state(self):
        code, result = self.request("/api/guided")
        self.assertEqual(code, 200)
        return result["state"]

    def catalogue(self):
        code, result = self.request("/api/workspace")
        self.assertEqual(code, 200)
        return result

    def command(self, name, args=None):
        current = self.current()
        return guided.command(current, {"command": name, "args": args or {}, "revision": current["workspace_revision"]}, self.services)

    def catalogue_search(self, provider=None):
        current = self.current()
        return workspace.run_search(current, {"params": self.params, "revision": self.catalogue()["revision"]},
                                    provider or self.services["search"])

    def catalogue_select(self):
        state = self.catalogue()
        query = state["workspace"]["runs"][0]["query"]
        return workspace.select_material(self.current(), {"revision": state["revision"], "query_id": query["id"],
            "item_id": self.item["id"], "asset": "B04"}, self.services["detail"])

    def populated_assistant(self):
        self.command("context.update", {"goal": "Assistant-only task"})
        area = self.command("area.upsert", {"area": {"name": "Assistant area", "bbox": [132, 43, 133, 44]}})["result"]["id"]
        interval = self.command("interval.upsert", {"interval": {"name": "Assistant season", "start": "2025-07-01", "end": "2025-07-15"}})["result"]["id"]
        plan = self.command("plan.upsert", {"plan": {"name": "Assistant search", "area_id": area, "interval_id": interval,
            "product": "sentinel-2", "profile_id": "surface"}})["result"]["id"]
        run = self.command("search.run", {"plan_ids": [plan]})["result"]["run_ids"][0]
        self.command("scene.select", {"run_id": run, "item_id": self.item["id"]})
        return plan

    def test_new_catalogue_results_and_materials_never_appear_in_assistant(self):
        before = self.assistant_state()
        self.catalogue_search(); self.catalogue_select()
        code, result = self.request("/api/workspace/context", {"revision": self.catalogue()["revision"], "goal": "Catalogue-only goal"})
        self.assertEqual(code, 200)
        self.assertEqual(result["context"]["goal"], "Catalogue-only goal")
        self.assertEqual(self.current()["context"], {})
        self.assertEqual(self.assistant_state(), before)
        self.assertEqual(len(self.catalogue()["workspace"]["runs"]), 1)
        self.assertEqual(len(self.catalogue()["workspace"]["materials"]), 1)

    def test_assistant_commands_and_selection_never_change_catalogue_or_its_revision(self):
        self.catalogue_search(); self.catalogue_select()
        before = deepcopy(self.catalogue())
        self.populated_assistant()
        self.assertEqual(self.request("/api/assistant/context", {"revision": self.assistant_state()["revision"], "goal": "Assistant-only legacy context"})[0], 200)
        self.assertEqual(self.catalogue(), before)
        self.assertEqual(len(self.assistant_state()["selections"]), 1)

    def test_catalogue_reset_preserves_assistant_chat_package_association_and_quota(self):
        self.populated_assistant()
        self.command("package.prepare", {"mode": "original"})
        self.catalogue_search(); self.catalogue_select()
        with storage.database() as db:
            db.execute("UPDATE sessions SET messages=%s,tokens=123,requests=7 WHERE id=%s",
                       (Jsonb([{"role": "user", "content": "Keep assistant conversation"}]), self.session["id"]))
        before = self.assistant_state()
        session_before = self.current()
        code, result = self.request("/api/workspace/reset", {"mode": "catalog", "revision": self.catalogue()["revision"]})
        self.assertEqual(code, 200)
        self.assertFalse(result["workspace"].get("runs"))
        self.assertEqual(self.assistant_state(), before)
        after = self.current()
        self.assertEqual(after["messages"], session_before["messages"])
        self.assertEqual((after["tokens"], after["requests"]), (123, 7))
        self.assertTrue(before["package_id"])

    def test_assistant_reset_preserves_catalogue_selection_and_changes_only_own_generation(self):
        self.catalogue_search(); self.catalogue_select(); self.populated_assistant()
        with storage.database() as db:
            db.execute("UPDATE sessions SET messages=%s,tokens=91 WHERE id=%s",
                       (Jsonb([{"role": "user", "content": "Old assistant task"}]), self.session["id"]))
        catalogue = deepcopy(self.catalogue())
        before = self.assistant_state()
        code, result = self.request("/api/guided/reset", {"revision": before["revision"]})
        self.assertEqual(code, 200)
        self.assertEqual(self.catalogue(), catalogue)
        self.assertEqual(result["state"]["reset_generation"], before["reset_generation"] + 1)
        for key in ("areas", "intervals", "plans", "runs", "selections", "proposals"):
            self.assertEqual(result["state"][key], [], key)
        self.assertEqual(result["state"]["goal"], "")
        self.assertIsNone(result["state"]["package_id"])
        self.assertEqual(self.current()["messages"], [])
        self.assertEqual(self.current()["tokens"], 91)

    def test_old_snapshot_of_other_mode_can_save_without_clobbering_new_assistant(self):
        old_session = self.current()
        old_catalogue = workspace.state(old_session)
        self.command("context.update", {"goal": "New assistant state"})
        value = deepcopy(old_catalogue["workspace"]); value["decision"] = "next"
        saved = workspace.save(old_session, {"revision": old_catalogue["revision"]}, value)
        self.assertEqual(saved["workspace"]["decision"], "next")
        self.assertEqual(self.assistant_state()["goal"], "New assistant state")

    def test_file_limits_are_64_per_mode_without_silently_sharing_capacity(self):
        plan = self.populated_assistant()
        for _ in range(15):
            run = self.command("search.run", {"plan_ids": [plan]})["result"]["run_ids"][0]
            self.command("scene.select", {"run_id": run, "item_id": self.item["id"]})
        self.assertEqual(sum(len(s["files"]) for s in self.assistant_state()["selections"]), 64)
        self.catalogue_search()
        files = [{"key": "asset-"+str(i)} for i in range(65)]
        for i in range(64):
            current = self.current(); catalogue = workspace.state(current)
            query = catalogue["workspace"]["runs"][0]["query"]
            workspace.select_material(current, {"revision": catalogue["revision"], "query_id": query["id"],
                "item_id": self.item["id"], "asset": "asset-"+str(i)}, lambda params: {"source": "https://example.test/fixture", "files": files})
        self.assertEqual(len(self.catalogue()["workspace"]["materials"]), 64)
        current = self.current(); catalogue = workspace.state(current)
        with self.assertRaises(ApiError) as error:
            workspace.select_material(current, {"revision": catalogue["revision"], "query_id": query["id"],
                "item_id": self.item["id"], "asset": "asset-64"}, lambda params: {"source": "https://example.test/fixture", "files": files})
        self.assertIn(error.exception.status, (400, 429))
        self.assertIn("64", str(error.exception))
        run = self.command("search.run", {"plan_ids": [plan]})["result"]["run_ids"][0]
        with self.assertRaises(ApiError) as error:
            self.command("scene.select", {"run_id": run, "item_id": self.item["id"]})
        self.assertEqual(error.exception.status, 429)
        self.assertEqual(len(self.catalogue()["workspace"]["materials"]), 64)

    def test_catalogue_reset_is_available_while_assistant_model_is_busy(self):
        self.catalogue_search(); self.command("context.update", {"goal": "Keep busy assistant task"})
        with storage.database() as db:
            db.execute("UPDATE sessions SET consent=true,consent_scope=%s WHERE id=%s",
                       (cfg.AI_CONSENT_SCOPE, self.session["id"]))
        request = storage.reserve(self.session["id"], "fixture", 10, self.current()["revision"])
        before = self.assistant_state()
        code, _ = self.request("/api/workspace/reset", {"mode": "catalog", "revision": self.catalogue()["revision"]})
        self.assertEqual(code, 200)
        self.assertEqual(self.assistant_state(), before)
        self.assertIsNotNone(self.current()["busy_until"])
        storage.finish(request, usage={"prompt_tokens": 3, "completion_tokens": 2})

    def test_catalogue_activity_during_assistant_provider_io_does_not_conflict_or_get_overwritten(self):
        self.populated_assistant()
        plan = self.assistant_state()["plans"][0]["id"]
        catalogue_marker = []
        def search(params):
            self.catalogue_search(); catalogue_marker.append(self.catalogue())
            return {"items": [self.item], "next": None}
        self.services["search"] = search
        # Catalogue fixture must avoid recursively calling this guided provider.
        original = self.catalogue_search
        self.catalogue_search = lambda provider=None: original(lambda params: {"items": [self.item], "next": None})
        self.command("search.run", {"plan_ids": [plan]})
        self.assertEqual(self.catalogue(), catalogue_marker[0])
        self.assertEqual(len(self.assistant_state()["runs"]), 2)

    def test_assistant_activity_during_catalogue_provider_io_does_not_conflict(self):
        def search(params):
            self.command("context.update", {"goal": "Changed while catalogue searched"})
            return {"items": [self.item], "next": None}
        self.catalogue_search(search)
        self.assertEqual(self.assistant_state()["goal"], "Changed while catalogue searched")
        self.assertEqual(len(self.catalogue()["workspace"]["runs"]), 1)

    def test_late_catalogue_provider_cannot_restore_results_after_catalogue_reset(self):
        def search(params):
            code, _ = self.request("/api/workspace/reset", {"mode": "catalog", "revision": self.catalogue()["revision"]})
            self.assertEqual(code, 200)
            return {"items": [self.item], "next": None}
        with self.assertRaises(ApiError) as error:
            self.catalogue_search(search)
        self.assertEqual(error.exception.status, 409)
        self.assertFalse(self.catalogue()["workspace"].get("runs"))

    def test_late_guided_provider_cannot_restore_results_after_assistant_reset(self):
        plan = self.populated_assistant()
        def search(params):
            code, _ = self.request("/api/guided/reset", {"revision": self.assistant_state()["revision"]})
            self.assertEqual(code, 200)
            return {"items": [self.item], "next": None}
        self.services["search"] = search
        try:
            self.command("search.run", {"plan_ids": [plan]})
        except ApiError as error:
            self.assertEqual(error.status, 409)
        self.assertEqual(self.assistant_state()["runs"], [])
        self.assertEqual(self.assistant_state()["areas"], [])

    def test_own_cas_and_foreign_session_remain_protected(self):
        before = self.catalogue()["revision"]
        self.catalogue_search()
        self.assertEqual(self.request("/api/workspace/reset", {"mode": "catalog", "revision": before})[0], 409)
        before = self.assistant_state()["revision"]
        self.command("context.update", {"goal": "Changed"})
        self.assertEqual(self.request("/api/guided/reset", {"revision": before})[0], 409)
        _, foreign_cookie = storage.get_session({}, create=True)
        code, foreign = self.request("/api/guided", cookie=foreign_cookie)
        self.assertEqual(code, 200)
        self.assertEqual(foreign["state"]["goal"], "")
        self.assertFalse(self.request("/api/workspace", cookie=foreign_cookie)[1]["workspace"].get("runs"))

    def test_old_ambiguous_reset_cannot_clear_catalogue_even_with_matching_revision(self):
        self.catalogue_search(); self.populated_assistant()
        before_catalogue = deepcopy(self.catalogue())
        before_assistant = deepcopy(self.assistant_state())
        code, error = self.request("/api/workspace/reset", {"revision": before_catalogue["revision"]})
        self.assertEqual(code, 409)
        self.assertEqual(error.get("code"), "mode_scope_required")
        self.assertEqual(self.catalogue(), before_catalogue)
        self.assertEqual(self.assistant_state(), before_assistant)
        code, _ = self.request("/api/workspace/reset", {"mode": "catalog", "revision": before_catalogue["revision"]})
        self.assertEqual(code, 200)
        self.assertEqual(self.assistant_state(), before_assistant)

    def test_old_assistant_entry_does_not_read_saved_catalogue_evidence(self):
        self.item["id"] = "catalogue-scene-sentinel"
        self.catalogue_search()
        with storage.database() as db:
            db.execute("UPDATE sessions SET consent=true,consent_scope=%s WHERE id=%s",
                       (cfg.AI_CONSENT_SCOPE, self.session["id"]))
        answer = {"choices": [{"message": {"content": json.dumps({"reply": "Metadata only"})}}],
                  "usage": {"prompt_tokens": 3, "completion_tokens": 2}}
        context = {"product": "sentinel-2", "bbox": [132, 43, 133, 44], "start": "2025-07-01", "end": "2025-07-15"}
        with patch.object(cfg, "AI_API_KEY", "fixture-key"), patch.object(cfg, "AI_MAX_PROMPT_BYTES", 100000), \
             patch.object(assistant, "call_model", return_value=answer) as model, \
             patch.object(app, "search", return_value={"items": [{**self.item, "id": "assistant-fresh-scene"}], "next": None}):
            code, result = self.request("/api/assistant/chat", {"mode": "scenes", "message": "Explain", "context": context})
        if code == 200:
            self.assertNotEqual(result.get("evidence_source"), "saved_results")
            for args in model.call_args_list:
                self.assertNotIn("catalogue-scene-sentinel", json.dumps(args.args, default=str))
        else:
            self.assertIn(code, (400, 409, 410, 422), "an explicitly retired compatibility route may reject the request")

    def test_late_legacy_model_finish_charges_usage_but_does_not_restore_reset_chat(self):
        self.catalogue_search()
        catalogue = deepcopy(self.catalogue())
        with storage.database() as db:
            db.execute("UPDATE sessions SET consent=true,consent_scope=%s WHERE id=%s",
                       (cfg.AI_CONSENT_SCOPE, self.session["id"]))
        current = self.current()
        request_id = storage.reserve(current["id"], "fixture", 10, current["revision"])
        # A provider may finish after the application's busy lease has expired.
        with storage.database() as db:
            db.execute("UPDATE sessions SET busy_until=now()-interval '1 second' WHERE id=%s", (current["id"],))
        code, _ = self.request("/api/guided/reset", {"revision": self.assistant_state()["revision"]})
        self.assertEqual(code, 200)
        storage.finish(request_id, usage={"prompt_tokens": 3, "completion_tokens": 2},
                       result={"context": {"goal": "Obsolete model answer"},
                               "messages": [{"role": "assistant", "content": "Obsolete answer"}]})
        current = self.current()
        self.assertEqual(current["messages"], [])
        self.assertEqual(self.assistant_state()["goal"], "")
        self.assertEqual(current["tokens"], 5, "actual provider usage is charged even when its task generation was reset")
        self.assertEqual(self.catalogue(), catalogue)

    def test_old_model_finish_cannot_release_busy_lease_of_new_task_request(self):
        with storage.database() as db:
            db.execute("UPDATE sessions SET consent=true,consent_scope=%s WHERE id=%s",
                       (cfg.AI_CONSENT_SCOPE, self.session["id"]))
        old = storage.reserve(self.session["id"], "fixture", 10, self.current()["revision"])
        with storage.database() as db:
            db.execute("UPDATE sessions SET busy_until=now()-interval '1 day',last_request=now()-interval '1 day' WHERE id=%s",
                       (self.session["id"],))
        self.assertEqual(self.request("/api/guided/reset", {"revision": self.assistant_state()["revision"]})[0], 200)
        new = storage.reserve(self.session["id"], "fixture", 20, self.current()["revision"])
        busy = self.current()["busy_until"]
        storage.finish(old, usage={"prompt_tokens": 5, "completion_tokens": 3},
                       result={"context": {"goal": "Old task"}, "messages": [{"role": "assistant", "content": "Old task"}]})
        current = self.current()
        self.assertEqual(current["busy_until"], busy, "an obsolete completion cannot unlock the currently running request")
        self.assertEqual(current["messages"], [])
        self.assertEqual(current["context"], {})
        self.assertEqual(current["tokens"], 28)
        storage.finish(new, usage={"prompt_tokens": 7, "completion_tokens": 3},
                       result={"context": {"goal": "New task"}, "messages": [{"role": "assistant", "content": "New task"}]})
        current = self.current()
        self.assertIsNone(current["busy_until"])
        self.assertEqual(current["context"]["goal"], "New task")
        self.assertEqual(current["tokens"], 18, "both actual usages remain charged")
        with storage.database() as db:
            ledger = db.execute("SELECT id,status,charged FROM ai_requests WHERE id IN (%s,%s)", (old,new)).fetchall()
        self.assertEqual({row["id"]: (row["status"], row["charged"]) for row in ledger}, {old:("complete",8),new:("complete",10)})

    def test_migration_freezes_old_effective_state_once_without_future_catalogue_import(self):
        query = {"id": "old-query", "product": "sentinel-2", "bbox": [132, 43, 133, 44],
                 "geometry": rectangle([132, 43, 133, 44]), "start": "2025-07-01", "end": "2025-07-15"}
        old = {"runs": [{"query": query, "items": [self.item], "checked_at": "2025-07-01", "next": None}],
               "materials": [{"query_id": query["id"], "query": query, "item_id": self.item["id"], "asset": "B04",
                              "file": {"key": "B04"}, "checked_at": "2025-07-01"}]}
        with storage.database() as db:
            db.execute("UPDATE sessions SET catalog_workspace=NULL,workspace=%s,context=%s WHERE id=%s",
                       (Jsonb(old), Jsonb({"goal": "Previous shared goal"}), self.session["id"]))
            storage.migrate_mode_states(db)
        first = self.assistant_state()
        self.assertEqual(len(first["runs"]), 1)
        self.assertEqual(len(first["selections"]), 1)
        self.assertEqual(first["goal"], "Previous shared goal")
        with storage.database() as db:
            storage.migrate_mode_states(db)
        self.assertEqual(self.assistant_state(), first)
        self.assertEqual(self.current()["workspace"]["runs"], old["runs"], "original archive preserved")
        self.catalogue_search()
        self.assertEqual(self.assistant_state(), first, "future catalogue runs are never auto-imported")
        selection_id = first["selections"][0]["id"]
        catalogue_before = deepcopy(self.catalogue())
        self.command("scene.remove", {"id": selection_id})
        self.assertEqual(self.catalogue(), catalogue_before, "removing historical assistant material preserves catalogue")
