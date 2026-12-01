"""Deterministic material planning shared by forms and assistant tools.

Editorial suitability, provider availability, and preparation acceptance are
different facts. Nothing here calls a model, provider, or database.
"""

from copy import deepcopy
from datetime import date
import re

from knowledge_store import STORE, PRODUCTS
from search_query import ApiError


DEFAULT_PROFILES = {
    "sentinel-2": "surface", "landsat": "surface", "aster": "spectral",
    "copernicus-dem": "terrain", "alos-dem": "terrain", "usgs-3dep": "terrain",
    "sentinel-1": "radar", "sentinel-5p-so2": "so2", "esa-worldcover": "cover",
    "jrc-gsw": "water", "modis-lst": "thermal",
}
INTENTS = {
    "surface": ("sentinel-2", "surface"), "vegetation": ("sentinel-2", "vegetation"),
    "spectral": ("sentinel-2", "spectral"), "terrain": ("copernicus-dem", "terrain"),
    "radar": ("sentinel-1", "radar"), "so2": ("sentinel-5p-so2", "so2"),
    "cover": ("esa-worldcover", "cover"), "water": ("jrc-gsw", "water"),
    "thermal": ("modis-lst", "thermal"), "thermal-night": ("modis-lst", "thermal-night"),
}


def _active(product):
    if not isinstance(product, str) or product not in PRODUCTS:
        raise ApiError(400, "Неизвестный или отключённый продукт.")
    return PRODUCTS[product]


def get_profile(product, profile_id=None, version=None):
    """Return an independent executable profile plus the shared knowledge rules."""
    _active(product)
    profile_id = DEFAULT_PROFILES[product] if profile_id in (None, "default") else profile_id
    found = next((p for p in STORE.material_profiles(product)
                  if p["id"] == profile_id and (version is None or str(version) == p["version"])), None)
    if not found:
        raise ApiError(422, "Этот профиль материалов не поддержан для выбранного продукта.")
    knowledge = STORE._profile(STORE.active_products[product])
    found["limitations"] = list(dict.fromkeys(found["limitations"] + knowledge["limits"] + knowledge["selection_checks"]))
    found["sources"] = knowledge["sources"]
    found["knowledge_version"] = STORE.version
    found["date_query"] = knowledge["offering"]["date_query"]
    found["observation_interval"] = knowledge["offering"].get("observation_interval")
    return deepcopy(found)


def capabilities(product):
    _active(product)
    # 05 owns this registry and does not import planning from its handler module.
    # Acceptance is not inferred from a TIFF suffix or a provider collection.
    try:
        from preparation_handlers import accepted_profiles
    except ImportError:
        accepted = {}
    else:
        accepted = accepted_profiles()
    handler = accepted.get(product)
    if isinstance(handler, dict):
        handler = handler.get("handler")
    if handler not in ("cog", "s5p_netcdf"):
        handler = None
    return {
        "search": True, "preview": "none" if product == "sentinel-5p-so2" else "scene_dependent",
        "original": True, "crop": "supported" if handler else "not_implemented",
        "crop_handler": handler,
        "limitations": ["Просмотр и получение зависят от фактических ресурсов сцены."] +
                        ([] if handler else ["Числовая подготовка этого профиля ещё не принята; доступен оригинал."]),
    }


def profiles_for(product):
    _active(product)
    return [get_profile(product, p["id"], p["version"]) for p in STORE.material_profiles(product)]


def validate_plan(product, area, interval=None, *, release_year=None):
    """Authoritative context checks for manual plan commands as well as proposals."""
    _active(product)
    offering = STORE.get_offering(product)
    unknowns = []
    if product == "usgs-3dep" and not _us_candidate(area):
        unknowns.append(_unknown("outside_3dep_region", "3DEP не предлагается для этого участка вне регионального покрытия США."))
    # A WorldCover release is a complete annual temporal choice on its own.
    # Observation/composite products still require a named query interval.
    if offering["date_query"] != "none" and product != "esa-worldcover":
        if not interval:
            unknowns.append(_unknown("interval_required", "Для этого продукта нужен именованный интервал."))
        elif interval["end"] < offering["start"] or offering["end"] and interval["start"] > offering["end"]:
            unknowns.append(_unknown("outside_archive", "Интервал вне подключённого архива; измените условия явно."))
    if product == "esa-worldcover" and (type(release_year) is not int or release_year not in (2020, 2021)):
        unknowns.append(_unknown("release_year_required", "Выберите доступный год карты WorldCover: 2020 или 2021."))
    return unknowns


