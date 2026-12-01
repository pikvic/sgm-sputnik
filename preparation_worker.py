"""Single-resource-at-a-time PostgreSQL worker. Run separately from Gunicorn."""

from copy import deepcopy
from datetime import timedelta
import json
from pathlib import Path
import shutil
import threading
import time
import zipfile
import argparse

from psycopg.types.json import Jsonb

import settings as cfg
import storage
from preparation_errors import PreparationError
from preparation_handlers import prepare_resource, handler_version
from preparation_io import checksum
from package_service import job_directory, now


def disk_bytes(root):
    return sum(path.stat().st_size for path in Path(root).rglob("*") if path.is_file()) if Path(root).exists() else 0


def alive():
    root = Path(cfg.PREPARATION_DIR)
    root.mkdir(parents=True, exist_ok=True)
    (root / ".worker-heartbeat").touch()


def cleanup():
    with storage.database() as db:
        rows = db.execute("UPDATE preparation_jobs SET status='expired',job_revision=job_revision+1,lease_until=NULL "
                          "WHERE expires<=now() AND status<>'expired' RETURNING id").fetchall()
    for row in rows:
        directory = job_directory(row["id"])
        # job_directory checks the resolved absolute path is a child of root.
        if directory.exists():
            shutil.rmtree(directory)


def claim():
    with storage.database() as db:
        row = db.execute("SELECT * FROM preparation_jobs WHERE expires>now() AND "
                         "(status='queued' OR (status='running' AND lease_until<now())) ORDER BY created "
                         "FOR UPDATE SKIP LOCKED LIMIT 1").fetchone()
        if not row:
            return None
        result = deepcopy(row["result"] or {})
        recoveries = result.get("recovery_attempts", 0) + 1
        if recoveries > 3:
            db.execute("UPDATE preparation_jobs SET status='error',error=%s,job_revision=job_revision+1 WHERE id=%s",
                       ("Исполнитель неоднократно прервался. Можно повторить пакет явно.", row["id"]))
            return None
        result["recovery_attempts"] = recoveries
        return db.execute("UPDATE preparation_jobs SET status='running',result=%s,job_revision=job_revision+1,lease_until=%s "
                          "WHERE id=%s RETURNING *", (Jsonb(result), now()+timedelta(seconds=cfg.PREPARATION_TIMEOUT_SECONDS+60), row["id"])).fetchone()


def _save(identifier, result, status="running", error=None):
    with storage.database() as db:
        db.execute("UPDATE preparation_jobs SET result=%s,status=%s,error=%s,job_revision=job_revision+1,lease_until=%s "
                   "WHERE id=%s AND expires>now() AND status<>'expired'",
                   (Jsonb(result), status, error, now()+timedelta(seconds=cfg.PREPARATION_TIMEOUT_SECONDS+60) if status == "running" else None, identifier))


def _resolve(resource):
    # This repeats product/collection and SO2 filtering in the actual app path.
    import app
    item, _ = app.item_for({"product": resource["product"], "id": resource["item_id"]})
    if item.get("collection") != resource["collection"]:
        raise PreparationError("source_mismatch", "Сцена больше не соответствует выбранной коллекции.")
    asset = item.get("assets", {}).get(resource["asset"])
    if not isinstance(asset, dict) or not app.downloadable(asset):
        raise PreparationError("missing_asset", "Выбранный исходный ресурс недоступен.")
    return {**resource, "href": app.sign_asset(asset["href"]),
            "source_asset_metadata": {k: asset[k] for k in ("raster:bands", "eo:bands", "classification:classes", "classification:bitfields") if k in asset}}


def _extension(resource):
    if resource["handler"] == "s5p_netcdf" or "netcdf" in (resource.get("media") or "").lower():
        return ".nc"
    if resource["operation"] == "crop" or "tiff" in (resource.get("media") or "").lower():
        return ".tif"
    return ".bin"


