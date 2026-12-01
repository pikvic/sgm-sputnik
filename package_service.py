"""Immutable package manifests, estimates and PostgreSQL queue API.

HTTP operations never download image bytes or run a preparation handler.
"""

from copy import deepcopy
from datetime import datetime, timedelta, timezone
import hashlib
import json
from pathlib import Path
import re
import secrets
from urllib.parse import urlsplit, urlunsplit

from psycopg.types.json import Jsonb

import settings as cfg
import storage
from knowledge_store import KNOWLEDGE
from catalog import PRODUCTS
from search_query import ApiError
from preparation_handlers import accepted_profiles, handler_version

JOB_ID = re.compile(r"pkg_[a-f0-9]{32}")


def now():
    return datetime.now(timezone.utc)


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()).hexdigest()


def job_directory(identifier):
    if not isinstance(identifier, str) or not JOB_ID.fullmatch(identifier):
        raise ApiError(404, "Пакет не найден.")
    root = Path(cfg.PREPARATION_DIR).resolve()
    target = (root / identifier).resolve()
    if not target.is_relative_to(root) or target == root:
        raise ApiError(404, "Пакет не найден.")
    return target


def _mode(args):
    mode = args.get("mode", "crop")
    if mode not in ("crop", "original"):
        raise ApiError(400, "Выберите обрезку или исходные файлы.")
    return mode


def _source_url(value):
    parts = urlsplit(value or "")
    return urlunsplit((parts.scheme, parts.netloc, parts.path, "", ""))


def build_manifest(session, state, args):
    mode = _mode(args)
    selections = state.get("selections", [])
    if not selections:
        raise ApiError(400, "Сначала выберите снимки.")
    if sum(len(s.get("files", [])) for s in selections) > 64:
        raise ApiError(429, "В пакет допускается до 64 конкретных файлов.")
    accepted = accepted_profiles()
    resources, groups = {}, {}
    for selection in selections:
        product = selection.get("product")
        if product not in PRODUCTS:
            raise ApiError(422, "Исторический отключённый продукт нельзя включить в новую подготовку.")
        query = selection["query"]
        if query.get("provider", "mpc") != "mpc" or query.get("collection") != PRODUCTS[product]["collection"]:
            raise ApiError(400, "Происхождение выбранного материала не соответствует активному продукту.")
        handler = accepted.get(product) if mode == "crop" else "original"
        version = handler_version(handler)
        group_key = selection.get("run_id") or selection.get("plan_id") or selection["id"]
        group = groups.setdefault(group_key, {"run_id": selection.get("run_id"), "name": selection.get("plan_name") or "Поиск",
                   "product": product, "selections": [], "resource_keys": []})
        group["selections"].append(selection["id"])
        for file in selection.get("files", []):
            source_key = digest(["mpc", query["collection"], selection["item_id"], file["asset"]])
            geometry = (selection.get("area") or {}).get("geometry") or query.get("geometry")
            key = digest([source_key, "original"] if mode == "original" else [source_key, "crop", geometry, version])
            provenance = {"selection_id": selection["id"], "run_id": selection.get("run_id"), "plan_id": selection.get("plan_id"),
                          "plan_name": selection.get("plan_name"), "area": deepcopy(selection.get("area")),
                          "profile_id": selection.get("profile_id"), "profile_version": selection.get("profile_version"),
                          "role": selection.get("role")}
            if key not in resources:
                resources[key] = {"key": key, "source_key": source_key, "product": product, "provider": "mpc",
                    "collection": query["collection"], "item_id": selection["item_id"], "asset": file["asset"],
                    "profile_id": selection.get("profile_id"), "profile_version": selection.get("profile_version"),
                    "operation": mode, "geometry": deepcopy(geometry), "crs": "EPSG:4326", "handler": handler,
                    "handler_version": version,
                    "media": file.get("media"), "title": file.get("title") or file["asset"],
                    "semantic": file.get("semantic"), "source_bytes": file.get("size"),
                    "profile_interpretation": {k: deepcopy(file[k]) for k in ("units", "scale", "offset", "band_indices", "dtype", "resolution", "mask", "conditions") if k in file},
                    "size_basis": file.get("size_basis", "unknown"), "checked_at": file.get("checked_at") or selection.get("selected_at"),
                    "source_url": _source_url(selection.get("source")), "provenance": [],
                    "supported": mode == "original" or bool(handler)}
            resources[key]["provenance"].append(provenance)
            if key not in group["resource_keys"]:
                group["resource_keys"].append(key)
    expires = min(session["expires"], now() + timedelta(hours=cfg.PREPARATION_TTL_HOURS))
    # Selections have no signed URLs. Their snapshots explain old conditions.
    return {"schema_version": 1, "knowledge_version": KNOWLEDGE["version"], "created_at": now().isoformat(),
            "selection_revision": state["revision"], "goal": state.get("goal", ""), "mode": mode,
            "selections": deepcopy(selections), "groups": list(groups.values()), "resources": list(resources.values()),
            "limits": {"max_source_bytes": cfg.PREPARATION_MAX_SOURCE_BYTES, "max_job_bytes": cfg.PREPARATION_MAX_JOB_BYTES,
                       "max_pixels": cfg.PREPARATION_MAX_PIXELS, "max_memory_bytes": cfg.PREPARATION_MAX_MEMORY_MB * 1024**2,
                       "timeout_seconds": cfg.PREPARATION_TIMEOUT_SECONDS}, "expires": expires.isoformat()}


