"""One revisioned domain API for the guided forms and assistant tools.

Provider I/O happens outside state transactions. A search reserves immutable run
identities first and merges only those runs after I/O, preserving later edits.
"""

from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from datetime import date, datetime, timezone
import hashlib
import json
import re
import secrets

from psycopg.types.json import Jsonb

from catalog import PRODUCTS
from knowledge_store import KNOWLEDGE, STORE
from search_query import ApiError, bbox_for, clean_geometry, normalize_search, rectangle, search_params
import storage

LIMITS = {"areas": 8, "intervals": 24, "plans": 24, "runs": 24, "items_per_run": 200, "files": 64}
IDENTIFIER = re.compile(r"[A-Za-z0-9_-]{1,60}\Z")
READ_ONLY = {"state.read", "scene.detail", "scene.focus", "area.show", "package.status"}


def now():
    return datetime.now(timezone.utc).isoformat()


def uid(prefix):
    return prefix + "_" + secrets.token_hex(12)


def stable(prefix, value):
    return prefix + "_" + hashlib.sha256(json.dumps(value, sort_keys=True, default=str).encode()).hexdigest()[:24]


def legacy_run_id(row):
    return row.get("id") or stable("legacy_run", [row["query"]["id"], row.get("checked_at")])


def _stored(value):
    return {k: v for k, v in value.items() if k not in ("revision", "reset_generation", "expires", "limits", "package", "products", "context_proposals")}


def fail(message, status=400, code="invalid_arguments", **details):
    raise ApiError(status, message, code, details)


def text(value, maximum=200, empty=False):
    if not isinstance(value, str) or len(value) > maximum or (not empty and not value.strip()):
        fail("Проверьте текстовое поле и его длину.")
    return value.strip()


def find(rows, identifier, label="Запись"):
    row = next((row for row in rows if row["id"] == identifier), None)
    if row is None:
        fail(label + " не найдена в этом подборе.", 404, "not_found")
    return row


def check_revision(session, revision):
    current = session.get("workspace_revision", 0)
    if type(revision) is not int or revision != current:
        fail("Подбор изменился в другой вкладке. Обновите состояние.", 409,
             "revision_conflict", revision=current)


def load(session_id, db=None):
    if db is not None:
        row = db.execute("SELECT * FROM sessions WHERE id=%s AND expires>now() FOR UPDATE", (session_id,)).fetchone()
    else:
        with storage.database() as connection:
            row = connection.execute("SELECT * FROM sessions WHERE id=%s AND expires>now()", (session_id,)).fetchone()
    if not row:
        fail("Сессия истекла. Обновите страницу.", 401, "expired")
    return row


def _blank(session):
    return {"schema_version": 1, "goal": "",
            "step": "context", "areas": [], "intervals": [], "plans": [], "runs": [],
            "selections": [], "proposals": [], "package_id": None, "package_stale": False}


