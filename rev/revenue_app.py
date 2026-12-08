"""Same-origin private revenue chat with durable native execution and saved results."""

import asyncio
import csv
import io
import ipaddress
import json
import logging
import re
import secrets
import time
from contextlib import asynccontextmanager
from pathlib import Path
from uuid import UUID, uuid4
from urllib.parse import urlsplit

from fastapi import Depends, FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.exc import SQLAlchemyError
from starlette.middleware.trustedhost import TrustedHostMiddleware
from starlette.staticfiles import StaticFiles

from rev.app_config import BLOCKED, RELEASE, Settings
from rev.app_store import ACTIVE, Store, StoreError, fingerprint
from rev.answers import chart_spec, saved_results
from rev.report_query import QUERY_TIMEOUT_SECONDS
from rev.observability import Telemetry

log = logging.getLogger("revenue")
COOKIE = "revenue_dev_session"


def secure_equal(left, right):
    return secrets.compare_digest(left.encode("utf-8"),right.encode("utf-8"))


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ConversationInput(Input):
    title: str = Field(default="New chat", min_length=1, max_length=160)


class TurnInput(Input):
    request_id: UUID
    message: str = Field(min_length=1, max_length=8000)


class ClarificationInput(Input):
    clarification_id: UUID
    answer: str = Field(min_length=1, max_length=500)
    revision: int = Field(ge=0)


class ContentInput(Input):
    package: dict


class ActivationInput(Input):
    version: str = Field(min_length=1, max_length=100)
    expected_active: str = Field(min_length=1, max_length=100)


class QueryControlInput(Input):
    enabled: bool = Field(strict=True)
    expected_revision: int | None = Field(default=None, strict=True, ge=0, le=2**63-2)


