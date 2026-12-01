"""Bounded streaming I/O shared by original and format-specific preparation."""

import hashlib
import time
from pathlib import Path
from urllib.request import Request, urlopen

from preparation_errors import PreparationError


def check_limits(limits, *, path=None, bytes_written=0):
    if time.monotonic() > limits["deadline"]:
        raise PreparationError("timeout", "Истёк лимит времени подготовки.", True)
    if bytes_written > limits["max_output_bytes"]:
        raise PreparationError("disk_limit", "Превышен лимит временных файлов.")
    if path and Path(path).exists() and Path(path).stat().st_size > limits["max_output_bytes"]:
        raise PreparationError("disk_limit", "Превышен лимит временных файлов.")


def checksum(path):
    digest = hashlib.sha256()
    with Path(path).open("rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def download_source(resource, destination, limits):
    """Stream a server-resolved source to disk; never allocate a whole file.

    Plain paths are supported for trusted worker fixtures. HTTP endpoints are
    resolved/allowlisted by the worker, never provided by a client command.
    """
    destination = Path(destination)
    destination.parent.mkdir(parents=True, exist_ok=True)
    href = resource["href"]
    source_limit = min(limits["max_source_bytes"], limits["max_output_bytes"])
    expected_length = None
    try:
        if str(href).startswith(("https://", "http://")):
            stream = urlopen(Request(href, headers={"Accept-Encoding": "identity"}),
                             timeout=max(1, min(30, limits["deadline"] - time.monotonic())))
            length = stream.headers.get("Content-Length", "")
            if stream.status != 200:
                stream.close()
                raise PreparationError("incomplete_source", "Поставщик не вернул полный исходный файл.", True)
            expected_length = int(length) if length.isdecimal() else None
            if length.isdecimal() and int(length) > source_limit:
                stream.close()
                raise PreparationError("source_limit", "Исходный файл превышает лимит загрузки.")
        else:
            stream = Path(href).open("rb")
        total = 0
        with stream, destination.open("wb") as target:
            while True:
                check_limits(limits)
                read = getattr(stream, "read1", stream.read)
                chunk = read(min(1024 * 1024, source_limit - total + 1))
                if not chunk:
                    break
                total += len(chunk)
                if total > source_limit:
                    raise PreparationError("source_limit", "Исходный файл превышает лимит загрузки.")
                target.write(chunk)
        if expected_length is not None and total != expected_length:
            raise PreparationError("incomplete_source", "Поставщик передал неполный исходный файл.", True)
        if total == 0:
            raise PreparationError("empty_source", "Поставщик вернул пустой исходный файл.", True)
        return total
    except PreparationError:
        destination.unlink(missing_ok=True)
        raise
    except (OSError, ValueError):
        destination.unlink(missing_ok=True)
        raise PreparationError("source_error", "Не удалось получить исходный файл у поставщика.", True) from None


def prepare_original(resource, destination, limits):
    size = download_source(resource, destination, limits)
    return {"status": "ready", "path": str(destination), "bytes": size,
            "sha256": checksum(destination), "metadata": {"operation": "original", "handler": "original",
            "handler_version": "1", "unchanged_source_bytes": True,
            "profile_interpretation": resource.get("profile_interpretation", {}),
            "source_asset_metadata": resource.get("source_asset_metadata", {})}, "warnings": []}
