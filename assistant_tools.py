"""Typed, bounded assistant tools over the same guided domain operations as forms."""

from copy import deepcopy
import calendar
from datetime import date
import json
import math
import re

import guided
import planning
from knowledge_store import assistant_projection
from search_query import ApiError, circle, rectangle

COMMAND_FIELDS = {
    "context.update": {"goal"}, "area.upsert": {"area"}, "area.remove": {"id"},
    "interval.upsert": {"interval"}, "interval.remove": {"id"}, "step.set": {"step"},
    "plan.propose": {"intent", "area_ids", "interval_ids", "products"},
    "proposal.apply": {"id"}, "plan.upsert": {"plan"}, "plan.remove": {"id"},
    "search.run": {"plan_ids"}, "search.more": {"run_id"}, "search.retry": {"run_id"},
    "scene.detail": {"run_id", "item_id"}, "scene.focus": {"run_id", "item_id"},
    "area.show": {"id"}, "scene.select": {"run_id", "item_id", "role"}, "scene.remove": {"id"},
    "package.estimate": {"mode"}, "package.prepare": {"mode"}, "package.retry": {"id"},
    "package.status": {"id"}, "state.read": set(),
}
PROPOSABLE = {"context.update", "area.upsert", "area.remove", "interval.upsert", "interval.remove", "plan.upsert", "plan.remove"}
SAFE = guided.READ_ONLY | {"step.set", "plan.propose", "package.estimate"}
FORBIDDEN = {"href", "url", "sql", "shell", "code", "script", "path", "render", "rescale", "colormap", "stretch"}


def fail(message, status=400, code="invalid_arguments"):
    raise ApiError(status, message, code)


def _function(name, description, properties, required):
    return {"type": "function", "function": {"name": name, "description": description,
            "parameters": {"type": "object", "properties": properties, "required": required,
                           "additionalProperties": False}}}


STRING = {"type": "string"}
READ_TOOLS = [
    _function("read_state", "Read current state (already included in each request).", {}, []),
    _function("read_run", "Read saved scenes: default3, maximum12. Use offset for the next local page.",
              {"run_id": STRING, "offset": {"type": "integer", "minimum": 0}, "limit": {"type": "integer", "minimum": 1, "maximum": 12}}, ["run_id"]),
    _function("product_profile", "Load complete rules and material profiles for one/two products.",
              {"products": {"type": "array", "items": STRING, "minItems": 1, "maxItems": 2}, "profile_id": STRING}, ["products"]),
    _function("find_place", "Find geographic candidates; ask when ambiguous.", {"query": STRING}, ["query"]),
]


def _object(properties, required=()):
    return {"type": "object", "properties": properties, "required": list(required), "additionalProperties": False}


AREA = _object({"id": STRING, "name": STRING,
               "bbox": {"type": "array", "items": {"type": "number"}, "minItems": 4, "maxItems": 4, "description": "[west,south,east,north], WGS84 longitude/latitude"},
               "crs": {"type": "string", "enum": ["EPSG:4326"]},
               "radius_km": {"type": "number", "minimum": 0.1, "maximum": 500, "description": "Server circle around object_ref; proposed unless user specified radius."},
               "coordinate_source": _object({"kind": {"type": "string", "enum": ["user", "gazetteer", "geocoder"]}, "label": STRING, "object_ref": STRING}, ["kind"])}, ["name"])
INTERVAL = _object({"id": STRING, "name": STRING, "start": {"type": "string", "description": "YYYY-MM-DD"}, "end": {"type": "string", "description": "YYYY-MM-DD"}}, ["name", "start", "end"])
PROFILE_IDS = sorted({row["id"] for product in planning.PRODUCTS for row in planning.profiles_for(product)})
next(tool for tool in READ_TOOLS if tool["function"]["name"] == "product_profile")["function"]["parameters"]["properties"]["profile_id"] = {"type": "string", "enum": PROFILE_IDS}
PLAN = _object({"id": STRING, "name": STRING, "area_id": STRING, "interval_id": {"type": ["string", "null"]},
                "product": {"type": "string", "enum": list(planning.PRODUCTS)}, "profile_id": {"type": "string", "enum": PROFILE_IDS},
                "profile_version": STRING, "release_year": {"type": "integer", "enum": [2020, 2021]}, "role": STRING}, ["name", "area_id", "product", "profile_id"])
SHAPES = {
    "context.update": ({"goal": STRING}, ["goal"]), "area.upsert": ({"area": AREA}, ["area"]),
    "interval.upsert": ({"interval": INTERVAL}, ["interval"]), "step.set": ({"step": {"type": "string", "enum": ["context", "plan", "results", "delivery"]}}, ["step"]),
    "plan.propose": ({"intent": {"type": "string", "enum": list(planning.INTENTS), "description": "Optional enum id, not prose. Free-text goal is in state.goal."}, "area_ids": {"type": "array", "items": STRING}, "interval_ids": {"type": "array", "items": STRING}, "products": {"type": "array", "items": {"type": "string", "enum": list(planning.PRODUCTS)}}}, []),
    "plan.upsert": ({"plan": PLAN}, ["plan"]),
    "search.run": ({"plan_ids": {"type": "array", "items": STRING, "minItems": 1, "maxItems": 6}}, ["plan_ids"]),
    "scene.detail": ({"run_id": STRING, "item_id": STRING}, ["run_id", "item_id"]),
    "scene.focus": ({"run_id": STRING, "item_id": STRING}, ["run_id", "item_id"]),
    "scene.select": ({"run_id": STRING, "item_id": STRING, "role": STRING}, ["run_id", "item_id"]),
    "package.estimate": ({"mode": {"type": "string", "enum": ["crop", "original"]}}, ["mode"]),
    "package.prepare": ({"mode": {"type": "string", "enum": ["crop", "original"]}}, ["mode"]),
}
for _command in ("area.remove", "interval.remove", "proposal.apply", "plan.remove", "scene.remove", "package.retry", "area.show"):
    SHAPES[_command] = ({"id": STRING}, ["id"])
for _command in ("search.more", "search.retry"):
    SHAPES[_command] = ({"run_id": STRING}, ["run_id"])
