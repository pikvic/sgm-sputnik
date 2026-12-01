"""Shared search validation and geodesic geometry, independent of HTTP and AI."""

import hashlib
import json
import math
from datetime import date

from pyproj import Geod
from shapely import make_valid
from shapely.affinity import translate
from shapely.geometry import Polygon, box
from shapely.geometry.polygon import orient
from shapely.ops import unary_union

from catalog import PRODUCTS

GEOD = Geod(ellps="WGS84")


def normalize_search(params):
    """Canonical conditions used by forms, workspace snapshots and AI evidence."""
    product = product_for(params)
    bbox = list(map(float, bbox_for(params.get("bbox", "")).split(",")))
    geometry = rectangle(bbox)
    if params.get("region"):
        raw = params["region"]
        if not isinstance(raw, str) or len(raw) > 16000:
            raise ApiError(400, "Слишком сложная область поиска.")
        try:
            geometry = clean_geometry(json.loads(raw))
        except (ValueError, TypeError, KeyError) as error:
            raise ApiError(400, "Некорректный полигон области поиска.") from error
    interval = search_dates(params, product)
    query = {
        "product": params["product"], "provider": product.get("provider", "mpc"),
        "collection": product["collection"], "bbox": bbox,
        "filters": product.get("filter", {}),
        "geometry": geometry, "start": date.fromisoformat(params["start"]).isoformat() if product["start"] else "",
        "end": date.fromisoformat(params["end"]).isoformat() if product["start"] else "",
    }
    encoded = json.dumps(query, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    query["id"] = hashlib.sha256(encoded.encode()).hexdigest()[:24]
    query["outside_archive"] = interval == ""
    return query


def search_params(query):
    result = {"product": query["product"], "bbox": ",".join(map(str, query["bbox"])),
              "start": query.get("start", ""), "end": query.get("end", "")}
    if query.get("geometry"):
        result["region"] = json.dumps(query["geometry"], separators=(",", ":"))
    return result

class ApiError(ValueError):
    def __init__(self, status, message, code=None, details=None):
        self.status = status
        self.code = code
        self.details = details or {}
        super().__init__(message)


def product_for(params):
    identifier = params.get("product")
    product = PRODUCTS.get(identifier) if isinstance(identifier, str) else None
    if product is None:
        raise ApiError(400, "Выберите продукт из каталога.")
    return product


def bbox_for(raw):
    if not isinstance(raw, str):
        raise ApiError(400, "Укажите четыре координаты области поиска.")
    try:
        west, south, east, north = map(float, raw.split(","))
    except (ValueError, TypeError) as error:
        raise ApiError(400, "Укажите четыре координаты области поиска.") from error
    if not (
        all(math.isfinite(value) for value in (west, south, east, north))
        and -180 <= west <= 180 and -180 <= east <= 180
        and -90 <= south < north <= 90 and west != east
        and not (west == 180 and east == -180)
    ):
        raise ApiError(400, "Проверьте границы области поиска и порядок координат.")
    return ",".join(map(str, (west, south, east, north)))


def search_dates(params, product):
    if product["start"] is None:
        return None
    try:
        start, end = (date.fromisoformat(params.get(key, "")) for key in ("start", "end"))
    except (ValueError, TypeError) as error:
        raise ApiError(400, "Укажите начало и конец периода.") from error
    if start > end:
        raise ApiError(400, "Дата окончания должна быть не раньше даты начала.")
    if (product.get("end") and start.isoformat() > product["end"]) or end.isoformat() < product["start"]:
        return ""
    return f"{start}T00:00:00Z/{end}T23:59:59.999Z"


def rectangle(bbox):
    west, south, east, north = bbox
    if east < west:
        east += 360
    return {"type": "Polygon", "coordinates": [[[west, south], [east, south], [east, north], [west, north], [west, south]]]}


def clean_geometry(value):
    from shapely.geometry import shape
    if not isinstance(value, dict) or value.get("type") != "Polygon":
        raise ValueError("Некорректный полигон области поиска.")
    rings = value.get("coordinates")
    if not isinstance(rings, list) or len(rings) != 1 or not isinstance(rings[0], list) or not 4 <= len(rings[0]) <= 150:
        raise ValueError("Слишком сложный полигон области поиска.")
    for point in rings[0]:
        if not isinstance(point, list) or len(point) != 2 or any(type(v) not in (int, float) or not math.isfinite(v) for v in point) or not -540 <= point[0] <= 540 or not -90 <= point[1] <= 90:
            raise ValueError("Некорректные координаты полигона.")
    geometry = shape(value)
    if rings[0][0] != rings[0][-1] or not geometry.is_valid or geometry.is_empty or not geometry.area:
        raise ValueError("Некорректные границы полигона.")
    return value


def circle(point, radius):
    lon, lat = point
    if GEOD.inv(lon, lat, lon, 90 if lat >= 0 else -90)[2] <= radius * 1000:
        raise ValueError("Круг охватывает полюс. Задайте область прямоугольником на карте.")
    ring = []
    for angle in range(0, 361, 5):
        x, y, _ = GEOD.fwd(lon, lat, angle, radius * 1000)
        x += round((lon - x) / 360) * 360
        ring.append([round(x, 6), round(y, 6)])
    west, east = min(p[0] for p in ring), max(p[0] for p in ring)
    # STAC bbox uses wrapped longitudes; GeoJSON remains continuous for display.
    wrap = lambda x: (x + 180) % 360 - 180
    bbox = [wrap(west), min(p[1] for p in ring), wrap(east), max(p[1] for p in ring)]
    return bbox, {"type": "Polygon", "coordinates": [ring]}


def area(geometry):
    if geometry.is_empty:
        return 0
    if geometry.geom_type == "Polygon":
        return abs(GEOD.geometry_area_perimeter(orient(geometry, sign=1))[0])
    if hasattr(geometry, "geoms"):
        return sum(area(part) for part in geometry.geoms)
    return 0


def unwrapped_ring(ring):
    points = []
    previous = ring[0][0]
    for raw in ring:
        lon, lat = raw[:2]
        lon += round((previous - lon) / 360) * 360
        points.append((lon, lat))
        previous = lon
    return points


def overlap(geometry, bbox, region_geometry=None):
    """Polygon intersection in lon/lat, with geodesic areas and dateline copies."""
    west, south, east, north = bbox
    if east < west:
        east += 360
    # Subdivision avoids treating a wide rectangle as a short geodesic wrap.
    cuts = [west] + [lon for lon in range(-180, 541, 60) if west < lon < east] + [east]
    region = unary_union([box(left, south, right, north) for left, right in zip(cuts, cuts[1:])])
    if region_geometry:
        rings = region_geometry["coordinates"]
        region = make_valid(Polygon(unwrapped_ring(rings[0]), [unwrapped_ring(ring) for ring in rings[1:]]))
        region = translate(region, xoff=round(((west + east) / 2 - region.centroid.x) / 360) * 360)
    if not geometry or geometry.get("type") not in ("Polygon", "MultiPolygon"):
        return None
    polygons = [geometry["coordinates"]] if geometry["type"] == "Polygon" else geometry["coordinates"]
    candidates = []
    for rings in polygons:
        outer = unwrapped_ring(rings[0])
        holes = [unwrapped_ring(ring) for ring in rings[1:]]
        poly = make_valid(Polygon(outer, holes))
        center_shift = round(((west + east) / 2 - poly.centroid.x) / 360) * 360
        for shift in (center_shift - 360, center_shift, center_shift + 360):
            candidates.append(translate(poly, xoff=shift))
    intersection = make_valid(unary_union(candidates)).intersection(region)
    # Use strips for geodesic area of AOIs larger than a hemisphere.
    total = sum(area(region.intersection(box(left, south, right, north))) for left, right in zip(cuts, cuts[1:]))
    parts = sum(area(intersection.intersection(box(left, south, right, north))) for left, right in zip(cuts, cuts[1:]))
    return round(min(100, max(0, parts / total * 100)), 2) if total else 0