def _legacy(value, session):
    """One-time pre-separation snapshot, used only by the storage migration."""
    workspace = session.get("workspace") or {}
    seen = value.setdefault("legacy_seen", {"runs": [], "materials": [], "contexts": []})
    current_materials = {stable("legacy_selection", [row["query_id"], row["item_id"], row["asset"]])
                         for row in workspace.get("materials", [])}
    # Explicit removal in the catalogue is reflected in the common selection.
    value["selections"] = [row for row in value["selections"] if row["profile_id"] != "legacy-files"
                            or row["id"] in current_materials]
    seen["materials"] = [key for key in seen["materials"] if key in current_materials]
    for row in (session.get("context") or {}).get("searches", []):
        key = stable("legacy_context", row)
        if key in seen["contexts"]:
            continue
        seen["contexts"].append(key)
        if not row.get("geometry") and not row.get("bbox"):
            continue
        geometry = row.get("geometry") or rectangle(row["bbox"])
        area_id = stable("legacy_area", [row.get("object_id"), geometry])
        if not any(a["id"] == area_id for a in value["areas"]) and len(value["areas"]) < LIMITS["areas"]:
            value["areas"].append({"id": area_id, "name": row.get("target") or "Прежний участок",
                                    "bbox": row.get("bbox") or geometry_bbox(geometry), "geometry": geometry,
                                    "crs": "EPSG:4326", "coordinate_source": {"kind": "legacy", "label": "Сохранённые условия"}})
        interval_id = None
        if row.get("start") and row.get("end") and PRODUCTS.get(row.get("product"), {}).get("start"):
            interval_id = stable("legacy_interval", [row["start"], row["end"]])
            if not any(t["id"] == interval_id for t in value["intervals"]) and len(value["intervals"]) < LIMITS["intervals"]:
                value["intervals"].append({"id": interval_id, "name": row["start"] + " — " + row["end"],
                                            "start": row["start"], "end": row["end"]})
        if row.get("product") and len(value["plans"]) < LIMITS["plans"]:
            plan_id = stable("legacy_plan", row.get("id") or key)
            if not any(p["id"] == plan_id for p in value["plans"]):
                value["plans"].append({"id": plan_id, "name": row.get("target") or "Прежний поиск", "area_id": area_id,
                                        "interval_id": interval_id, "product": row["product"], "profile_id": "legacy-files",
                                        "profile_version": "1", "enabled": False, "stale": True,
                                        "historical": True, "unknowns": [{"code": "legacy_profile", "blocking": True,
                                        "question": "Выберите профиль материалов перед новым поиском."}]})
    for row in workspace.get("runs", []):
        run_id = legacy_run_id(row)
        if run_id in seen["runs"]:
            target = next((run for run in value["runs"] if run["id"] == run_id), None)
            if target and target.get("profile_id") == "legacy-files":
                # Catalogue pagination updates this same execution. A fresh
                # search has a new id and cannot overwrite old provenance.
                target.update({key: deepcopy(row[key]) for key in ("items", "next", "checked_at", "limited", "reason", "pages") if key in row})
                target["status"] = "ready" if target["items"] else "empty"
            continue
        seen["runs"].append(run_id)
        value["runs"].append({**deepcopy(row), "id": run_id, "plan_id": None,
                              "plan_name": "Каталог · " + row["query"]["product"], "profile_id": "legacy-files",
                              "profile_version": "1", "area": {"geometry": row["query"].get("geometry"), "bbox": row["query"]["bbox"]},
                              "interval": {"start": row["query"].get("start"), "end": row["query"].get("end")},
                              "started_at": row.get("started_at") or row.get("checked_at"), "pages": row.get("pages", 1), "historical": True,
                              "status": "ready" if row.get("items") else "empty", "error": None})
    for row in workspace.get("materials", []):
        selection_id = stable("legacy_selection", [row["query_id"], row["item_id"], row["asset"]])
        if selection_id in seen["materials"]:
            continue
        seen["materials"].append(selection_id)
        run_id = row.get("run_id") or stable("legacy_run", [row["query_id"], row.get("checked_at")])
        file = deepcopy(row.get("file") or {})
        file["asset"] = row["asset"]
        value["selections"].append({**deepcopy(row), "id": selection_id, "run_id": run_id,
                                     "product": row["query"]["product"], "plan_id": None, "plan_name": "Каталог",
                                     "area": {"geometry": row["query"].get("geometry"), "bbox": row["query"]["bbox"]},
                                     "interval": {"start": row["query"].get("start"), "end": row["query"].get("end")},
                                     "profile_id": "legacy-files", "profile_version": "1", "files": [file],
                                     "selected_at": row.get("metadata_checked_at"), "historical": True})
    return value


def geometry_bbox(geometry):
    ring = geometry["coordinates"][0]
    west, east = min(p[0] for p in ring), max(p[0] for p in ring)
    wrap = lambda x: (x + 180) % 360 - 180
    # Keep normal endpoints at +180; use wrapped bbox for a continuous dateline polygon.
    return [west if -180 <= west <= 180 else wrap(west), min(p[1] for p in ring),
            east if -180 <= east <= 180 else wrap(east), max(p[1] for p in ring)]


