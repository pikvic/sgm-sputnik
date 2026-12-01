"""Domain/API integration against an explicitly isolated PostgreSQL.

STAC metadata and scene files are fixtures. No live provider or model is used.
"""
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from wsgiref.util import setup_testing_defaults

from psycopg.types.json import Jsonb

import app
import guided
import settings as cfg
import storage
import workspace
from search_query import ApiError, rectangle


@unittest.skipUnless(os.getenv("SPUTNIK_TEST_DATABASE") == "1", "An isolated database is required")
class GuidedTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        storage.initialize()

    def setUp(self):
        with storage.database() as db:
            db.execute("TRUNCATE sessions,daily_usage,ai_requests,events,oauth_states,geocode_cache,object_candidates,preparation_jobs")
        self.session, self.cookie = storage.get_session({}, create=True)
        self.detail = {"source": "https://example.test/stac/item", "files": [
            {"key": key, "title": key, "media": "image/tiff", "size": 100} for key in ("B02", "B03", "B04", "SCL")],
            "metadata": {"collection": "sentinel-2-l2a"}}
        self.item = {"id": "scene", "date": "2025-07-01T00:00:00Z", "start_date": "2025-07-01T00:00:00Z",
                     "end_date": "2025-07-08T23:59:59Z", "geometry": rectangle([132, 43, 133, 44])}
        self.services = {"search": lambda params: {"items": [self.item], "next": None},
                         "detail": lambda params: self.detail}

    def call(self, name, args=None, revision=None):
        self.session = guided.load(self.session["id"])
        return guided.command(self.session, {"command": name, "args": args or {},
                              "revision": self.session["workspace_revision"] if revision is None else revision}, self.services)

    def area(self, name="Участок", bbox=None):
        return self.call("area.upsert", {"area": {"name": name, "bbox": bbox or [132, 43, 133, 44]}})["result"]["id"]

    def interval(self, name="Сезон", start="2025-07-01", end="2025-07-31"):
        return self.call("interval.upsert", {"interval": {"name": name, "start": start, "end": end}})["result"]["id"]

    def plan(self, area=None, interval=None, **extra):
        area = area or self.area()
        interval = interval or self.interval()
        return self.call("plan.upsert", {"plan": {"name": "Поиск", "area_id": area, "interval_id": interval,
                         "product": "sentinel-2", "profile_id": "surface", **extra}})["result"]["id"]

    def search_run(self, plan):
        return self.call("search.run", {"plan_ids": [plan]})["result"]["run_ids"][0]

    def test_two_named_intervals_and_repeat_keep_original_selection(self):
        area = self.area()
        t1, t2 = self.interval("Ранняя кампания"), self.interval("Поздняя кампания", "2025-08-01", "2025-08-31")
        p1, p2 = self.plan(area, t1), self.plan(area, t2)
        r1, r2 = self.search_run(p1), self.search_run(p2)
        self.call("scene.select", {"run_id": r1, "item_id": "scene"})
        self.call("scene.select", {"run_id": r2, "item_id": "scene"})
        r3 = self.search_run(p1)
        state = self.call("state.read")["state"]
        self.assertEqual(len(state["runs"]), 3)
        self.assertNotEqual(r1, r3)
        self.assertEqual({row["run_id"] for row in state["selections"]}, {r1, r2})
        self.assertEqual(state["selections"][0]["end_date"], self.item["end_date"])
        self.assertNotEqual(state["runs"][0]["query"]["id"], state["runs"][1]["query"]["id"])

    def test_rename_does_not_change_fingerprint_or_stale_plan(self):
        a = self.area(); t = self.interval(); p = self.plan(a, t)
        before = self.call("state.read")["state"]["plans"][0]
        self.call("area.upsert", {"area": {"id": a, "name": "Другое имя", "bbox": [132, 43, 133, 44]}})
        after = self.call("state.read")["state"]["plans"][0]
        self.assertEqual(before["query_fingerprint"], after["query_fingerprint"])
        self.assertFalse(after["stale"])

    def test_plan_name_only_update_preserves_semantics_history_and_package(self):
        area = self.area(); interval = self.interval()
        plan = self.plan(area, interval)
        other = self.plan(area, interval)
        run = self.search_run(plan)
        self.call("scene.select", {"run_id": run, "item_id": "scene"})
        self.call("package.prepare", {"mode": "original"})
        # Preserve persisted fields even when the current plan needs review or
        # its linked context has since been removed. Renaming is not approval.
        session = guided.load(self.session["id"])
        value = session["workspace"]
        original = next(row for row in value["guided"]["plans"] if row["id"] == plan)
        original.update(origin="model", stale=True, enabled=False,
                        unknowns=[{"code": "scene_qa", "question": "Проверьте QA", "blocking": True}],
                        source_verification={"method": "reviewed fixture", "date": "2026-12-01"})
        value["guided"]["areas"] = []
        value["guided"]["intervals"] = []
        with storage.database() as db:
            db.execute("UPDATE sessions SET workspace=%s WHERE id=%s", (Jsonb(value), session["id"]))
        before = self.call("state.read")["state"]
        old_plan = next(row for row in before["plans"] if row["id"] == plan)
        result = self.call("plan.upsert", {"plan": {"id": plan, "name": "Новое имя поиска"}})
        after = result["state"]
        renamed = next(row for row in after["plans"] if row["id"] == plan)
        self.assertEqual(renamed["name"], "Новое имя поиска")
        self.assertEqual({key: value for key, value in renamed.items() if key != "name"},
                         {key: value for key, value in old_plan.items() if key != "name"})
        self.assertEqual([row["id"] for row in after["plans"]], [plan, other])
        for key in ("runs", "selections", "areas", "intervals", "package_id", "package", "package_stale"):
            self.assertEqual(after[key], before[key], key)
        self.assertEqual(after["revision"], before["revision"] + 1)
        self.assertEqual(result["events"][0]["payload"]["stale_plan_ids"], [plan])

    def test_plan_name_only_update_validates_ids_name_and_revision_without_writes(self):
        plan = self.plan()
        before = self.call("state.read")["state"]
        cases = [({"name": "Имя"}, 400), ({"id": plan}, 400),
                 ({"id": None, "name": "Имя"}, 400), ({"id": "bad/id", "name": "Имя"}, 400),
                 ({"id": "missing_plan", "name": "Имя"}, 404),
                 ({"id": plan, "name": "  "}, 400), ({"id": plan, "name": "x" * 201}, 400)]
        for incoming, expected_status in cases:
            with self.subTest(incoming=incoming):
                with self.assertRaises(ApiError) as error:
                    self.call("plan.upsert", {"plan": incoming})
                self.assertEqual(error.exception.status, expected_status)
                self.assertEqual(self.call("state.read")["state"], before)
        self.call("context.update", {"goal": "Новая ревизия"})
        latest = self.call("state.read")["state"]
        with self.assertRaises(ApiError) as error:
            self.call("plan.upsert", {"plan": {"id": plan, "name": "Позднее имя"}}, revision=before["revision"])
        self.assertEqual(error.exception.code, "revision_conflict")
        self.assertEqual(self.call("state.read")["state"], latest)

    def test_full_plan_upsert_still_revalidates_scientific_conditions(self):
        area = self.area(); interval = self.interval()
        plan = self.plan(area, interval)
        before = self.call("state.read")["state"]["plans"][0]
        self.call("context.update", {"goal": "Уточнённая задача"})
        updated = self.call("plan.upsert", {"plan": {"id": plan, "name": "Проверенные условия", "area_id": area,
                            "interval_id": interval, "product": "sentinel-2", "profile_id": "vegetation"}})["state"]["plans"][0]
        self.assertEqual(updated["profile_id"], "vegetation")
        self.assertFalse(updated["stale"])
        self.assertEqual(updated["origin"], "user")
        self.assertEqual(updated["query_fingerprint"], before["query_fingerprint"])

    def test_missing_asset_selection_is_atomic_and_repeated_selection_idempotent(self):
        r = self.search_run(self.plan())
        self.detail["files"].pop()
        with self.assertRaises(ApiError) as error:
            self.call("scene.select", {"run_id": r, "item_id": "scene"})
        self.assertEqual(error.exception.code, "missing_assets")
        self.assertEqual(self.call("state.read")["state"]["selections"], [])
        self.detail["files"].append({"key": "SCL", "media": "image/tiff"})
        first = self.call("scene.select", {"run_id": r, "item_id": "scene"})
        second = self.call("scene.select", {"run_id": r, "item_id": "scene"})
        self.assertEqual(first["result"]["id"], second["result"]["id"])
        self.assertEqual(first["state"]["revision"], second["state"]["revision"])

    def test_limit_counts_files_atomically_instead_of_scenes(self):
        run = self.search_run(self.plan())
        files = [{"asset": "file" + str(index)} for index in range(65)]
        with patch("planning.expand_scene", return_value={"complete": True, "files": files, "warnings": []}):
            with self.assertRaises(ApiError) as error:
                self.call("scene.select", {"run_id": run, "item_id": "scene"})
        self.assertEqual(error.exception.code, "limit_exceeded")
        self.assertEqual(self.call("state.read")["state"]["selections"], [])

    def test_stale_revision_rejected_before_provider_io(self):
        p = self.plan()
        with patch.dict(self.services, search=unittest.mock.Mock()) as services:
            with self.assertRaises(ApiError) as error:
                self.call("search.run", {"plan_ids": [p]}, revision=0)
            self.assertEqual(error.exception.status, 409)
            services["search"].assert_not_called()

    def test_provider_completion_preserves_concurrent_context_change(self):
        p = self.plan()
        def searching(params):
            self.call("context.update", {"goal": "Новая цель во время поиска"})
            return {"items": [self.item], "next": None}
        self.services["search"] = searching
        self.search_run(p)
        state = self.call("state.read")["state"]
        self.assertEqual(state["goal"], "Новая цель во время поиска")
        self.assertEqual(state["runs"][0]["status"], "ready")

    def test_partial_group_failure_keeps_success_and_selection(self):
        a = self.area(); t = self.interval(); p1, p2 = self.plan(a, t), self.plan(a, t)
        def searching(params):
            if params["product"] == "landsat":
                raise OSError("private URL must not be stored")
            return {"items": [self.item], "next": None}
        self.call("plan.upsert", {"plan": {"id": p2, "name": "Landsat", "area_id": a, "interval_id": t,
                                          "product": "landsat", "profile_id": "surface"}})
        self.services["search"] = searching
        result = self.call("search.run", {"plan_ids": [p1, p2]})
        self.assertEqual({r["status"] for r in result["state"]["runs"]}, {"ready", "error"})
        self.assertNotIn("private URL", json.dumps(result))

    def test_empty_page_with_next_can_continue(self):
        self.services["search"] = lambda params: {"items": [], "next": "next-page"}
        r = self.search_run(self.plan())
        self.services["search"] = lambda params: {"items": [self.item], "next": None}
        result = self.call("search.more", {"run_id": r})
        run = result["state"]["runs"][0]
        self.assertEqual(run["status"], "ready")
        self.assertEqual(run["pages"], 2)

    def test_delete_area_preserves_selection_and_blocks_stale_plan(self):
        a = self.area(); p = self.plan(a); r = self.search_run(p)
        self.call("scene.select", {"run_id": r, "item_id": "scene"})
        self.call("area.remove", {"id": a})
        state = self.call("state.read")["state"]
        self.assertEqual(len(state["selections"]), 1)
        self.assertTrue(state["selections"][0]["historical"])
        with self.assertRaises(ApiError):
            self.search_run(p)

    def test_two_areas_are_not_merged_and_static_has_no_interval(self):
        a1, a2 = self.area("Первый"), self.area("Второй", [147, 62, 148, 63])
        t = self.interval()
        self.plan(a1, t)
        self.plan(a2, t)
        self.call("plan.upsert", {"plan": {"name": "Рельеф", "area_id": a2,
                  "product": "copernicus-dem", "profile_id": "terrain", "interval_id": t}})
        plans = self.call("state.read")["state"]["plans"]
        self.assertIsNone(plans[-1]["interval_id"])
        self.assertEqual(len({p["area_id"] for p in plans}), 2)
        r = self.search_run(plans[-1]["id"])
        run = self.call("state.read")["state"]["runs"][0]
        self.assertEqual(run["query"]["start"], "")

    def test_worldcover_explicit_year_and_disabled_product(self):
        a = self.area()
        with self.assertRaises(ApiError):
            self.call("plan.upsert", {"plan": {"name": "Карта", "area_id": a,
                      "product": "esa-worldcover", "profile_id": "cover"}})
        self.call("plan.upsert", {"plan": {"name": "Карта", "area_id": a, "release_year": 2021,
                  "product": "esa-worldcover", "profile_id": "cover"}})
        with self.assertRaises(ApiError):
            self.call("plan.upsert", {"plan": {"name": "NASA", "area_id": a, "product": "srtm", "profile_id": "terrain"}})
        self.assertEqual(len(self.call("state.read")["state"]["products"]), 11)

    def test_proposal_stale_and_geometry_bbox_mismatch(self):
        self.area(); self.interval()
        proposal = self.call("plan.propose", {"intent": "surface"})["result"]["proposal"]
        self.call("context.update", {"goal": "Изменённая задача"})
        with self.assertRaises(ApiError) as error:
            self.call("proposal.apply", {"id": proposal["id"]})
        self.assertEqual(error.exception.code, "stale_proposal")
        with self.assertRaises(ApiError):
            self.call("area.upsert", {"area": {"name": "Несовместимо", "bbox": [0, 0, 1, 1], "geometry": rectangle([2, 2, 3, 3])}})

    def test_legacy_migration_is_deterministic_and_does_not_write_on_read(self):
        query = {"id": "old-query", "product": "sentinel-2", "bbox": [132, 43, 133, 44],
                 "geometry": rectangle([132, 43, 133, 44]), "start": "2025-07-01", "end": "2025-07-31"}
        workspace = {"runs": [{"query": query, "items": [self.item], "checked_at": "2025-07-01", "next": None}],
                     "materials": [{"query_id": query["id"], "query": query, "item_id": "scene", "asset": "B04",
                                    "file": {"key": "B04"}, "checked_at": "2025-07-01"}]}
        with storage.database() as db:
            db.execute("UPDATE sessions SET workspace=%s WHERE id=%s", (Jsonb(workspace), self.session["id"]))
        first = self.call("state.read")["state"]
        second = self.call("state.read")["state"]
        self.assertEqual(first, second)
        self.assertEqual(first["revision"], 0)
        self.assertEqual(first["selections"][0]["profile_id"], "legacy-files")
        self.call("context.update", {"goal": "Сохранить миграцию"})
        self.assertEqual(guided.load(self.session["id"])["workspace"]["materials"], workspace["materials"])
        selection_id = first["selections"][0]["id"]
        self.call("scene.remove", {"id": selection_id})
        self.assertEqual(guided.load(self.session["id"])["workspace"]["materials"], [])
        self.assertEqual(self.call("state.read")["state"]["selections"], [])

    def test_post_origin_session_isolation_and_context_cas(self):
        def request(path, cookie, body=None, origin=None):
            env = {}; setup_testing_defaults(env)
            data = json.dumps(body or {}).encode()
            env.update(PATH_INFO=path, HTTP_COOKIE=cookie or "", HTTP_ORIGIN=origin or cfg.APP_URL,
                       REQUEST_METHOD="POST" if body is not None else "GET", CONTENT_TYPE="application/json",
                       CONTENT_LENGTH=str(len(data)), **{"wsgi.input": io.BytesIO(data)})
            seen = {}
            response = b"".join(app.application(env, lambda status, headers, exc_info=None: seen.update(status=int(status.split()[0]))))
            return seen["status"], json.loads(response)
        body = {"command": "context.update", "revision": 0, "args": {"goal": "Test"}}
        self.assertEqual(request("/api/guided/command", self.cookie, body, "https://foreign.test")[0], 403)
        self.assertEqual(request("/api/guided/command", None, body)[0], 401)
        self.assertEqual(request("/api/guided/command", self.cookie, body)[0], 200)
        self.assertEqual(request("/api/assistant/context", self.cookie, {"revision": 0, "goal": "Old"})[0], 409)
        _, foreign_cookie = storage.get_session({}, create=True)
        self.assertEqual(request("/api/guided", foreign_cookie)[1]["state"]["goal"], "")

    def test_late_llm_finish_keeps_new_context(self):
        with storage.database() as db:
            db.execute("UPDATE sessions SET consent=true,consent_scope=%s WHERE id=%s", (cfg.AI_CONSENT_SCOPE, self.session["id"]))
        request = storage.reserve(self.session["id"], "fixture", 1, 0)
        self.call("context.update", {"goal": "Новая цель"})
        storage.finish(request, usage={"prompt_tokens": 1, "completion_tokens": 1},
                       result={"context": {"goal": "Старый ответ"}, "messages": [{"role": "assistant", "content": "Late"}]})
        current = guided.load(self.session["id"])
        self.assertEqual(guided.read(current)["goal"], "Новая цель")
        self.assertNotEqual(current["context"].get("goal"), "Старый ответ")
        self.assertTrue(current["messages"][0]["stale"])

    def _retry_historical_package(self, all_failed=False):
        """Real queue/worker/ZIP with local byte fixtures; no provider/model."""
        import package_service
        import preparation_worker
        from preparation_errors import PreparationError
        with tempfile.TemporaryDirectory() as temporary, patch.object(cfg, "PREPARATION_DIR", str(Path(temporary) / "jobs")):
            source = Path(temporary) / "source.bin"
            source.write_bytes(b"bounded original-file fixture\x00\x01" * 100)
            plan = self.plan()
            run = self.search_run(plan)
            self.call("scene.select", {"run_id": run, "item_id": "scene"})
            prepared = self.call("package.prepare", {"mode": "original"})
            job_id = prepared["result"]["package_id"]
            self.assertFalse(prepared["state"]["package_stale"])
            # A different selection is added while the immutable job is queued.
            another_run = self.search_run(plan)
            self.call("scene.select", {"run_id": another_run, "item_id": "scene"})
            def partial_source(resource):
                if all_failed or resource["asset"] == "B03":
                    raise PreparationError("fixture_failure", "Local fixture failed", True)
                return {**resource, "href": str(source)}
            self.assertEqual(preparation_worker.process_job(preparation_worker.claim(), resolver=partial_source),
                             "error" if all_failed else "partial")
            before = package_service.status(self.session, {"id": job_id})
            ready = {key: part for key, part in before["parts"].items() if part["status"] == "ready"}
            if not all_failed:
                self.assertEqual(len(ready), 3)
            # Reading derives staleness from the job snapshot even if an old
            # persisted flag claimed the previous job was current.
            with storage.database() as db:
                db.execute("UPDATE sessions SET workspace=jsonb_set(workspace,'{guided,package_stale}','false') WHERE id=%s",
                           (self.session["id"],))
            self.assertTrue(self.call("state.read")["state"]["package_stale"])
            retried = self.call("package.retry", {"id": job_id})
            self.assertTrue(retried["state"]["package_stale"])
            self.assertTrue(retried["events"][0]["payload"]["stale"])
            calls = []
            def successful_source(resource):
                calls.append(resource["asset"])
                return {**resource, "href": str(source)}
            self.assertEqual(preparation_worker.process_job(preparation_worker.claim(), resolver=successful_source), "ready")
            after = package_service.status(self.session, {"id": job_id})
            for key, part in ready.items():
                self.assertEqual(after["parts"][key]["sha256"], part["sha256"])
                self.assertEqual(after["parts"][key]["attempts"], 1)
            if not all_failed:
                self.assertEqual(calls, ["B03"])
            self.assertTrue(self.call("state.read")["state"]["package_stale"])
            # A new preparation for the current selection becomes current.
            current = self.call("package.prepare", {"mode": "original"})
            self.assertFalse(current["state"]["package_stale"])

    def test_partial_retry_retains_ready_files_and_stale_selection_snapshot(self):
        self._retry_historical_package()

    def test_error_retry_keeps_old_selection_snapshot_stale(self):
        self._retry_historical_package(all_failed=True)

    def test_run_budget_is_shared_by_catalogue_and_guided_without_dropping_selection(self):
        area = self.area(); interval = self.interval()
        plans = [self.plan(area, interval) for _ in range(6)]
        for _ in range(4):
            self.call("search.run", {"plan_ids": plans})
        current = self.call("state.read")["state"]
        selected_run = current["runs"][0]["id"]
        self.call("scene.select", {"run_id": selected_run, "item_id": "scene"})
        params = {"product": "sentinel-2", "bbox": "132,43,133,44", "start": "2025-07-01", "end": "2025-07-31"}
        provider = unittest.mock.Mock(return_value={"items": [self.item], "next": None})
        with self.assertRaises(ApiError) as error:
            session = guided.load(self.session["id"])
            workspace.run_search(session, {"revision": session["workspace_revision"], "params": params}, provider)
        self.assertEqual(error.exception.code, "limit_exceeded")
        provider.assert_not_called()
        # Explicitly freeing an unselected native execution makes room for one
        # catalogue execution; neither path can add the twenty-fifth.
        self.call("run.remove", {"id": current["runs"][-1]["id"]})
        session = guided.load(self.session["id"])
        workspace.run_search(session, {"revision": session["workspace_revision"], "params": params}, provider)
        state = self.call("state.read")["state"]
        self.assertEqual(len(state["runs"]), 24)
        self.assertEqual(state["selections"][0]["run_id"], selected_run)
        with self.assertRaises(ApiError):
            self.call("search.run", {"plan_ids": [plans[0]]})
        with self.assertRaises(ApiError):
            session = guided.load(self.session["id"])
            workspace.run_search(session, {"revision": session["workspace_revision"], "params": params}, provider)

    def test_catalogue_pagination_keeps_run_identity_and_repeat_keeps_selected_provenance(self):
        params = {"product": "sentinel-2", "bbox": "132,43,133,44", "start": "2025-07-01", "end": "2025-07-31"}
        def catalogue(params, result):
            session = guided.load(self.session["id"])
            return workspace.run_search(session, {"revision": session["workspace_revision"], "params": params}, lambda _: result)
        first = catalogue(params, {"items": [self.item], "next": "next-page"})
        run_id = first["workspace"]["runs"][0]["id"]
        another_item = {**self.item, "id": "second-scene"}
        catalogue({**params, "token": "next-page"}, {"items": [another_item], "next": None})
        state = self.call("state.read")["state"]
        self.assertEqual(len(state["runs"]), 1)
        self.assertEqual(state["runs"][0]["id"], run_id)
        self.assertEqual(state["runs"][0]["pages"], 2)
        self.assertEqual({row["id"] for row in state["runs"][0]["items"]}, {"scene", "second-scene"})
        session = guided.load(self.session["id"])
        workspace.select_material(session, {"revision": session["workspace_revision"], "query_id": state["runs"][0]["query"]["id"],
                                  "item_id": "scene", "asset": "B04"}, self.services["detail"])
        catalogue(params, {"items": [{**self.item, "id": "repeat-scene"}], "next": None})
        state = self.call("state.read")["state"]
        self.assertEqual(len(state["runs"]), 2)
        self.assertEqual(state["selections"][0]["run_id"], run_id)
        old_run = next(row for row in state["runs"] if row["id"] == run_id)
        self.assertEqual({row["id"] for row in old_run["items"]}, {"scene", "second-scene"})
        with self.assertRaises(ApiError):
            self.call("run.remove", {"id": run_id})
        current_id = next(row["id"] for row in state["runs"] if row["id"] != run_id)
        self.call("run.remove", {"id": current_id})
        self.assertEqual(guided.load(self.session["id"])["workspace"]["runs"], [])
        self.assertEqual(len(self.call("state.read")["state"]["runs"]), 1)
