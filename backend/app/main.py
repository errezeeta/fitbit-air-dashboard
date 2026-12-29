from __future__ import annotations

import hmac
import json
import os
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import date
from typing import Literal
from urllib.parse import urlencode
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import httpx
from fastapi import FastAPI, Header, HTTPException, Query, Response
from fastapi.responses import RedirectResponse, StreamingResponse
from pydantic import BaseModel, Field

from backend.app.assistant_queue import AssistantQueue, AssistantReply
from backend.app.assistant_reply import (
    dashboard_detail,
    normalize_chart,
    normalize_suggestions,
    parse_reply,
)
from backend.app.auth_service import GoogleAuthService
from backend.app.google_client import CachedTokenStore, GoogleClient, GoogleError
from backend.app.google_health import GoogleHealthClient
from backend.app.hermes_client import HermesClient
from backend.app.sismo import MAX_DAYS, Sismo
from backend.app.oauth import (
    GOOGLE_DEVICE_SCOPE,
    build_google_authorization_url,
    create_oauth_state,
    verify_oauth_state,
)
from backend.app.secret_store import GoogleRefreshTokenSecret
from backend.app.auth_service import SESSION_TTL_SECONDS
from backend.app.tokens import sign_token, verify_token


MOBILE_CALLBACK_URI = "fitbitair://oauth/callback"
SISMO_CALLBACK_URI = "sismo://oauth/callback"
SESSION_RENEW_AFTER_SECONDS = 24 * 60 * 60

# Google's numbers move slowly, so a short cache turns "open the app again" from
# four Google round trips into an instant answer. Keyed by day so a new day never
# serves yesterday's "today" totals.
_DASHBOARD_CACHE_SECONDS = float(os.getenv("DASHBOARD_CACHE_SECONDS", "60"))
_dashboard_cache: dict[tuple, tuple[float, dict]] = {}


def _cached_dashboard(key: tuple, loader) -> dict:
    moment = time.monotonic()
    hit = _dashboard_cache.get(key)
    if hit is not None and moment - hit[0] < _DASHBOARD_CACHE_SECONDS:
        return hit[1]
    payload = loader()
    if isinstance(payload, dict) and payload.get("status") in {"ready", "empty"}:
        _dashboard_cache[key] = (moment, payload)
    return payload


@dataclass(frozen=True)
class AppSettings:
    google_client_id: str = ""
    google_client_secret: str = ""
    google_redirect_uri: str = ""
    allowed_email: str = ""
    app_signing_secret: str = ""
    google_project_id: str = ""
    refresh_token_secret_name: str = ""
    hermes_api_base_url: str = ""
    hermes_api_server_key: str = ""
    hermes_bridge_secret: str = ""
    hermes_bridge_wait_seconds: float = 25.0

    @classmethod
    def from_environment(cls) -> AppSettings:
        return cls(
            google_client_id=os.getenv("GOOGLE_OAUTH_CLIENT_ID", ""),
            google_client_secret=os.getenv("GOOGLE_OAUTH_CLIENT_SECRET", ""),
            google_redirect_uri=os.getenv("GOOGLE_OAUTH_REDIRECT_URI", ""),
            allowed_email=os.getenv("GOOGLE_ALLOWED_EMAIL", ""),
            app_signing_secret=os.getenv("APP_SIGNING_SECRET", ""),
            google_project_id=os.getenv("GOOGLE_CLOUD_PROJECT", ""),
            refresh_token_secret_name=os.getenv(
                "GOOGLE_REFRESH_TOKEN_SECRET_NAME", ""
            ),
            hermes_api_base_url=os.getenv("HERMES_API_BASE_URL", ""),
            hermes_api_server_key=os.getenv("HERMES_API_SERVER_KEY", ""),
            hermes_bridge_secret=os.getenv("HERMES_BRIDGE_SECRET", ""),
            hermes_bridge_wait_seconds=float(
                os.getenv("HERMES_BRIDGE_WAIT_SECONDS", "25") or 25
            ),
        )


