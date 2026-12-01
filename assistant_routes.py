import json
from ipaddress import ip_address
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs

import psycopg
from psycopg.types.json import Jsonb

from catalog import PRODUCTS
import research_context
import workspace
import guided
import integrations
import settings as cfg
import storage

from app import ApiError, json_response, response


def guided_services():
    """The same server callables are passed to HTTP forms and assistant tools."""
    from app import search, item_for, scene_detail, scene_file_sizes
    def detail(params):
        item, source = item_for(params)
        return scene_detail(item, source)
    return {"search": search, "detail": detail, "item": item_for, "sizes": scene_file_sizes}


def client_address(environ):
    raw_peer = environ.get("REMOTE_ADDR", "")
    try:
        peer = ip_address(raw_peer)
        forwarded = environ.get("HTTP_X_FORWARDED_FOR", "").split(",")
        if len(forwarded) > 20:
            return str(peer)
        for value in reversed(forwarded):
            if not any(peer in network for network in cfg.TRUSTED_PROXY_NETWORKS):
                break
            peer = ip_address(value.strip())
        return str(peer)
    except ValueError:
        return raw_peer


def body_json(environ):
    if environ.get("CONTENT_TYPE", "").split(";")[0] != "application/json":
        raise ApiError(415, "Нужен запрос в формате JSON.")
    length = int(environ.get("CONTENT_LENGTH") or "0")
    if not 0 < length <= 40000:
        raise ApiError(413, "Слишком большой или пустой запрос.")
    data = json.loads(environ["wsgi.input"].read(length))
    if not isinstance(data, dict):
        raise ApiError(400, "Некорректное тело запроса.")
    return data


def require_post(environ):
    if environ["REQUEST_METHOD"] != "POST":
        raise ApiError(405, "Для этого действия нужен POST-запрос.")
    if environ.get("HTTP_ORIGIN", "") != cfg.APP_URL:
        raise ApiError(403, "Источник запроса не совпадает с адресом сервиса.")