def expand_scene(product, profile_id, detail, *, version=None):
    """Resolve required semantic resources only against server scene metadata.

    ASTER band indices describe channels inside a physical asset; the physical
    file is included once and retains all its bands. NetCDF internals are checked
    by the dedicated handler, never claimed to have been opened here.
    """
    profile = get_profile(product, profile_id, version)
    if not isinstance(detail, dict) or not isinstance(detail.get("files"), list):
        raise ApiError(400, "Нет проверенного состава файлов сцены.")
    collection = detail.get("metadata", {}).get("collection")
    if collection is not None and collection != PRODUCTS[product]["collection"]:
        raise ApiError(400, "Сцена относится к другой коллекции.")
    available = {row.get("key"): row for row in detail["files"] if isinstance(row, dict) and isinstance(row.get("key"), str)}
    result, missing, warnings = {}, [], []
    for requirement, required in [(r, True) for r in profile["required"]] + [(r, False) for r in profile["optional"]]:
        key = next((key for key in requirement["asset_keys"] if key in available), None)
        if key is None:
            message = {"semantic": requirement["semantic"], "asset_keys": requirement["asset_keys"]}
            if required:
                missing.append(message)
            else:
                warnings.append("Не предоставлен дополнительный ресурс: " + requirement["semantic"])
            continue
        source = available[key]
        bands = source.get("raster_bands") or source.get("raster:bands") or source.get("bands")
        if isinstance(bands, list) and requirement["band_indices"] and max(requirement["band_indices"]) > len(bands):
            missing.append({"semantic": requirement["semantic"], "asset_keys": [key], "reason": "missing_internal_band"})
            continue
        if not isinstance(bands, list) and len(requirement["band_indices"]) > 1:
            warnings.append("Число внутренних каналов " + key + " проверяется при чтении файла.")
        media = source.get("media")
        if media and ((product == "sentinel-5p-so2" and "netcdf" not in media.lower()) or
                      (product != "sentinel-5p-so2" and not any(t in media.lower() for t in ("tiff", "geotiff")))):
            missing.append({"semantic": requirement["semantic"], "asset_keys": [key], "reason": "unexpected_format"})
            continue
        size = source.get("size")
        size = size if type(size) is int and size >= 0 else None
        basis = source.get("size_basis") if source.get("size_basis") in ("stac", "head") else ("stac" if size is not None else "unknown")
        if key in result:
            result[key]["semantic"] += ", " + requirement["semantic"]
            result[key]["band_indices"] = sorted(set(result[key]["band_indices"] + requirement["band_indices"]))
            continue
        result[key] = {
            "asset": key, "title": source.get("title") or key, "media": media,
            "semantic": requirement["semantic"], "band_indices": requirement["band_indices"],
            "size": size, "size_basis": basis, "checked_at": source.get("checked_at"),
            "resolution": requirement.get("resolution"), "dtype": requirement.get("dtype"),
            "units": requirement.get("units"), "mask": requirement["mask"],
            "conditions": requirement["conditions"], "required": required,
            **{name: requirement[name] for name in ("scale", "offset") if name in requirement},
        }
    if product == "sentinel-5p-so2":
        warnings.append("Наличие переменных SO₂, QA и геолокации проверяет обработчик NetCDF; профиль не означает пройденную проверку качества.")
    return {"complete": not missing, "files": list(result.values()), "missing": missing,
            "warnings": warnings, "profile": profile}


def _unknown(code, question, blocking=True):
    return {"code": code, "question": question, "blocking": blocking}


def _selected(rows, requested, kind):
    if not isinstance(rows, list) or not all(isinstance(row, dict) and isinstance(row.get("id"), str) for row in rows):
        raise ApiError(400, "Некорректный список " + kind + ".")
    if requested is None:
        return rows
    if not isinstance(requested, list) or any(not isinstance(key, str) for key in requested):
        raise ApiError(400, "Некорректные идентификаторы " + kind + ".")
    indexed = {row["id"]: row for row in rows}
    if any(key not in indexed for key in requested):
        raise ApiError(400, "Неизвестный идентификатор " + kind + ".")
    return [indexed[key] for key in dict.fromkeys(requested)]