class OAuthExchangeRequest(BaseModel):
    handoff: str = Field(min_length=1, max_length=4096)
    app_state: str = Field(min_length=16, max_length=128)
    code_verifier: str = Field(min_length=43, max_length=128)


class AssistantRequest(BaseModel):
    question: str = Field(min_length=1, max_length=800)
    range: Literal["week", "month"] = "week"
    timezone: str = Field(default="UTC", min_length=1, max_length=100)


class BridgeAnswerRequest(BaseModel):
    jobId: str = Field(min_length=1, max_length=64)
    answer: str = Field(min_length=1, max_length=4000)
    chart: dict | None = None
    suggestions: list[str] | None = Field(default=None, max_length=6)


class BridgeStageRequest(BaseModel):
    """What the bridge is doing right now, for the progress line in the app."""

    jobId: str = Field(min_length=1, max_length=64)
    stage: str = Field(min_length=1, max_length=32)
    label: str = Field(min_length=1, max_length=80)
    detail: str | None = Field(default=None, max_length=120)


class BridgeChunkRequest(BaseModel):
    """A slice of the answer as the agent writes it."""

    jobId: str = Field(min_length=1, max_length=64)
    text: str = Field(min_length=1, max_length=8000)


def create_app(
    *,
    settings: AppSettings | None = None,
    refresh_token_store=None,
    auth_service=None,
    health_client=None,
    hermes_client=None,
    sismo: Sismo | None = None,
    http_client: httpx.Client | None = None,
) -> FastAPI:
    settings = settings or AppSettings.from_environment()
    owned_http_client = http_client is None
    http_client = http_client or httpx.Client()

    if refresh_token_store is None and settings.google_project_id and settings.refresh_token_secret_name:
        refresh_token_store = GoogleRefreshTokenSecret(
            project_id=settings.google_project_id,
            secret_name=settings.refresh_token_secret_name,
        )

    if refresh_token_store is not None:
        refresh_token_store = CachedTokenStore(refresh_token_store)

    oauth_ready = all(
        (
            settings.google_client_id,
            settings.google_client_secret,
            settings.google_redirect_uri,
            settings.allowed_email,
            settings.app_signing_secret,
            refresh_token_store,
        )
    )
    if auth_service is None and oauth_ready:
        auth_service = GoogleAuthService(
            client_id=settings.google_client_id,
            client_secret=settings.google_client_secret,
            redirect_uri=settings.google_redirect_uri,
            allowed_email=settings.allowed_email,
            state_signing_secret=settings.app_signing_secret,
            session_signing_secret=settings.app_signing_secret,
            refresh_token_store=refresh_token_store,
            http_client=http_client,
            id_token_verifier=_verify_google_id_token,
        )

    health_ready = all(
        (
            settings.google_client_id,
            settings.google_client_secret,
            settings.app_signing_secret,
            settings.allowed_email,
            refresh_token_store,
        )
    )
    if health_client is None and health_ready:
        health_client = GoogleHealthClient(
            client_id=settings.google_client_id,
            client_secret=settings.google_client_secret,
            http_client=http_client,
            refresh_token_store=refresh_token_store,
        )
    if sismo is None and health_ready:
        sismo = Sismo(
            GoogleClient(
                client_id=settings.google_client_id,
                client_secret=settings.google_client_secret,
                http_client=http_client,
                store=refresh_token_store,
            )
        )
    if hermes_client is None and settings.hermes_api_base_url and settings.hermes_api_server_key:
        hermes_client = HermesClient(
            api_base_url=settings.hermes_api_base_url,
            api_server_key=settings.hermes_api_server_key,
            http_client=http_client,
        )

    # The Hermes host cannot be reached inbound, so it polls for questions.
    bridge_ready = bool(settings.hermes_bridge_secret)
    assistant_queue = AssistantQueue() if bridge_ready else None

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        try:
            yield
        finally:
            if owned_http_client:
                http_client.close()

    app = FastAPI(
        title="Fitbit Air private health backend",
        version="1.0.0",
        lifespan=lifespan,
    )

    # Not "/healthz": Cloud Run's front end intercepts that path and answers with
    # its own HTML 404, so the request never reaches the container.
    @app.get("/api/health")
    def healthz() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/api/status")
    def api_status() -> dict[str, bool]:
        return {
            "googleOAuthConfigured": bool(oauth_ready),
            "healthConfigured": bool(health_ready),
            "assistantConfigured": hermes_client is not None or bridge_ready,
        }

    @app.get("/auth/google/start")
    def google_auth_start(
        app_state: str = Query(min_length=16, max_length=128),
        code_challenge: str = Query(pattern=r"^[A-Za-z0-9_-]{43}$"),
        client: Literal["", "sismo"] = Query(default=""),
        device: bool = Query(default=False),
    ) -> dict[str, str]:
        if not oauth_ready:
            raise HTTPException(status_code=503, detail="Google OAuth is not configured")
        state = create_oauth_state(
            app_state=app_state,
            code_challenge=code_challenge,
            secret=settings.app_signing_secret,
            client=client,
        )
        authorization_url = build_google_authorization_url(
            client_id=settings.google_client_id,
            redirect_uri=settings.google_redirect_uri,
            signed_state=state,
            extra_scopes=(GOOGLE_DEVICE_SCOPE,) if device else (),
        )
        return {"authorizationUrl": authorization_url, "state": state}

    @app.get("/oauth/google/callback")
    def google_oauth_callback(
        code: str | None = Query(default=None, max_length=4096),
        state: str | None = Query(default=None, max_length=4096),
        error: str | None = Query(default=None, max_length=256),
    ) -> RedirectResponse:
        if error:
            response = RedirectResponse(
                f"{_callback_uri(state, settings)}?error=authorization_cancelled", status_code=303
            )
            _set_private_redirect_headers(response)
            return response
        if not code or not state:
            raise HTTPException(status_code=400, detail="OAuth callback is incomplete")
        try:
            state_claims = verify_oauth_state(state, secret=settings.app_signing_secret)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail="OAuth state is invalid or expired") from exc
        if auth_service is None:
            raise HTTPException(status_code=503, detail="Google OAuth is not configured")
        try:
            handoff = auth_service.complete_google_callback(code=code, state=state)
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail="Google account authorization failed") from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail="OAuth callback is invalid") from exc
        except RuntimeError as exc:
            raise HTTPException(status_code=502, detail="Google token exchange failed") from exc
        target = f"{_callback_uri(state, settings)}?{urlencode({'handoff': handoff, 'app_state': state_claims['app_state']})}"
        response = RedirectResponse(target, status_code=303)
        _set_private_redirect_headers(response)
        return response

    @app.post("/auth/google/exchange")
    def google_auth_exchange(request: OAuthExchangeRequest) -> dict[str, str]:
        if auth_service is None:
            raise HTTPException(status_code=503, detail="Google OAuth is not configured")
        try:
            return auth_service.exchange_handoff(
                handoff=request.handoff,
                app_state=request.app_state,
                code_verifier=request.code_verifier,
            )
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail="Google account authorization failed") from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail="OAuth request is invalid or expired") from exc
        except RuntimeError as exc:
            raise HTTPException(status_code=502, detail="Google token exchange failed") from exc

    @app.get("/api/dashboard")
    def get_dashboard(
        range_name: Literal["week", "month"] = Query(default="week", alias="range"),
        timezone_name: str = Query(default="UTC", alias="timezone", min_length=1, max_length=100),
        authorization: str | None = Header(default=None),
    ) -> dict:
        if health_client is None or refresh_token_store is None:
            raise HTTPException(status_code=503, detail="Google Health is not configured")
        session = _session_claims(authorization, settings)
        if session.get("email", "").casefold() != settings.allowed_email.casefold():
            raise HTTPException(status_code=403, detail="Google account is not authorized")
        if session.get("scope") != "dashboard":
            raise HTTPException(status_code=403, detail="Session does not allow dashboard access")
        try:
            ZoneInfo(timezone_name)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise HTTPException(status_code=400, detail="Timezone is invalid") from exc
        try:
            refresh_token = refresh_token_store.read_refresh_token()
            client = health_client

            def load() -> dict:
                return client.load_dashboard(
                    refresh_token=refresh_token,
                    timezone_name=timezone_name,
                    days=7 if range_name == "week" else 30,
                )

            cache_key = ("dashboard", session["email"].casefold(), timezone_name, range_name, date.today().isoformat())
            return _cached_dashboard(cache_key, load)
        except RuntimeError as exc:
            raise HTTPException(status_code=502, detail="Google Health request failed") from exc

    @app.post("/api/assistant")
    def ask_assistant(
        request: AssistantRequest,
        authorization: str | None = Header(default=None),
    ) -> dict:
        if hermes_client is None and assistant_queue is None:
            raise HTTPException(status_code=503, detail="Hermes is not configured")
        if health_client is None or refresh_token_store is None:
            raise HTTPException(status_code=503, detail="Google Health is not configured")
        session = _session_claims(authorization, settings)
        if session.get("email", "").casefold() != settings.allowed_email.casefold():
            raise HTTPException(status_code=403, detail="Google account is not authorized")
        if session.get("scope") != "dashboard":
            raise HTTPException(status_code=403, detail="Session does not allow assistant access")
        try:
            ZoneInfo(request.timezone)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise HTTPException(status_code=400, detail="Timezone is invalid") from exc
        try:
            refresh_token = refresh_token_store.read_refresh_token()
            client = health_client
            days = 7 if request.range == "week" else 30

            def load() -> dict:
                return client.load_dashboard(
                    refresh_token=refresh_token,
                    timezone_name=request.timezone,
                    days=days,
                )

            cache_key = (
                "dashboard",
                session["email"].casefold(),
                request.timezone,
                request.range,
                date.today().isoformat(),
            )
            dashboard = _cached_dashboard(cache_key, load)
        except RuntimeError as exc:
            raise HTTPException(status_code=502, detail="Google Health request failed") from exc
        try:
            reply = _assistant_answer(
                question=request.question,
                range_name=request.range,
                timezone_name=request.timezone,
                dashboard=dashboard,
                hermes_client=hermes_client,
                assistant_queue=assistant_queue,
                wait_seconds=settings.hermes_bridge_wait_seconds,
            )
        except PermissionError as exc:
            raise HTTPException(status_code=503, detail="Hermes API tool access is not restricted") from exc
        except TimeoutError as exc:
            raise HTTPException(status_code=504, detail="Hermes bridge did not answer in time") from exc
        except RuntimeError as exc:
            raise HTTPException(status_code=502, detail="Hermes assistant request failed") from exc
        if not reply.answer.strip():
            raise HTTPException(status_code=502, detail="Hermes returned an empty answer")
        return {**reply.to_payload(), "dataRange": request.range}

    @app.post("/api/assistant/stream")
    def ask_assistant_stream(
        request: AssistantRequest,
        authorization: str | None = Header(default=None),
    ) -> StreamingResponse:
        """The same question, answered as it is written.

        Events: `stage` (what the agent is doing right now), `delta` (text as it
        arrives), `done` (final answer with its chart and chips), `error`.
        """
        if hermes_client is None and assistant_queue is None:
            raise HTTPException(status_code=503, detail="Hermes is not configured")
        if health_client is None or refresh_token_store is None:
            raise HTTPException(status_code=503, detail="Google Health is not configured")
        session = _session_claims(authorization, settings)
        if session.get("email", "").casefold() != settings.allowed_email.casefold():
            raise HTTPException(status_code=403, detail="Google account is not authorized")
        if session.get("scope") != "dashboard":
            raise HTTPException(status_code=403, detail="Session does not allow assistant access")
        try:
            ZoneInfo(request.timezone)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise HTTPException(status_code=400, detail="Timezone is invalid") from exc

        def events():
            yield _sse_event(
                {
                    "stage": "datos",
                    "label": "Recogiendo tus datos",
                    # The client uses this to count the seconds it has been waiting.
                    "since": int(time.time() * 1000),
                }
            )
            try:
                refresh_token = refresh_token_store.read_refresh_token()
                client = health_client
                days = 7 if request.range == "week" else 30

                def load() -> dict:
                    return client.load_dashboard(
                        refresh_token=refresh_token,
                        timezone_name=request.timezone,
                        days=days,
                    )

                cache_key = (
                    "dashboard",
                    session["email"].casefold(),
                    request.timezone,
                    request.range,
                    date.today().isoformat(),
                )
                dashboard = _cached_dashboard(cache_key, load)
            except RuntimeError:
                yield _sse_event({"error": "No se pudieron leer tus datos de Google Health."})
                return
            # The next step is emitted by _assistant_stream, which knows what
            # was actually read and can say it.
            for event in _assistant_stream(
                question=request.question,
                range_name=request.range,
                timezone_name=request.timezone,
                dashboard=dashboard,
                hermes_client=hermes_client,
                assistant_queue=assistant_queue,
                wait_seconds=settings.hermes_bridge_wait_seconds,
            ):
                yield _sse_event(event)

        return StreamingResponse(
            events(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-store",
                "X-Accel-Buffering": "no",
                "Connection": "keep-alive",
            },
        )

    def _sismo_session(authorization: str | None, timezone_name: str) -> tuple[dict, ZoneInfo]:
        if sismo is None:
            raise HTTPException(status_code=503, detail="not_configured")
        session = _session_claims(authorization, settings)
        if (
            session.get("email", "").casefold() != settings.allowed_email.casefold()
            or session.get("scope") != "dashboard"
        ):
            raise HTTPException(status_code=403, detail="not_allowed")
        try:
            return session, ZoneInfo(timezone_name)
        except (ZoneInfoNotFoundError, ValueError, OSError) as exc:
            raise HTTPException(status_code=400, detail="bad_timezone") from exc

    def _ask_google(load) -> dict:
        try:
            return load()
        except GoogleError as exc:
            # 409: lo arregla el usuario volviendo a conectar. 502: esperar.
            status = 502 if exc.code == "google_unavailable" else 409
            raise HTTPException(status_code=status, detail=exc.code) from exc
        except RuntimeError as exc:
            raise HTTPException(status_code=502, detail="google_unavailable") from exc

    @app.get("/v2/sync")
    def sismo_sync(
        response: Response,
        timezone_name: str = Query(alias="timezone", min_length=1, max_length=100),
        days: int = Query(default=MAX_DAYS, ge=1, le=MAX_DAYS),
        authorization: str | None = Header(default=None),
    ) -> dict:
        session, zone = _sismo_session(authorization, timezone_name)
        payload = _ask_google(lambda: sismo.sync(zone=zone, days=days))
        response.headers["Cache-Control"] = "no-store"
        # Usar la app mantiene la sesión viva: no caduca a los 30 días.
        now = int(time.time())
        if now - int(session.get("iat") or 0) > SESSION_RENEW_AFTER_SECONDS:
            response.headers["X-Sismo-Session"] = sign_token(
                {**session, "iat": now, "exp": now + SESSION_TTL_SECONDS},
                secret=settings.app_signing_secret,
            )
        return payload

    @app.get("/v2/day")
    def sismo_day(
        response: Response,
        day: date = Query(alias="date"),
        timezone_name: str = Query(alias="timezone", min_length=1, max_length=100),
        authorization: str | None = Header(default=None),
    ) -> dict:
        _, zone = _sismo_session(authorization, timezone_name)
        response.headers["Cache-Control"] = "no-store"
        try:
            return _ask_google(lambda: sismo.day(zone=zone, day=day))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail="bad_date") from exc

    def _require_bridge_key(candidate: str | None) -> None:
        if not bridge_ready:
            raise HTTPException(status_code=503, detail="Hermes bridge is not configured")
        if not candidate or not hmac.compare_digest(candidate, settings.hermes_bridge_secret):
            raise HTTPException(status_code=401, detail="Bridge key is invalid")

    @app.post("/bridge/claim")
    def bridge_claim(
        x_bridge_key: str | None = Header(default=None),
    ) -> dict:
        """The Hermes host asks for outstanding work; empty job means "nothing"."""
        _require_bridge_key(x_bridge_key)
        assert assistant_queue is not None
        return {"job": assistant_queue.claim()}

    @app.post("/bridge/answer")
    def bridge_answer(
        payload: BridgeAnswerRequest,
        x_bridge_key: str | None = Header(default=None),
    ) -> dict[str, bool]:
        _require_bridge_key(x_bridge_key)
        assert assistant_queue is not None
        # Re-validate here: the bridge is trusted, the shape it forwards is not.
        accepted = assistant_queue.answer(
            payload.jobId,
            payload.answer,
            chart=normalize_chart(payload.chart),
            suggestions=normalize_suggestions(payload.suggestions),
        )
        return {"accepted": accepted}

    @app.post("/bridge/stage")
    def bridge_stage(
        payload: BridgeStageRequest,
        x_bridge_key: str | None = Header(default=None),
    ) -> dict[str, bool]:
        _require_bridge_key(x_bridge_key)
        assert assistant_queue is not None
        accepted = assistant_queue.set_stage(
            payload.jobId,
            {
                "stage": payload.stage,
                "label": payload.label,
                "detail": payload.detail,
            },
        )
        return {"accepted": accepted}

    @app.post("/bridge/chunk")
    def bridge_chunk(
        payload: BridgeChunkRequest,
        x_bridge_key: str | None = Header(default=None),
    ) -> dict[str, bool]:
        _require_bridge_key(x_bridge_key)
        assert assistant_queue is not None
        return {"accepted": assistant_queue.append_chunk(payload.jobId, payload.text)}

    @app.post("/bridge/enqueue")
    def bridge_enqueue(
        request: AssistantRequest,
        x_bridge_key: str | None = Header(default=None),
    ) -> dict[str, str]:
        """Guarded self-test: queue a question without an app session, so the
        whole claim/answer hop can be exercised from outside."""
        _require_bridge_key(x_bridge_key)
        assert assistant_queue is not None
        job_id = assistant_queue.enqueue(
            question=request.question,
            range_name=request.range,
            timezone=request.timezone,
            dashboard={"status": "self-test"},
        )
        return {"jobId": job_id}

    @app.get("/bridge/pending")
    def bridge_pending(
        x_bridge_key: str | None = Header(default=None),
    ) -> dict[str, int]:
        _require_bridge_key(x_bridge_key)
        assert assistant_queue is not None
        return {"pending": assistant_queue.pending_count()}

    return app