SHAPES["package.status"] = ({"id": STRING}, [])
NATIVE_COMMANDS = {name.replace(".", "_"): name for name in SHAPES}
DESCRIPTIONS = {
    "context.update": "Save user's goal.", "area.upsert": "Add/edit area; new area requires name+bbox. Never invent coordinates.",
    "interval.upsert": "Add/edit named interval: name,start,end.",
    "plan.propose": "Propose named searches from state.goal, optional enum intent. Do not apply/search.",
    "proposal.apply": "Apply an already displayed proposal id.", "plan.upsert": "Save one explicit area/interval/product/profile link.",
    "search.run": "Run visible plan_ids on user request.", "scene.select": "Select saved scene using server channel profile.",
    "scene.focus": "Show saved scene on map and open results.",
    "package.prepare": "Queue known selected package only on direct user order.",
    "package.estimate": "Estimate selected package with basis; do not prepare.",
}


FAMILIES = {
    "context": {"context.update", "area.upsert", "area.remove", "interval.upsert", "interval.remove"},
    "plan": {"plan.propose", "proposal.apply", "plan.upsert", "plan.remove", "search.run"},
    "results": {"search.more", "search.retry", "scene.detail", "scene.focus", "scene.select", "scene.remove"},
    "delivery": {"package.estimate", "package.prepare", "package.status", "package.retry", "scene.remove"},
}
OPEN_TOOLS = _function("open_tools", "Switch missing tools: context=add/rename/remove areas AND intervals,goal; plan=propose/apply/search; results=read/focus/select; delivery=estimate/prepare/status. All groups always reachable. Current group already open; state unchanged.",
                       {"group": {"type": "string", "enum": list(FAMILIES)}}, ["group"])
RENAME_RECORD = _function("rename_record", "Rename an existing area, interval or plan on any beat. Resolve exact old name/id; preserve all other fields. No discovery needed.",
    {"kind": {"type": "string", "enum": ["area", "interval", "plan"]}, "reference": STRING, "new_name": STRING,
     "authorization": {"type": "string", "enum": ["requested", "suggested"]}, "user_quote": STRING},
    ["kind", "reference", "new_name", "authorization", "user_quote"])
APPLY_CHANGE = _function("apply_proposed_change", "Apply a displayed pending context change by id. Server uses its saved args/revision; do not resend dates/coordinates. Plan proposals use proposal_apply.",
    {"id": STRING, "user_quote": STRING,"continue_after":{"type":"boolean","description":"True only if user requested further steps needing another model turn. Otherwise server confirms completion."}}, ["id", "user_quote"])
PROPOSE_CHANGE = _function("propose_context_change", "Register a confirmable context change WITHOUT applying it. REQUIRED when asked to propose or show changes before approval; prose alone creates no proposal. Existing exact names bind existing records.",
    {"command":{"type":"string","enum":["context.update","area.upsert","area.remove","interval.upsert","interval.remove"]},
     "args":_object({"goal":STRING,"area":AREA,"interval":INTERVAL,"id":STRING}),
     "reference":STRING,"reason":STRING,"create_new":{"type":"boolean"}},["command","args"])
ESTIMATE_PREPARE = _function("estimate_and_prepare_package", "When user explicitly requests BOTH estimate AND preparation of the known selection, use this instead of separate calls. Server estimates then queues preparation with fresh revision. Queued is not ready.",
    {"mode":{"type":"string","enum":["crop","original"]},"authorization":{"type":"string","enum":["requested"]},"user_quote":STRING,
     "continue_after":{"type":"boolean","description":"True only for user-requested further steps needing another model turn; otherwise server confirms actual package status."}},
    ["mode","authorization","user_quote"])


def _shown_proposals(session):
    """Return trusted displayed proposals and their response group."""
    result = {}
    for group, row in enumerate(session.get("messages", [])):
        answer = row.get("answer") or {}
        if row.get("role") != "assistant" or answer.get("guided") is not True: continue
        for proposal in answer.get("proposals", []):
            if not isinstance(proposal, dict) or proposal.get("command") not in PROPOSABLE: continue
            if not isinstance(proposal.get("id"), str) or type(proposal.get("base_revision")) is not int: continue
            result[proposal["id"]] = (deepcopy(proposal), group)
    return result


def _proposal_ledger(session):
    return deepcopy((session.get("workspace") or {}).get("guided", {}).get("_context_proposals") or {})


def _new_target_absent(proposal, state):
    command, args = proposal["command"], proposal.get("args") or {}
    field, bucket = {"area.upsert": ("area", "areas"), "interval.upsert": ("interval", "intervals")}.get(command, (None, None))
    incoming = args.get(field) if field else None
    if not isinstance(incoming, dict) or incoming.get("id") or not isinstance(incoming.get("name"), str): return False
    normalize = lambda name: " ".join(name.casefold().split())
    return not any(normalize(row["name"]) == normalize(incoming["name"]) for row in state[bucket])


def _legacy_proposal_satisfied(proposal, state):
    """An exact existing new record needs no duplicate application or recovery."""
    if proposal["base_revision"] >= state["revision"]: return False
    field, bucket = {"area.upsert": ("area", "areas"), "interval.upsert": ("interval", "intervals")}.get(proposal["command"], (None, None))
    incoming = (proposal.get("args") or {}).get(field) if field else None
    if not isinstance(incoming, dict) or incoming.get("id"): return False
    return any(all(row.get(key) == value for key, value in incoming.items()) for row in state[bucket])


def context_proposal_statuses(session, state):
    ledger = _proposal_ledger(session)
    applied, eligible = set(ledger.get("applied", [])), ledger.get("eligible", {})
    result = []
    for identifier, (proposal, _) in _shown_proposals(session).items():
        status = ("applied" if identifier in applied or _legacy_proposal_satisfied(proposal, state)
                  else "pending" if proposal["base_revision"] == state["revision"] or eligible.get(identifier) == state["revision"]
                  else "stale")
        result.append({"id": identifier, "status": status,
                       "refreshable": status == "stale" and _new_target_absent(proposal, state)})
    return result


