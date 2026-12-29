"""Cliente de Google Health para Sismo.

Distingue lo que la app puede arreglar (volver a conectar, dar un permiso) de
lo que solo pide esperar, reintenta los fallos pasajeros y guarda en memoria el
token de acceso para no pedir uno nuevo en cada consulta.
"""

from __future__ import annotations

import logging
import random
import threading
import time
from datetime import datetime, timedelta, timezone

import httpx

logger = logging.getLogger(__name__)

TOKEN_URL = "https://oauth2.googleapis.com/token"
BASE_URL = "https://health.googleapis.com/v4/users/me"
WEARABLES = "users/me/dataSourceFamilies/google-wearables"
TRANSIENT = {429, 500, 502, 503, 504}
MAX_PAGES = 12


class GoogleError(RuntimeError):
    """Google no ha respondido bien; volver a probar más tarde tiene sentido."""

    code = "google_unavailable"


class ConnectionExpired(GoogleError):
    """El permiso ha caducado o se ha retirado: hay que volver a conectar."""

    code = "google_expired"


class PermissionMissing(GoogleError):
    """La cuenta está conectada, pero sin permiso para este dato."""

    code = "google_permission"


class CachedTokenStore:
    """Evita leer Secret Manager en cada consulta."""

    def __init__(self, store):
        self._store = store
        self._value: str | None = None

    def read_refresh_token(self) -> str:
        if self._value is None:
            self._value = self._store.read_refresh_token()
        return self._value

    def write_refresh_token(self, value: str) -> None:
        self._store.write_refresh_token(value)
        self._value = value

    def forget(self) -> None:
        self._value = None