def estimate(session, state, args, services):
    manifest = build_manifest(session, state, args)
    checked_at = now().isoformat()
    resolved = {}
    previous_sizes = {r["source_key"]: r for r in (state.get("estimate") or {}).get("resources", [])}
    needed = {}
    for resource in manifest["resources"]:
        needed.setdefault((resource["product"],resource["item_id"]),set()).add(resource["asset"])
    # Metadata/HEAD only. Original bytes are read exclusively by the worker.
    for resource in manifest["resources"]:
        if type(resource.get("source_bytes")) is int:
            continue
        previous = previous_sizes.get(resource["source_key"])
        if previous and type(previous.get("source_bytes")) is int:
            resource.update({k:previous.get(k) for k in ("source_bytes","size_basis","checked_at")})
            continue
        if previous and previous.get("size_attempted_at"):
            try:
                recent = now()-datetime.fromisoformat(previous["size_attempted_at"]) < timedelta(seconds=60)
            except ValueError:
                recent = False
            if recent:
                resource["size_attempted_at"] = previous["size_attempted_at"]
                continue
        identity = (resource["product"], resource["item_id"])
        if identity not in resolved and len(resolved)<2 and services.get("item") and services.get("sizes"):
            try:
                item, _ = services["item"]({"product": identity[0], "id": identity[1]})
                item={**item,"assets":{k:v for k,v in item.get("assets",{}).items() if k in needed[identity]}}
                sizes = services["sizes"](item)
                resolved[identity] = sizes.get("sizes", sizes) if isinstance(sizes, dict) else {}
            except (OSError, ValueError, KeyError):
                resolved[identity] = {}
        size = resolved.get(identity, {}).get(resource["asset"])
        if identity in resolved:
            resource["size_attempted_at"] = checked_at
        if type(size) is int and size >= 0:
            resource.update(source_bytes=size, size_basis="head", checked_at=checked_at)
    resources = manifest["resources"]
    def unique_sources(rows):
        unique = {}
        for resource in rows:
            previous = unique.get(resource["source_key"])
            if previous is None or type(previous.get("source_bytes")) is not int:
                unique[resource["source_key"]] = resource
        return list(unique.values())
    sources = unique_sources(resources)
    known = sum(r["source_bytes"] for r in sources if type(r.get("source_bytes")) is int)
    unknown = sum(type(r.get("source_bytes")) is not int for r in sources)
    warnings = []
    unsupported = [r for r in resources if not r["supported"]]
    too_large = any(type(r.get("source_bytes")) is int and r["source_bytes"] > cfg.PREPARATION_MAX_SOURCE_BYTES
                    and (manifest["mode"] == "original" or r.get("handler") == "s5p_netcdf") for r in resources)
    if unsupported:
        warnings.append("Некоторые профили не поддерживают обрезку; выберите исходные файлы или исключите эти снимки.")
    if too_large:
        warnings.append("Некоторые исходники превышают лимит загрузки исполнителя.")
    if unknown:
        warnings.append("Не все размеры известны. За одно уточнение проверяются до двух сцен и только выбранные ресурсы; повторное уточнение продолжит проверку. Во время загрузки действуют точные ограничения байтов.")
    warnings.append("COG читается ограниченными HTTP-диапазонами по исходной сетке. Для NetCDF и оригиналов нужна временная загрузка файла; переданный объём не равен размеру обрезки.")
    for group in manifest["groups"]:
        group_resources = unique_sources([r for r in resources if r["key"] in group["resource_keys"]])
        group["known_source_bytes"] = sum(r["source_bytes"] for r in group_resources if type(r.get("source_bytes")) is int)
        group["unknown_source_count"] = sum(type(r.get("source_bytes")) is not int for r in group_resources)
    return {"mode": manifest["mode"], "groups": manifest["groups"], "resources": resources,
            "selection_ids": [s["id"] for s in state["selections"]],
            "known_source_bytes": known, "unknown_source_count": unknown, "estimated_output_bytes": None,
            "estimate_basis": "source: STAC/HEAD; cropped output unknown until grid is read; ZIP compression unknown",
            "checked_at": checked_at, "warnings": warnings, "can_prepare": not unsupported and not too_large,
            "limits": manifest["limits"]}