def pending_proposals(session, revision, current_only=True):
    """Only trusted proposals; a confirmed independent sibling may advance."""
    shown = _shown_proposals(session)
    if not current_only: return [proposal for proposal, _ in shown.values()]
    state = guided.read(session)
    if state["revision"] != revision: return []
    available = {row["id"] for row in context_proposal_statuses(session, state) if row["status"] == "pending"}
    return [proposal for identifier, (proposal, _) in shown.items() if identifier in available]


def _independent_proposals(first, second):
    """Only independent context records can share approval lineage."""
    left, right = first["command"].split("."), second["command"].split(".")
    if left[0] not in ("area", "interval") or right[0] not in ("area", "interval"): return False
    if left[0] != right[0]: return True
    def target(proposal, kind):
        args = proposal.get("args") or {}
        row = args.get(kind) or {}
        return row.get("id") or args.get("id"), " ".join(str(row.get("name", "")).casefold().split())
    left_id, left_name = target(first, left[0]); right_id, right_name = target(second, right[0])
    return bool((not left_id or not right_id or left_id != right_id)
                and (not left_name or not right_name or left_name != right_name)
                and (left_id or left_name) and (right_id or right_name))


def apply_context_proposal(session, identifier, revision, services, *, refresh=False):
    """Resolve approval by id, keeping CAS and sibling lineage on the server."""
    guided.check_revision(session, revision)
    shown = _shown_proposals(session)
    if identifier not in shown: fail("Показанное изменение не найдено в истории этой сессии.", 404, "not_found")
    saved, group = shown[identifier]
    state = guided.read(session)
    statuses = {row["id"]: row for row in context_proposal_statuses(session, state)}
    status = statuses[identifier]
    if status["status"] == "applied": fail("Показанное изменение уже применено.", 409, "proposal_already_applied")
    if refresh:
        if not status["refreshable"]: fail("Это изменение нельзя восстановить автоматически. Создайте новое предложение.", 409, "stale_proposal")
    elif status["status"] != "pending":
        fail("Условия изменились после предложения. Проверьте его заново.", 409, "stale_proposal")
    command, args = saved["command"], deepcopy(saved.get("args"))
    _safe_args(command, args)
    bound = deepcopy(args)
    _bind_existing(command, bound, state, create_new=saved.get("create_new") is True)
    if bound != args: fail("Показанное предложение не зафиксировало существующую запись. Создайте новое предложение изменения.", 409, "proposal_target_unbound")
    _validate_proposal(command, args, session, state)
    eligible = [other_id for other_id, (other, other_group) in shown.items()
                if statuses[other_id]["status"] == "pending"
                and (refresh or (other_group == group and _independent_proposals(saved, other)))]
    if refresh:
        eligible.append(identifier)
        value = guided.read(session)
        guided.record_context_proposal(session, value, eligible=eligible)
        changed = guided._persist(session, revision, value)
        return guided._response(changed, "context.proposal.refresh", "ui", {"refreshed_proposal_id": identifier})
    return guided.command(session, {"command": command, "args": args, "revision": revision, "source": "assistant"},
                          services, _context_proposal={"applied": identifier, "eligible": eligible})


def visible_proposals(session, revision):
    result = pending_proposals(session, revision)[-6:]
    for proposal in result:
        area = proposal.get("args", {}).get("area")
        if isinstance(area, dict) and "geometry" in area:
            geometry = area.pop("geometry")
            area["geometry_type"] = geometry.get("type")
            area["geometry_saved_on_server"] = True
    return result


def default_group(state):
    """Choose useful schemas from saved progress, independent of chat wording/UI.

    The user can keep an earlier beat visible while progressing through chat.
    Tool discovery remains available for returning to any other operation.
    """
    if state.get("selections") or state.get("package_id"): return "delivery"
    if state.get("runs"): return "results"
    if state.get("proposals") or state.get("plans"): return "plan"
    if state.get("goal") and state.get("areas") and state.get("intervals"): return "plan"
    return "context"


def tool_catalog(state, group=None):
    """All operations remain discoverable; expose one exact schema family."""
    group = group or default_group(state)
    if group not in FAMILIES: group = "context"
    available = {"context.update", "area.upsert", "interval.upsert", "step.set", "plan.propose"}
    if state.get("areas"): available.update(("area.remove", "area.show", "plan.upsert"))
    if state.get("intervals"): available.add("interval.remove")
    if state.get("proposals"): available.add("proposal.apply")
    if state.get("plans"): available.update(("plan.remove", "search.run"))
    if state.get("runs"): available.update(("search.more", "search.retry", "scene.detail", "scene.focus", "scene.select"))
    if state.get("selections"): available.update(("scene.remove", "package.estimate", "package.prepare"))
    if state.get("package_id"): available.update(("package.status", "package.retry"))
    reads = {"read_state"}
    if group == "context": reads.add("find_place")
    if group in ("plan", "delivery"): reads.add("product_profile")
    if group == "results" and state.get("runs"): reads.add("read_run")
    discovery = deepcopy(OPEN_TOOLS)
    discovery["function"]["parameters"]["properties"]["group"]["enum"] = [value for value in FAMILIES if value != group]
    result = [RENAME_RECORD, *([APPLY_CHANGE] if state.get("pending_proposals") else []), discovery,
              *[tool for tool in READ_TOOLS if tool["function"]["name"] in reads]]
    if group == "context": result.append(PROPOSE_CHANGE)
    if group == "delivery" and state.get("selections"): result.append(ESTIMATE_PREPARE)
    allowed = FAMILIES[group] | {"step.set", "area.show"}
    for command in SHAPES:
        if command not in available or command not in allowed: continue
        properties, required = deepcopy(SHAPES[command])
        if command not in SAFE:
            properties.update(authorization={"type": "string", "enum": ["requested", "suggested"]}, user_quote=STRING, reason=STRING)
            required += ["authorization", "user_quote"]
            if command in {"area.upsert", "area.remove", "interval.upsert", "interval.remove", "plan.upsert", "plan.remove"}:
                properties["reference"] = {"type": "string", "description": "User's exact existing target name/id, distinct from a new name. Do not select another id for an outdated name."}
            if command in {"area.upsert", "interval.upsert", "plan.upsert"}:
                properties["create_new"] = {"type":"boolean","description":"True only for an explicitly requested separate new record with an existing name."}
        result.append(_function(command.replace(".", "_"), DESCRIPTIONS.get(command, command), properties, required))
    return result