def _infer(goal):
    value = goal.lower()
    if re.search(r"insar|инсар|интерферометр|подсч[её]т.*запас|расч[её]т.*индекс|вычисл.*индекс|мозаик", value):
        return [], [_unknown("unsupported_method", "Этот метод требует внешней обработки. Уточните, какие исходные наблюдения нужно подобрать.")]
    found = []
    for intent, pattern in (
        ("so2", r"so[₂2]|диоксид.*сер|сернист|двуокис.*сер"),
        ("thermal", r"температур|теплов|геотерм|термаль"),
        ("cover", r"worldcover|карт[ауы].*покров|категори.*покров|класс.*покров"),
        ("water", r"jrc|встречаемост.*вод|историческ.*вод|сводк.*вод"),
        ("radar", r"радар|радиолокац|sar|поляризац"),
        ("terrain", r"рельеф|высот|dem|dsm|3dep|alos|линеамент"),
        ("vegetation", r"раститель|озелен|лесн.*покров"),
        ("spectral", r"спектрал|swir|гидротерм|измен[её]нн.*пород"),
        ("surface", r"поверхност|карьер|отвал|осмотр|видим.*измен|снимк.*сравн|сравн.*снимк"),
    ):
        if re.search(pattern, value):
            found.append(intent)
    if "thermal" in found and re.search(r"ночн", value):
        found[found.index("thermal")] = "thermal-night"
    if "surface" in found and any(i in found for i in ("vegetation", "spectral", "cover", "water", "thermal", "thermal-night")):
        found.remove("surface")
    if not found:
        return [], [_unknown("task_unclear", "Какие признаки нужны: видимая поверхность, растительность, рельеф, покров, вода, температура или SO₂?")]
    return found, []


def _pairs(context, areas, intervals, unknowns):
    if len(areas) == 1:
        return [(areas[0], interval) for interval in intervals]
    if len(intervals) == 1:
        return [(area, intervals[0]) for area in areas]
    # Existing explicit links are reusable. Names and list order do not imply
    # a before/after relationship or a cartesian product.
    a = {row["id"]: row for row in areas}; t = {row["id"]: row for row in intervals}
    links = list(dict.fromkeys((p.get("area_id"), p.get("interval_id")) for p in context.get("plans", [])
                              if p.get("area_id") in a and p.get("interval_id") in t))
    if links:
        return [(a[area_id], t[interval_id]) for area_id, interval_id in links]
    if areas and intervals:
        unknowns.append(_unknown("pairing_required", "Укажите связи участков и интервалов в именованных поисках; все комбинации автоматически не создаются."))
    return []


def _us_candidate(area):
    bbox = area.get("bbox")
    if not isinstance(bbox, list) or len(bbox) != 4:
        return False
    w, s, e, n = bbox
    # A regional plausibility check, not an availability or political-boundary
    # assertion. Actual coverage remains the result of STAC search.
    return any(w >= x0 and e <= x1 and s >= y0 and n <= y1 for x0,y0,x1,y1 in
               [(-125,24,-66,50), (-180,50,-129,72), (-161,18,-154,23), (-68,17,-64,19)])