def route(environ, start):
    path = environ["PATH_INFO"]
    if not cfg.DATABASE_URL:
        return json_response(start, {"error": "Помощник ещё не настроен администратором."}, 503)
    try:
        session, cookie = storage.get_session(environ, create=path in ("/api/assistant/session", "/api/workspace", "/api/guided", "/auth/login"))
        if not session:
            raise ApiError(401, "Откройте панель помощника, чтобы начать сессию.")

        def with_cookie(status, headers, exc_info=None):
            if cookie:
                headers = headers + [("Set-Cookie", cookie)]
            return start(status, headers, exc_info)

        method = environ["REQUEST_METHOD"]
        if path == "/api/guided" and method == "GET":
            return json_response(with_cookie, {"state": guided.read(session), "events": []})
        if path == "/api/guided/package" and method == "GET":
            import package_service
            params = {key: values[0] for key, values in parse_qs(environ.get("QUERY_STRING", ""), max_num_fields=4).items()}
            return json_response(with_cookie, package_service.status(session, params))
        if path == "/api/guided/package/download" and method == "GET":
            import package_service
            params = {key: values[0] for key, values in parse_qs(environ.get("QUERY_STRING", ""), max_num_fields=4).items()}
            path, filename = package_service.download(session, params)
            file = open(path, "rb")
            try:
                import os
                size = os.fstat(file.fileno()).st_size
                safe_name = "".join(c for c in filename if c.isascii() and (c.isalnum() or c in "-_."))
                with_cookie("200 OK", [("Content-Type", "application/zip"), ("Content-Length", str(size)),
                             ("Content-Disposition", 'attachment; filename="' + safe_name + '"'),
                             ("Cache-Control", "private, no-store"), ("X-Content-Type-Options", "nosniff")])
            except Exception:
                file.close()
                raise
            if environ.get("wsgi.file_wrapper"):
                return environ["wsgi.file_wrapper"](file, 65536)
            def stream():
                try:
                    while chunk := file.read(65536):
                        yield chunk
                finally:
                    file.close()
            return stream()
        if path == "/api/workspace/export" and method == "GET":
            payload = json.dumps(workspace.export_materials(session), ensure_ascii=False, indent=2).encode("utf-8")
            return response(with_cookie, 200, payload, "application/json; charset=utf-8",
                            headers=(("Content-Disposition", 'attachment; filename="sputnik-materials.json"'),))
        if path == "/api/workspace" and method == "GET":
            return json_response(with_cookie, {**workspace.state(session), "context": session.get("catalog_context") or {},
                                               "expires": session["expires"].isoformat(),
                                               "previous_session_expired": bool(cookie and storage.COOKIE + "=" in environ.get("HTTP_COOKIE", ""))})
        if path == "/api/assistant/session" and method == "GET":
            state = storage.status(session)
            state["yandex_id"] = session["uid"]
            return json_response(with_cookie, state)
        if path == "/auth/login" and method == "GET":
            return response(with_cookie, 302, headers=(("Location", integrations.authorize(session)),))
        if path == "/auth/callback" and method == "GET":
            params = {key: values[0] for key, values in parse_qs(environ.get("QUERY_STRING", ""), max_num_fields=10).items()}
            integrations.callback(session, params)
            return response(with_cookie, 302, headers=(("Location", cfg.APP_URL + "/#assistant"),))
        if path == "/api/admin/telemetry" and method == "GET":
            if not storage.is_admin(session):
                raise ApiError(403, "Телеметрия доступна администратору.")
            return json_response(with_cookie, storage.telemetry())
        if path == "/api/geocode" and method == "GET":
            params = {key: values[0] for key, values in parse_qs(environ.get("QUERY_STRING", ""), max_num_fields=6).items()}
            return json_response(with_cookie, integrations.geocode(session, params))
        require_post(environ)
        body = body_json(environ)
        if path == "/api/guided/command":
            # A browser cannot grant itself assistant authorization by changing source.
            return json_response(with_cookie, guided.command(session, {**body, "source": "ui"}, guided_services()))
        if path == "/api/guided/chat":
            import assistant
            return json_response(with_cookie, assistant.guided_chat(session, body, client_address(environ), guided_services()))
        if path == "/api/guided/reset":
            return json_response(with_cookie, guided.reset(session, body))
        if path == "/api/workspace/search":
            from app import search
            return json_response(with_cookie, workspace.run_search(session, body, search))
        if path == "/api/workspace/material":
            from app import item_for, scene_detail
            def detail(params):
                item, source = item_for(params)
                return scene_detail(item, source)
            return json_response(with_cookie, workspace.select_material(session, body, detail))
        if path == "/api/workspace/decision":
            decision = body.get("decision")
            if decision not in ("enough", "refine", "next"):
                raise ApiError(400, "Неизвестное решение по подбору.")
            value = workspace.state(session)["workspace"]
            if decision == "enough" and not value.get("materials"):
                raise ApiError(400, "Сначала выберите материалы.")
            value["decision"] = decision
            return json_response(with_cookie, workspace.save(session, body, value))
        if path == "/api/workspace/reset":
            if body.get("mode") != "catalog":
                raise ApiError(409, "Режимы сброса разделены. Обновите страницу перед сбросом каталога.", "mode_scope_required")
            return json_response(with_cookie, workspace.reset(session, body))
        if path == "/api/assistant/consent":
            if body.get("accepted") is not True:
                raise ApiError(400, "Подтвердите условия передачи данных.")
            with storage.database() as db:
                db.execute("UPDATE sessions SET consent=true,consent_scope=%s WHERE id=%s", (cfg.AI_CONSENT_SCOPE, session["id"]))
            return json_response(with_cookie, {"ok": True})
        if path == "/api/assistant/reset":
            with storage.database() as db:
                changed = db.execute(
                    """UPDATE sessions SET messages='[]',revision=revision+1
                    WHERE id=%s AND (busy_until IS NULL OR busy_until<now()) RETURNING id""", (session["id"],),
                ).fetchone()
                if not changed:
                    raise ApiError(409, "Дождитесь завершения текущего запроса.")
            return json_response(with_cookie, {"ok": True})
        if path == "/api/workspace/context":
            context = research_context.clean(body, session["id"])
            workspace.check_revision(session, body.get("revision"))
            with storage.database() as db:
                changed = db.execute(
                    """UPDATE sessions SET catalog_context=%s,catalog_revision=catalog_revision+1
                    WHERE id=%s AND catalog_revision=%s AND expires>now() RETURNING *""",
                    (Jsonb(context), session["id"], body["revision"]),
                ).fetchone()
            if not changed:
                raise ApiError(409, "Каталог изменился. Обновите состояние.", "revision_conflict")
            return json_response(with_cookie, {**workspace.state(changed), "context": context})
        if path == "/api/assistant/context":
            context = research_context.clean(body, session["id"])
            with storage.database() as db:
                latest = guided.load(session["id"], db)
                guided.check_revision(latest, body.get("revision"))
                changed = db.execute(
                    """UPDATE sessions SET context=%s,revision=revision+1,workspace_revision=workspace_revision+1
                    WHERE id=%s AND workspace_revision=%s RETURNING *""", (Jsonb(context), session["id"], body["revision"]),
                ).fetchone()
                if not changed:
                    raise ApiError(409, "Подбор изменился. Обновите состояние.", "revision_conflict")
            return json_response(with_cookie, {"context": context, "revision": changed["workspace_revision"]})
        if path == "/auth/logout":
            with storage.database() as db:
                db.execute("UPDATE sessions SET uid=NULL,yandex_login=NULL WHERE id=%s", (session["id"],))
            return json_response(with_cookie, {"ok": True})
        if path == "/api/assistant/chat":
            import assistant
            return json_response(with_cookie, assistant.chat(session, body, client_address(environ)))
        if path == "/api/events":
            if body.get("kind") not in ("assistant_open", "plan_apply", "object_confirm", "scene_open"):
                raise ApiError(400, "Неизвестный тип события.")
            # Only allow product identifiers. User messages and coordinates are not telemetry.
            data = {"product": body["product"]} if body.get("product") in PRODUCTS else {}
            storage.record(session["id"], body["kind"], data)
            return json_response(with_cookie, {"ok": True})
        raise ApiError(404, "Страница не найдена.")
    except storage.LimitError as error:
        return json_response(start, {"error": str(error)}, 429)
    except ApiError as error:
        return json_response(start, {"error": str(error), **({"code": error.code, "details": error.details} if error.code else {})}, error.status)
    except (ValueError, KeyError, TypeError) as error:
        message = str(error) if isinstance(error, ValueError) else "Получен неподдерживаемый ответ внешнего сервиса."
        return json_response(start, {"error": message}, 400)
    except (OSError, HTTPError, URLError):
        return json_response(start, {"error": "Сервис не ответил. Повторите запрос позже. Повторный запрос учитывается в лимите."}, 502)
    except psycopg.Error:
        return json_response(start, {"error": "Учёт лимитов временно недоступен. Попробуйте позже."}, 503)


def log_service(environ, status, elapsed_ms):
    if not cfg.DATABASE_URL or not environ["PATH_INFO"].startswith("/api/") or environ["PATH_INFO"].startswith(("/api/assistant", "/api/admin", "/api/events", "/api/geocode")):
        return
    try:
        session, _ = storage.get_session(environ)
        data = {"path": environ["PATH_INFO"], "status": status, "elapsed_ms": elapsed_ms}
        params = parse_qs(environ.get("QUERY_STRING", ""))
        product = params.get("product", [""])[0]
        if product in PRODUCTS:
            data["product"] = product
        storage.record(session["id"] if session else None, "service_request", data)
    except (psycopg.Error, OSError, ValueError):
        pass