# Compatibility for clients that inspect the complete schema; guided_chat uses
# the current state to avoid advertising actions on records that do not exist.
_ALL_STATE = {"areas": [1], "intervals": [1], "proposals": [1], "plans": [1], "runs": [1], "selections": [1], "package_id": "available", "pending_proposals":[1]}
TOOLS = list({tool["function"]["name"]: tool for group in FAMILIES for tool in tool_catalog(_ALL_STATE, group)}.values())


def compact(state, view=None):
    """Never include 24x200 items, file links, or the full products projection."""
    fields = ("id", "name", "area_id", "interval_id", "product", "profile_id", "profile_version", "release_year",
              "stale", "date_query", "observation_interval", "reason", "unknowns")
    query_fields = ("id", "product", "provider", "collection", "bbox", "start", "end", "filters")
    runs = [{key: row.get(key) for key in ("id", "plan_id", "plan_name", "status", "profile_id", "profile_version", "historical")}
            | {"count": len(row.get("items", [])), "has_more": bool(row.get("next")), "query": {k: row.get("query", {}).get(k) for k in query_fields}}
            for row in state.get("runs", [])]
    result = {key: deepcopy(state.get(key)) for key in ("revision", "goal", "step", "intervals", "limits", "package_id", "package_stale")}
    result["areas"] = [{key: a.get(key) for key in ("id", "name", "bbox", "crs", "coordinate_source")}
                       | {"geometry_type": a.get("geometry", {}).get("type")} for a in state.get("areas", [])]
    result["plans"] = [{key: row.get(key) for key in fields} for row in state.get("plans", [])]
    result["runs"] = runs
    result["selections"] = [{key: row.get(key) for key in ("id", "run_id", "item_id", "product", "plan_name", "role", "profile_id", "historical")}
                            | {"files": [file.get("asset") for file in row.get("files", [])]} for row in state.get("selections", [])]
    result["proposals"] = [{key: row.get(key) for key in ("id", "base_revision", "summary", "unknowns")}
                           | {"plans": [{key: plan.get(key) for key in fields} for plan in row.get("plans", [])]}
                           for row in state.get("proposals", [])]
    package = state.get("package")
    if package:
        result["package"] = {key: package.get(key) for key in ("id", "status", "job_revision", "expires", "bytes", "error", "download_url")}
    if view:
        # A browser can identify an existing focus, never invent scene evidence.
        if view.get("run_id") and view.get("item_id"):
            run = next((r for r in state.get("runs", []) if r["id"] == view["run_id"]), None)
            if run and any(i["id"] == view["item_id"] for i in run.get("items", [])):
                result["view"] = {key: view[key] for key in ("run_id", "item_id")}
        if view.get("area_id") and any(a["id"] == view["area_id"] for a in state.get("areas", [])):
            result.setdefault("view", {})["area_id"] = view["area_id"]
    return result


def candidates():
    value = assistant_projection("discuss", product_ids=[])
    # Task presets are discoverable from the forms. Full selected-product rules
    # are read intact by product_profile; none are silently truncated.
    value["candidates"] = [{key: row[key] for key in ("id", "name", "summary", "archive")} for row in value["candidates"]]
    return {key: value[key] for key in ("knowledge_version", "principles", "candidates", "unresolved_conditions")}


def _safe_args(command, args):
    if command not in COMMAND_FIELDS or not isinstance(args, dict) or set(args) - COMMAND_FIELDS[command]:
        fail("Неизвестная команда или неподдерживаемые аргументы инструмента.")
    def walk(value):
        if isinstance(value, dict):
            if FORBIDDEN.intersection(value):
                fail("Инструмент не принимает URL, код, пути или настройки визуализации.")
            for child in value.values(): walk(child)
        elif isinstance(value, list):
            for child in value: walk(child)
    walk(args)
    nested_fields = {"area": {"id", "name", "bbox", "geometry", "crs", "coordinate_source", "radius_km"},
                     "interval": {"id", "name", "start", "end"},
                     "plan": {"id", "name", "area_id", "interval_id", "product", "profile_id", "profile_version", "release_year", "role"}}
    for key, fields in nested_fields.items():
        if key in args and (not isinstance(args[key], dict) or set(args[key]) - fields):
            fail("Неизвестные поля записи инструмента.")
    if len(json.dumps(args, ensure_ascii=False)) > 20000:
        fail("Слишком большие аргументы инструмента.")


def _bind_existing(command, args, state, reference=None, create_new=False):
    kind, _, operation = command.partition(".")
    bucket = {"area":"areas","interval":"intervals","plan":"plans"}.get(kind)
    if not bucket or operation != "upsert":
        if create_new: fail("Признак новой записи допустим только для участка, интервала или плана.")
        return
    incoming = args.get(kind)
    if not isinstance(incoming,dict): return
    if create_new:
        if incoming.get("id") or reference: fail("Новая отдельная запись не должна ссылаться на существующий id.")
        return
    if incoming.get("id"): return
    value = reference if reference is not None else incoming.get("name")
    if not isinstance(value,str): return
    normalize = lambda text:" ".join(text.casefold().split())
    matches = [row for row in state[bucket] if row["id"] == value]
    if not matches: matches = [row for row in state[bucket] if normalize(row["name"]) == normalize(value)]
    if len(matches) > 1 or (reference is not None and not matches):
        fail("Не удалось однозначно определить существующую запись. Укажите точное имя или id.",422,"ambiguous_reference")
    if matches: incoming["id"] = matches[0]["id"]


def _validate_proposal(command, args, session, state):
    """Validate displayed edits without persisting or performing external work."""
    if command == "context.update": guided.text(args.get("goal"), 4000, empty=True)
    elif command == "area.upsert": guided.clean_area(args.get("area"), session)
    elif command == "interval.upsert":
        interval = args.get("interval")
        if not isinstance(interval, dict): fail("Укажите интервал.")
        guided.text(interval.get("name"), 200)
        try:
            if date.fromisoformat(interval["start"]) > date.fromisoformat(interval["end"]): raise ValueError()
        except (ValueError, KeyError, TypeError): fail("Проверьте даты интервала.")
    elif command == "plan.upsert": guided.clean_plan(args.get("plan"), state)
    else:
        bucket = {"area.remove": "areas", "interval.remove": "intervals", "plan.remove": "plans"}[command]
        guided.find(state[bucket], args.get("id"))


