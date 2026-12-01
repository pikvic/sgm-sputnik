"""Saved search evidence and material selection, independent of a conversation."""

from datetime import datetime, timezone
from copy import deepcopy
from psycopg.types.json import Jsonb

import storage
from knowledge_store import KNOWLEDGE
from search_query import ApiError, normalize_search, search_params

MAX_RUNS = 24
MAX_ITEMS = 200
MAX_MATERIALS = 64


def export_materials(session):
    value = state(session)["workspace"]
    if not value.get("materials"):
        raise ApiError(400, "Сначала выберите материалы.")
    return {"exported_at": datetime.now(timezone.utc).isoformat(),
            "knowledge_version": KNOWLEDGE["version"],
            "goal": (session.get("catalog_context") or {}).get("goal", ""),
            "materials": value["materials"], "search_roles": state(session)["search_roles"],
            "decision": value.get("decision"),
            "note": "Качество пикселей, скачивание и научная пригодность не подтверждены сервисом."}


def state(session):
    value = deepcopy(session.get("catalog_workspace") or {"runs": [], "materials": []})
    selected = {row["query_id"] for row in value.get("materials", [])}
    roles = []
    for query in (session.get("catalog_context") or {}).get("searches", []):
        query_id = None
        try:
            query_id = normalize_search(search_params(query))["id"]
        except (ValueError, KeyError, TypeError):
            pass
        roles.append({"id": query.get("id"), "query_id": query_id,
                      "has_selected_files": query_id in selected,
                      "role": query.get("product_reason") or "Поиск"})
    return {"workspace": value, "revision": session.get("catalog_revision", 0), "search_roles": roles,
            "reset_generation": session.get("catalog_reset_generation", 0)}


def check_revision(session, revision):
    if type(revision) is not int or revision != session.get("catalog_revision", 0):
        raise ApiError(409, "Каталог изменился в другой вкладке. Обновите состояние.", "revision_conflict")


def save(session, body, value):
    revision = body.get("revision")
    check_revision(session, revision)
    with storage.database() as db:
        row = db.execute(
            "UPDATE sessions SET catalog_workspace=%s,catalog_revision=catalog_revision+1 "
            "WHERE id=%s AND catalog_revision=%s AND expires>now() RETURNING *",
            (Jsonb(value), session["id"], revision),
        ).fetchone()
    if not row:
        raise ApiError(409, "Подбор изменился в другой вкладке. Обновите состояние.")
    return state(row)


def reset(session, body):
    """Clear only the catalogue, even while the independent assistant is busy."""
    check_revision(session, body.get("revision"))
    with storage.database() as db:
        row = db.execute(
            """UPDATE sessions SET catalog_workspace='{}',catalog_context='{}',
            catalog_revision=catalog_revision+1,catalog_reset_generation=catalog_reset_generation+1
            WHERE id=%s AND catalog_revision=%s AND expires>now() RETURNING *""",
            (session["id"], body["revision"]),
        ).fetchone()
    if not row:
        raise ApiError(409, "Каталог изменился в другой вкладке. Обновите состояние.", "revision_conflict")
    return {**state(row), "context": {}}


