"""Public NASA CMR-STAC metadata for SRTM; raster access needs Earthdata Login.

The February 2000 mission interval belongs to the DEM, independently of the
optical slot's requested dates. HTTP I/O is injected by the application.
"""

import math
import re
from urllib.parse import parse_qs, quote, urlencode, urlsplit


STAC = "https://cmr.earthdata.nasa.gov/stac/LPCLOUD"
COLLECTION = "SRTMGL3_003"
PROVIDER = "nasa-cmr"
LIMIT = 20
_TILE = r"[NS](?:[0-8][0-9]|90)[EW](?:0[0-9]{2}|1[0-7][0-9]|180)"
_ID = re.compile(rf"{_TILE}\.SRTMGL3\.hgt\Z")
_CURSOR = re.compile(r"[A-Za-z0-9+/=_-]{1,4096}\Z")
_DATA_PATH = re.compile(
    rf"/lp-prod-protected/SRTMGL3\.003/({_TILE})\.SRTMGL3\.hgt/\1\.SRTMGL3\.hgt\.zip\Z"
)
_PREVIEW_PATH = re.compile(
    rf"/lp-prod-public/SRTMGL3\.003/({_TILE})\.SRTMGL3\.hgt/\1\.SRTMGL3\.jpg\.2\.jpg\Z"
)


class SourceError(ValueError):
    """An input or provider-format error, translated by the HTTP application."""

    def __init__(self, status, message):
        self.status = status
        super().__init__(message)


def _parts(href):
    if not isinstance(href, str) or any(ord(char) <= 32 for char in href):
        return None
    try:
        parts = urlsplit(href)
    except ValueError:
        return None
    if parts.scheme != "https" or parts.fragment or "\\" in href:
        return None
    return parts


def supported_asset_url(href):
    """Only the observed NASA HTTPS SRTM data and browse URLs are accepted."""
    parts = _parts(href)
    return bool(
        parts and parts.netloc == "data.lpdaac.earthdatacloud.nasa.gov"
        and not parts.query
        and (_DATA_PATH.fullmatch(parts.path) or _PREVIEW_PATH.fullmatch(parts.path))
    )


def downloadable(asset):
    """Recognize the protected HGT ZIP, never a JPEG, HTML or S3 alternative."""
    if not isinstance(asset, dict) or not supported_asset_url(asset.get("href")):
        return False
    return bool(
        "data" in (asset.get("roles") or [])
        and _DATA_PATH.fullmatch(urlsplit(asset["href"]).path)
    )


def _bbox(raw):
    try:
        values = [float(value) for value in raw.split(",")]
        west, south, east, north = values
    except (ValueError, AttributeError, TypeError) as error:
        raise SourceError(400, "Укажите четыре координаты области поиска SRTM.") from error
    if not (
        all(math.isfinite(value) for value in values)
        and -180 <= west <= 180 and -180 <= east <= 180
        and -90 <= south < north <= 90 and west != east
    ):
        raise SourceError(400, "Проверьте границы области поиска SRTM.")
    if west > east:
        raise SourceError(400, "Для SRTM разделите область по линии перемены дат.")
    return ",".join(map(str, values))


def _cursor(raw, status=400):
    if not isinstance(raw, str) or not _CURSOR.fullmatch(raw):
        raise SourceError(status, "Некорректный маркер следующей страницы NASA.")
    return raw


def _next_cursor(payload):
    for link in payload.get("links", []):
        if not isinstance(link, dict) or link.get("rel") != "next":
            continue
        parts = _parts(link.get("href"))
        if not (
            parts and parts.netloc == "cmr.earthdata.nasa.gov"
            and parts.path == "/stac/LPCLOUD/search"
            and link.get("method", "GET") == "GET"
        ):
            raise SourceError(502, "NASA вернула неподдерживаемую ссылку следующей страницы.")
        query = parse_qs(parts.query, keep_blank_values=True)
        if (
            query.get("collections") != [COLLECTION]
            or len(query.get("cursor", [])) != 1
        ):
            raise SourceError(502, "NASA вернула неожиданный маркер следующей страницы.")
        return _cursor(query["cursor"][0], 502)
    return None


def _validate_item(item, expected_id=None):
    if not isinstance(item, dict):
        raise SourceError(502, "NASA вернула неожиданный формат записи SRTM.")
    identifier = item.get("id")
    if (
        not isinstance(identifier, str) or not _ID.fullmatch(identifier)
        or item.get("collection") != COLLECTION
        or (expected_id is not None and identifier != expected_id)
        or not isinstance(item.get("properties", {}), dict)
        or not isinstance(item.get("assets", {}), dict)
    ):
        raise SourceError(502, "NASA вернула запись другого продукта или неверный идентификатор.")
    return item


def _summary(item):
    item = _validate_item(item)
    props = item.get("properties", {})
    return {
        "id": item["id"],
        "platform": props.get("platform") or "SRTM",
        "date": props.get("datetime") or props.get("start_datetime"),
        "start_date": props.get("start_datetime"),
        "end_date": props.get("end_datetime"),
        "cloud": None,
        "bbox": item.get("bbox"),
        "geometry": item.get("geometry"),
        "assets": [key for key, asset in item.get("assets", {}).items() if downloadable(asset)],
        "polarizations": None,
        "orbit": None,
        "provider": PROVIDER,
        "collection": COLLECTION,
        "requires_login": True,
    }


def search(params, read_json):
    """Search static DEM tiles; only an opaque cursor crosses the UI boundary."""
    query = {"collections": COLLECTION, "bbox": _bbox(params.get("bbox", "")), "limit": LIMIT}
    if params.get("token"):
        query["cursor"] = _cursor(params["token"])
    payload = read_json(f"{STAC}/search?{urlencode(query)}")
    if not isinstance(payload, dict) or not isinstance(payload.get("features"), list):
        raise SourceError(502, "NASA вернула неожиданный формат результатов поиска.")
    items = [_summary(item) for item in payload["features"]]
    # CMR can emit next even on its final, short page. An empty page ends it.
    token = _next_cursor(payload) if items else None
    return {"items": items, "next": token}


def item_for(params, read_json):
    identifier = params.get("id", "")
    if not isinstance(identifier, str) or not _ID.fullmatch(identifier):
        raise SourceError(400, "Некорректный идентификатор плитки SRTM.")
    url = f"{STAC}/collections/{COLLECTION}/items/{quote(identifier, safe='')}"
    return _validate_item(read_json(url, item_lookup=True), identifier), url