def read(session):
    value = deepcopy((session.get("workspace") or {}).get("guided") or _blank(session))
    value["revision"] = session.get("workspace_revision", 0)
    value["reset_generation"] = session.get("guided_reset_generation", 0)
    value["limits"] = deepcopy(LIMITS)
    expires = session.get("expires")
    value["expires"] = expires.isoformat() if hasattr(expires, "isoformat") else expires
    value["package"] = None
    try:
        import planning
        value["products"] = [{"id": product, "name": info["name"],
                               "date_query": STORE.get_offering(product)["date_query"],
                               "observation_interval": STORE.get_offering(product).get("observation_interval"),
                               "profiles": planning.profiles_for(product), "capabilities": planning.capabilities(product)}
                              for product, info in PRODUCTS.items()]
    except ImportError:
        value["products"] = []
    if value.get("package_id"):
        try:
            import package_service
            value["package"] = package_service.status(session, {"id": value["package_id"]})
            if "selection_ids" in value["package"]:
                snapshot_ids = set(value["package"]["selection_ids"])
                current_ids = {row["id"] for row in value["selections"]}
                value["package_stale"] = bool(value.get("package_stale") or snapshot_ids != current_ids)
        except ImportError:
            pass
        except ApiError as error:
            if error.status not in (404, 410):
                raise
            value["package"] = {"id": value["package_id"], "status": "expired"}
    active_plans = {row["id"]: row for row in value["plans"]}
    for row in value["runs"] + value["selections"]:
        plan = active_plans.get(row.get("plan_id"))
        row["historical"] = bool(row.get("historical") or not plan or plan.get("stale")
                                  or plan.get("query_fingerprint") != row.get("query", {}).get("id"))
    import assistant_tools
    value.pop("_context_proposals", None)
    value["context_proposals"] = assistant_tools.context_proposal_statuses(session, value)
    return value


def record_context_proposal(session, value, *, eligible, applied=None):
    """Advance only server-validated sibling approvals in the same CAS write."""
    import assistant_tools
    shown = assistant_tools._shown_proposals(session)
    prior = deepcopy((session.get("workspace") or {}).get("guided", {}).get("_context_proposals") or {})
    accepted = set(prior.get("applied", []))
    if applied: accepted.add(applied)
    value["_context_proposals"] = {"applied": sorted(accepted.intersection(shown)),
                                   "eligible": {identifier: session["workspace_revision"] + 1
                                                for identifier in eligible if identifier in shown and identifier not in accepted}}


def _persist(session, revision, value, db=None):
    check_revision(session, revision)
    workspace = deepcopy(session.get("workspace") or {})
    # Historical imported materials are now independent snapshots. Removing one
    # must never reach back into the catalogue or the archival pre-split keys.
    value.pop("pending_legacy_removal", None)
    value.pop("pending_legacy_run_removal", None)
    persisted = _stored(value)
    if "_context_proposals" not in persisted and "_context_proposals" in (workspace.get("guided") or {}):
        persisted["_context_proposals"] = deepcopy(workspace["guided"]["_context_proposals"])
    workspace["guided"] = persisted
    def write(connection):
        row = connection.execute("UPDATE sessions SET workspace=%s,workspace_revision=workspace_revision+1 "
                                 "WHERE id=%s AND workspace_revision=%s AND expires>now() RETURNING *",
                                 (Jsonb(workspace), session["id"], revision)).fetchone()
        if not row:
            fail("Подбор изменился в другой вкладке. Обновите состояние.", 409, "revision_conflict")
        return row
    if db is not None:
        return write(db)
    with storage.database() as connection:
        return write(connection)


def reset(session, body):
    """Reset only the assistant task; preserve catalogue, identity and usage."""
    check_revision(session, body.get("revision"))
    with storage.database() as db:
        row = db.execute(
            """UPDATE sessions SET workspace=jsonb_set(workspace,'{guided}',%s::jsonb),
            workspace_revision=workspace_revision+1,guided_reset_generation=guided_reset_generation+1,
            context='{}',messages='[]',revision=revision+1
            WHERE id=%s AND workspace_revision=%s AND expires>now() RETURNING *""",
            (Jsonb(_blank(session)), session["id"], body["revision"]),
        ).fetchone()
        if not row:
            fail("Подбор изменился в другой вкладке. Обновите состояние.", 409, "revision_conflict")
    return _response(row, "task.reset", "ui", events=[("guided_reset", {
        "reset_generation": row["guided_reset_generation"]})])


def _event(kind, state, command, source, payload):
    return {"type": kind, "revision": state["revision"], "reason": command, "source": source, "payload": payload}


def _response(session, name, source, result=None, events=()):
    state = read(session)
    return {"state": state, "events": [_event(kind, state, name, source, payload) for kind, payload in events],
            "result": result or {}}