def recommend(context, *, intent=None, area_ids=None, interval_ids=None, products=None):
    if not isinstance(context, dict):
        raise ApiError(400, "Некорректный контекст подбора.")
    goal = context.get("goal", "")
    if not isinstance(goal, str) or len(goal) > 4000:
        raise ApiError(400, "Некорректная цель подбора.")
    areas = _selected(context.get("areas", []), area_ids, "участков")
    intervals = _selected(context.get("intervals", []), interval_ids, "интервалов")
    for interval in intervals:
        try:
            start, end = date.fromisoformat(interval["start"]), date.fromisoformat(interval["end"])
            if start > end:
                raise ValueError()
        except (KeyError, TypeError, ValueError) as error:
            raise ApiError(400, "Проверьте границы именованного интервала.") from error
    if intent is not None:
        if not isinstance(intent, str) or intent not in INTENTS:
            return {"origin":"rules", "summary":"Метод требует уточнения.", "plans":[],
                    "unknowns":[_unknown("unsupported_method", "Выберите поддержанную цель подбора исходных материалов.")], "limitations":[]}
        intents, unknowns = [intent], []
    else:
        intents, unknowns = _infer(goal)
    explicit = products is not None
    if explicit:
        if not isinstance(products, list) or not products or len(products) > 11:
            raise ApiError(400, "Укажите непустой список продуктов.")
        for product in products:
            _active(product)
        products = list(dict.fromkeys(products))
        # A known non-optical product already specifies the material, even if
        # the free-text task is too general for inference.
        if not intents and all(DEFAULT_PROFILES[p] not in ("surface", "spectral") for p in products):
            unknowns = []
    if not areas:
        unknowns.append(_unknown("area_required", "Добавьте участок с проверенными координатами."))
    requested = []
    if explicit:
        for product in products:
            available = {p["id"] for p in STORE.material_profiles(product)}
            compatible = [i for i in intents if i in available]
            if compatible:
                requested.extend((product, i) for i in compatible)
            elif intents:
                # Choosing a DEM explicitly is a separate terrain material;
                # optical spectral methods still require a matching profile.
                default = DEFAULT_PROFILES[product]
                if default not in ("surface", "spectral"):
                    requested.append((product, default))
                else:
                    unknowns.append(_unknown("incompatible_profile", "Для " + product + " не поддержан профиль этой задачи; уточните материал."))
            elif not unknowns:
                requested.append((product, DEFAULT_PROFILES[product]))
    else:
        for purpose in intents:
            product, profile = INTENTS[purpose]
            if purpose in ("surface", "vegetation", "spectral") and intervals and any(i["start"] < PRODUCTS["sentinel-2"]["start"] for i in intervals):
                product = "landsat"
            if purpose == "spectral" and re.search(r"aster|астер", goal, re.I) and intervals and all(i["end"] <= "2006-12-31" for i in intervals):
                product = "aster"
            requested.append((product, profile))
    requested = list(dict.fromkeys(requested))
    plans, pairs = [], None
    for product, profile_id in requested:
        offering = STORE.get_offering(product)
        profile = get_profile(product, profile_id)
        static = offering["date_query"] == "none"
        explicit_map_years = set(re.findall(r"(?<!\d)((?:19|20)\d{2})(?!\d)", goal)) if product == "esa-worldcover" else set()
        explicit_map_year = int(next(iter(explicit_map_years))) if len(explicit_map_years) == 1 and explicit_map_years <= {"2020", "2021"} else None
        if static:
            links = [(area, None) for area in areas]
        elif product == "esa-worldcover" and (explicit_map_years or not intervals):
            if explicit_map_year is None:
                unknowns.append(_unknown("release_year_required", "Выберите год карты WorldCover: 2020 или 2021; именованный интервал наблюдений для годовой карты не нужен."))
                links = []
            else:
                # The explicitly chosen annual release is independent of any
                # optical/composite intervals in the surrounding task.
                links = [(area, None) for area in areas]
        else:
            if not intervals:
                unknowns.append(_unknown("interval_required", "Добавьте именованный интервал для " + PRODUCTS[product]["name"] + "."))
            if pairs is None:
                pairs = _pairs(context, areas, intervals, unknowns)
            links = pairs
        for area, interval in links:
            row_unknowns, year = [], None
            if product == "usgs-3dep":
                if not _us_candidate(area):
                    unknowns.append(_unknown("outside_3dep_region", "3DEP не предлагается для этого участка вне подтверждённого регионального покрытия США; рассмотрите Copernicus DEM."))
                    continue
                row_unknowns.append(_unknown("3dep_tile_metadata", "Проверьте фактическое покрытие, разрешение, исходную эпоху и высотную основу плитки 3DEP.", False))
            if product == "esa-worldcover":
                years = [explicit_map_year] if explicit_map_year else [y for y in (2020,2021) if interval["start"] <= f"{y}-12-31" and interval["end"] >= f"{y}-01-01"]
                if len(years) == 1:
                    year = years[0]
                else:
                    row_unknowns.append(_unknown("release_year_required", "Выберите доступный год карты WorldCover: 2020 или 2021; произвольный месяц наблюдения не поддерживается."))
            elif interval and (interval["end"] < offering["start"] or offering["end"] and interval["start"] > offering["end"]):
                row_unknowns.append(_unknown("outside_archive", "Именованный интервал вне подключённого архива " + product + "; измените продукт или период явно."))
            name = area.get("name", area["id"]) + " · " + (str(year) if year else interval.get("name", interval["id"]) if interval else profile["role"]) + " · " + PRODUCTS[product]["name"]
            plans.append({
                "name": name, "area_id": area["id"], "interval_id": interval["id"] if interval else None,
                "product": product, "provider": offering["provider"], "collection": offering["collection"],
                "profile_id": profile["id"], "profile_version": profile["version"], "role": profile["role"],
                "reason": profile["reason"], "limitations": profile["limitations"], "sources": profile["sources"],
                "unknowns": row_unknowns, "date_query": offering["date_query"],
                "observation_interval": offering.get("observation_interval"), "release_year": year,
                "enabled": True, "stale": False, "query_fingerprint": None, "origin": "rules",
            })
    # Identical static/year materials do not multiply when intervals overlap.
    unique = {}
    for plan in plans:
        key = (plan["area_id"], plan["product"], plan["profile_id"], plan["release_year"] if plan["release_year"] else plan["interval_id"])
        unique.setdefault(key, plan)
    plans = list(unique.values())
    if len(plans) > 24:
        plans = []
        unknowns.append(_unknown("plan_limit", "Предложение превышает 24 поиска. Выберите необходимые участки, интервалы и материалы."))
    unknowns = list({(u["code"],u["question"]):u for u in unknowns}.values())
    return {"origin": "rules", "summary": "Предложены конкретные материалы и именованные поиски." if plans else "Уточните условия подбора.",
            "plans": plans, "unknowns": unknowns,
            "limitations": ["Рекомендации основаны на правилах знаний; наличие и качество наблюдений устанавливаются отдельно."]}