def _explicit_dates(values, interval, message):
    """Ground date values, not action words: ISO, Russian dates or a full month."""
    spelled = set(re.findall(r"\d{4}-\d{2}-\d{2}", message))
    for day, month, year in re.findall(r"\b(\d{1,2})\.(\d{1,2})\.(\d{4})\b", message):
        try: spelled.add(date(int(year), int(month), int(day)).isoformat())
        except ValueError: pass
    if all(value in spelled for value in values): return True
    months = ("январ", "феврал", "март", "апрел", "ма[йя]", "июн", "июл", "август", "сентябр", "октябр", "ноябр", "декабр")
    numbers = re.findall(r"\d+", message)
    if len(numbers) != 1 or len(numbers[0]) != 4: return False
    year = int(numbers[0])
    for month, stem in enumerate(months, 1):
        if re.search(r"\b"+stem+r"[а-яё]*\b", message, re.I):
            try:
                return (interval.get("start") == date(year, month, 1).isoformat()
                        and interval.get("end") == date(year, month, calendar.monthrange(year, month)[1]).isoformat())
            except ValueError: return False
    return False


def _user_radii(message):
    values = re.findall(r"радиус[а-яё]*\s*(?:[а-яё]+\s+){0,3}(\d+(?:[.,]\d+)?)\s*(?:км|километр[а-яё]*)\b", message, re.I)
    return {float(value.replace(",", ".")) for value in values}


def _ground_area(area, existing, session, message):
    """A trusted point/reference never authorizes unrelated model bounds.

    Return an ordinary domain area and an optional proposal reason. A radius
    is tool input only: its polygon is always calculated by search_query.circle.
    """
    from shapely.geometry import shape
    area = deepcopy(area)
    geometry = area.get("geometry")
    if isinstance(geometry, dict) and geometry.get("type") == "Polygon" and isinstance(geometry.get("coordinates"), list) and len(geometry["coordinates"]) != 1:
        fail("Участок поддерживает Polygon с одним внешним кольцом без отверстий.", 422, "unsupported_geometry")
    radius = area.pop("radius_km", None)
    if radius is not None and (type(radius) not in (int, float) or not math.isfinite(radius) or not .1 <= radius <= 500):
        fail("Радиус должен быть от 0,1 до 500 км.")
    source = area.get("coordinate_source") or {}
    radii = _user_radii(message)
    same_geometry = existing is not None and all(area.get(key, existing.get(key)) == existing.get(key) for key in ("bbox", "geometry"))
    if same_geometry and radius is None:
        # A rename cannot relabel trusted coordinate provenance either.
        area["coordinate_source"] = deepcopy(existing.get("coordinate_source"))
        return area, None

    # Validate geometry separately from a claimed source, then test all supplied
    # coordinates, not only a bbox hiding an unrelated interior polygon.
    canonical = None
    if area.get("bbox") is not None or area.get("geometry") is not None:
        canonical = guided.clean_area({**area, "coordinate_source": {"kind": "user", "label": "Проверяемая область"}}, session)
        coordinates = list(area.get("bbox") or [])
        coordinates_from_bbox = bool(coordinates)
        if area.get("geometry"):
            is_bbox_rectangle = bool(area.get("bbox")) and shape(area["geometry"]).equals(shape(rectangle(area["bbox"])))
            if not is_bbox_rectangle:
                coordinates_from_bbox = False
                coordinates.extend(value for ring in area["geometry"]["coordinates"] for point in ring for value in point)
        numbers = {float(value.replace(",", ".")) for value in re.findall(r"[-+]?\d+(?:[.,]\d+)?", message)}
        # An integer CSV bbox such as [0,0,1,1] must not be mistaken for two
        # decimal-comma numbers. Match that complete ordered tuple separately.
        integer_csv = (coordinates_from_bbox and all(float(v).is_integer() for v in coordinates)
                       and re.search(r"(?<![\d.])" + r"\s*,\s*".join(str(int(v)) for v in coordinates) + r"(?![\d.])", message))
        if coordinates and (all(float(value) in numbers for value in coordinates) or integer_csv):
            area["coordinate_source"] = {"kind": "user", "label": "Координаты явно заданы пользователем"}
            return area, None

    if source.get("kind") not in ("gazetteer", "geocoder"):
        if canonical is None:
            fail("Укажите координаты области или выберите проверенную точку и радиус.", 422, "area_extent_required")
        area["coordinate_source"] = {"kind": "user", "label": "Область предложена ассистентом и требует проверки"}
        return area, "Проверьте предложенные координаты перед применением."

    import gazetteer
    candidate = gazetteer.resolve(source.get("object_ref"), session["id"])
    reference = source["object_ref"]
    server_source = {"kind": "gazetteer" if reference.startswith("geo:") else "geocoder", "object_ref": reference, "label": candidate["name"]}
    if radius is None and len(radii) == 1:
        radius = next(iter(radii))
    if radius is not None:
        if not math.isfinite(radius) or not .1 <= radius <= 500:
            fail("Радиус должен быть от 0,1 до 500 км.")
        if not candidate.get("point"):
            fail("У найденного варианта нет проверенной центральной точки для радиуса.", 422, "area_extent_required")
        bbox, geometry = circle(candidate["point"], radius)
        area.update(bbox=bbox, geometry=geometry, coordinate_source=server_source)
        if radius in radii:
            return area, None
        return area, f"Радиус {radius:g} км предложен ассистентом вокруг проверенной точки. Проверьте размер области перед применением."

    if candidate.get("bbox"):
        server = guided.clean_area({"name": area.get("name"), "bbox": candidate["bbox"], "coordinate_source": {"kind": "user", "label": "Область кандидата"}}, session)
        if canonical is not None and canonical["bbox"] == server["bbox"] and shape(canonical["geometry"]).equals(shape(server["geometry"])):
            area.update(bbox=server["bbox"], geometry=server["geometry"], coordinate_source=server_source)
            return area, None
        if canonical is None:
            area.update(bbox=server["bbox"], geometry=server["geometry"], coordinate_source=server_source)
            return area, None
        area["coordinate_source"] = {"kind": "user", "label": "Предложенные ассистентом границы отличаются от области геокодера"}
        return area, "Предложенные границы не совпадают с областью серверного кандидата. Проверьте их перед применением."
    # A named point alone has no approved size. In particular, containment of
    # that point in a guessed rectangle does not establish coordinate origin.
    fail("Справочник подтвердил только точку объекта. Укажите радиус в километрах или конкретные границы участка.", 422, "area_extent_required")