def prepare(session, state, args, services):
    db = services["db"]
    manifest = build_manifest(session, state, args)
    if any(not r["supported"] for r in manifest["resources"]):
        raise ApiError(422, "Обрезка части выбранных профилей пока не поддержана. Выберите исходные файлы.")
    if any(type(r.get("source_bytes")) is int and r["source_bytes"] > cfg.PREPARATION_MAX_SOURCE_BYTES
           and (manifest["mode"] == "original" or r.get("handler") == "s5p_netcdf") for r in manifest["resources"]):
        raise ApiError(422, "Исходник превышает лимит загрузки исполнителя.")
    active = db.execute("SELECT count(*) AS n FROM preparation_jobs WHERE session_id=%s AND status IN ('queued','running') AND expires>now()",
                        (session["id"],)).fetchone()["n"]
    if active >= cfg.PREPARATION_MAX_JOBS:
        raise ApiError(429, "Достигнут лимит одновременно подготавливаемых пакетов.")
    identifier = "pkg_" + secrets.token_hex(16)
    result = {"parts": {r["key"]: {"status": "queued", "attempts": 0} for r in manifest["resources"]}, "recovery_attempts": 0}
    db.execute("INSERT INTO preparation_jobs(id,session_id,created,expires,status,job_revision,manifest,result) VALUES(%s,%s,now(),%s,'queued',0,%s,%s)",
               (identifier, session["id"], manifest["expires"], Jsonb(manifest), Jsonb(result)))
    return {"package_id": identifier, "status": "queued", "expires": manifest["expires"]}


def _owned(session, args, db):
    identifier = args.get("id") or args.get("package_id")
    job_directory(identifier)
    row = db.execute("SELECT * FROM preparation_jobs WHERE id=%s AND session_id=%s", (identifier, session["id"])).fetchone()
    if not row:
        raise ApiError(404, "Пакет не найден.")
    if row["expires"] <= now() or row["status"] == "expired":
        raise ApiError(410, "Срок хранения пакета истёк.")
    return row


def obsolete_cog_recipe(manifest):
    # COG1 used projected polygon chords for a geographic boundary and is not
    # safe to present as an accepted scientific subset. Original1/NetCDF1 did
    # not have that defect. Project this warning without rewriting history.
    return any(resource.get("operation") == "crop" and resource.get("handler") == "cog"
               and resource.get("handler_version") != handler_version("cog")
               for resource in manifest.get("resources", []))


OBSOLETE_MESSAGE = "Этот пакет создан предыдущей версией обрезки с ошибкой пространственной маски. Подготовьте новый пакет. История и файлы сохранены до срока хранения."


def public_job(row):
    result = deepcopy(row["result"] or {})
    value = {"id": row["id"], "status": row["status"], "job_revision": row["job_revision"],
             "created_at": row["created"].isoformat(), "expires": row["expires"].isoformat(),
             "mode": row["manifest"].get("mode"), "selection_revision": row["manifest"].get("selection_revision"),
             "selection_ids": [s["id"] for s in row["manifest"].get("selections", [])],
             "groups": row["manifest"].get("groups", []), "parts": result.get("parts", {}), "error": row.get("error")}
    if obsolete_cog_recipe(row["manifest"]):
        value.update(status="error",error_code="obsolete_recipe",error=OBSOLETE_MESSAGE)
        return value
    archive = job_directory(row["id"]) / "package.zip"
    if row["status"] in ("ready", "partial") and archive.is_file():
        value.update(download_url="/api/guided/package/download?id=" + row["id"],
                     bytes=archive.stat().st_size, sha256=result.get("sha256"))
    return value


def status(session, args):
    with storage.database() as db:
        return public_job(_owned(session, args, db))


def retry(session, args, services):
    db = services["db"]
    row = _owned(session, args, db)
    if obsolete_cog_recipe(row["manifest"]):
        raise ApiError(409,OBSOLETE_MESSAGE,code="obsolete_recipe")
    if row["status"] not in ("partial", "error"):
        raise ApiError(409, "Повтор доступен после завершения с ошибками.")
    active = db.execute("SELECT count(*) AS n FROM preparation_jobs WHERE session_id=%s AND status IN ('queued','running') AND expires>now()",
                        (session["id"],)).fetchone()["n"]
    if active >= cfg.PREPARATION_MAX_JOBS:
        raise ApiError(429, "Достигнут лимит одновременно подготавливаемых пакетов.")
    result = deepcopy(row["result"] or {})
    if not any(part["status"] not in ("ready", "empty") for part in result.get("parts", {}).values()):
        raise ApiError(409, "Нет неудавшихся частей для повтора. Пустое пересечение требует других условий поиска.")
    for part in result.get("parts", {}).values():
        if part["status"] not in ("ready", "empty"):
            part.update(status="queued", error=None)
    result["recovery_attempts"] = 0
    result.pop("sha256", None)
    db.execute("UPDATE preparation_jobs SET status='queued',result=%s,job_revision=job_revision+1,lease_until=NULL,error=NULL WHERE id=%s",
               (Jsonb(result), row["id"]))
    return {"package_id": row["id"], "status": "queued"}


def download(session, args):
    with storage.database() as db:
        row = _owned(session, args, db)
    if obsolete_cog_recipe(row["manifest"]):
        raise ApiError(409,OBSOLETE_MESSAGE,code="obsolete_recipe")
    if row["status"] not in ("ready", "partial"):
        raise ApiError(409, "Пакет ещё не подготовлен.")
    archive = job_directory(row["id"]) / "package.zip"
    if not archive.is_file():
        raise ApiError(410, "Подготовленный файл больше недоступен.")
    return archive, "sputnik-" + row["id"] + ".zip"
