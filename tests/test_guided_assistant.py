"""Assistant fixtures use an isolated PostgreSQL, never a provider or real LLM."""

import json
import os
from pathlib import Path
import unittest
from unittest.mock import patch

from psycopg.types.json import Jsonb

import assistant
import assistant_tools
import guided
import gazetteer
import planning
import settings as cfg
import storage
from search_query import ApiError, circle, rectangle


def model(content="Готово.", calls=None):
    message = {"role": "assistant", "content": content}
    if calls: message["tool_calls"] = calls
    return {"choices": [{"message": message, "finish_reason": "tool_calls" if calls else "stop"}],
            "usage": {"prompt_tokens": 100, "completion_tokens": 20}}


def call(name, args, index=1):
    return {"id": "fixture_"+str(index), "type": "function", "function": {"name": name, "arguments": json.dumps(args)}}


def command(name, args, quote, requested=True, index=1):
    return call("sputnik_command", {"command": name, "args": args,
                "authorization": "requested" if requested else "suggested", "user_quote": quote, "reason": "Fixture proposal"}, index)


@unittest.skipUnless(os.getenv("SPUTNIK_TEST_DATABASE") == "1", "An isolated database is required")
class GuidedAssistantTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls): storage.initialize()

    def setUp(self):
        with storage.database() as db:
            db.execute("TRUNCATE sessions,daily_usage,ai_requests,events,oauth_states,geocode_cache,object_candidates")
        self.session, self.cookie = storage.get_session({}, create=True)
        with storage.database() as db:
            db.execute("UPDATE sessions SET consent=true,consent_scope=%s WHERE id=%s", (cfg.AI_CONSENT_SCOPE, self.session["id"]))
        self.session = guided.load(self.session["id"])
        self.services = {"search": lambda p: {"items": [{"id": "scene_1", "date": "2025-07-14", "cloud": None, "overlap_percent": 100}], "next": None},
                         "detail": lambda p: {"files": [{"key": key, "media": "image/tiff", "size": 100} for key in ("B02", "B03", "B04", "B08", "SCL")]}}
        self.key = patch.object(cfg, "AI_API_KEY", "fixture-only")
        self.key.start(); self.addCleanup(self.key.stop)

    def mutate(self, name, args):
        self.session = guided.load(self.session["id"])
        result = guided.command(self.session, {"command": name, "args": args, "revision": self.session["workspace_revision"]}, self.services)
        self.session = guided.load(self.session["id"])
        return result

    def setup_plan(self):
        self.mutate("context.update", {"goal": "Сравнить растительный покров"})
        self.area = self.mutate("area.upsert", {"area": {"name": "Тест", "bbox": [132.79,43.69,132.8,43.7]}})["result"]["id"]
        self.interval = self.mutate("interval.upsert", {"interval": {"name": "Сезон", "start": "2025-07-01", "end": "2025-07-31"}})["result"]["id"]
        self.plan = self.mutate("plan.upsert", {"plan": {"name": "Поиск", "area_id": self.area, "interval_id": self.interval,
                                "product": "sentinel-2", "profile_id": "vegetation"}})["result"]["id"]

    def chat(self, text, answers, **kwargs):
        self.session = guided.load(self.session["id"])
        answers = iter(answers)
        def respond(payload, **options):
            value = next(answers)
            if isinstance(value, Exception): raise value
            return value(payload, **options) if callable(value) else value
        with patch.object(assistant, "call_model", side_effect=respond) as fake:
            value = assistant.guided_chat(self.session, {"message": text, "revision": self.session["workspace_revision"], **kwargs}, "fixture", self.services)
        return value, fake

    def test_direct_command_uses_shared_operation_and_each_model_call_is_charged(self):
        text = "Сохрани цель: осмотреть поверхность"
        result, fake = self.chat(text, [model(calls=[command("context.update", {"goal": "Осмотреть поверхность"}, text)]), model("Цель сохранена.")])
        self.assertEqual(result["state"]["goal"], "Осмотреть поверхность")
        self.assertEqual(fake.call_count, 2)
        self.assertEqual(result["session"]["remaining_requests"], cfg.AI_SESSION_REQUESTS-2)
        with storage.database() as db:
            self.assertEqual(db.execute("SELECT count(*) n FROM ai_requests WHERE status='complete'").fetchone()["n"], 2)
        self.assertEqual(result["session"]["messages"][-1]["answer"]["actions"][0]["command"], "context.update")

    def test_model_suggestion_is_visible_without_applying_and_revision_is_pinned(self):
        result, _ = self.chat("Какие условия посоветуешь?", [model(calls=[command("context.update", {"goal": "Предложенная цель"}, "", False)]), model("Предлагаю уточнить цель.")])
        self.assertEqual(result["state"]["goal"], "")
        proposal = result["result"]["proposals"][0]
        self.mutate("context.update", {"goal": "Новая цель формы"})
        with self.assertRaises(ApiError) as error:
            guided.command(self.session, {"command": proposal["command"], "args": proposal["args"], "revision": proposal["base_revision"]}, self.services)
        self.assertEqual(error.exception.status, 409)

    def test_late_model_command_does_not_overwrite_new_revision(self):
        text = "Поставь прежнюю цель"
        def late(payload, **kwargs):
            self.mutate("context.update", {"goal": "Новая цель из формы"})
            return model(calls=[command("context.update", {"goal": "Старая цель"}, text)])
        result, _ = self.chat(text, [late])
        self.assertEqual(result["state"]["goal"], "Новая цель из формы")
        self.assertTrue(result["result"]["stale"])
        self.assertEqual(result["events"], [])

    def test_forms_chat_and_mixed_input_share_search_and_selection(self):
        self.setup_plan()
        text = "Запусти поиск и выбери снимок scene_1"
        def select_after_run(payload, **kwargs):
            run = guided.read(guided.load(self.session["id"]))["runs"][0]
            return model(calls=[command("scene.select", {"run_id": run["id"], "item_id": "scene_1"}, text)])
        result, _ = self.chat(text, [model(calls=[command("search.run", {"plan_ids": [self.plan]}, text)]), select_after_run, model("Снимок выбран.")])
        self.assertEqual(len(result["state"]["runs"]), 1)
        self.assertEqual(len(result["state"]["selections"]), 1)
        self.assertEqual(len(result["state"]["selections"][0]["files"]), 5)
        # A form command continues the chat selection without copying context.
        selected = result["state"]["selections"][0]["id"]
        self.mutate("scene.remove", {"id": selected})
        self.assertEqual(guided.read(self.session)["selections"], [])

    def test_unknown_scene_and_arbitrary_code_are_rejected(self):
        self.setup_plan()
        run = self.mutate("search.run", {"plan_ids": [self.plan]})["result"]["run_ids"][0]
        text = "Выбери выдуманный снимок"
        result, _ = self.chat(text, [model(calls=[command("scene.select", {"run_id": run, "item_id": "forged"}, text)]), model("Снимок не найден.")])
        self.assertEqual(result["state"]["selections"], [])
        self.assertFalse(result["result"]["actions"][0]["ok"])
        tools = assistant_tools.Tools(guided.load(self.session["id"]), self.services, text, result["state"]["revision"])
        with self.assertRaises(ApiError): tools.execute("sputnik_command", {"command": "context.update", "args": {"goal": "x", "shell": "rm"}})

    def test_chain_limit_and_tool_failures_preserve_state(self):
        read = call("read_state", {})
        result, fake = self.chat("Проверь состояние", [model(calls=[read]) for _ in range(6)])
        self.assertEqual(fake.call_count, 6)
        self.assertIn("предел", result["reply"])
        self.assertEqual(result["state"]["revision"], 0)
        # Too many calls are rejected before any of the group is performed.
        with storage.database() as db: db.execute("UPDATE sessions SET last_request='epoch' WHERE id=%s", (self.session["id"],))
        result, _ = self.chat("Прочитай всё", [model(calls=[call("read_state", {}, i) for i in range(7)])])
        self.assertEqual(result["result"]["actions"], [])
        self.assertEqual(result["result"]["limitation"], "tool_limit")

    def test_model_unavailable_consent_quota_and_invalid_arguments(self):
        with patch.object(cfg, "AI_API_KEY", ""):
            with self.assertRaises(ApiError): assistant.guided_chat(self.session, {"message": "x", "revision": 0}, "fixture", self.services)
        with self.assertRaises(ApiError): assistant.guided_chat(self.session, {"message": "x", "revision": 0, "url": "https://bad.test"}, "fixture", self.services)
        with patch.object(cfg, "AI_SESSION_REQUESTS", 0), patch.object(assistant, "call_model") as fake:
            with self.assertRaises(storage.LimitError): assistant.guided_chat(self.session, {"message": "x", "revision": 0}, "fixture", self.services)
            fake.assert_not_called()
        with storage.database() as db: db.execute("UPDATE sessions SET consent=false WHERE id=%s", (self.session["id"],))
        with self.assertRaises(ApiError): assistant.guided_chat(guided.load(self.session["id"]), {"message": "x", "revision": 0}, "fixture", self.services)

    def test_scene_focus_delivers_presentation_event_and_navigates_results(self):
        self.setup_plan()
        run = self.mutate("search.run", {"plan_ids": [self.plan]})["result"]["run_ids"][0]
        text = "Покажи снимок"
        result, _ = self.chat(text, [model(calls=[command("scene.focus", {"run_id": run, "item_id": "scene_1"}, text)]), model("Открыл снимок.")])
        self.assertEqual(result["state"]["step"], "results")
        self.assertTrue(any(e["type"] == "scene_focused" for e in result["events"]))

    def test_rename_preserves_polygon_and_invented_coordinates_are_only_proposed(self):
        polygon = {"type":"Polygon","coordinates":[[[132,43],[133,43],[132.5,44],[132,43]]]}
        area = self.mutate("area.upsert", {"area": {"name": "A", "geometry": polygon}})["result"]["id"]
        text = "Назови участок Б"
        result, _ = self.chat(text, [model(calls=[command("area.upsert", {"area": {"id": area, "name": "Б"}}, text)]), model("Переименовал.")])
        self.assertEqual(result["state"]["areas"][0]["geometry"], polygon)
        with storage.database() as db: db.execute("UPDATE sessions SET last_request='epoch' WHERE id=%s", (self.session["id"],))
        result, _ = self.chat("Добавь участок", [model(calls=[command("area.upsert", {"area": {"name": "Новый", "bbox": [1,2,3,4]}}, "Добавь участок")]), model("Проверьте границы.")])
        self.assertEqual(len(result["state"]["areas"]), 1)
        self.assertEqual(len(result["result"]["proposals"]), 1)

    def test_compact_state_omits_duplicate_vertices_and_unbounded_items(self):
        self.setup_plan()
        self.mutate("search.run", {"plan_ids": [self.plan]})
        state = guided.read(self.session)
        state["runs"][0]["items"] *= 200
        compact = assistant_tools.compact(state, {"run_id": "forged", "item_id": "forged"})
        self.assertNotIn("geometry", compact["areas"][0])
        self.assertNotIn("geometry", compact["runs"][0]["query"])
        self.assertNotIn("items", compact["runs"][0])
        self.assertNotIn("view", compact)

    def test_provider_failure_after_mutation_keeps_successful_action(self):
        text = "Сохрани цель"
        result, _ = self.chat(text, [model(calls=[command("context.update", {"goal": "Сохранено"}, text)]), OSError("fixture offline")])
        self.assertEqual(result["state"]["goal"], "Сохранено")
        self.assertEqual(result["result"]["limitation"], "provider_or_format")

    def test_profile_rules_survive_read_run_and_complete_request_fits_budget(self):
        self.setup_plan()
        run = self.mutate("search.run", {"plan_ids": [self.plan]})["result"]["run_ids"][0]
        self.mutate("scene.select",{"run_id":run,"item_id":"scene_1"})
        before=guided.read(self.session)
        pending=assistant_tools.Tools(self.session,self.services,"Предложи уточнение цели.",self.session["workspace_revision"])
        pending.execute("propose_context_change",{"command":"context.update","args":{"goal":"Показанная уточнённая цель"}})
        assistant._guided_history(self.session["id"],"Прошлый пользовательский запрос. "*45,
            {"reply":"Очень длинное прежнее объяснение ассистента. "*80,"proposals":pending.proposals,"actions":[],"steps":[],"stale":False,"base_revision":self.session["workspace_revision"]},self.session["revision"])
        original_history=guided.load(self.session["id"])["messages"]
        result, fake = self.chat("Объясни каналы и найденные сцены", [model(calls=[call("product_profile", {"products": ["sentinel-2"], "profile_id": "vegetation"})]),
                        model(calls=[call("read_run", {"run_id": run})]), model("Включены каналы и SCL; качество пикселей ещё не проверено.")])
        self.assertEqual(fake.call_count, 3)
        requests = [item.args[0] for item in fake.call_args_list]
        self.assertTrue(all(len(assistant._model_bytes(p)) <= cfg.AI_MAX_PROMPT_BYTES for p in requests))
        for request in requests[1:]:
            content = json.loads(next(m["content"] for m in request["messages"] if m["role"] == "user" and m["content"].startswith('{')))
            profile = content["loaded_profiles"]["sentinel-2"]
            expected=assistant_tools.assistant_projection("discuss",product_ids=["sentinel-2"])["products"][0]
            self.assertEqual(profile["knowledge"],expected)
            self.assertEqual(profile["materials"]["vegetation"]["id"], "vegetation")
            self.assertEqual(content["state"],assistant_tools.compact(before))
            self.assertEqual(content["pending_proposals"],pending.proposals)
            self.assertEqual([len(row["content"]) for row in content["dialogue"]],[400,100])
        self.assertEqual(guided.load(self.session["id"])["messages"][:2],original_history)

    def test_unspecified_dates_are_a_proposal_while_explicit_dates_apply(self):
        self.assertTrue(assistant_tools._explicit_dates(["2024-08-01", "2024-08-31"], {"start": "2024-08-01", "end": "2024-08-31"}, "Добавь август 2024"))
        self.assertFalse(assistant_tools._explicit_dates(["2024-08-01", "2024-08-31"], {"start": "2024-08-01", "end": "2024-08-31"}, "Добавь период с 1 по 15 августа 2024"))
        self.assertTrue(assistant_tools._explicit_dates(["2024-08-01", "2024-08-15"], {}, "С 01.08.2024 по 15.08.2024"))
        text = "Добавь интервал"
        args = {"interval": {"name": "Предложенный", "start": "2025-07-01", "end": "2025-07-31"}}
        result, _ = self.chat(text, [model(calls=[command("interval.upsert", args, text)]), model("Предлагаю июль2025.")])
        self.assertEqual(result["state"]["intervals"], [])
        self.assertEqual(len(result["result"]["proposals"]), 1)
        with storage.database() as db: db.execute("UPDATE sessions SET last_request='epoch' WHERE id=%s", (self.session["id"],))
        text = "Добавь интервал с2025-07-01 по2025-07-31"
        result, _ = self.chat(text, [model(calls=[command("interval.upsert", args, text)]), model("Интервал добавлен.")])
        self.assertEqual(len(result["state"]["intervals"]), 1)

    def test_delivery_tools_queue_the_same_real_package_operation_without_downloading(self):
        self.setup_plan()
        run = self.mutate("search.run", {"plan_ids": [self.plan]})["result"]["run_ids"][0]
        self.mutate("scene.select", {"run_id": run, "item_id": "scene_1"})
        text = "Оцени пакет и подготовь исходные файлы"
        with patch("preparation_handlers.prepare_resource") as preparation:
            result, fake = self.chat(text, [model(calls=[call("estimate_and_prepare_package", {"mode":"original","authorization":"requested","user_quote":text})]), model("Ошибочная модельная интерпретация не должна вызываться.")])
        preparation.assert_not_called()
        self.assertEqual(fake.call_count,1)
        self.assertIn("поставлена в очередь",result["reply"])
        self.assertNotIn("пакет готов",result["reply"].lower())
        self.assertEqual([a["command"] for a in result["result"]["actions"]],["package.estimate","package.prepare"])
        self.assertEqual(result["state"]["package"]["status"], "queued")
        with storage.database() as db:
            job = db.execute("SELECT manifest FROM preparation_jobs WHERE id=%s", (result["state"]["package_id"],)).fetchone()
        self.assertEqual(job["manifest"]["mode"], "original")
        self.assertEqual(len(job["manifest"]["resources"]), 5)

    def test_native_operation_schemas_ground_area_interval_and_preserve_reasoning_chain(self):
        text = "Сохрани цель осмотра. Добавь участок bbox132.79,43.69,132.80,43.70 и интервал2025-07-01 —2025-07-15"
        first = model(calls=[call("context_update", {"goal": "Осмотр", "authorization": "requested", "user_quote": text})])
        first["choices"][0]["message"]["reasoning_content"] = "private continuation fixture one"
        second = model(calls=[call("area_upsert", {"area": {"name": "Тест", "bbox": [132.79,43.69,132.8,43.7]}, "authorization": "requested", "user_quote": text}, 2),
                              call("interval_upsert", {"interval": {"name": "Сезон", "start": "2025-07-01", "end": "2025-07-15"}, "authorization": "requested", "user_quote": text}, 3)])
        second["choices"][0]["message"]["reasoning_content"] = "private continuation fixture two"
        self.session["messages"] = [{"role": "assistant", "content": "Ранее обсуждали задачу."}]
        with storage.database() as db: db.execute("UPDATE sessions SET messages=%s WHERE id=%s", (Jsonb(self.session["messages"]), self.session["id"]))
        with patch.object(cfg, "AI_REASONING_EFFORT", "high"):
            result, fake = self.chat(text, [first, second, model("Контекст сохранён.")])
        self.assertEqual(len(result["state"]["areas"]), 1)
        self.assertEqual(len(result["state"]["intervals"]), 1)
        third = fake.call_args_list[2].args[0]
        native = [m for m in third["messages"] if m["role"] == "assistant"]
        self.assertEqual([m["reasoning_content"] for m in native], ["private continuation fixture one", "private continuation fixture two"])
        self.assertEqual(native[0]["tool_calls"], first["choices"][0]["message"]["tool_calls"])
        self.assertEqual(third["reasoning_effort"], "high")
        self.assertEqual(third["max_tokens"], cfg.AI_MAX_OUTPUT_TOKENS)
        self.assertNotIn("thinking", third)
        content = json.loads(third["messages"][1]["content"])
        self.assertTrue(content["dialogue"])
        self.assertNotIn("private continuation fixture", json.dumps(result))
        initial_schema = {t["function"]["name"]: t["function"]["parameters"] for t in fake.call_args_list[0].args[0]["tools"]}
        self.assertIn("area", initial_schema["area_upsert"]["properties"])
        self.assertIn("interval", initial_schema["interval_upsert"]["properties"])
        self.assertNotIn("search_run", initial_schema)

    def test_deepseek_default_disables_thinking_but_explicit_effort_is_respected(self):
        with patch.object(cfg, "AI_BASE_URL", "https://api.deepseek.com"), patch.object(cfg, "AI_REASONING_EFFORT", ""):
            _, fake = self.chat("Какие условия известны?", [model("Подбор пока пуст.")])
        self.assertEqual(fake.call_args.args[0]["thinking"], {"type": "disabled"})
        request = fake.call_args.args[0]
        self.assertEqual(request["max_tokens"], min(cfg.AI_MAX_OUTPUT_TOKENS,2048))
        with storage.database() as db:
            reserved=db.execute("SELECT reserved FROM ai_requests WHERE session_id=%s",(self.session["id"],)).fetchone()["reserved"]
        self.assertEqual(reserved,len(assistant._model_bytes(request))+1024+request["max_tokens"])

    def test_deepseek_lower_output_setting_is_preserved_in_request_and_reservation(self):
        with patch.object(cfg,"AI_BASE_URL","https://api.deepseek.com"),patch.object(cfg,"AI_REASONING_EFFORT",""),patch.object(cfg,"AI_MAX_OUTPUT_TOKENS",900):
            _,fake=self.chat("Какие условия известны?",[model("Подбор пуст.")])
        request=fake.call_args.args[0]
        self.assertEqual(request["max_tokens"],900)
        with storage.database() as db:
            reserved=db.execute("SELECT reserved FROM ai_requests WHERE session_id=%s",(self.session["id"],)).fetchone()["reserved"]
        self.assertEqual(reserved,len(assistant._model_bytes(request))+1024+900)

    def test_other_provider_keeps_configured_output_limit(self):
        with patch.object(cfg,"AI_BASE_URL","https://example.test/v1"),patch.object(cfg,"AI_REASONING_EFFORT",""),patch.object(cfg,"AI_MAX_OUTPUT_TOKENS",4096):
            _,fake=self.chat("Какие условия известны?",[model("Подбор пуст.")])
        self.assertEqual(fake.call_args.args[0]["max_tokens"],4096)
        self.assertNotIn("thinking",fake.call_args.args[0])

    def test_deepseek_none_adapter_normalizes_non_thinking_without_affecting_other_options(self):
        with patch.object(cfg,"AI_BASE_URL","https://api.deepseek.com"),patch.object(cfg,"AI_MAX_OUTPUT_TOKENS",4096):
            for effort in ("",None,"none","None"," NONE "," nOnE "):
                with self.subTest(effort=effort),patch.object(cfg,"AI_REASONING_EFFORT",effort):
                    self.assertEqual(assistant._guided_model_options(),{"thinking":{"type":"disabled"},"max_tokens":2048})
            with patch.object(cfg,"AI_REASONING_EFFORT","high"):
                self.assertEqual(assistant._guided_model_options(),{"max_tokens":4096,"reasoning_effort":"high"})
            with patch.object(cfg,"AI_BASE_URL","https://example.test/v1"),patch.object(cfg,"AI_REASONING_EFFORT","none"):
                self.assertEqual(assistant._guided_model_options(),{"max_tokens":4096,"reasoning_effort":"none"})

    def test_deepseek_none_is_disabled_on_actual_wire_and_uses_actual_output_reserve(self):
        with patch.object(cfg,"AI_BASE_URL","https://api.deepseek.com"),patch.object(cfg,"AI_REASONING_EFFORT"," none "),patch.object(cfg,"AI_MAX_OUTPUT_TOKENS",4096):
            _,fake=self.chat("Какие условия известны?",[model("Подбор пуст.")])
        request=fake.call_args.args[0]
        self.assertEqual(request["thinking"],{"type":"disabled"})
        self.assertNotIn("reasoning_effort",request)
        self.assertEqual(request["max_tokens"],2048)
        with storage.database() as db:
            reserved=db.execute("SELECT reserved FROM ai_requests WHERE session_id=%s",(self.session["id"],)).fetchone()["reserved"]
        self.assertEqual(reserved,len(assistant._model_bytes(request))+1024+2048)

    def area_tool(self, message, area):
        self.session = guided.load(self.session["id"])
        tools = assistant_tools.Tools(self.session, self.services, message, self.session["workspace_revision"])
        result = tools.execute("area_upsert", {"area": area, "authorization": "requested", "user_quote": message})
        self.session = guided.load(self.session["id"])
        return tools, result, guided.read(self.session)

    def test_trusted_named_point_does_not_authorize_unrelated_or_containing_model_bbox(self):
        candidate = gazetteer.search("Старая Линза")[0]
        for bbox in ([0,0,1,1], [60,56,61,57]):
            with self.subTest(bbox=bbox):
                with self.assertRaises(ApiError) as error:
                    self.area_tool("Добавь найденный участок Старая Линза", {"name": "Старая Линза", "bbox": bbox,
                                   "coordinate_source": {"kind": "gazetteer", "object_ref": candidate["id"]}})
                self.assertEqual(error.exception.code, "area_extent_required")
                self.assertEqual(guided.read(guided.load(self.session["id"]))["areas"], [])

    def test_geocoder_bbox_must_match_exact_server_extent_and_not_just_contain_point(self):
        candidate = {"id": "osm:fixture", "name": "Серверный участок", "point": [60.5,56.5], "bbox": [60,56,61,57], "source": "osm"}
        gazetteer.remember(self.session["id"], [candidate])
        source = {"kind": "geocoder", "object_ref": candidate["id"]}
        tools, _, state = self.area_tool("Добавь найденный серверный участок", {"name": candidate["name"], "bbox": [59,55,62,58], "coordinate_source": source})
        self.assertEqual(state["areas"], [])
        self.assertEqual(len(tools.proposals), 1)
        self.assertEqual(tools.proposals[0]["args"]["area"]["coordinate_source"]["kind"], "user")
        triangle = {"type":"Polygon","coordinates":[[[60,56],[61,56],[60.5,57],[60,56]]]}
        tools, _, state = self.area_tool("Добавь найденный серверный участок", {"name": candidate["name"], "geometry": triangle, "coordinate_source": source})
        self.assertEqual(state["areas"], [])
        self.assertEqual(len(tools.proposals), 1)
        tools, _, state = self.area_tool("Добавь найденный серверный участок", {"name": candidate["name"], "bbox": candidate["bbox"], "coordinate_source": source})
        self.assertEqual(state["areas"][0]["geometry"], rectangle(candidate["bbox"]))
        self.assertEqual(state["areas"][0]["coordinate_source"]["object_ref"], candidate["id"])
        self.assertEqual(tools.proposals, [])

    def test_user_radius_uses_server_point_and_circle_instead_of_model_bbox(self):
        candidate = gazetteer.search("Старая Линза")[0]
        area = {"name": "Старая Линза", "bbox": [0,0,1,1], "radius_km": 10,
                "coordinate_source": {"kind": "gazetteer", "object_ref": candidate["id"]}}
        tools, _, state = self.area_tool("Добавь участок Старая Линза радиусом 10 км", area)
        bbox, geometry = circle(candidate["point"], 10)
        for actual, expected in zip(state["areas"][0]["bbox"], bbox):
            self.assertAlmostEqual(actual, expected, places=9)
        self.assertEqual(state["areas"][0]["geometry"], geometry)
        self.assertNotEqual(state["areas"][0]["bbox"], area["bbox"])
        self.assertEqual(tools.proposals, [])
        tools, _, state = self.area_tool("Добавь другой участок вокруг найденной точки", {**area, "name": "Предложенный радиус", "radius_km": 20})
        self.assertEqual(len(state["areas"]), 1)
        self.assertEqual(len(tools.proposals), 1)
        self.assertEqual(tools.proposals[0]["args"]["area"]["geometry"], circle(candidate["point"], 20)[1])

    def test_explicit_user_coordinates_have_user_origin_and_rename_preserves_it(self):
        candidate = gazetteer.search("Старая Линза")[0]
        tools, _, state = self.area_tool("Задай bbox [0,0,1,1]", {"name": "Пользовательская область", "bbox": [0,0,1,1],
                                     "coordinate_source": {"kind": "gazetteer", "object_ref": candidate["id"]}})
        area = state["areas"][0]
        self.assertEqual(area["coordinate_source"]["kind"], "user")
        self.assertNotIn("object_ref", area["coordinate_source"])
        tools, _, state = self.area_tool("Переименуй участок", {"id": area["id"], "name": "Новое имя",
                                     "coordinate_source": {"kind": "gazetteer", "object_ref": candidate["id"]}})
        self.assertEqual(state["areas"][0]["geometry"], area["geometry"])
        self.assertEqual(state["areas"][0]["coordinate_source"], area["coordinate_source"])

    def test_plan_propose_native_schema_uses_supported_intent_ids(self):
        schema = next(tool["function"]["parameters"] for tool in assistant_tools.tool_catalog({}, "plan") if tool["function"]["name"] == "plan_propose")
        self.assertEqual(set(schema["properties"]["intent"]["enum"]), set(planning.INTENTS))
        self.setup_plan()
        self.session = guided.load(self.session["id"])
        tools = assistant_tools.Tools(self.session, self.services, "Предложи план осмотра поверхности", self.session["workspace_revision"])
        answer = tools.execute("plan_propose", {"intent": "surface", "area_ids": [self.area], "interval_ids": [self.interval]})
        self.assertTrue(answer["result"]["proposal"]["plans"])

    def test_user_bbox_does_not_authorize_an_invented_polygon_hole(self):
        bbox = [0,0,4,4]
        geometry = rectangle(bbox)
        geometry["coordinates"].append([[.7,.7],[1.3,.7],[1.3,1.3],[.7,1.3],[.7,.7]])
        message = "Задай bbox [0,0,4,4]"
        model_area = {"name": "Модельное отверстие", "bbox": bbox, "geometry": geometry}
        with self.assertRaises(ApiError) as error:
            self.area_tool(message, model_area)
        self.assertEqual(error.exception.code, "unsupported_geometry")
        self.assertEqual(guided.read(guided.load(self.session["id"]))["areas"], [])
        identifier = self.mutate("area.upsert", {"area": {"name": "Существующий участок", "bbox": bbox}})["result"]["id"]
        before = guided.read(guided.load(self.session["id"]))
        with self.assertRaises(ApiError):
            self.area_tool(message, {**model_area, "id": identifier})
        after = guided.read(guided.load(self.session["id"]))
        self.assertEqual(after["revision"], before["revision"])
        self.assertEqual(after["areas"], before["areas"])

    def test_tool_families_keep_all_operations_discoverable(self):
        schemas = {group: assistant_tools.tool_catalog(assistant_tools._ALL_STATE, group) for group in assistant_tools.FAMILIES}
        advertised = {tool["function"]["name"] for tools in schemas.values() for tool in tools}
        self.assertTrue(set(assistant_tools.NATIVE_COMMANDS).issubset(advertised))
        self.assertTrue(all(any(tool["function"]["name"] == "open_tools" for tool in tools) for tools in schemas.values()))
        self.assertFalse(any(tool["function"]["name"] == "read_run" for tool in schemas["context"]))
        self.assertTrue(any(tool["function"]["name"] == "read_run" for tool in schemas["results"]))
        for group, tools in schemas.items():
            discovery = next(t for t in tools if t["function"]["name"] == "open_tools")
            self.assertEqual(set(discovery["function"]["parameters"]["properties"]["group"]["enum"]), set(assistant_tools.FAMILIES)-{group})

    def test_default_family_uses_saved_progress_without_changing_ui_or_domain(self):
        state = guided.read(self.session)
        self.assertEqual(assistant_tools.default_group(state), "context")
        self.setup_plan()
        tools = assistant_tools.Tools(self.session, self.services, "Не менять состояние", self.session["workspace_revision"])
        self.assertEqual(tools.group, "plan")
        # A visible context beat does not force an unnecessary discovery call.
        self.assertEqual(guided.read(self.session)["step"], "context")
        run = self.mutate("search.run", {"plan_ids": [self.plan]})["result"]["run_ids"][0]
        tools = assistant_tools.Tools(self.session, self.services, "Открыть выдачу", self.session["workspace_revision"])
        self.assertEqual(tools.group, "results")
        self.mutate("scene.select", {"run_id": run, "item_id": "scene_1"})
        before = guided.read(self.session)
        tools = assistant_tools.Tools(self.session, self.services, "Оценить пакет", self.session["workspace_revision"])
        self.assertEqual(tools.group, "delivery")
        self.assertEqual(guided.read(guided.load(self.session["id"])), before)
        # All other operations remain reachable explicitly, regardless of progress.
        tools.execute("open_tools", {"group": "context"})
        self.assertEqual(tools.group, "context")

    def test_ready_context_opens_planning_and_proposal_loads_complete_rules(self):
        self.mutate("context.update", {"goal": "Осмотреть поверхность"})
        area = self.mutate("area.upsert", {"area": {"name": "Тест", "bbox": [132.79,43.69,132.8,43.7]}})["result"]["id"]
        interval = self.mutate("interval.upsert", {"interval": {"name": "Сезон", "start": "2025-07-01", "end": "2025-07-15"}})["result"]["id"]
        state = guided.read(self.session)
        self.assertFalse(state["plans"])
        tools = assistant_tools.Tools(self.session, self.services, "Предложи один поиск", self.session["workspace_revision"])
        self.assertEqual(tools.group, "plan")
        proposal = tools.execute("plan_propose", {"intent": "surface", "area_ids": [area], "interval_ids": [interval], "products": ["sentinel-2"]})["result"]["proposal"]
        self.assertTrue(proposal["plans"])
        for row in proposal["plans"]:
            cached = tools.loaded_profiles[row["product"]]
            profile = planning.get_profile(row["product"], row["profile_id"])
            material = cached["materials"][row["profile_id"]]
            self.assertEqual(material["required"], profile["required"])
            all_limits = set(cached["knowledge"]["limits"] + cached["knowledge"]["selection_checks"] + material["limitations"])
            self.assertTrue(set(profile["limitations"]).issubset(all_limits))
        self.assertEqual([a["command"] for a in tools.actions], ["plan.propose"])

    def test_bounded_run_wire_retains_quality_and_never_sends_asset_urls(self):
        self.setup_plan()
        assets = {key: {"href": "https://example.test/fixture-do-not-send-url", "raster:bands": [{"scale": .01}]} for key in ["B02", "B03", "B04", "B08", "SCL", *["extra_"+str(i) for i in range(25)]]}
        items = [{"id": "S2_PUBLIC_FIXTURE_SCENE_"+str(i).zfill(3), "date": "2025-07-14", "cloud": None if i == 0 else i,
                  "start_date": "2025-07-14", "end_date": "2025-07-14", "assets": assets, "overlap_percent": 100-i,
                  "platform": "sentinel-2", "geometry": rectangle([132.7,43.6,132.9,43.8])} for i in range(12)]
        self.services["search"] = lambda p: {"items": items, "next": None}
        run = self.mutate("search.run", {"plan_ids": [self.plan]})["result"]["run_ids"][0]
        prior = [{"role": "user", "content": "Ранее обсуждали задачу. "*70},
                 {"role": "assistant", "content": "Длинное прошлое объяснение не заменяет актуальные условия. "*70}]
        with storage.database() as db:
            db.execute("UPDATE sessions SET messages=%s WHERE id=%s", (Jsonb(prior), self.session["id"]))
        text = "Прочитай выдачу и выбери первый снимок"
        result, fake = self.chat(text, [model(calls=[call("read_run", {"run_id": run})]),
                            model(calls=[call("scene_focus", {"run_id": run, "item_id": items[0]["id"]}),
                                         call("scene_select", {"run_id": run, "item_id": items[0]["id"], "authorization": "requested", "user_quote": text}, 2)]),
                            model("Первый снимок выбран; облачность не предоставлена.")])
        self.assertEqual(len(result["state"]["selections"]), 1)
        requests = [item.args[0] for item in fake.call_args_list]
        observations = [json.loads(message["content"]) for request in requests for message in request["messages"] if message["role"] == "tool"]
        page = next(value for value in observations if "items" in value)
        self.assertEqual(len(page["items"]), 3)
        self.assertEqual(page["next_offset"], 3)
        self.assertNotIn("geometry", page["query"])
        self.assertEqual(page["items"][1]["cloud"], 1)
        self.assertTrue(all(isinstance(key, str) for key in page["items"][0]["assets"]))
        self.assertNotIn("fixture-do-not-send-url", json.dumps(requests))
        dialogue = json.loads(requests[0]["messages"][1]["content"])["dialogue"]
        self.assertEqual([len(row["content"]) for row in dialogue], [400, 100])
        self.assertEqual(guided.load(self.session["id"])["messages"][:2], prior)
        self.assertLess(max(len(assistant._model_bytes(p)) for p in requests), 20000)
        if os.getenv("SPUTNIK_ASSISTANT_WIRE_DIR"):
            folder = Path(os.environ["SPUTNIK_ASSISTANT_WIRE_DIR"]); folder.mkdir(parents=True, exist_ok=True)
            for index, request in enumerate(requests): (folder / f"request-{index+1}.json").write_bytes(assistant._model_bytes(request))
            metrics = {"fixture_only": True, "request_bytes": [len(assistant._model_bytes(p)) for p in requests],
                       "tool_schema_bytes": [len(assistant._model_bytes(p["tools"])) for p in requests],
                       "groups": [json.loads(p["messages"][1]["content"])["tool_group"] for p in requests],
                       "default_scene_count": len(page["items"]), "no_asset_urls": True,
                       "output_max_tokens": [p["max_tokens"] for p in requests],
                       "max_reservation_bytes_plus_output": max(len(assistant._model_bytes(p))+1024+p["max_tokens"] for p in requests)}
            (folder / "metrics.json").write_text(json.dumps(metrics, indent=2), encoding="utf-8")

    def test_multiple_read_profiles_retain_all_constraints_without_common_duplicates(self):
        tools = assistant_tools.Tools(self.session, self.services, "Объясни профили", self.session["workspace_revision"])
        tools.execute("product_profile", {"products": ["sentinel-2"], "profile_id": "surface"})
        tools.execute("product_profile", {"products": ["sentinel-2"], "profile_id": "vegetation"})
        cached = tools.loaded_profiles["sentinel-2"]
        common = set(cached["knowledge"]["limits"] + cached["knowledge"]["selection_checks"])
        for profile in ("surface", "vegetation"):
            original = planning.get_profile("sentinel-2", profile)
            material = cached["materials"][profile]
            self.assertTrue(set(original["limitations"]).issubset(common | set(material["limitations"])))
            self.assertFalse(common.intersection(material["limitations"]))
            self.assertEqual(original["required"], material["required"])
            self.assertNotIn("sources", material)
        self.assertTrue(tools.loaded_sources)

    def test_quoted_old_name_cannot_rename_or_remove_another_entity(self):
        for kind, bucket in (("area", "areas"), ("interval", "intervals"), ("plan", "plans")):
            with self.subTest(kind=kind):
                # Reset only the current domain, keeping this isolated session.
                with storage.database() as db: db.execute("UPDATE sessions SET workspace='{}',workspace_revision=workspace_revision+1 WHERE id=%s", (self.session["id"],))
                self.setup_plan()
                if kind == "area": second = self.mutate("area.upsert", {"area": {"name": "Другой", "bbox": [1,2,3,4]}})["result"]["id"]
                elif kind == "interval": second = self.mutate("interval.upsert", {"interval": {"name": "Другой", "start": "2024-07-01", "end": "2024-07-15"}})["result"]["id"]
                else: second = self.mutate("plan.upsert", {"plan": {"name": "Другой", "area_id": self.area, "interval_id": self.interval, "product": "sentinel-2", "profile_id": "surface"}})["result"]["id"]
                before = guided.read(guided.load(self.session["id"]))
                target = next(row for row in before[bucket] if row["id"] == second)
                for operation, text in (("upsert", 'Переименуй «Несуществующее прежнее имя» в «Новое имя».'), ("remove", 'Удали «Несуществующее прежнее имя».')):
                    tools = assistant_tools.Tools(guided.load(self.session["id"]), self.services, text, before["revision"])
                    args = {kind: {**target, "name": "Новое имя"}} if operation == "upsert" else {"id": second}
                    if kind == "plan" and operation == "upsert": args[kind] = {key: args[kind][key] for key in ("id", "name", "area_id", "interval_id", "product", "profile_id")}
                    with self.assertRaises(ApiError) as error:
                        tools.execute("sputnik_command", {"command": kind+"."+operation, "args": args, "authorization": "requested", "user_quote": text})
                    self.assertEqual(error.exception.code, "ambiguous_reference")
                    self.assertEqual(guided.read(guided.load(self.session["id"]))[bucket], before[bucket])

    def test_exact_old_name_and_explicit_id_allow_the_intended_existing_edit(self):
        self.setup_plan()
        message = 'Переименуй интервал «Сезон» в «Новое имя». Даты не меняй.'
        tools = assistant_tools.Tools(self.session, self.services, message, self.session["workspace_revision"])
        tools.execute("interval_upsert", {"interval": {"id": self.interval, "name": "Новое имя"}, "authorization": "requested", "user_quote": message})
        state = guided.read(guided.load(self.session["id"]))
        self.assertEqual(state["intervals"][0]["name"], "Новое имя")
        message = 'Удали интервал id '+self.interval
        tools = assistant_tools.Tools(guided.load(self.session["id"]), self.services, message, state["revision"])
        tools.execute("interval_remove", {"id": self.interval, "authorization": "requested", "user_quote": message})
        self.assertEqual(guided.read(guided.load(self.session["id"]))["intervals"], [])

    def test_delivery_can_discover_context_and_rename_only_the_named_interval(self):
        self.setup_plan()
        run = self.mutate("search.run", {"plan_ids": [self.plan]})["result"]["run_ids"][0]
        self.mutate("scene.select", {"run_id": run, "item_id": "scene_1"})
        other = self.mutate("interval.upsert", {"interval": {"name": "Другой сезон", "start": "2024-07-01", "end": "2024-07-15"}})["result"]["id"]
        before = guided.read(self.session)
        text = 'Переименуй только интервал «Сезон» в «Полевой сезон2025». Даты и другой интервал не меняй.'
        result, fake = self.chat(text, [model(calls=[call("open_tools", {"group": "context"})]),
                   model(calls=[call("interval_upsert", {"interval": {"id": self.interval, "name": "Полевой сезон2025", "start": "2025-07-01", "end": "2025-07-31"},
                         "authorization": "requested", "user_quote": text})]), model("Интервал переименован; даты сохранены.")])
        first = fake.call_args_list[0].args[0]
        self.assertEqual(json.loads(first["messages"][1]["content"])["tool_group"], "delivery")
        self.assertNotIn("interval_upsert", [tool["function"]["name"] for tool in first["tools"]])
        self.assertIn("interval_upsert", [tool["function"]["name"] for tool in fake.call_args_list[1].args[0]["tools"]])
        after = {row["id"]: row for row in result["state"]["intervals"]}
        original = {row["id"]: row for row in before["intervals"]}
        self.assertEqual(after[self.interval], {**original[self.interval], "name": "Полевой сезон2025"})
        self.assertEqual(after[other], original[other])

    def test_always_visible_typed_rename_from_delivery_ignores_old_refusal(self):
        self.setup_plan()
        run = self.mutate("search.run", {"plan_ids": [self.plan]})["result"]["run_ids"][0]
        self.mutate("scene.select", {"run_id": run, "item_id": "scene_1"})
        other = self.mutate("interval.upsert", {"interval": {"name": "Другой сезон", "start": "2024-07-01", "end": "2024-07-15"}})["result"]["id"]
        before = guided.read(self.session)
        with storage.database() as db:
            db.execute("UPDATE sessions SET messages=%s WHERE id=%s", (Jsonb([{"role":"assistant","content":"Функции переименования нет."}]), self.session["id"]))
        text = 'Переименуй только интервал «Сезон» в «Полевой сезон2025». Даты не меняй.'
        result, fake = self.chat(text, [model(calls=[call("rename_record", {"kind":"interval", "reference":"Сезон", "new_name":"Полевой сезон2025", "authorization":"requested", "user_quote":text})]),
                                     model("Интервал переименован; даты сохранены.")])
        first = fake.call_args_list[0].args[0]
        self.assertEqual(json.loads(first["messages"][1]["content"])["tool_group"], "delivery")
        self.assertIn("rename_record", [t["function"]["name"] for t in first["tools"]])
        self.assertEqual([s["name"] for s in result["result"]["steps"] if s["stage"] == "tool"], ["rename_record"])
        after = {row["id"]:row for row in result["state"]["intervals"]}
        original = {row["id"]:row for row in before["intervals"]}
        self.assertEqual(after[self.interval], {**original[self.interval], "name":"Полевой сезон2025"})
        self.assertEqual(after[other], original[other])

    def test_typed_rename_preserves_all_other_fields_for_all_record_kinds(self):
        self.setup_plan()
        triangle = {"type":"Polygon","coordinates":[[[132.79,43.69],[132.8,43.69],[132.795,43.7],[132.79,43.69]]]}
        self.mutate("area.upsert", {"area":{"id":self.area,"name":"Тест","geometry":triangle}})
        for kind,bucket,identifier in (("area","areas",self.area),("interval","intervals",self.interval),("plan","plans",self.plan)):
            with self.subTest(kind=kind):
                before = guided.read(guided.load(self.session["id"]))
                target = next(row for row in before[bucket] if row["id"] == identifier)
                text = 'Переименуй «'+target["name"]+'» в «Новое имя '+kind+'».'
                reference = target["name"]
                if kind == "plan":
                    reference = identifier
                    text = 'Переименуй запись id '+identifier+' в «Новое имя '+kind+'».'
                tools = assistant_tools.Tools(guided.load(self.session["id"]), self.services, text, before["revision"])
                tools.execute("rename_record", {"kind":kind,"reference":reference,"new_name":"Новое имя "+kind,"authorization":"requested","user_quote":text})
                after = guided.read(guided.load(self.session["id"]))
                row = next(row for row in after[bucket] if row["id"] == identifier)
                self.assertEqual(row, {**target,"name":"Новое имя "+kind})
                for group in assistant_tools.FAMILIES:
                    self.assertIn("rename_record", [t["function"]["name"] for t in assistant_tools.tool_catalog(after,group)])

    def test_typed_rename_rejects_missing_ambiguous_and_nonliteral_references(self):
        self.setup_plan()
        before = guided.read(self.session)
        for reference in ("Старое отсутствующее имя", "Поиск"):
            text = 'Переименуй «Старое отсутствующее имя» в «Новое имя».'
            tools = assistant_tools.Tools(guided.load(self.session["id"]), self.services, text, before["revision"])
            with self.assertRaises(ApiError):
                tools.execute("rename_record", {"kind":"interval","reference":reference,"new_name":"Новое имя","authorization":"requested","user_quote":text})
        self.mutate("interval.upsert", {"interval":{"name":"Сезон","start":"2024-01-01","end":"2024-01-31"}})
        before = guided.read(self.session)
        text = 'Переименуй «Сезон» в «Новое имя».'
        tools = assistant_tools.Tools(self.session, self.services, text, before["revision"])
        with self.assertRaises(ApiError) as error:
            tools.execute("rename_record", {"kind":"interval","reference":"Сезон","new_name":"Новое имя","authorization":"requested","user_quote":text})
        self.assertEqual(error.exception.code, "ambiguous_reference")
        self.assertEqual(guided.read(guided.load(self.session["id"]))["intervals"], before["intervals"])

    def test_model_invented_rename_is_a_visible_proposal_and_stale_call_cannot_write(self):
        self.setup_plan()
        text = 'Предложи короткое имя интервалу «Сезон».'
        tools = assistant_tools.Tools(self.session, self.services, text, self.session["workspace_revision"])
        tools.execute("rename_record", {"kind":"interval","reference":"Сезон","new_name":"Июль","authorization":"requested","user_quote":text})
        self.assertEqual(guided.read(guided.load(self.session["id"]))["intervals"][0]["name"], "Сезон")
        self.assertEqual(tools.proposals[0]["args"]["interval"]["name"], "Июль")
        self.mutate("context.update", {"goal":"Новая цель формы"})
        with self.assertRaises(ApiError) as error:
            tools.execute("rename_record", {"kind":"interval","reference":"Сезон","new_name":"Июль","authorization":"requested","user_quote":text})
        self.assertEqual(error.exception.status, 409)

    def saved_date_proposal(self):
        self.session = guided.load(self.session["id"])
        text = 'Добавь интервал «Лето2025».'
        tools = assistant_tools.Tools(self.session, self.services, text, self.session["workspace_revision"])
        tools.execute("interval_upsert", {"interval":{"name":"Лето2025","start":"2025-06-01","end":"2025-08-31"},"authorization":"requested","user_quote":text})
        assistant._guided_history(self.session["id"], text, {"reply":"Предлагаю июнь–август2025, применить?", "proposals":tools.proposals, "actions":[],"steps":[],"stale":False,"base_revision":self.session["workspace_revision"]}, self.session["revision"])
        self.session = guided.load(self.session["id"])
        return tools.proposals[0]

    def test_chat_applies_displayed_context_proposal_without_repeating_dates(self):
        proposal = self.saved_date_proposal()
        text = "Да, примени показанное."
        result, fake = self.chat(text, [model(calls=[call("apply_proposed_change", {"id":proposal["id"],"user_quote":text})]),model("Не могу применить: pending пуст.")])
        self.assertEqual(fake.call_count,1)
        self.assertEqual(result["reply"],"Показанное изменение применено.")
        initial = fake.call_args_list[0].args[0]
        content = json.loads(initial["messages"][1]["content"])
        self.assertEqual(content["pending_proposals"], [proposal])
        self.assertIn("apply_proposed_change", [t["function"]["name"] for t in initial["tools"]])
        for group in assistant_tools.FAMILIES:
            self.assertIn("apply_proposed_change",[t["function"]["name"] for t in assistant_tools.tool_catalog({"pending_proposals":[proposal]},group)])
        self.assertEqual(result["state"]["intervals"][0]["start"], "2025-06-01")
        self.assertEqual(result["state"]["intervals"][0]["end"], "2025-08-31")
        self.assertEqual(result["result"]["proposals"], [])
        self.assertEqual(assistant_tools.pending_proposals(guided.load(self.session["id"]), result["state"]["revision"]), [])

    def test_proposal_apply_rejects_foreign_ids_altered_args_and_replay(self):
        proposal = self.saved_date_proposal()
        text = "Примени показанное."
        other,_ = storage.get_session({},create=True)
        foreign = assistant_tools.Tools(other,self.services,text,other["workspace_revision"])
        with self.assertRaises(ApiError) as error: foreign.execute("apply_proposed_change", {"id":proposal["id"],"user_quote":text})
        self.assertEqual(error.exception.status,404)
        tools = assistant_tools.Tools(self.session,self.services,text,self.session["workspace_revision"])
        with self.assertRaises(ApiError): tools.execute("apply_proposed_change", {"id":proposal["id"],"user_quote":text,"args":{"start":"1900-01-01"}})
        tools.execute("apply_proposed_change", {"id":proposal["id"],"user_quote":text})
        latest = guided.load(self.session["id"])
        repeated = assistant_tools.Tools(latest,self.services,text,latest["workspace_revision"])
        with self.assertRaises(ApiError) as error: repeated.execute("apply_proposed_change", {"id":proposal["id"],"user_quote":text})
        self.assertEqual(error.exception.status,409)
        self.assertEqual(len(guided.read(latest)["intervals"]),1)

    def test_stale_or_expired_proposal_cannot_write(self):
        proposal = self.saved_date_proposal()
        self.mutate("context.update",{"goal":"Более новая задача формы"})
        text = "Примени показанное."
        tools = assistant_tools.Tools(self.session,self.services,text,self.session["workspace_revision"])
        with self.assertRaises(ApiError) as error: tools.execute("apply_proposed_change",{"id":proposal["id"],"user_quote":text})
        self.assertEqual(error.exception.status,409)
        self.assertEqual(guided.read(guided.load(self.session["id"]))["intervals"],[])
        with storage.database() as db: db.execute("UPDATE sessions SET expires=now()-interval '1 second' WHERE id=%s",(self.session["id"],))
        with self.assertRaises(ApiError): tools.execute("apply_proposed_change",{"id":proposal["id"],"user_quote":text})

    def test_pending_geometry_projection_keeps_full_server_args_for_approved_apply(self):
        bbox,geometry=circle([60.6,56.6],10)
        text="Предложи область вокруг участка."
        tools=assistant_tools.Tools(self.session,self.services,text,self.session["workspace_revision"])
        tools.execute("area_upsert",{"area":{"name":"Предложенная область","bbox":bbox,"geometry":geometry},"authorization":"suggested","user_quote":""})
        proposal=tools.proposals[0]
        assistant._guided_history(self.session["id"],text,{"reply":"Предлагаю показанные границы.","proposals":tools.proposals,"actions":[],"steps":[],"stale":False,"base_revision":self.session["workspace_revision"]},self.session["revision"])
        self.session=guided.load(self.session["id"])
        projected=assistant_tools.visible_proposals(self.session,self.session["workspace_revision"])[0]
        self.assertNotIn("geometry",projected["args"]["area"])
        self.assertEqual(projected["args"]["area"]["bbox"],bbox)
        self.assertEqual(assistant_tools.pending_proposals(self.session,self.session["workspace_revision"])[0]["args"]["area"]["geometry"],geometry)
        approved=assistant_tools.Tools(self.session,self.services,"Примени показанную область.",self.session["workspace_revision"])
        approved.execute("apply_proposed_change",{"id":proposal["id"],"user_quote":"Примени показанную область."})
        self.assertEqual(guided.read(guided.load(self.session["id"]))["areas"][0]["geometry"],geometry)

    def test_suggested_date_change_without_id_binds_existing_interval_before_approval(self):
        self.setup_plan()
        other=self.mutate("interval.upsert",{"interval":{"name":"Другой сезон","start":"2024-07-01","end":"2024-07-15"}})["result"]["id"]
        before=guided.read(self.session)
        text='Предложи для интервала «Сезон» даты2025-08-01 —2025-08-31, пока не применяй.'
        result,_=self.chat(text,[model(calls=[call("propose_context_change",{"command":"interval.upsert","args":{"interval":{"name":"Сезон","start":"2025-08-01","end":"2025-08-31"}},"reason":"Предлагаемые даты существующего интервала"})]),model("Предлагаю август.")])
        proposal=result["result"]["proposals"][0]
        self.assertEqual(proposal["args"]["interval"]["id"],self.interval)
        self.assertEqual(result["state"]["intervals"],before["intervals"])
        session=guided.load(self.session["id"])
        approved=assistant_tools.Tools(session,self.services,"Да, примени.",session["workspace_revision"])
        approved.execute("apply_proposed_change",{"id":proposal["id"],"user_quote":"Да, примени."})
        after=guided.read(guided.load(self.session["id"]))
        self.assertEqual(len(after["intervals"]),2)
        self.assertEqual(next(row for row in after["intervals"] if row["id"]==self.interval)["start"],"2025-08-01")
        self.assertEqual(next(row for row in after["intervals"] if row["id"]==other),next(row for row in before["intervals"] if row["id"]==other))

    def test_missing_upsert_id_binds_unique_existing_area_and_plan(self):
        self.setup_plan()
        for kind,bucket,identifier in (("area","areas",self.area),("plan","plans",self.plan)):
            state=guided.read(guided.load(self.session["id"]))
            target=next(row for row in state[bucket] if row["id"]==identifier)
            text='Измени «'+target["name"]+'».'
            tools=assistant_tools.Tools(guided.load(self.session["id"]),self.services,text,state["revision"])
            tools.execute(kind+"_upsert",{kind:{"name":target["name"]},"authorization":"suggested","user_quote":text})
            self.assertEqual(tools.proposals[0]["args"][kind]["id"],identifier)
            self.assertEqual(guided.read(guided.load(self.session["id"]))[bucket],state[bucket])

    def test_duplicate_name_requires_explicit_create_new_and_ambiguous_binding_fails(self):
        self.setup_plan()
        text='Создай другой интервал «Сезон» с2024-08-01 по2024-08-31.'
        tools=assistant_tools.Tools(self.session,self.services,text,self.session["workspace_revision"])
        tools.execute("interval_upsert",{"interval":{"name":"Сезон","start":"2024-08-01","end":"2024-08-31"},"create_new":True,"authorization":"requested","user_quote":text})
        state=guided.read(guided.load(self.session["id"]))
        self.assertEqual(len(state["intervals"]),2)
        self.assertIn(self.interval,[row["id"] for row in state["intervals"]])
        tools=assistant_tools.Tools(guided.load(self.session["id"]),self.services,text,state["revision"])
        with self.assertRaises(ApiError) as error:
            tools.execute("interval_upsert",{"interval":{"name":"Сезон","start":"2025-08-01","end":"2025-08-31"},"authorization":"suggested","user_quote":text})
        self.assertEqual(error.exception.code,"ambiguous_reference")
        self.assertEqual(guided.read(guided.load(self.session["id"]))["intervals"],state["intervals"])

    def test_legacy_proposal_missing_existing_target_id_cannot_create_duplicate(self):
        self.setup_plan()
        proposal={"id":"assistant_proposal_legacy","base_revision":self.session["workspace_revision"],"command":"interval.upsert","args":{"interval":{"name":"Сезон","start":"2025-08-01","end":"2025-08-31"}},"reason":"Legacy unbound change"}
        assistant._guided_history(self.session["id"],"Предложи август",{"reply":"Предлагаю август.","proposals":[proposal],"actions":[],"steps":[],"stale":False,"base_revision":self.session["workspace_revision"]},self.session["revision"])
        self.session=guided.load(self.session["id"])
        tools=assistant_tools.Tools(self.session,self.services,"Примени.",self.session["workspace_revision"])
        with self.assertRaises(ApiError) as error: tools.execute("apply_proposed_change",{"id":proposal["id"],"user_quote":"Примени."})
        self.assertEqual(error.exception.code,"proposal_target_unbound")
        self.assertEqual(len(guided.read(guided.load(self.session["id"]))["intervals"]),1)

    def test_explicit_context_proposal_tool_registers_each_supported_change_without_writing(self):
        self.setup_plan()
        before=guided.read(self.session)
        cases=[("context.update",{"goal":"Предложенная задача"}),
               ("area.upsert",{"area":{"name":"Тест","bbox":[132.79,43.69,132.8,43.7]}}),
               ("area.remove",{"id":self.area}),
               ("interval.upsert",{"interval":{"name":"Сезон","start":"2025-08-01","end":"2025-08-31"}}),
               ("interval.remove",{"id":self.interval})]
        for command,args in cases:
            with self.subTest(command=command):
                tools=assistant_tools.Tools(self.session,self.services,"Покажи предложение, не применяй.",before["revision"])
                result=tools.execute("propose_context_change",{"command":command,"args":args})
                self.assertFalse(result["applied"])
                self.assertEqual(tools.actions,[])
                self.assertEqual(len(tools.proposals),1)
                self.assertEqual(guided.read(guided.load(self.session["id"])),before)
        tools=assistant_tools.Tools(self.session,self.services,"Покажи предложение.",before["revision"])
        for args in ({"command":"search.run","args":{"plan_ids":[self.plan]}},
                     {"command":"interval.remove","args":{"id":self.interval},"authorization":"requested"},
                     {"command":"context.update","args":{"interval":{"name":"Не тот тип"}}}):
            with self.assertRaises(ApiError): tools.execute("propose_context_change",args)
        for group in assistant_tools.FAMILIES:
            names=[t["function"]["name"] for t in assistant_tools.tool_catalog(before,group)]
            self.assertEqual("propose_context_change" in names,group=="context")

    def test_compound_delivery_preserves_estimate_when_preparation_fails(self):
        self.setup_plan()
        run=self.mutate("search.run",{"plan_ids":[self.plan]})["result"]["run_ids"][0]
        self.mutate("scene.select",{"run_id":run,"item_id":"scene_1"})
        tools=assistant_tools.Tools(self.session,self.services,"Оцени и подготовь.",self.session["workspace_revision"])
        with self.assertRaises(ApiError): tools.execute("estimate_and_prepare_package",{"mode":"original","authorization":"suggested","user_quote":"Оцени и подготовь."})
        self.assertEqual(tools.actions,[])
        common=guided.command
        def fail_prepare(session,body,services):
            if body["command"]=="package.prepare": raise ApiError(502,"Fixture preparation failure","source_error")
            return common(session,body,services)
        with patch.object(guided,"command",side_effect=fail_prepare),self.assertRaises(ApiError):
            tools.execute("estimate_and_prepare_package",{"mode":"original","authorization":"requested","user_quote":"Оцени и подготовь."})
        state=guided.read(guided.load(self.session["id"]))
        self.assertIsNotNone(state.get("estimate"))
        self.assertIsNone(state.get("package_id"))
        self.assertEqual([a["command"] for a in tools.actions],["package.estimate"])

    def test_compound_delivery_rechecks_revision_between_estimate_and_prepare(self):
        self.setup_plan()
        run=self.mutate("search.run",{"plan_ids":[self.plan]})["result"]["run_ids"][0]
        self.mutate("scene.select",{"run_id":run,"item_id":"scene_1"})
        tools=assistant_tools.Tools(self.session,self.services,"Оцени и подготовь.",self.session["workspace_revision"])
        common=guided.command
        def concurrent_edit(session,body,services):
            response=common(session,body,services)
            if body["command"]=="package.estimate": self.mutate("context.update",{"goal":"Более новая задача формы"})
            return response
        with patch.object(guided,"command",side_effect=concurrent_edit),self.assertRaises(ApiError) as error:
            tools.execute("estimate_and_prepare_package",{"mode":"original","authorization":"requested","user_quote":"Оцени и подготовь."})
        self.assertEqual(error.exception.status,409)
        self.assertIsNone(guided.read(guided.load(self.session["id"])).get("package_id"))

    def test_terminal_approval_executes_entire_emitted_group_before_server_ack(self):
        proposal=self.saved_date_proposal()
        text="Примени показанное и сохрани цель Дополнительная задача."
        result,fake=self.chat(text,[model(calls=[call("apply_proposed_change",{"id":proposal["id"],"user_quote":text}),
            call("context_update",{"goal":"Дополнительная задача","authorization":"requested","user_quote":text},2)])])
        self.assertEqual(fake.call_count,1)
        self.assertEqual(len(result["state"]["intervals"]),1)
        self.assertEqual(result["state"]["goal"],"Дополнительная задача")
        self.assertEqual([a["command"] for a in result["result"]["actions"]],["interval.upsert","context.update"])
        self.assertEqual(result["reply"],"Показанное изменение применено.")

    def test_terminal_approval_continues_when_requested_and_group_failure_has_no_success_ack(self):
        proposal=self.saved_date_proposal()
        text="Примени и затем продолжи уточнять задачу."
        result,fake=self.chat(text,[model(calls=[call("apply_proposed_change",{"id":proposal["id"],"user_quote":text,"continue_after":True})]),model("Продолжаю уточнение задачи.")])
        self.assertEqual(fake.call_count,2)
        self.assertEqual(result["reply"],"Продолжаю уточнение задачи.")
        self.assertEqual(len(result["state"]["intervals"]),1)

    def test_failure_after_terminal_action_does_not_hide_failed_part_with_success_ack(self):
        proposal=self.saved_date_proposal()
        text="Примени показанное и уточни ещё один шаг."
        result,fake=self.chat(text,[model(calls=[call("apply_proposed_change",{"id":proposal["id"],"user_quote":text}),call("unknown_operation",{},2)]),
                                    model("Изменение применено; другое действие недоступно.")])
        self.assertEqual(fake.call_count,2)
        self.assertNotEqual(result["reply"],"Показанное изменение применено.")
        self.assertFalse(result["result"]["actions"][-1]["ok"])

    def test_revision_changed_after_terminal_action_prevents_stale_success_ack(self):
        proposal=self.saved_date_proposal()
        text="Примени показанное."
        common=guided.command
        def late_change(session,body,services):
            response=common(session,body,services)
            if body["command"]=="interval.upsert": self.mutate("context.update",{"goal":"Более новая задача формы"})
            return response
        with patch.object(guided,"command",side_effect=late_change):
            result,fake=self.chat(text,[model(calls=[call("apply_proposed_change",{"id":proposal["id"],"user_quote":text})])])
        self.assertEqual(fake.call_count,1)
        self.assertTrue(result["result"]["stale"])
        self.assertNotEqual(result["reply"],"Показанное изменение применено.")
        self.assertEqual(result["state"]["goal"],"Более новая задача формы")
        self.assertEqual(result["events"],[])