def _guard_reference(command, args, state, message, quote, reference=None):
    """Bind existing-record edits/removes to a user's literal name/id.

    This validates a chosen operation's target, not keyword routing. In a
    quoted old-name/new-name pair the destination cannot authorize another id.
    """
    kind, _, operation = command.partition(".")
    bucket = {"area": "areas", "interval": "intervals", "plan": "plans"}.get(kind)
    if not bucket or operation not in ("upsert", "remove"): return
    incoming = args.get(kind, {}) if operation == "upsert" else {}
    identifier = incoming.get("id") if operation == "upsert" else args.get("id")
    if not identifier: return
    rows = state[bucket]
    existing = guided.find(rows, identifier, kind)
    if identifier in message: return  # An explicit stable user id is authoritative.
    normalize = lambda value: " ".join(str(value).casefold().split())
    quoted = [next(value for value in match if value) for match in re.findall(r'«([^»]+)»|"([^"]+)"|“([^”]+)”', quote)]
    new_name = incoming.get("name")
    renaming = operation == "upsert" and normalize(new_name) != normalize(existing["name"])
    if operation == "upsert" and len(quoted) >= 2 and normalize(quoted[-1]) == normalize(new_name):
        source_name = quoted[-2]
    elif reference:
        if not isinstance(reference, str) or normalize(reference) not in normalize(message):
            fail("Ссылка на изменяемую запись должна быть явно указана пользователем.", 422, "reference_mismatch")
        source_name = reference
    else:
        source_quotes = [value for value in quoted if not renaming or normalize(value) != normalize(new_name)]
        if len(source_quotes) == 1:
            source_name = source_quotes[0]
        else:
            candidates = [row for row in rows if re.search(r"(?<!\w)" + re.escape(normalize(row["name"])) + r"(?!\w)", normalize(quote))
                          and (not renaming or normalize(row["name"]) != normalize(new_name))]
            if len(candidates) == 1:
                if candidates[0]["id"] != identifier:
                    fail("Указанное пользователем имя относится к другой записи. Уточните цель изменения.", 422, "reference_mismatch")
                return
            if not quoted and len(rows) == 1:
                return  # The only record is an unambiguous pronoun target.
            fail("Не удалось однозначно определить запись по текущему имени. Укажите точное имя, id или даты.", 422, "ambiguous_reference")
    matches = [row for row in rows if normalize(row["name"]) == normalize(source_name) or row["id"] == source_name]
    if len(matches) != 1:
        fail("Точное прежнее имя не найдено однозначно. Уточните текущее имя, id или даты записи.", 422, "ambiguous_reference")
    if matches[0]["id"] != identifier:
        fail("Указанное пользователем имя относится к другой записи. Уточните цель изменения.", 422, "reference_mismatch")


