"""Validated, versioned product knowledge, shared by the catalogue and assistant.

The JSON files are editorial knowledge, not evidence that a scene is available or
that a selection check has run. Provider archive facts belong to offerings.
Projections return copies: callers cannot mutate the validated store.
"""

from copy import deepcopy
from datetime import date
import json
import math
from pathlib import Path
from urllib.parse import urlsplit


class KnowledgeError(ValueError):
    """Invalid editorial knowledge; fail startup instead of silently omitting rules."""


def _require(ok, message):
    if not ok:
        raise KnowledgeError(message)


def _text(value):
    return isinstance(value, str) and bool(value.strip())


def _strings(value, nonempty=True):
    return (isinstance(value, list) and (bool(value) or not nonempty)
            and all(_text(item) for item in value))


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        _require(key not in result, f"Duplicate JSON key: {key}")
        result[key] = value
    return result


class KnowledgeStore:
    """Load one schema; project legacy search fields, UI cards and LLM context."""

    TABLES = ("products", "offerings", "sources", "observables", "conditions", "roles", "tasks")
    PRODUCT_TEXT = ("name", "level", "type", "resolution", "summary", "description",
                    "caveat", "candidate_summary", "candidate_caveat")

    def __init__(self, data):
        self.data = deepcopy(data)
        _require(isinstance(self.data, dict), "Knowledge must be an object")
        metadata = self.data.get("metadata")
        _require(isinstance(metadata, dict), "Missing metadata")
        _require(type(metadata.get("schema_version")) is int and metadata["schema_version"] == 1,
                 "Unsupported schema_version")
        for field in ("knowledge_version", "scope"):
            _require(_text(metadata.get(field)), f"Missing metadata.{field}")
        _require(_strings(metadata.get("principles")), "Missing principles")
        self.tables = {}
        for table in self.TABLES:
            rows = self.data.get(table)
            _require(isinstance(rows, list) and rows, f"Missing {table}")
            indexed = {}
            for row in rows:
                _require(isinstance(row, dict) and _text(row.get("id")), f"Invalid {table} record")
                _require(row["id"] not in indexed, f"Duplicate {table} id: {row['id']}")
                indexed[row["id"]] = row
            self.tables[table] = indexed
        self._validate()
        self._validate_material_profiles()
        self.active_products = {key: row for key, row in self.tables["products"].items()
                                if row.get("enabled", True)}
        _require(bool(self.active_products), "No active products")

    def _validate_material_profiles(self):
        """Optional executable resource profiles, versioned independently of prose."""
        profiles = self.data.get("material_profiles", [])
        _require(isinstance(profiles, list), "Invalid material_profiles")
        seen = set()
        for profile in profiles:
            _require(isinstance(profile, dict), "Invalid material profile")
            product = profile.get("product")
            # Disabling a product preserves its historical resource profiles;
            # active projections and planning reject it at their entry points.
            _require(product in self.tables["products"], "Material profile references unknown product")
            for key in ("id", "version", "role", "reason"):
                _require(_text(profile.get(key)), f"Missing material profile {key}")
            identity = (product, profile["id"], profile["version"])
            _require(identity not in seen, "Duplicate material profile")
            seen.add(identity)
            _require(_strings(profile.get("limitations"), nonempty=False), "Invalid profile limitations")
            _require(isinstance(profile.get("required"), list) and profile["required"], "Missing required resources")
            _require(isinstance(profile.get("optional"), list), "Missing optional resources")
            for resource in profile["required"] + profile["optional"]:
                _require(isinstance(resource, dict) and _text(resource.get("semantic")), "Invalid resource semantic")
                _require(_strings(resource.get("asset_keys")), "Missing resource asset keys")
                indices = resource.get("band_indices")
                _require(isinstance(indices, list) and all(type(i) is int and i > 0 for i in indices),
                         "Invalid band indices")
                _require(type(resource.get("mask")) is bool, "Invalid resource mask flag")
                _require(_strings(resource.get("conditions"), nonempty=False), "Invalid resource conditions")

    def material_profiles(self, product_id):
        _require(product_id in self.active_products, f"Unknown or disabled product: {product_id}")
        return deepcopy([row for row in self.data.get("material_profiles", []) if row["product"] == product_id])

    def _refs(self, row, field, table, nonempty=True):
        refs = row.get(field)
        _require(_strings(refs, nonempty), f"Invalid {row['id']}.{field}")
        _require(len(refs) == len(set(refs)), f"Duplicate reference in {row['id']}.{field}")
        for ref in refs:
            _require(ref in self.tables[table], f"Unknown {table} reference {ref} in {row['id']}.{field}")
        return refs

    def _validate(self):
        for row in self.tables["sources"].values():
            for field in ("title", "url", "status", "claim_scope", "review_owner"):
                _require(_text(row.get(field)), f"Missing source {row['id']}.{field}")
            url = urlsplit(row["url"])
            _require(url.scheme == "https" and bool(url.netloc), f"Invalid source URL: {row['id']}")
            _require("checked_on" in row, f"Missing source {row['id']}.checked_on")
            if row["checked_on"] is not None:
                self._date(row["checked_on"], f"source {row['id']}.checked_on")
        for row in self.tables["observables"].values():
            _require(_text(row.get("name")), f"Missing observable name: {row['id']}")
        for row in self.tables["conditions"].values():
            _require(row.get("kind") in ("limit", "selection_check"), f"Invalid condition kind: {row['id']}")
            _require(row.get("scope") in ("product", "offering"), f"Invalid condition scope: {row['id']}")
            _require(_text(row.get("text")), f"Missing condition text: {row['id']}")
            _require(type(row.get("order")) is int and row["order"] >= 0, f"Invalid condition order: {row['id']}")
            _require(row.get("status") == "editorial_rule", f"Invalid condition status: {row['id']}")
            self._refs(row, "source_ids", "sources")
            if row["kind"] == "selection_check":
                _require(row.get("consumer") == "researcher_external", f"Missing check consumer: {row['id']}")
        for row in self.tables["products"].values():
            _require(type(row.get("enabled", True)) is bool, f"Invalid product enabled flag: {row['id']}")
            for field in self.PRODUCT_TEXT:
                _require(_text(row.get(field)), f"Missing product {row['id']}.{field}")
            for field in ("tags", "observables", "suitable_for"):
                _require(_strings(row.get(field)), f"Missing product {row['id']}.{field}")
            self._refs(row, "source_ids", "sources")
            self._refs(row, "observable_ids", "observables")
            self._refs(row, "offering_ids", "offerings")
            _require(len(row["offering_ids"]) == 1,
                     f"Exactly one connected offering is currently supported: {row['id']}")
            for field, kind in (("limit_ids", "limit"), ("selection_check_ids", "selection_check")):
                for ref in self._refs(row, field, "conditions"):
                    condition = self.tables["conditions"][ref]
                    _require(condition["kind"] == kind and condition["scope"] == "product",
                             f"Wrong condition type/scope: {row['id']}.{field}: {ref}")
            for ref in row["offering_ids"]:
                _require(self.tables["offerings"][ref].get("product_id") == row["id"],
                         f"Offering does not belong to product: {ref}")
        collections = set()
        for row in self.tables["offerings"].values():
            product_id = row.get("product_id")
            _require(_text(product_id) and product_id in self.tables["products"],
                     f"Unknown offering product: {row['id']}")
            _require(row["id"] in self.tables["products"][product_id]["offering_ids"],
                     f"Unlinked offering: {row['id']}")
            for field in ("provider", "provider_name", "collection", "dataset_url"):
                _require(_text(row.get(field)), f"Missing offering {row['id']}.{field}")
            _require(row["collection"] not in collections, f"Duplicate collection: {row['collection']}")
            collections.add(row["collection"])
            self._refs(row, "source_ids", "sources")
            for ref in self._refs(row, "limit_ids", "conditions", nonempty=False):
                condition = self.tables["conditions"][ref]
                _require(condition["kind"] == "limit" and condition["scope"] == "offering",
                         f"Wrong offering condition: {ref}")
            _require(row.get("date_query") in ("required", "none"), f"Invalid date_query: {row['id']}")
            _require("start" in row and "end" in row, f"Missing archive period: {row['id']}")
            if row["date_query"] == "none":
                _require(row["start"] is None and row["end"] is None,
                         f"Dateless offering has a period: {row['id']}")
            else:
                self._date(row["start"], f"offering {row['id']}.start")
                if row["end"] is not None:
                    self._date(row["end"], f"offering {row['id']}.end")
                    _require(row["start"] <= row["end"], f"Reversed archive period: {row['id']}")
            _require(isinstance(row.get("fixed_query"), dict), f"Invalid fixed_query: {row['id']}")
            if "render" in row:
                render = row["render"]
                _require(_text(row.get("render_note")), f"Missing render note: {row['id']}")
                _require(isinstance(render, dict) and set(render) == {"assets", "rescale", "colormap_name", "nodata"},
                         f"Invalid render configuration: {row['id']}")
                _require(_strings(render["assets"]) and all(
                    all(c.isalnum() or c in "_-" for c in asset) for asset in render["assets"]),
                    f"Invalid render assets: {row['id']}")
                try:
                    low, high = map(float, render["rescale"].split(","))
                    valid_range = math.isfinite(low) and math.isfinite(high) and low < high
                except (AttributeError, TypeError, ValueError):
                    valid_range = False
                _require(valid_range and render["colormap_name"] in ("viridis", "inferno", "gray")
                         and type(render["nodata"]) in (int, float) and math.isfinite(render["nodata"]),
                         f"Invalid render parameters: {row['id']}")
            if product_id == "sentinel-5p-so2":
                _require(row["collection"] == "sentinel-5p-l2-netcdf"
                         and row["fixed_query"] == {"s5p:product_name": {"eq": "so2"}},
                         "SO2 offering must retain the SO2 collection and fixed query")
            if row["provider"] == "mpc":
                dataset_url = f"https://planetarycomputer.microsoft.com/dataset/{row['collection']}"
                collection_url = f"https://planetarycomputer.microsoft.com/api/stac/v1/collections/{row['collection']}"
            elif row["provider"] == "nasa-cmr":
                _require(product_id == "srtm" and row["collection"] == "SRTMGL3_003",
                         "NASA offering must use the connected SRTMGL3_003 collection")
                _require(row["date_query"] == "none", "Static SRTM must not inherit optical date filters")
                _require(row.get("observation_interval") == {"start": "2000-02-11", "end": "2000-02-21"},
                         "SRTM must retain its observation interval")
                _require(isinstance(row.get("access"), dict), "Missing SRTM access description")
                _require(row["access"].get("metadata") == "public"
                         and row["access"].get("files") == "earthdata_login_external"
                         and row["access"].get("download_verified") is False,
                         "SRTM must retain the external Earthdata Login access limitation")
                dataset_url = collection_url = "https://cmr.earthdata.nasa.gov/stac/LPCLOUD/collections/SRTMGL3_003"
            else:
                raise KnowledgeError(f"Unsupported provider: {row['id']}")
            _require(row["dataset_url"] == dataset_url, f"Dataset URL does not match collection: {row['id']}")
            _require(any(self.tables["sources"][ref]["url"] == collection_url for ref in row["source_ids"]),
                     f"Missing collection source: {row['id']}")
            if product_id != "sentinel-5p-so2":
                _require(row["fixed_query"] == {}, f"Unexpected fixed query: {row['id']}")
        # Every condition must have an owner; otherwise a rule could disappear from both projections.
        used = set()
        for row in self.tables["products"].values():
            used.update(row["limit_ids"])
            used.update(row["selection_check_ids"])
        for row in self.tables["offerings"].values():
            used.update(row["limit_ids"])
        _require(used == set(self.tables["conditions"]), "Unreferenced conditions")
        for row in self.tables["roles"].values():
            _require(_text(row.get("title")), f"Missing role title: {row['id']}")
            self._refs(row, "observable_ids", "observables")
            for product_id in self._refs(row, "product_ids", "products"):
                _require(set(row["observable_ids"]) <= set(self.tables["products"][product_id]["observable_ids"]),
                         f"Role observable does not match product: {row['id']}/{product_id}")
        for row in self.tables["tasks"].values():
            for field in ("title", "question", "observable_sign", "candidate_caveat"):
                _require(_text(row.get(field)), f"Missing task {row['id']}.{field}")
            for field in ("limitations", "conditions"):
                _require(_strings(row.get(field)), f"Missing task {row['id']}.{field}")
            self._refs(row, "observable_ids", "observables")
            self._refs(row, "source_ids", "sources")
            _require(row.get("aoi_status") == "approximate_demo", f"Task AOI must be marked approximate: {row['id']}")
            provenance = row.get("provenance")
            _require(isinstance(provenance, list) and provenance, f"Missing task provenance: {row['id']}")
            for entry in provenance:
                _require(isinstance(entry, dict) and _text(entry.get("document"))
                         and entry["document"].startswith("research/concept-discovery/")
                         and ".." not in entry["document"] and _text(entry.get("section"))
                         and _strings(entry.get("supports")), f"Invalid task provenance: {row['id']}")
            materials = row.get("materials")
            _require(isinstance(materials, list) and materials, f"Missing task materials: {row['id']}")
            seen_roles, observable_ids = set(), set()
            for material in materials:
                _require(isinstance(material, dict), f"Invalid task material: {row['id']}")
                role_id, product_id = material.get("role"), material.get("product_id")
                _require(_text(role_id) and role_id in self.tables["roles"], f"Unknown task role: {row['id']}")
                _require(_text(product_id) and product_id in self.tables["products"], f"Unknown task product: {row['id']}")
                _require(self.tables["products"][product_id].get("enabled", True),
                         f"Disabled task product: {row['id']}/{product_id}")
                _require(role_id not in seen_roles, f"Duplicate task role: {row['id']}/{role_id}")
                seen_roles.add(role_id)
                role = self.tables["roles"][role_id]
                _require(product_id in role["product_ids"], f"Product not allowed for task role: {row['id']}/{role_id}")
                observable_ids.update(role["observable_ids"])
                _require(type(material.get("required")) is bool, f"Missing required flag: {row['id']}/{role_id}")
                _require(material.get("aoi_status") == "approximate_demo", f"Material AOI must be approximate: {row['id']}")
                bbox = material.get("bbox")
                _require(isinstance(bbox, list) and len(bbox) == 4
                         and all(type(value) in (int, float) and math.isfinite(value) for value in bbox),
                         f"Invalid task bbox: {row['id']}/{role_id}")
                _require(-180 <= bbox[0] < bbox[2] <= 180 and -90 <= bbox[1] < bbox[3] <= 90,
                         f"Invalid task bbox bounds: {row['id']}/{role_id}")
                _require("start" in material and "end" in material, f"Missing task period: {row['id']}/{role_id}")
                offering = self._offering(self.tables["products"][product_id])
                if offering["date_query"] == "none":
                    _require(material["start"] is None and material["end"] is None,
                             f"Static task material must not use optical dates: {row['id']}/{role_id}")
                else:
                    self._date(material["start"], f"task {row['id']}/{role_id}.start")
                    self._date(material["end"], f"task {row['id']}/{role_id}.end")
                    _require(material["start"] <= material["end"], f"Reversed task period: {row['id']}/{role_id}")
                    _require(material["start"] >= offering["start"]
                             and (offering["end"] is None or material["end"] <= offering["end"]),
                             f"Task period outside connected archive: {row['id']}/{role_id}")
            _require(set(row["observable_ids"]) == observable_ids, f"Task observables do not match materials: {row['id']}")

    @staticmethod
    def _date(value, name):
        _require(_text(value), f"Invalid date: {name}")
        try:
            parsed = date.fromisoformat(value)
        except ValueError as exc:
            raise KnowledgeError(f"Invalid date: {name}") from exc
        _require(parsed.isoformat() == value, f"Invalid date: {name}")

    @property
    def version(self):
        return self.data["metadata"]["knowledge_version"]

    def _offering(self, product):
        # Current catalogue has one connected offering per product. This is not a connector framework.
        return self.tables["offerings"][product["offering_ids"][0]]

    def get_offering(self, product_id):
        _require(_text(product_id) and product_id in self.tables["products"],
                 f"Unknown product: {product_id}")
        return deepcopy(self._offering(self.tables["products"][product_id]))

    def _rules(self, product, field):
        refs = list(product[field])
        if field == "limit_ids":
            refs += self._offering(product)["limit_ids"]
        return sorted((self.tables["conditions"][ref] for ref in refs), key=lambda row: row["order"])

    def _profile(self, product):
        limits = self._rules(product, "limit_ids")
        checks = self._rules(product, "selection_check_ids")
        offering = self._offering(product)
        return {
            "id": product["id"], "observables": product["observables"],
            "suitable_for": product["suitable_for"],
            "limits": [row["text"] for row in limits],
            "selection_checks": [row["text"] for row in checks],
            "required_checks": [{"id": row["id"], "consumer": row["consumer"],
                                 "status": "not_checked"} for row in checks],
            "sources": [self.tables["sources"][ref] for ref in product["source_ids"]],
            "offering": offering,
        }

    def legacy_products(self):
        result = {}
        for product in self.active_products.values():
            offering = self._offering(product)
            row = {field: product[field] for field in self.PRODUCT_TEXT
                   if not field.startswith("candidate_")}
            row.update(tags=product["tags"], collection=offering["collection"], start=offering["start"],
                       provider=offering["provider"], provider_name=offering["provider_name"],
                       source=offering["dataset_url"])
            if offering["end"] is not None:
                row["end"] = offering["end"]
            if offering["fixed_query"]:
                row["filter"] = offering["fixed_query"]
            if offering.get("render"):
                row["render"] = offering["render"]
                row["render_note"] = offering["render_note"]
            result[product["id"]] = row
        return deepcopy(result)

    def legacy_knowledge(self):
        return deepcopy({"version": self.version, "knowledge_version": self.version,
                         "scope": self.data["metadata"]["scope"],
                         "principles": self.data["metadata"]["principles"],
                         "products": [self._profile(row) for row in self.active_products.values()]})

    def public_catalog(self):
        products = self.legacy_products()
        result = []
        for product in self.active_products.values():
            profile = self._profile(product)
            limits = profile["limits"]
            result.append({**{key: value for key, value in products[product["id"]].items() if key != "filter"},
                           **profile, "knowledge_version": self.version, "mandatory_limits": limits,
                           "source": profile["offering"]["dataset_url"]})
        return deepcopy(result)

    def list_tasks(self):
        """Demo presets, not user state or a claim of reproducing article inputs."""
        result = []
        for task in self.tables["tasks"].values():
            result.append({**task, "knowledge_version": self.version,
                           "sources": [self.tables["sources"][ref] for ref in task["source_ids"]],
                           "materials": [{**material,
                                          "role_title": self.tables["roles"][material["role"]]["title"]}
                                         for material in task["materials"]]})
        return deepcopy(result)

    def assistant_projection(self, mode, product_id=None, product_ids=None):
        """All short candidates, then complete rules only for explicit selections.

        Pass active product_id and/or all context.searches product_ids. An empty
        discuss selection keeps alternatives open. Scenes requires a product.
        Unknown IDs fail instead of quietly losing a requested material.
        """
        _require(mode in ("discuss", "scenes"), "Unknown assistant mode")
        _require(product_id is None or _text(product_id), "Invalid product_id")
        _require(product_ids is None or _strings(product_ids, nonempty=False), "Invalid product_ids")
        selected = list(dict.fromkeys(([product_id] if product_id is not None else []) + (product_ids or [])))
        _require(mode != "scenes" or bool(selected), "Scenes requires a selected product")
        for product in selected:
            _require(product in self.active_products, f"Unknown or disabled selected product: {product}")
        candidates = []
        for product in self.active_products.values():
            offering = self._offering(product)
            candidates.append({"id": product["id"], "name": product["name"],
                               "observable_ids": product["observable_ids"], "resolution": product["resolution"],
                               "summary": product["candidate_summary"], "caveat": product["candidate_caveat"],
                               "archive": {"start": offering["start"], "end": offering["end"],
                                           "date_query": offering["date_query"]}})
        profiles = []
        for product_id in selected:
            profile = self._profile(self.tables["products"][product_id])
            # URLs/metadata are resolved by the server; keep all source references in the model context.
            profile["source_ids"] = [source["id"] for source in profile.pop("sources")]
            offering = profile.pop("offering")
            profile["provider"] = offering["provider"]
            profile["date_query"] = offering["date_query"]
            if "observation_interval" in offering:
                profile["observation_interval"] = offering["observation_interval"]
            if "access" in offering:
                profile["access"] = offering["access"]
            profiles.append(profile)
        return deepcopy({"knowledge_version": self.version, "scope": self.data["metadata"]["scope"],
                         "principles": self.data["metadata"]["principles"],
                         "candidate_ids": list(self.active_products), "candidates": candidates,
                         "task_candidates": [
                             {"id": task["id"], "title": task["title"], "question": task["question"],
                              "observable_sign": task["observable_sign"], "observable_ids": task["observable_ids"],
                              "caveat": task["candidate_caveat"], "source_ids": task["source_ids"],
                              "materials": [{key: material[key] for key in ("role", "product_id", "required")}
                                            for material in task["materials"]]}
                             for task in self.tables["tasks"].values()],
                         "products": profiles,
                         "unresolved_conditions": "Selection checks are not evidence of completed checks."})


def load_knowledge(directory=None):
    directory = Path(directory) if directory is not None else Path(__file__).with_name("knowledge")
    data = {}
    for table in ("metadata", *KnowledgeStore.TABLES, "material_profiles"):
        if table == "material_profiles" and not (directory / f"{table}.json").exists():
            continue  # Historical knowledge snapshots remain readable.
        try:
            data[table] = json.loads((directory / f"{table}.json").read_text(encoding="utf-8"),
                                     object_pairs_hook=_unique_object)
        except (OSError, json.JSONDecodeError) as exc:
            raise KnowledgeError(f"Cannot load knowledge/{table}.json: {exc}") from exc
    return KnowledgeStore(data)


STORE = load_knowledge()
PRODUCTS = STORE.legacy_products()
KNOWLEDGE = STORE.legacy_knowledge()
public_catalog = STORE.public_catalog
assistant_projection = STORE.assistant_projection
get_offering = STORE.get_offering
list_tasks = STORE.list_tasks