def clean_area(raw, session):
    if not isinstance(raw, dict):
        fail("Укажите участок.")
    result = {"id": raw.get("id") or uid("area"), "name": text(raw.get("name")), "crs": "EPSG:4326"}
    if not IDENTIFIER.fullmatch(result["id"]):
        fail("Некорректный id участка.")
    if raw.get("crs", "EPSG:4326") != "EPSG:4326":
        fail("Координаты ввода должны быть в WGS 84 (EPSG:4326).")
    bbox = raw.get("bbox")
    if bbox is not None:
        if not isinstance(bbox, list) or len(bbox) != 4:
            fail("Укажите четыре координаты области.")
        bbox = list(map(float, bbox_for(",".join(map(str, bbox))).split(",")))
    geometry = clean_geometry(raw["geometry"]) if raw.get("geometry") is not None else rectangle(bbox) if bbox else None
    if geometry is None:
        fail("Укажите область участка.")
    derived = geometry_bbox(geometry)
    if bbox is not None and any(abs(a-b) > 1e-6 for a, b in zip(bbox, derived)):
        fail("Координаты bbox не совпадают с границами полигона.")
    result.update(bbox=derived, geometry=geometry)
    source = raw.get("coordinate_source") or {"kind": "user", "label": "Введены координаты"}
    if not isinstance(source, dict) or source.get("kind") not in ("user", "gazetteer", "geocoder", "legacy"):
        fail("Укажите происхождение координат.")
    if source["kind"] in ("gazetteer", "geocoder"):
        import gazetteer
        reference = text(source.get("object_ref"), 120)
        candidate = gazetteer.resolve(reference, session["id"])
        source = {"kind": source["kind"], "object_ref": reference, "label": candidate["name"]}
    result["coordinate_source"] = {"kind": source["kind"], "label": text(source.get("label", "Координаты"), 300),
                                     **({"object_ref": source["object_ref"]} if source.get("object_ref") else {})}
    return result


def _put(value, bucket, row):
    previous = next((item for item in value[bucket] if item["id"] == row["id"]), None)
    if previous is None and len(value[bucket]) >= LIMITS[bucket]:
        fail("Достигнут предел записей: " + str(LIMITS[bucket]), 429, "limit_exceeded")
    value[bucket] = [item for item in value[bucket] if item["id"] != row["id"]] + [row]
    return previous


def _stale(value, field=None, identifier=None):
    for plan in value["plans"]:
        if field is None or plan.get(field) == identifier:
            plan["stale"] = True


def clean_plan(raw, value):
    if isinstance(raw, dict) and set(raw) <= {"id", "name"}:
        if set(raw) != {"id", "name"}:
            fail("Для переименования укажите id и новое имя плана.")
        identifier = raw["id"]
        if not isinstance(identifier, str) or not IDENTIFIER.fullmatch(identifier):
            fail("Некорректный id плана.")
        row = deepcopy(find(value["plans"], identifier, "План"))
        row["name"] = text(raw["name"])
        return row
    import planning
    if not isinstance(raw, dict) or raw.get("product") not in PRODUCTS:
        fail("Выберите активный продукт.")
    product = raw["product"]
    area = find(value["areas"], raw.get("area_id"), "Участок")
    offering = STORE.get_offering(product)
    profile = planning.get_profile(product, raw.get("profile_id"), raw.get("profile_version"))
    interval = None
    release_year = None
    if offering["date_query"] != "none":
        if product == "esa-worldcover":
            release_year = raw.get("release_year")
            if type(release_year) is not int or release_year not in (2020, 2021):
                fail("Выберите год карты WorldCover: 2020 или 2021.")
            start, end = f"{release_year}-01-01", f"{release_year}-12-31"
            if raw.get("interval_id"):
                interval = find(value["intervals"], raw["interval_id"], "Интервал")
        else:
            interval = find(value["intervals"], raw.get("interval_id"), "Интервал")
            start, end = interval["start"], interval["end"]
    else:
        start = end = ""
    query = normalize_search({"product": product, "bbox": ",".join(map(str, area["bbox"])),
                              "region": json.dumps(area["geometry"]), "start": start, "end": end})
    identifier = raw.get("id") or uid("plan")
    if not isinstance(identifier, str) or not IDENTIFIER.fullmatch(identifier):
        fail("Некорректный id плана.")
    unknowns = planning.validate_plan(product, area, interval, release_year=release_year)
    return {"id": identifier, "name": text(raw.get("name")), "area_id": area["id"],
            "interval_id": interval["id"] if interval else None, "product": product,
            "provider": offering["provider"], "collection": offering["collection"],
            "profile_id": profile["id"], "profile_version": profile["version"],
            "role": text(raw.get("role") or profile["role"], 200), "reason": profile["reason"],
            "limitations": deepcopy(profile.get("limitations", [])), "unknowns": unknowns,
            "sources": deepcopy(profile.get("sources", [])), "date_query": offering["date_query"],
            "observation_interval": deepcopy(offering.get("observation_interval")), "release_year": release_year,
            "enabled": True, "stale": False, "origin": "user", "query_fingerprint": query["id"]}