class Tools:
    def __init__(self, session, services, message, revision):
        self.session_id = session["id"]
        self.services = services
        self.message = message
        self.revision = revision
        self.events = []
        self.actions = []
        self.proposals = []
        self.conflict = False
        self.loaded_profiles = {}
        self.loaded_sources = {}
        self.terminal_acks = []
        self.terminal_continue = False
        self.group = default_group(guided.read(session))

    def fresh(self):
        session = guided.load(self.session_id)
        guided.check_revision(session, self.revision)
        return session, guided.read(session)

    def remember_profile(self, product, profile_id=None):
        profile = assistant_projection("discuss", product_ids=[product])["products"][0]
        material = planning.get_profile(product, profile_id)
        for source in material.pop("sources", []):
            self.loaded_sources[source.get("id") or source.get("url")] = source
        common = set(profile.get("limits", []) + profile.get("selection_checks", []))
        material["limitations"] = [value for value in material["limitations"] if value not in common]
        for key in ("knowledge_version", "date_query", "observation_interval"):
            if key == "knowledge_version" or material.get(key) == profile.get(key): material.pop(key, None)
        cached = self.loaded_profiles.setdefault(product, {"knowledge": profile, "materials": {},
            "alternatives": [{k: row[k] for k in ("id", "role")} for row in planning.profiles_for(product)]})
        cached["materials"][material["id"]] = material

    def execute(self, name, arguments):
        if not isinstance(arguments, dict): fail("Аргументы инструмента должны быть объектом.")
        if name == "estimate_and_prepare_package":
            if set(arguments)-{"mode","authorization","user_quote","continue_after"} or not {"mode","authorization","user_quote"}.issubset(arguments) or arguments.get("mode") not in ("crop","original"):
                fail("Укажите crop или original и прямое поручение подготовки известного пакета.")
            if type(arguments.get("continue_after",False)) is not bool: fail("continue_after должен быть логическим признаком.")
            quote=arguments.get("user_quote")
            if arguments.get("authorization") != "requested" or not isinstance(quote,str) or not quote.strip() or quote not in self.message:
                fail("Оценку с запуском подготовки нужно явно поручить.",403,"authorization_required")
            estimate=self.execute("package_estimate",{"mode":arguments["mode"]})
            preparation=self.execute("package_prepare",{k:v for k,v in arguments.items() if k != "continue_after"})
            if not arguments.get("continue_after",False):
                status=preparation["result"].get("status")
                self.terminal_acks.append({"queued":"Оценка объёма выполнена. Подготовка пакета поставлена в очередь.",
                    "running":"Оценка объёма выполнена. Подготовка пакета выполняется.",
                    "ready":"Оценка объёма выполнена. Пакет готов к скачиванию.",
                    "partial":"Оценка объёма выполнена. Пакет подготовлен частично; проверьте состав и ошибки.",
                    "error":"Оценка объёма выполнена. Подготовка завершилась с ошибкой; проверьте состояние пакета."
                }.get(status,"Оценка объёма выполнена. Состояние подготовки обновлено; проверьте пакет."))
            else: self.terminal_continue = True
            return {"revision":self.revision,"estimate":estimate["result"].get("estimate"),"preparation":preparation["result"]}
        if name == "propose_context_change":
            allowed = {"command","args","reference","reason","create_new"}
            if set(arguments)-allowed or not {"command","args"}.issubset(arguments) or arguments["command"] not in PROPOSE_CHANGE["function"]["parameters"]["properties"]["command"]["enum"]:
                fail("Неподдерживаемые параметры предложения контекста.")
            return self.execute("sputnik_command",{**arguments,"authorization":"suggested","user_quote":""})
        if name in NATIVE_COMMANDS:
            command = NATIVE_COMMANDS[name]
            controls = ("authorization", "user_quote", "reason", "reference", "create_new")
            arguments = {"command": command, "args": {k: v for k, v in arguments.items() if k not in controls},
                         **{k: arguments[k] for k in controls if k in arguments}}
            name = "sputnik_command"
        if name == "read_state":
            if arguments: fail("Чтение состояния не принимает аргументов.")
            session = guided.load(self.session_id)
            return {"revision": session["workspace_revision"], "state_in_request": True}
        session, state = self.fresh()
        if name == "apply_proposed_change":
            if set(arguments)-{"id","user_quote","continue_after"} or not {"id","user_quote"}.issubset(arguments) or not isinstance(arguments.get("id"), str):
                fail("Применение принимает только id показанного изменения и цитату поручения.")
            if type(arguments.get("continue_after",False)) is not bool: fail("continue_after должен быть логическим признаком.")
            quote = arguments.get("user_quote")
            if not isinstance(quote, str) or not quote.strip() or quote not in self.message:
                fail("Применение показанного изменения нужно явно поручить.", 403, "authorization_required")
            saved = next((p for p in pending_proposals(session, self.revision, current_only=False) if p["id"] == arguments["id"]), None)
            if saved is None: fail("Показанное изменение не найдено в истории этой сессии.", 404, "not_found")
            command, args = saved["command"], deepcopy(saved.get("args"))
            response = apply_context_proposal(session, saved["id"], self.revision, self.services)
            self.revision = response["state"]["revision"]
            self.events.extend(response.get("events", []))
            self.actions.append({"command":command, "args":args, "revision":self.revision, "ok":True, "approved_proposal_id":saved["id"]})
            if not arguments.get("continue_after",False): self.terminal_acks.append("Показанное изменение применено.")
            else: self.terminal_continue = True
            return {"revision":self.revision, "applied_proposal_id":saved["id"], "result":response.get("result", {})}
        if name == "rename_record":
            fields = {"kind", "reference", "new_name", "authorization", "user_quote"}
            if set(arguments) != fields or arguments.get("kind") not in ("area", "interval", "plan"):
                fail("Укажите тип записи, точное прежнее имя/id и новое имя.")
            if arguments.get("authorization") not in ("requested", "suggested") or not isinstance(arguments.get("user_quote"), str):
                fail("Некорректное основание переименования.")
            reference = guided.text(arguments["reference"])
            new_name = guided.text(arguments["new_name"])
            kind = arguments["kind"]
            rows = state[{"area": "areas", "interval": "intervals", "plan": "plans"}[kind]]
            normalize = lambda value: " ".join(str(value).casefold().split())
            matches = [row for row in rows if row["id"] == reference]
            if not matches: matches = [row for row in rows if normalize(row["name"]) == normalize(reference)]
            if len(matches) != 1:
                fail("Точное прежнее имя не найдено однозначно. Уточните имя или id записи.", 422, "ambiguous_reference")
            authorization = arguments["authorization"]
            if normalize(new_name) not in normalize(self.message): authorization = "suggested"
            # Name-only upsert is the ordinary domain operation. It retains
            # dates, Polygon, source attribution and plan scientific metadata.
            return self.execute("sputnik_command", {"command": kind+".upsert", "args": {kind: {"id": matches[0]["id"], "name": new_name}},
                "authorization": authorization, "user_quote": arguments["user_quote"], "reference": reference,
                "reason": "Предлагаемое новое имя: "+new_name})
        if name == "open_tools":
            if set(arguments) != {"group"} or arguments.get("group") not in FAMILIES:
                fail("Выберите семейство инструментов context, plan, results или delivery.")
            self.group = arguments["group"]
            return {"group": self.group, "tools": [tool["function"]["name"] for tool in tool_catalog({**state,"pending_proposals":visible_proposals(session,self.revision)}, self.group)]}
        if name == "read_run":
            if set(arguments) - {"run_id", "offset", "limit"}: fail("Неизвестные аргументы выдачи.")
            run = guided.find(state["runs"], arguments.get("run_id"), "Выполнение")
            offset, limit = arguments.get("offset", 0), arguments.get("limit", 3)
            if type(offset) is not int or offset < 0 or type(limit) is not int or not 1 <= limit <= 12: fail("Проверьте страницу выдачи.")
            fields = ("id", "date", "start_date", "end_date", "cloud", "overlap_percent", "platform", "polarizations", "orbit")
            items = []
            for row in run["items"][offset:offset+limit]:
                item = {key: row[key] for key in fields if row.get(key) is not None}
                assets = row.get("assets") or []
                item["assets"] = [key for key in assets if isinstance(key, str)] if isinstance(assets, (dict, list)) else []
                items.append(item)
            return {"run_id": run["id"], "plan_name": run["plan_name"], "query": {key: run["query"].get(key) for key in ("id", "product", "provider", "collection", "bbox", "start", "end", "filters")},
                    "items": items,
                    "count": len(run["items"]), "next_offset": offset+limit if len(run["items"]) > offset+limit else None,
                    "provider_has_more": bool(run.get("next")), "date_query": run.get("date_query"), "observation_interval": run.get("observation_interval")}
        if name == "product_profile":
            if set(arguments) - {"products", "profile_id"}: fail("Неизвестные аргументы профиля.")
            products = arguments.get("products")
            if not isinstance(products, list) or not 1 <= len(products) <= 2 or not all(isinstance(p, str) for p in products): fail("Выберите один или два продукта.")
            for product in products:
                self.remember_profile(product, arguments.get("profile_id"))
            # The next model request carries these complete rules once in its
            # state, and retains them after intervening read_run/tool results.
            return {"loaded_products": products, "rules_in_state": True,
                    "knowledge_version": planning.STORE.version}
        if name == "find_place":
            if set(arguments) != {"query"}: fail("Укажите название объекта.")
            query = guided.text(arguments.get("query"), 180)
            import integrations
            return integrations.geocode(session, {"q": query, "mode": "search"})
        if name != "sputnik_command": fail("Неизвестный инструмент.")
        if set(arguments) - {"command", "args", "authorization", "user_quote", "reason", "reference", "create_new"}: fail("Неизвестные поля инструмента.")
        command, args = arguments.get("command"), arguments.get("args")
        _safe_args(command, args)
        args = deepcopy(args)
        create_new = arguments.get("create_new",False)
        if type(create_new) is not bool: fail("create_new должен быть логическим признаком.")
        _bind_existing(command,args,state,arguments.get("reference"),create_new)
        if command == "area.upsert" and isinstance(args.get("area"), dict) and args["area"].get("id"):
            existing = guided.find(state["areas"], args["area"]["id"], "Участок")
            incoming = args["area"]
            args["area"] = {**deepcopy(existing), **incoming}
            if "bbox" in incoming and "geometry" not in incoming and incoming["bbox"] != existing.get("bbox"):
                args["area"].pop("geometry", None)
            if "geometry" in incoming and "bbox" not in incoming and incoming["geometry"] != existing.get("geometry"):
                args["area"].pop("bbox", None)
        if command == "interval.upsert" and isinstance(args.get("interval"), dict) and args["interval"].get("id"):
            args["interval"] = {**guided.find(state["intervals"], args["interval"]["id"], "Интервал"), **args["interval"]}
        quote = arguments.get("user_quote", "")
        authorized = (arguments.get("authorization") == "requested" and isinstance(quote, str)
                      and bool(quote.strip()) and quote in self.message)
        if authorized:
            _guard_reference(command, args, state, self.message, quote, arguments.get("reference"))
        if command == "area.upsert":
            area = args.get("area")
            if not isinstance(area, dict): fail("Укажите участок.")
            existing = next((a for a in state["areas"] if a["id"] == area.get("id")), None)
            args["area"], origin_proposal = _ground_area(area, existing, session, self.message)
            if origin_proposal:
                authorized = False
                arguments = {**arguments, "reason": origin_proposal}
        if command not in SAFE and not authorized:
            if command not in PROPOSABLE: fail("Это действие нужно явно поручить: " + command, 403, "authorization_required")
            _validate_proposal(command, args, session, state)
            proposal = {"id": guided.uid("assistant_proposal"), "base_revision": self.revision, "command": command,
                        "args": deepcopy(args), "reason": guided.text(arguments.get("reason") or "Предложение ассистента", 1000)}
            if create_new:
                proposal["create_new"] = True
                proposal["reason"] = "Создать отдельную новую запись. "+proposal["reason"][:965]
            self.proposals.append(proposal)
            return {"proposed": proposal, "applied": False}
        if command == "interval.upsert" and authorized:
            interval = args.get("interval", {})
            existing = next((i for i in state["intervals"] if i["id"] == interval.get("id")), {})
            changed_dates = [interval.get(k) for k in ("start", "end") if interval.get(k) != existing.get(k)]
            if not _explicit_dates(changed_dates, interval, self.message):
                # Full calendar dates are unambiguous. A date window inferred
                # from a vague season or an omitted year remains a proposal.
                return self.execute("sputnik_command", {**arguments, "args": args, "authorization": "suggested", "reason": "Проверьте границы предложенного интервала перед применением."})
        # Show the same beat as its form operation. Navigate before creating a
        # proposal, so its base_revision is not invalidated by presentation.
        destination = {"plan.propose": "plan", "search.run": "results", "search.more": "results", "search.retry": "results", "scene.focus": "results",
                       "package.estimate": "delivery", "package.prepare": "delivery"}.get(command)
        if destination and state["step"] != destination:
            navigation = guided.command(session, {"command": "step.set", "args": {"step": destination}, "revision": self.revision, "source": "assistant"}, self.services)
            self.events.extend(navigation["events"]); self.revision = navigation["state"]["revision"]
            session = guided.load(self.session_id)
        response = guided.command(session, {"command": command, "args": args, "revision": self.revision, "source": "assistant"}, self.services)
        self.revision = response["state"]["revision"]
        self.events.extend(response.get("events", []))
        self.actions.append({"command": command, "args": deepcopy(args), "revision": self.revision, "ok": True})
        result = response.get("result", {})
        if command == "state.read": return compact(response["state"])
        if command == "scene.detail":
            detail = result.get("detail", {})
            return {"run_id": args["run_id"], "item_id": args["item_id"], "detail": {key: detail.get(key) for key in ("id", "date", "start_date", "end_date", "metadata", "files", "preview_note", "source")}, "preview_available": bool(detail.get("preview")), "tiles_available": bool(detail.get("tilejson"))}
        if command == "package.estimate":
            estimate = result.get("estimate", {})
            result = {"estimate": {key: estimate.get(key) for key in ("mode", "known_source_bytes", "unknown_source_count", "estimated_output_bytes", "estimate_basis", "warnings", "can_prepare", "checked_at")}}
        if command == "package.status":
            package = result.get("package", {})
            result = {"package": {key: package.get(key) for key in ("id", "status", "job_revision", "expires", "mode", "selection_revision", "download_url", "bytes", "error")}}
        if command == "plan.propose":
            for row in response["state"]["proposals"][-1].get("plans", []):
                self.remember_profile(row["product"], row["profile_id"])
            result = {"proposal": compact(response["state"])["proposals"][-1]}
        return {"revision": self.revision, "result": result}