def run_search(session, body, search):
    import guided
    check_revision(session, body.get("revision"))
    params = body.get("params", {})
    if not isinstance(params, dict):
        raise ApiError(400, "Некорректные параметры поиска.")
    query = normalize_search(params)
    value = state(session)["workspace"]
    runs = value.setdefault("runs", [])
    previous = next((row for row in reversed(runs) if row["query"]["id"] == query["id"]), None)
    token = params.get("token")
    if token and (not previous or token != previous.get("next")):
        raise ApiError(400, "Страница не относится к сохранённому поиску.")
    if token and len(previous["items"]) >= MAX_ITEMS:
        raise ApiError(400, "Сохранены 200 записей этого поиска. Уточните область или период.")
    if not token and len(runs) >= MAX_RUNS:
        raise ApiError(429, "В каталоге сохранены 24 выполнения. Начните новый поиск после сброса каталога.", "limit_exceeded")
    result = search(params)
    items = (previous["items"] if token else []) + result["items"]
    # Deduplicate pagination without silently claiming exhaustive coverage.
    items = list({item["id"]: item for item in items}.values())
    checked_at = datetime.now(timezone.utc).isoformat()
    identifier = guided.legacy_run_id(previous) if token else guided.uid("legacy_run")
    run = {"id": identifier, "query": query, "items": items[:MAX_ITEMS], "next": result.get("next"),
           "checked_at": checked_at, "reason": result.get("reason"),
           "started_at": previous.get("started_at") or previous.get("checked_at") if token else checked_at,
           "pages": previous.get("pages", 1) + 1 if token else 1,
           "knowledge_version": KNOWLEDGE["version"],
           "limited": len(items) >= MAX_ITEMS and bool(result.get("next"))}
    value["runs"] = [row for row in runs if not token or guided.legacy_run_id(row) != identifier] + [run]
    value["active_id"] = query["id"]
    value["active_run_id"] = identifier
    value.pop("decision", None)
    saved = save(session, body, value)
    return {**saved, "result": {**result, "query": query, "checked_at": checked_at,
                                "limited": run["limited"]}}


def select_material(session, body, get_detail):
    check_revision(session, body.get("revision"))
    value = state(session)["workspace"]
    runs = value.get("runs", [])
    materials = value.setdefault("materials", [])
    key = (body.get("query_id"), body.get("item_id"), body.get("asset"))
    existing = next((row for row in materials if (row["query_id"], row["item_id"], row["asset"]) == key), None)
    if body.get("remove") is True:
        if existing:
            materials.remove(existing)
        value.pop("decision", None)
        return save(session, body, value)
    requested_run = body.get("run_id") or (value.get("active_run_id") if value.get("active_id") == body.get("query_id") else None)
    run = next((row for row in reversed(runs) if row["query"]["id"] == body.get("query_id")
                and (not requested_run or row.get("id") == requested_run)), None)
    item = next((row for row in run["items"] if row["id"] == body.get("item_id")), None) if run else None
    if not item:
        raise ApiError(400, "Наблюдение отсутствует в сохранённой выдаче.")
    asset = body.get("asset")
    if not isinstance(asset, str) or not 1 <= len(asset) <= 120:
        raise ApiError(400, "Выберите файл наблюдения.")
    key = (run["query"]["id"], item["id"], asset)
    existing = next((row for row in materials if (row["query_id"], row["item_id"], row["asset"]) == key), None)
    if not existing:
        import guided
        if len(materials) >= MAX_MATERIALS:
            raise ApiError(400, "В каталоге уже 64 файла.")
        details = get_detail({"product": run["query"]["product"], "id": item["id"]})
        file = next((row for row in details["files"] if row["key"] == asset), None)
        if not file:
            raise ApiError(400, "Поставщик не подтвердил этот файл.")
        role = body.get("role", "Материал")
        if not isinstance(role, str) or not 1 <= len(role.strip()) <= 80:
            raise ApiError(400, "Укажите роль материала длиной до 80 символов.")
        materials.append({"query_id": key[0], "item_id": key[1], "asset": asset,
                          "run_id": guided.legacy_run_id(run),
                          "query": run["query"], "role": role.strip(),
                          "date": item.get("date"), "checked_at": run["checked_at"],
                          "start_date": item.get("start_date"), "end_date": item.get("end_date"),
                          "source": details["source"], "file": file,
                          "knowledge_version": run.get("knowledge_version"),
                          "metadata_checked_at": datetime.now(timezone.utc).isoformat(),
                          "requires_login": details.get("requires_login", False),
                          "quality": "not_checked", "download": "not_confirmed"})
    value.pop("decision", None)
    return save(session, body, value)


def evidence(session, context):
    """Read exactly the stored conditions and records, never browser-supplied scenes."""
    from search_query import search_params
    query = normalize_search(search_params(context))
    run = next((row for row in state(session)["workspace"].get("runs", [])
                if row["query"]["id"] == query["id"]), None)
    if not run:
        return None
    return {"items": run["items"], "next": run.get("next"),
            "query": run["query"], "checked_at": run["checked_at"], "limited": run.get("limited", False)}