def _assistant_answer(
    *,
    question: str,
    range_name: str,
    timezone_name: str,
    dashboard: dict,
    hermes_client,
    assistant_queue: AssistantQueue | None,
    wait_seconds: float,
) -> AssistantReply:
    """Prefer a direct Hermes call; otherwise park the question for the bridge.

    The bridge host polls for work because it has no inbound port, so the wait
    happens here and the app only sees a slightly slower answer. Both paths end
    up in the same envelope: prose, plus an optional chart and follow-up chips.
    """
    if hermes_client is not None:
        return parse_reply(hermes_client.ask(question=question, dashboard=dashboard))
    if assistant_queue is None:
        raise RuntimeError("assistant is not configured")
    job_id = assistant_queue.enqueue(
        question=question,
        range_name=range_name,
        timezone=timezone_name,
        dashboard=dashboard,
    )
    reply = assistant_queue.wait(job_id, timeout=wait_seconds)
    if reply is None:
        raise TimeoutError("Hermes bridge did not answer in time")
    return reply


def _assistant_stream(
    *,
    question: str,
    range_name: str,
    timezone_name: str,
    dashboard: dict,
    hermes_client,
    assistant_queue: AssistantQueue | None,
    wait_seconds: float,
    poll_seconds: float = 0.12,
):
    """Yield the events of one question: stages, text deltas, then the result.

    The bridge writes the prose as the agent produces it and posts only the
    part worth showing, so a delta here is text the user can read, never raw
    JSON in transit. Stages carry a `detail` so the progress line says what is
    actually being read or built, not just "thinking".
    """
    if hermes_client is not None:
        detail = dashboard_detail(dashboard, range_name)
        yield {"stage": "pensando", "label": "Leyendo tus métricas", "detail": detail}
        reply = parse_reply(hermes_client.ask(question=question, dashboard=dashboard))
        if reply.chart:
            yield {
                "stage": "grafico",
                "label": "Preparando el gráfico",
                "detail": f"{len(reply.chart['points'])} puntos",
            }
        yield {"delta": reply.answer}
        yield {"done": reply.to_payload()}
        return

    if assistant_queue is None:
        yield {"error": "El asistente no está configurado."}
        return

    job_id = assistant_queue.enqueue(
        question=question,
        range_name=range_name,
        timezone=timezone_name,
        dashboard=dashboard,
    )
    deadline = time.time() + wait_seconds
    sent = 0
    announced_writing = False
    announced_chart = False
    last_bridge_stage: dict | None = None
    yield {
        "stage": "pensando",
        "label": "Leyendo tus métricas",
        "detail": dashboard_detail(dashboard, range_name),
    }

    while time.time() < deadline:
        state = assistant_queue.stream_state(job_id)

        # Whatever the bridge reported (it knows the point count, for instance).
        bridge_stage = state["stage"]
        if bridge_stage and bridge_stage != last_bridge_stage:
            last_bridge_stage = bridge_stage
            if bridge_stage.get("stage") == "escribiendo":
                announced_writing = True
            if bridge_stage.get("stage") == "grafico":
                announced_chart = True
            yield bridge_stage

        partial = state["partial"]
        if len(partial) > sent:
            if not announced_writing:
                announced_writing = True
                yield {"stage": "escribiendo", "label": "Redactando la respuesta"}
            yield {"delta": partial[sent:]}
            sent = len(partial)

        reply = state["reply"]
        if reply is not None:
            if reply.chart and not announced_chart:
                announced_chart = True
                yield {
                    "stage": "grafico",
                    "label": "Preparando el gráfico",
                    "detail": f"{len(reply.chart['points'])} puntos",
                }
            if sent == 0 and reply.answer:
                # No chunks arrived (an old bridge, or a very short answer).
                yield {"delta": reply.answer}
            yield {"done": reply.to_payload()}
            return

        if state["gone"]:
            yield {"error": "La pregunta caducó antes de responderse."}
            return
        time.sleep(poll_seconds)

    yield {"error": "El asistente tardó demasiado en responder."}