def _query(plan, value):
    area = find(value["areas"], plan["area_id"], "Участок")
    interval = find(value["intervals"], plan["interval_id"], "Интервал") if plan.get("interval_id") else None
    start, end = (interval["start"], interval["end"]) if interval else ("", "")
    if plan.get("release_year"):
        start, end = f"{plan['release_year']}-01-01", f"{plan['release_year']}-12-31"
    query = normalize_search({"product": plan["product"], "bbox": ",".join(map(str, area["bbox"])),
                              "region": json.dumps(area["geometry"]), "start": start, "end": end})
    return query, deepcopy(area), deepcopy(interval)


def _run(plan, value):
    if plan.get("stale") or not plan.get("enabled", True) or any(row.get("blocking") for row in plan.get("unknowns", [])):
        fail("Уточните устаревшие или неизвестные условия поиска перед запуском.", 409, "stale_proposal")
    query, area, interval = _query(plan, value)
    return {"id": uid("run"), "plan_id": plan["id"], "plan_name": plan["name"], "query": query,
            "profile_id": plan["profile_id"], "profile_version": plan["profile_version"], "role": plan["role"],
            "date_query": plan["date_query"], "observation_interval": plan.get("observation_interval"),
            "area": area, "interval": interval, "started_at": now(), "checked_at": None,
            "status": "running", "items": [], "next": None, "pages": 0, "limited": False,
            "error": None, "knowledge_version": KNOWLEDGE["version"]}


def _search(session, body, services, value, source):
    name, args = body["command"], body.get("args", {})
    revision = body["revision"]
    if name == "search.run":
        identifiers = args.get("plan_ids")
        if not isinstance(identifiers, list) or not 1 <= len(identifiers) <= 6 or len(set(identifiers)) != len(identifiers):
            fail("Запускайте от одного до шести конкретных поисков за раз.")
        runs = [_run(find(value["plans"], key, "План поиска"), value) for key in identifiers]
    elif name == "search.retry":
        previous = find(value["runs"], args.get("run_id"), "Выполнение")
        if previous["query"]["product"] not in PRODUCTS:
            fail("Продукт отключён для новых операций.")
        runs = [{**deepcopy(previous), "id": uid("run"), "started_at": now(), "checked_at": None,
                 "status": "running", "items": [], "next": None, "pages": 0, "limited": False, "error": None}]
    else:
        previous = find(value["runs"], args.get("run_id"), "Выполнение")
        if previous["status"] == "running":
            fail("Это выполнение ещё работает.", 409, "revision_conflict")
        if not previous.get("next") or len(previous["items"]) >= LIMITS["items_per_run"]:
            fail("Для этой выдачи нет доступной следующей страницы.")
        if previous["query"]["product"] not in PRODUCTS:
            fail("Продукт отключён для новых операций.")
        previous["status"] = "running"
        runs = [deepcopy(previous)]
    if name != "search.more":
        if len(value["runs"]) + len(runs) > LIMITS["runs"]:
            fail("Сохранено 24 выполнения. Удалите неиспользуемое выполнение.", 429, "limit_exceeded")
        value["runs"].extend(runs)
    started = _persist(session, revision, value)
    def fetch(run):
        params = search_params(run["query"])
        if name == "search.more":
            params["token"] = run["next"]
        try:
            return run["id"], services["search"](params), None
        except Exception as error:
            # Provider errors can contain expiring signed URLs. Persist safe text only.
            return run["id"], None, {"code": "source_error", "message": "Источник не ответил. Повторите эту часть поиска.",
                                       "type": type(error).__name__}
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(fetch, runs))
    with storage.database() as db:
        latest = load(session["id"], db)
        if latest.get("guided_reset_generation", 0) != started.get("guided_reset_generation", 0):
            # A reset creates a new task. Even an otherwise harmless revision
            # increment from old provider I/O would invalidate its fresh drafts.
            return _response(latest, name, source, {"run_ids": [], "cancelled": True})
        current = read(latest)
        for identifier, result, error in results:
            target = next((row for row in current["runs"] if row["id"] == identifier), None)
            if target is None:
                continue  # Explicit reset/removal while provider was running.
            target["checked_at"] = now()
            target["error"] = error
            if error:
                target["status"] = "partial" if target["items"] else "error"
            else:
                items = target["items"] + result.get("items", [])
                target["items"] = list({row["id"]: row for row in items}.values())[:LIMITS["items_per_run"]]
                target["next"] = result.get("next")
                target["reason"] = result.get("reason")
                target["limited"] = len(target["items"]) >= LIMITS["items_per_run"] and bool(target["next"])
                target["pages"] += 1
                target["status"] = "ready" if target["items"] else "empty"
        latest = _persist(latest, latest["workspace_revision"], current, db)
    ids = [row["id"] for row in runs]
    return _response(latest, name, source, {"run_ids": ids}, [("search_started", {"run_ids": ids,
                     "plan_ids": [row.get("plan_id") for row in runs]}), ("search_updated", {"run_ids": ids,
                     "statuses": {row["id"]: row["status"] for row in read(latest)["runs"] if row["id"] in ids}})])