def create_app(settings: Settings, store: Store | None = None, *, runtime=None):
    store = store or Store(settings.database_url, content_root=settings.content_path)
    if runtime is not None and (runtime.ledger is not store
            or runtime.agent.turn_timeout_seconds != settings.turn_timeout_seconds):
        raise ValueError("Native execution requires matching persistence and execution budget")
    cookie_name = COOKIE if settings.dev_identity else "__Host-revenue_session"
    telemetry = (runtime.telemetry if runtime is not None else None) or Telemetry(settings)
    verifier = None
    if settings.organization_identity:
        from rev.identity import IdentityVerifier
        verifier = IdentityVerifier(settings)

    def development_peer(request):
        host = request.client.host if request.client else ""
        try:
            return (ipaddress.ip_address(host).is_loopback
                    or bool(settings.dev_proxy_ip) and host == settings.dev_proxy_ip)
        except ValueError:
            return False

    @asynccontextmanager
    async def lifespan(app):
        try:
            if runtime is not None:
                await runtime.start()
            yield
        finally:
            if runtime is not None:
                await runtime.stop()
            telemetry.shutdown()

    # Export only explicitly reviewed application telemetry. Native validation/error
    # instrumentation can capture inputs and exception strings before our redaction.
    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None, telemetry={
        "tracing": False, "metrics": False, "logs": False,
        "operation_spans": False, "auto_configure": False,
    })
    app.state.store, app.state.settings = store, settings
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=[urlsplit(settings.origin).hostname, *settings.internal_hosts])

    def public_error(code, status, support=None):
        reference = support or str(uuid4())
        return JSONResponse({"error": code, "support_reference": reference,
                             "next_action": "Reopen the conversation to check its saved status. "
                             "Contact support with this reference if the problem continues."}, status_code=status)

    def public_result(data):
        return {**{key: data[key] for key in ("columns", "column_types", "complete", "context_version",
                "watermark", "currency", "period", "synthetic", "column_labels", "column_units", "quality") if key in data},
                "observed": data.get("execution_evidence", {}).get("load_contract", {}).get("mode") == "observed"}

    def public_run(row):
        # Query text, saved rows and internal context stay in protected storage.
        results = [{**public_result(r), "total_rows": len(r["rows"])} for r in saved_results(row)]
        return {**{key: value for key, value in row.items() if key != "context"},
                "result": results[-1] if results else None, "results": results}

    def selected_result(owner, run_id, analysis):
        results = saved_results(store.run(owner, str(run_id)))
        if not results:
            raise StoreError("result_unavailable", 409)
        if analysis is not None and not 0 <= analysis < len(results):
            raise StoreError("invalid_analysis_selection", 422)
        return results[-1] if analysis is None else results[analysis]

    @app.exception_handler(StoreError)
    async def store_error(request, exc):
        owner = getattr(request.state, "owner", None)
        if owner and exc.status in (403, 404):
            try:
                await asyncio.to_thread(store.record_denial, owner, exc.code,
                                        fingerprint([request.method, request.url.path]))
            except SQLAlchemyError:
                return public_error("persistence_unavailable", 503, request.state.support_reference)
        return public_error(exc.code, exc.status, request.state.support_reference)

    @app.exception_handler(SQLAlchemyError)
    async def database_error(request, exc):
        # Never log driver error strings: DSNs, bound SQL and financial values may appear in them.
        log.error("persistence_unavailable", extra={"support_reference": request.state.support_reference,
                                                    "release": RELEASE})
        return public_error("persistence_unavailable", 503, request.state.support_reference)

    @app.exception_handler(RequestValidationError)
    async def validation_error(request, exc):
        # FastAPI's standard error includes rejected request values; do not echo those.
        return public_error("invalid_request", 422, request.state.support_reference)

    @app.middleware("http")
    async def boundary(request, call_next):
        request.state.support_reference = str(uuid4())
        if request.method in ("POST", "PUT", "PATCH", "DELETE"):
            if request.headers.get("origin") != settings.origin:
                return public_error("origin_denied", 403, request.state.support_reference)
            length = request.headers.get("content-length")
            if length and (not length.isdigit() or int(length) > 40_000):
                return public_error("request_too_large", 413, request.state.support_reference)
            # Enforce the actual body limit as well as Content-Length (including chunked input).
            size = 0
            chunks = []
            async for chunk in request.stream():
                size += len(chunk)
                if size > 40_000:
                    return public_error("request_too_large", 413, request.state.support_reference)
                chunks.append(chunk)
            request._body = b"".join(chunks)
        try:
            with telemetry.span("http") as span:
                response = await call_next(request)
                telemetry.response(response.status_code)
                if span is not None:
                    span.set_attribute("http.request.method",request.method)
                    span.set_attribute("http.response.status_code",response.status_code)
                    span.set_attribute("http.route",getattr(request.scope.get("route"),"path","unmatched"))
        except Exception:
            log.error("unhandled_request_failure", extra={"support_reference": request.state.support_reference})
            response = public_error("request_failed", 500, request.state.support_reference)
        response.headers.update({
            "Cache-Control": "no-store", "X-Content-Type-Options": "nosniff",
            "Referrer-Policy": "no-referrer", "X-Frame-Options": "DENY",
            "Content-Security-Policy": "default-src 'self'; script-src 'self'; style-src 'self'; "
                                       "connect-src 'self'; img-src 'self'; object-src 'none'; "
                                       "base-uri 'none'; frame-ancestors 'none'; form-action 'self'",
        })
        return response

    def identity(request: Request, response: Response):
        if not settings.dev_identity:
            if verifier is None:
                raise StoreError("organization_sign_in_not_configured", 503)
            subject = verifier.subject(request.headers)
            try:
                session = store.session(request.cookies.get(cookie_name,""))
                if session["owner"] != subject:
                    raise StoreError("authentication_required",401)
            except StoreError as error:
                if error.status != 401 or request.url.path != "/api/session":
                    raise
                token, csrf = store.new_session(subject,settings.session_seconds)
                response.set_cookie(cookie_name,token,max_age=settings.session_seconds,httponly=True,secure=True,samesite="strict",path="/")
                session = {"owner":subject,"csrf":csrf}
            request.state.owner = session["owner"]
            return session
        if not development_peer(request):
            raise StoreError("development_identity_loopback_only", 403)
        token = request.cookies.get(cookie_name, "")
        if not token:
            raise StoreError("authentication_required", 401)
        session = store.session(token)
        request.state.owner = session["owner"]
        return session

    def mutation(request: Request, session=Depends(identity)):
        if not secure_equal(request.headers.get("x-csrf-token", ""), session["csrf"]):
            raise StoreError("csrf_denied", 403)
        return session

    def content_admin(session=Depends(identity)):
        if session["owner"] not in settings.content_admins:
            raise StoreError("admin_required", 403)
        return session

    def content_mutation(session=Depends(mutation)):
        return content_admin(session)

    @app.get("/admin")
    def admin_page(session=Depends(content_admin)):
        return FileResponse(Path(__file__).resolve().parent.parent / "static/admin.html")

    @app.get("/api/admin/content")
    def content_list(session=Depends(content_admin)):
        return store.list_content()

    @app.get("/api/admin/content/{version}")
    def content_detail(version: str, session=Depends(content_admin)):
        record = store.content(version)
        return {"version": record["version"], "package": record["package"]}

    @app.get("/api/admin/content/{version}/export")
    def content_export(version: str, session=Depends(content_admin)):
        record = store.content(version)
        with store.engine.begin() as db:
            store._audit(db, session["owner"], "content_exported", record["version"])
        return Response(json.dumps(record["package"], ensure_ascii=False, separators=(",", ":")), media_type="application/json",
                        headers={"Content-Disposition": 'attachment; filename="business-content.json"'})

    @app.post("/api/admin/content")
    def content_import(body: ContentInput, session=Depends(content_mutation)):
        try:
            return {"version": store.import_content(session["owner"], body.package)}
        except ValueError as error:
            code = str(error)
            raise StoreError(code if re.fullmatch(r"[a-z_]{1,80}", code) else "invalid_business_content", 422) from None

    @app.post("/api/admin/content/activate")
    def content_activate(body: ActivationInput, session=Depends(content_mutation)):
        try:
            return {"active": store.activate_content(session["owner"], body.version, body.expected_active)}
        except ValueError as error:
            code = str(error)
            raise StoreError(code if re.fullmatch(r"[a-z_]{1,80}", code) else "invalid_business_content", 422) from None

    @app.get("/api/admin/query-control")
    def query_control(session=Depends(content_admin)):
        return {**store.query_control(), "available": bool(runtime is not None and runtime.ready),
                "qualification": runtime.qualification_status() if runtime is not None else {"state": "unconfigured"},
                "check_timeout_seconds": QUERY_TIMEOUT_SECONDS}

    @app.get("/api/admin/services")
    def services(session=Depends(content_admin)):
        return {"release":RELEASE,"telemetry":telemetry.status(),"identity":"development" if settings.dev_identity else "verified_upstream_token",
                "persistence": "available", "execution": runtime.qualification_status() if runtime is not None else {"state": "unconfigured"},
                "surface_checks": dict(runtime.surface_checks) if runtime is not None else {},
                "recent_runs": store.operational_runs(), "recent_stages": telemetry.recent(),
                "model":{"alias":settings.gateway.model_alias,"max_input_tokens":settings.gateway.max_input_tokens,
                         "max_input_bytes":settings.gateway.max_input_bytes,"max_output_tokens":settings.gateway.max_output_tokens} if settings.gateway else None}

    @app.get("/api/diagnostics/runs/{run_id}")
    def diagnostic(run_id: UUID,session=Depends(identity)):
        if session["owner"] not in settings.diagnostic_users:
            raise StoreError("diagnostic_role_required",403)
        return store.diagnostic_access(session["owner"],str(run_id))

    @app.get("/metrics")
    def metrics(request: Request):
        if not settings.metrics_key or not secure_equal(request.headers.get("authorization",""),"Bearer "+settings.metrics_key):
            raise StoreError("not_found",404)
        return Response(telemetry.prometheus(),media_type="text/plain; version=0.0.4")

    @app.get("/api/auth-mode")
    def auth_mode():
        return {"development":settings.dev_identity,"configured":settings.dev_identity or verifier is not None}

    @app.post("/api/admin/query-control")
    async def change_query_control(body: QueryControlInput, session=Depends(content_mutation)):
        if body.enabled:
            if body.expected_revision is None:
                raise StoreError("query_control_revision_required", 422)
            current = await asyncio.to_thread(store.query_control)
            if body.expected_revision != current["revision"]:
                raise StoreError("query_control_conflict")
            if runtime is None:
                raise StoreError("query_dependencies_unqualified", 503)
            try:
                async with asyncio.timeout(QUERY_TIMEOUT_SECONDS):
                    await runtime.qualify(force=True)
            except Exception:
                raise StoreError("query_dependencies_unqualified", 503) from None
        return await asyncio.to_thread(store.set_queries_enabled, session["owner"], body.enabled,
                                       expected_revision=body.expected_revision if body.enabled else None)

    @app.get("/health/live")
    def live():
        return {"status": "alive", "release": RELEASE}

    @app.get("/health/ready")
    def ready():
        try:
            store.ping()
            persistence = "available"
        except Exception:
            persistence = "unavailable"
        if persistence == "available" and (settings.dev_identity or verifier is not None):
            status = query_status()
            return {"status": "ready" if status == "available" else "ready_for_saved_work",
                    "persistence": persistence, "query_status": status,
                    "query_execution": ("synthetic_development" if settings.dev_identity else "qualified_internal") if status == "available" else "unqualified"}
        return JSONResponse({"status": "not_ready", "persistence": persistence,
                             "query_execution": "unqualified"}, status_code=503)

    def query_status():
        if runtime is None or not store.queries_enabled():
            return "disabled"
        if runtime.ready:
            return "available"
        return "checking" if runtime.qualification_status()["state"] == "checking" else "unavailable"

    @app.post("/auth/development")
    def development_login(request: Request):
        if not settings.dev_identity:
            raise StoreError("development_identity_disabled", 404)
        if not development_peer(request):
            raise StoreError("development_identity_loopback_only", 403)
        value = request.headers.get("authorization", "")
        if not secure_equal(value, "Bearer " + settings.dev_login_key):
            raise StoreError("authentication_required", 401)
        token, csrf = store.new_session(settings.dev_subject, settings.session_seconds)
        response = JSONResponse({"subject": settings.dev_subject, "csrf": csrf, "development": True})
        response.set_cookie(COOKIE, token, max_age=settings.session_seconds,
                            httponly=True, secure=False, samesite="strict", path="/")
        return response

    @app.get("/api/session")
    def current_session(session=Depends(identity)):
        status = query_status()
        return {"subject": session["owner"], "csrf": session["csrf"], "development": settings.dev_identity,
                "release": RELEASE, "context_version": store.content()["version"],
                "content_admin": session["owner"] in settings.content_admins,
                "query_status": status,
                "query_execution": ("synthetic_development" if settings.dev_identity else "qualified_internal") if status == "available" else "unqualified"}

    @app.post("/auth/logout")
    def logout(request: Request, session=Depends(mutation)):
        store.logout(request.cookies.get(cookie_name, ""))
        response = JSONResponse({"status": "signed_out"})
        response.delete_cookie(cookie_name, path="/",secure=not settings.dev_identity)
        return response

    @app.get("/api/conversations")
    def list_conversations(session=Depends(identity)):
        return [{k: v for k, v in row.items() if k != "context"}
                for row in store.list_conversations(session["owner"])]

    @app.post("/api/conversations")
    def new_conversation(body: ConversationInput, session=Depends(mutation)):
        return store.create_conversation(session["owner"], body.title)

    @app.get("/api/conversations/{conversation_id}")
    def conversation(conversation_id: UUID, session=Depends(identity)):
        value = store.conversation(session["owner"], str(conversation_id))
        return {**{k: v for k, v in value.items() if k != "context"},
                "runs": [public_run(r) for r in value["runs"]]}

    @app.post("/api/conversations/{conversation_id}/runs")
    async def submit(conversation_id: UUID, body: TurnInput, session=Depends(mutation)):
        if runtime is not None:
            return public_run(await runtime.accept(session["owner"], str(conversation_id), str(body.request_id),
                                                   body.message, blocked_reason=BLOCKED))
        return public_run(await asyncio.to_thread(store.submit, session["owner"], str(conversation_id), str(body.request_id), body.message,
                            release=RELEASE, blocked_reason=BLOCKED))

    @app.get("/api/runs/{run_id}")
    def run(run_id: UUID, session=Depends(identity)):
        return public_run(store.run(session["owner"], str(run_id)))

    @app.post("/api/runs/{run_id}/clarification")
    async def clarify(run_id: UUID, body: ClarificationInput, session=Depends(mutation)):
        if runtime is not None:
            return public_run(await runtime.clarify(session["owner"], str(run_id), str(body.clarification_id),
                                                    body.answer, body.revision))
        return public_run(await asyncio.to_thread(store.clarify, session["owner"], str(run_id),
                             str(body.clarification_id), body.answer, body.revision, blocked_reason=BLOCKED))

    @app.post("/api/runs/{run_id}/stop")
    async def stop(run_id: UUID, session=Depends(mutation)):
        if runtime is not None:
            return public_run(await runtime.cancel(session["owner"], str(run_id)))
        return public_run(await asyncio.to_thread(store.stop, session["owner"], str(run_id)))

    @app.get("/api/runs/{run_id}/result")
    def result(run_id: UUID, offset: int = 0, limit: int = 10, analysis: int | None = None, session=Depends(identity)):
        if offset < 0 or offset > 1000 or limit not in (10, 30, 100):
            raise StoreError("invalid_result_page", 422)
        data = selected_result(session["owner"], run_id, analysis)
        return {**public_result(data), "rows": data["rows"][offset:offset + limit], "offset": offset,
                "limit": limit, "total_rows": len(data["rows"])}

    @app.get("/api/runs/{run_id}/daily-series")
    def daily_series(run_id: UUID, analysis: int | None = None, session=Depends(identity)):
        data = selected_result(session["owner"], run_id, analysis)
        if (not data or not data["complete"] or len(data["rows"]) < 3
                or "revenue_date" not in data["columns"] or "net_revenue" not in data["columns"]):
            raise StoreError("daily_chart_unavailable", 409)
        x, y = data["columns"].index("revenue_date"), data["columns"].index("net_revenue")
        if data["column_types"][x] != "date" or data["column_types"][y] != "decimal":
            raise StoreError("daily_chart_unavailable", 409)
        points = [{"date": record[x], "value": record[y]} for record in data["rows"]]
        if (any(p["date"] is None or p["value"] is None for p in points)
                or len({p["date"] for p in points}) != len(points)):
            raise StoreError("daily_chart_unavailable", 409)
        return {"points": sorted(points, key=lambda p: p["date"]), "currency": data["currency"],
                "period": data["period"], "watermark": data["watermark"], "complete": True}

    @app.get("/api/runs/{run_id}/chart")
    def chart(run_id: UUID, analysis: int | None = None, measure: int | None = None, session=Depends(identity)):
        try:
            return chart_spec(selected_result(session["owner"], run_id, analysis), measure)
        except ValueError:
            raise StoreError("chart_unavailable", 409) from None

    @app.get("/api/runs/{run_id}/export")
    def export(run_id: UUID, analysis: int | None = None, session=Depends(identity)):
        data = selected_result(session["owner"], run_id, analysis)
        output = io.StringIO(newline="")
        writer = csv.writer(output)

        def safe(value):
            if value is None:
                return ""
            value = str(value)
            # Preserve exact values, including negative financial values, as literal CSV text.
            return "'" + value if value.lstrip().startswith(("=", "+", "-", "@", "\t", "\r")) else value

        writer.writerow(["completeness", "complete" if data["complete"] else "INCOMPLETE"])
        writer.writerow(["period", safe(data["period"])])
        writer.writerow(["currency", safe(data["currency"])])
        writer.writerow(["watermark", safe(data["watermark"] or "unavailable")])
        writer.writerow(["context_version", safe(data["context_version"])])
        writer.writerow([safe(v) for v in data["columns"]])
        writer.writerows([[safe(v) for v in record] for record in data["rows"]])
        with store.engine.begin() as db:
            store._audit(db, session["owner"], "result_exported", str(run_id),
                         query_fingerprint=fingerprint(data["execution_evidence"]["sql"]))
        return Response(output.getvalue(), media_type="text/csv; charset=utf-8",
                        headers={"Content-Disposition": f'attachment; filename="revenue-{run_id}.csv"'})

    @app.get("/api/runs/{run_id}/events")
    async def stream(run_id: UUID, request: Request, after: int = -1, session=Depends(identity)):
        run_id = str(run_id)
        # Ownership must be checked BEFORE streaming starts so unauthorized IDs return 404.
        await asyncio.to_thread(store.run, session["owner"], run_id)
        raw_cursor = request.headers.get("last-event-id")
        if raw_cursor is not None:
            try:
                after = int(raw_cursor)
            except ValueError:
                raise StoreError("invalid_event_cursor", 422) from None
        if not -1 <= after <= 2_147_483_647:
            raise StoreError("invalid_event_cursor", 422)

        async def generate():
            cursor = after
            deadline = time.monotonic() + 25  # Transport lease, never an executor deadline.
            while time.monotonic() < deadline:
                if await request.is_disconnected():
                    return
                try:
                    # Recheck expiry/revocation during long-lived streams.
                    await asyncio.to_thread(store.session, request.cookies.get(COOKIE, ""))
                    page = await asyncio.to_thread(store.event_page, session["owner"], run_id, cursor)
                    for event in page:
                        cursor = event["sequence"]
                        yield (f"id: {cursor}\nevent: status\ndata: "
                               + json.dumps(event["data"], ensure_ascii=False) + "\n\n")
                    current = await asyncio.to_thread(store.run, session["owner"], run_id)
                    if current["state"] not in ACTIVE or current["state"] in ("uncertain", "stopping", "clarifying"):
                        yield "event: snapshot\ndata: " + json.dumps(public_run(current), ensure_ascii=False) + "\n\n"
                        return
                except StoreError:
                    yield 'event: error\ndata: {"error":"authentication_required"}\n\n'
                    return
                except SQLAlchemyError:
                    yield 'event: error\ndata: {"error":"persistence_unavailable"}\n\n'
                    return
                yield ": heartbeat\n\n"
                await asyncio.sleep(2)
            yield 'event: reconnect\ndata: {"action":"reconnect_to_saved_run"}\n\n'

        return StreamingResponse(generate(), media_type="text/event-stream",
                                 headers={"X-Accel-Buffering": "no"})

    static = Path(__file__).resolve().parent.parent / "static"
    app.mount("/static", StaticFiles(directory=static), name="static")

    @app.get("/")
    def index():
        return FileResponse(static / "index.html")

    return app


def configured_app():
    settings = Settings.from_env()
    store = Store(settings.database_url, content_root=settings.content_path)
    runtime = None
    if settings.gateway is not None:
        from rev.revenue_agent import create_runtime

        runtime = create_runtime(settings, store, settings.gateway.connection())
    return create_app(settings, store, runtime=runtime)