def process_job(job, *, resolver=None, handler=None):
    resolver = resolver or _resolve
    handler = handler or prepare_resource
    root = job_directory(job["id"])
    root.mkdir(parents=True, exist_ok=True)
    data_directory = root / "data"
    data_directory.mkdir(exist_ok=True)
    (root / "package.zip").unlink(missing_ok=True)
    manifest = job["manifest"]
    result = deepcopy(job["result"] or {})
    parts = result.setdefault("parts", {})
    deadline = time.monotonic() + manifest["limits"]["timeout_seconds"]
    stop = threading.Event()
    def heartbeat():
        while not stop.wait(10):
            try:
                alive()
                with storage.database() as db:
                    db.execute("UPDATE preparation_jobs SET lease_until=%s WHERE id=%s AND status='running' AND expires>now()",
                               (now()+timedelta(seconds=cfg.PREPARATION_TIMEOUT_SECONDS+60), job["id"]))
            except Exception:
                pass  # The bounded I/O still stops at its deadline; lease recovery remains possible.
    thread = threading.Thread(target=heartbeat, daemon=True)
    thread.start()
    try:
        for resource in manifest["resources"]:
            key = resource["key"]
            part = parts.setdefault(key, {"status": "queued", "attempts": 0})
            destination = data_directory / (key + _extension(resource))
            recorded_version=resource.get("handler_version")
            if recorded_version is None and resource.get("handler") == "s5p_netcdf":
                recorded_version="1"  # unchanged legacy NetCDF recipe remains valid
            if resource["operation"] == "crop" and recorded_version != handler_version(resource.get("handler")):
                part.update(status="error",error={"code":"obsolete_recipe","message":"Версия пространственной подготовки устарела. Создайте новый пакет; старые части не переиспользуются.","retryable":False})
                _save(job["id"],result)
                continue
            if part["status"] == "ready" and destination.is_file() and checksum(destination) == part.get("sha256"):
                continue
            if part["status"] == "empty":
                continue
            part.update(status="running", attempts=part.get("attempts", 0)+1)
            _save(job["id"], result)
            try:
                if now() >= job["expires"]:
                    raise PreparationError("expired", "Срок хранения пакета истёк.")
                if time.monotonic() > deadline:
                    raise PreparationError("timeout", "Истёк лимит времени подготовки.", True)
                remaining = min(manifest["limits"]["max_job_bytes"] - disk_bytes(root),
                                cfg.PREPARATION_MAX_TOTAL_BYTES - disk_bytes(cfg.PREPARATION_DIR))
                if remaining <= 65536:
                    raise PreparationError("disk_limit", "Достигнут лимит временного хранилища.")
                limits = {"max_source_bytes": manifest["limits"]["max_source_bytes"], "max_output_bytes": remaining,
                          "max_pixels": manifest["limits"]["max_pixels"], "max_memory_bytes": manifest["limits"]["max_memory_bytes"],
                          "deadline": deadline}
                prepared = handler(resolver(resource), destination, limits)
                part.update({k: v for k, v in prepared.items() if k != "path"})
                if prepared["status"] == "ready":
                    if not destination.is_file() or checksum(destination) != prepared["sha256"]:
                        raise PreparationError("invalid_output", "Исполнитель не подтвердил подготовленный файл.")
                    part["filename"] = "data/" + destination.name
                part.pop("error", None)
            except PreparationError as error:
                destination.unlink(missing_ok=True)
                part.update(status="error", error={"code": error.code, "message": error.message, "retryable": error.retryable})
            except Exception:
                destination.unlink(missing_ok=True)
                part.update(status="error", error={"code": "preparation_error", "message": "Подготовка этого ресурса завершилась ошибкой.", "retryable": True})
            _save(job["id"], result)
        ready = [part for part in parts.values() if part["status"] == "ready"]
        failures = [part for part in parts.values() if part["status"] != "ready"]
        status = "partial" if ready and failures else "ready" if ready else "error"
        if ready:
            passport = {**manifest, "package_id": job["id"], "status": status, "prepared_at": now().isoformat(),
                        "parts": parts, "note": "Пространственная выборка не подтверждает качество пикселей или научную достаточность."}
            temporary_archive = root / "package.tmp"
            with zipfile.ZipFile(temporary_archive, "w", compression=zipfile.ZIP_STORED, allowZip64=True) as archive:
                encoded = json.dumps(passport, ensure_ascii=False, indent=2, allow_nan=False).encode("utf-8")
                def check_archive(extra=0):
                    if time.monotonic() > deadline:
                        raise PreparationError("timeout", "Истёк лимит времени подготовки архива.", True)
                    if disk_bytes(root)+extra+65536 > manifest["limits"]["max_job_bytes"] or disk_bytes(cfg.PREPARATION_DIR)+extra+65536 > cfg.PREPARATION_MAX_TOTAL_BYTES:
                        raise PreparationError("disk_limit", "Архив превышает лимит временного хранилища.")
                def write_entry(file, name):
                    with file.open("rb") as source, archive.open(name,"w",force_zip64=True) as target:
                        for chunk in iter(lambda:source.read(1024*1024),b""):
                            check_archive(len(chunk))
                            target.write(chunk)
                check_archive(len(encoded))
                archive.writestr("manifest.json", encoded)
                for part in ready:
                    file = root / part["filename"]
                    write_entry(file, part["filename"])
                    for suffix in (".msk", ".aux.xml"):
                        auxiliary = Path(str(file)+suffix)
                        if auxiliary.is_file():
                            write_entry(auxiliary, part["filename"]+suffix)
                    check_archive()
            temporary_archive.replace(root / "package.zip")
            result.update(sha256=checksum(root / "package.zip"), bytes=(root / "package.zip").stat().st_size)
        _save(job["id"], result, status, "Область не содержит допустимых пикселей или все части завершились ошибкой." if status == "error" else None)
        return status
    except Exception:
        (root / "package.tmp").unlink(missing_ok=True)
        _save(job["id"], result, "error", "Не удалось завершить архив в пределах ограничений.")
        return "error"
    finally:
        stop.set()
        thread.join(timeout=1)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--once", action="store_true", help="Process at most one available job")
    args = parser.parse_args()
    storage.initialize()
    while True:
        alive()
        cleanup()
        job = claim()
        if job:
            process_job(job)
        if args.once:
            break
        if not job:
            time.sleep(2)


if __name__ == "__main__":
    main()