def _file_count(value):
    return sum(len(row.get("files", [])) for row in value["selections"])


def command(session, body, services, *, _context_proposal=None):
    if not isinstance(body, dict) or not isinstance(body.get("command"), str) or not isinstance(body.get("args", {}), dict):
        fail("Некорректная команда подбора.")
    name, args = body["command"], body.get("args", {})
    if name in ("context.proposal.apply", "context.proposal.refresh"):
        if set(args) != {"id"} or not isinstance(args["id"], str):
            fail("Укажите только id показанного предложения.")
        import assistant_tools
        return assistant_tools.apply_context_proposal(session, args["id"], body.get("revision"), services,
                                                      refresh=name == "context.proposal.refresh")
    source = body.get("source", "ui")
    if source not in ("ui", "assistant", "legacy"):
        fail("Неизвестный источник команды.")
    value = read(session)
    if name not in READ_ONLY:
        check_revision(session, body.get("revision"))
    result, events = {}, []
    if name == "state.read":
        return _response(session, name, source)
    if name.startswith("search.") and name in ("search.run", "search.more", "search.retry"):
        return _search(session, body, services, value, source)
    if name in ("scene.detail", "scene.focus", "scene.select"):
        run = find(value["runs"], args.get("run_id"), "Выполнение")
        item = next((row for row in run["items"] if row["id"] == args.get("item_id")), None)
        if item is None:
            fail("Наблюдение отсутствует в сохранённой выдаче.", 404, "not_found")
        if name == "scene.focus":
            return _response(session, name, source, events=[("scene_focused", {"run_id": run["id"], "item_id": item["id"]})])
        if run["query"]["product"] not in PRODUCTS:
            fail("Продукт отключён для новых операций.")
        if name == "scene.detail":
            detail = services["detail"]({"product": run["query"]["product"], "id": item["id"]})
            return _response(session, name, source, {"detail": detail, "run_id": run["id"], "item_id": item["id"]})
        existing = next((row for row in value["selections"] if (row["run_id"], row["item_id"], row["profile_id"], row["profile_version"])
                         == (run["id"], item["id"], run["profile_id"], run["profile_version"])), None)
        if existing:
            return _response(session, name, source, {"id": existing["id"], "already_selected": True})
        import planning
        detail = services["detail"]({"product": run["query"]["product"], "id": item["id"]})
        expanded = planning.expand_scene(run["query"]["product"], run["profile_id"], detail, version=run["profile_version"])
        if not expanded["complete"]:
            fail("Не хватает обязательных ресурсов профиля.", 422, "missing_assets", missing=expanded.get("missing", []))
        if _file_count(value) + len(expanded["files"]) > LIMITS["files"]:
            fail("В подборе допускается до 64 конкретных файлов, включая маски.", 429, "limit_exceeded")
        selection = {"id": uid("selection"), "run_id": run["id"], "item_id": item["id"],
                     **{key: deepcopy(run.get(key)) for key in ("plan_id", "plan_name", "query", "area", "interval", "profile_id", "profile_version",
                        "knowledge_version", "date_query", "observation_interval")},
                     **{key: item.get(key) for key in ("date", "start_date", "end_date", "cloud", "overlap_percent")},
                     "product": run["query"]["product"], "role": text(args.get("role") or run.get("role") or "Материал", 200),
                     "files": expanded["files"], "warnings": expanded.get("warnings", []), "selected_at": now(),
                     "source": detail.get("source"), "quality": "not_checked"}
        value["selections"].append(selection)
        value["package_stale"] = bool(value.get("package_id"))
        result = {"id": selection["id"]}
        events = [("selection_changed", {"added_ids": [selection["id"]], "removed_ids": [], "file_count": _file_count(value)})]
    elif name == "area.show":
        area = find(value["areas"], args.get("id"), "Участок")
        return _response(session, name, source, events=[("area_shown", {"area_id": area["id"]})])
    elif name == "context.update":
        goal = text(args.get("goal"), 4000, empty=True)
        changed = value["goal"] != goal
        value["goal"] = goal
        if changed:
            _stale(value)
        events = [("context_changed", {"area_ids": [], "interval_ids": [], "goal_changed": changed, "semantic_changed": changed})]
    elif name in ("area.upsert", "interval.upsert"):
        bucket, field = ("areas", "area") if name == "area.upsert" else ("intervals", "interval")
        raw = args.get(field)
        if not isinstance(raw, dict):
            fail("Укажите поля записи.")
        if field == "area":
            row = clean_area(raw, session)
        else:
            identifier = raw.get("id") or uid("interval")
            if not isinstance(identifier, str) or not IDENTIFIER.fullmatch(identifier):
                fail("Некорректный id интервала.")
            try:
                start, end = date.fromisoformat(raw["start"]).isoformat(), date.fromisoformat(raw["end"]).isoformat()
            except (KeyError, TypeError, ValueError):
                fail("Укажите корректные границы интервала.")
            if start > end:
                fail("Проверьте порядок дат.")
            row = {"id": identifier, "name": text(raw.get("name")), "start": start, "end": end}
        previous = _put(value, bucket, row)
        semantic = previous is None or any(previous.get(key) != row.get(key) for key in (("geometry",) if field == "area" else ("start", "end")))
        if semantic:
            _stale(value, field + "_id", row["id"])
        result = {"id": row["id"]}
        events = [("context_changed", {"area_ids": [row["id"]] if field == "area" else [],
                     "interval_ids": [row["id"]] if field == "interval" else [], "goal_changed": False, "semantic_changed": semantic})]
    elif name in ("area.remove", "interval.remove"):
        bucket, field = ("areas", "area") if name == "area.remove" else ("intervals", "interval")
        row = find(value[bucket], args.get("id"))
        value[bucket].remove(row)
        _stale(value, field + "_id", row["id"])
        events = [("context_changed", {"area_ids": [row["id"]] if field == "area" else [],
                     "interval_ids": [row["id"]] if field == "interval" else [], "goal_changed": False, "semantic_changed": True})]
    elif name == "step.set":
        if args.get("step") not in ("context", "plan", "results", "delivery"):
            fail("Неизвестный такт.")
        value["step"] = args["step"]
        events = [("step_changed", {"step": value["step"]})]
    elif name == "plan.propose":
        import planning
        proposal = planning.recommend(value, **{key: args[key] for key in ("intent", "area_ids", "interval_ids", "products") if key in args})
        proposal.update(id=uid("proposal"), base_revision=body["revision"] + 1, created_at=now())
        proposal.setdefault("changes", [{"plans": deepcopy(proposal.get("plans", []))}])
        value["proposals"] = [proposal]
        result = {"proposal": proposal}
        events = [("plan_changed", {"plan_ids": [], "proposal_id": proposal["id"], "stale_plan_ids": []})]
    elif name == "proposal.apply":
        proposal = find(value["proposals"], args.get("id"), "Предложение")
        if proposal["base_revision"] != body["revision"]:
            fail("Условия изменились после предложения. Получите актуальный план.", 409, "stale_proposal")
        if any(row.get("blocking") for row in proposal.get("unknowns", [])):
            fail("Сначала уточните неизвестные условия предложения.", 422, "invalid_arguments", unknowns=proposal["unknowns"])
        plans = [clean_plan(row, value) for row in proposal.get("plans", [])]
        for plan in plans:
            plan["origin"] = proposal.get("origin", "rules")
        if len(plans) > LIMITS["plans"]:
            fail("В плане допускается до 24 поисков.", 429, "limit_exceeded")
        value["plans"] = plans
        value["proposals"] = []
        result = {"plan_ids": [row["id"] for row in plans]}
        events = [("plan_changed", {"plan_ids": result["plan_ids"], "stale_plan_ids": []})]
    elif name == "plan.upsert":
        incoming = args.get("plan")
        row = clean_plan(incoming, value)
        if isinstance(incoming, dict) and set(incoming) == {"id", "name"}:
            # A label edit must not revalidate scientific conditions, clear
            # stale/unknown flags, or reorder the already accepted plan.
            value["plans"] = [row if existing["id"] == row["id"] else existing for existing in value["plans"]]
        else:
            _put(value, "plans", row)
        result = {"id": row["id"]}
        events = [("plan_changed", {"plan_ids": [row["id"]], "stale_plan_ids": [row["id"]] if row.get("stale") else []})]
    elif name == "plan.remove":
        row = find(value["plans"], args.get("id"), "План")
        value["plans"].remove(row)
        events = [("plan_changed", {"plan_ids": [row["id"]], "stale_plan_ids": []})]
    elif name == "run.remove":
        row = find(value["runs"], args.get("id"), "Выполнение")
        if any(s["run_id"] == row["id"] for s in value["selections"]):
            fail("Выполнение содержит выбранные материалы; сначала уберите выбор.")
        value["runs"].remove(row)
        if row.get("profile_id") == "legacy-files":
            value["pending_legacy_run_removal"] = [row["id"]]
        events = [("search_updated", {"run_ids": [row["id"]], "statuses": {row["id"]: "removed"}})]
    elif name == "scene.remove":
        row = find(value["selections"], args.get("id"), "Выбор")
        value["selections"].remove(row)
        if row.get("profile_id") == "legacy-files":
            value["pending_legacy_removal"] = [row["id"]]
        value["package_stale"] = bool(value.get("package_id"))
        events = [("selection_changed", {"added_ids": [], "removed_ids": [row["id"]], "file_count": _file_count(value)})]
    elif name.startswith("package."):
        import package_service
        if name == "package.status":
            return _response(session, name, source, {"package": package_service.status(session, args)})
        if name == "package.estimate":
            estimate = package_service.estimate(session, value, args, services)
            value["estimate"] = estimate
            result = {"estimate": estimate}
            events = [("package_estimated", {key: estimate.get(key) for key in ("mode", "known_source_bytes", "unknown_source_count", "can_prepare")})]
        elif name in ("package.prepare", "package.retry"):
            with storage.database() as db:
                latest = load(session["id"], db)
                check_revision(latest, body.get("revision"))
                value = read(latest)
                if name == "package.prepare":
                    result = package_service.prepare(latest, value, args, {**services, "db": db})
                else:
                    result = package_service.retry(latest, args, {**services, "db": db})
                value["package_id"] = result.get("package_id") or result.get("id")
                snapshot = db.execute("SELECT manifest FROM preparation_jobs WHERE id=%s AND session_id=%s",
                                      (value["package_id"], latest["id"])).fetchone()
                if not snapshot:
                    fail("Пакет не найден.", 404, "not_found")
                snapshot_ids = {row["id"] for row in snapshot["manifest"].get("selections", [])}
                value["package_stale"] = snapshot_ids != {row["id"] for row in value["selections"]}
                saved = _persist(latest, body["revision"], value, db)
            return _response(saved, name, source, result, [("package_updated", {"package_id": value["package_id"], "status": result.get("status", "queued"), "stale": value["package_stale"]})])
        else:
            fail("Неизвестная команда пакета.")
    else:
        fail("Неизвестная команда подбора.")
    if _context_proposal is not None:
        record_context_proposal(session, value, **_context_proposal)
    saved = _persist(session, body.get("revision"), value)
    return _response(saved, name, source, result, events)