class GoogleClient:
    def __init__(self, *, client_id, client_secret, http_client, store, sleep=time.sleep):
        self._client_id = client_id
        self._client_secret = client_secret
        self._http = http_client
        self._store = store
        self._sleep = sleep
        self._lock = threading.Lock()
        self._access: tuple[str, str, float] | None = None
        self.expires_at: str | None = None

    # --- token -----------------------------------------------------------

    def _access_token(self, rejected: str | None = None) -> str:
        with self._lock:
            refresh = self._store.read_refresh_token()
            if self._access:
                known, token, until = self._access
                if known == refresh and token != rejected and time.monotonic() < until:
                    return token
            try:
                return self._refresh(refresh)
            except ConnectionExpired:
                # Otra instancia pudo guardar un permiso nuevo.
                self._store.forget()
                latest = self._store.read_refresh_token()
                if latest == refresh:
                    raise
                return self._refresh(latest)

    def _refresh(self, refresh: str) -> str:
        response = self._send(
            "POST",
            TOKEN_URL,
            data={
                "client_id": self._client_id,
                "client_secret": self._client_secret,
                "refresh_token": refresh,
                "grant_type": "refresh_token",
            },
        )
        body = _json(response)
        if response.status_code != 200:
            error = str(body.get("error") or "")[:60]
            logger.warning("token refresh rejected: %s %s", response.status_code, error)
            if error == "invalid_grant":
                raise ConnectionExpired("refresh token no longer valid")
            raise GoogleError("token refresh failed")
        token = body.get("access_token")
        if not isinstance(token, str) or not token:
            raise GoogleError("token response without access token")
        rotated = body.get("refresh_token")
        if isinstance(rotated, str) and rotated and rotated != refresh:
            self._store.write_refresh_token(rotated)
            refresh = rotated
        # Solo llega si el proyecto de Google está «en pruebas»: 7 días.
        left = body.get("refresh_token_expires_in")
        self.expires_at = (
            (datetime.now(timezone.utc) + timedelta(seconds=left)).isoformat(timespec="seconds")
            if isinstance(left, int) and left > 0
            else None
        )
        lifetime = body.get("expires_in")
        lifetime = lifetime if isinstance(lifetime, int) else 0
        self._access = (refresh, token, time.monotonic() + max(lifetime - 120, 0))
        return token

    def connect(self) -> None:
        """Comprueba el permiso una vez, antes de lanzar las consultas a la vez."""
        self._access_token()

    # --- peticiones --------------------------------------------------------

    def _send(self, method: str, url: str, **kwargs) -> httpx.Response:
        for attempt in range(3):
            last = attempt == 2
            try:
                response = self._http.request(method, url, timeout=15.0, **kwargs)
            except httpx.HTTPError as exc:
                if last:
                    raise GoogleError(f"network: {type(exc).__name__}") from exc
            else:
                if response.status_code not in TRANSIENT or last:
                    return response
            self._sleep((0.4, 1.2)[attempt] + random.random() * 0.3)
        raise AssertionError("unreachable")

    def call(self, method: str, path: str, **kwargs) -> dict:
        token = self._access_token()
        url = f"{BASE_URL}/{path}"
        response = self._send(method, url, headers=_bearer(token), **kwargs)
        if response.status_code == 401:
            token = self._access_token(rejected=token)
            response = self._send(method, url, headers=_bearer(token), **kwargs)
        if response.status_code == 200:
            return _json(response)
        error = _json(response).get("error")
        status = str(error.get("status") or "") if isinstance(error, dict) else ""
        message = str(error.get("message") or "")[:200] if isinstance(error, dict) else ""
        logger.warning("%s %s: %s %s %s", method, path, response.status_code, status, message)
        if response.status_code == 401:
            raise ConnectionExpired("access token rejected")
        if response.status_code == 403:
            raise PermissionMissing("scope not granted")
        raise GoogleError(f"google answered {response.status_code}")

    def _pages(self, fetch, key: str) -> list[dict]:
        found: list[dict] = []
        page = None
        for _ in range(MAX_PAGES):
            body = fetch(page)
            found.extend(item for item in body.get(key) or [] if isinstance(item, dict))
            page = body.get("nextPageToken")
            if not page:
                return found
        logger.warning("stopped after %s pages", MAX_PAGES)
        return found

    def points(self, data_type: str, query: str, *, size: int, reconcile: bool = False) -> list[dict]:
        path = f"dataTypes/{data_type}/dataPoints" + (":reconcile" if reconcile else "")
        params = {"filter": query, "pageSize": size}
        if not reconcile:
            params["dataSourceFamily"] = WEARABLES
        return self._pages(
            lambda page: self.call("GET", path, params={**params, **({"pageToken": page} if page else {})}),
            "dataPoints",
        )

    def daily(self, data_type: str, start, end) -> list[dict]:
        body = {
            "range": {"start": {"date": _date(start)}, "end": {"date": _date(end)}},
            "windowSizeDays": 1,
            "pageSize": 90,
            "dataSourceFamily": WEARABLES,
        }
        return self._rollup(f"dataTypes/{data_type}/dataPoints:dailyRollUp", body)

    def windows(self, data_type: str, start: datetime, end: datetime, seconds: int) -> list[dict]:
        body = {
            "range": {"startTime": _utc(start), "endTime": _utc(end)},
            "windowSize": f"{seconds}s",
            "pageSize": 1440,
            "dataSourceFamily": WEARABLES,
        }
        return self._rollup(f"dataTypes/{data_type}/dataPoints:rollUp", body)

    def _rollup(self, path: str, body: dict) -> list[dict]:
        return self._pages(
            lambda page: self.call("POST", path, json={**body, **({"pageToken": page} if page else {})}),
            "rollupDataPoints",
        )

    def devices(self) -> list[dict]:
        found = self.call("GET", "pairedDevices").get("pairedDevices") or []
        return [item for item in found if isinstance(item, dict)]


def _bearer(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


def _json(response: httpx.Response) -> dict:
    try:
        body = response.json()
    except ValueError:
        return {}
    return body if isinstance(body, dict) else {}


def _date(value) -> dict:
    return {"year": value.year, "month": value.month, "day": value.day}


def _utc(value: datetime) -> str:
    return value.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