def _sse_event(payload: dict) -> str:
    return f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"


def _callback_uri(state: str | None, settings: AppSettings) -> str:
    """A qué app vuelve el navegador; lo dice el estado, que va firmado."""
    try:
        claims = verify_oauth_state(state or "", secret=settings.app_signing_secret)
    except ValueError:
        return MOBILE_CALLBACK_URI
    return SISMO_CALLBACK_URI if claims.get("client") == "sismo" else MOBILE_CALLBACK_URI


def _session_claims(authorization: str | None, settings: AppSettings) -> dict:
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Bearer session token required")
    token = authorization.removeprefix("Bearer ").strip()
    try:
        return verify_token(token, secret=settings.app_signing_secret)
    except ValueError as exc:
        raise HTTPException(status_code=401, detail="Session token is invalid or expired") from exc


def _verify_google_id_token(token: str, audience: str) -> dict:
    from google.auth.transport.requests import Request
    from google.oauth2 import id_token

    return id_token.verify_oauth2_token(token, Request(), audience=audience)


def _set_private_redirect_headers(response: RedirectResponse) -> None:
    response.headers["Cache-Control"] = "no-store"
    response.headers["Pragma"] = "no-cache"
    response.headers["Referrer-Policy"] = "no-referrer"


app = create_app()
