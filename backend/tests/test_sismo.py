import time
import unittest
from datetime import date, datetime, timezone
from urllib.parse import parse_qs, urlparse
from zoneinfo import ZoneInfo

import httpx

from backend.app.google_client import CachedTokenStore, ConnectionExpired, GoogleClient, GoogleError
from backend.app.sismo import Sismo
from backend.app.main import AppSettings, create_app
from backend.app.oauth import create_oauth_state
from backend.app.tokens import DEFAULT_AUDIENCE, DEFAULT_ISSUER, sign_token, verify_token

MADRID = ZoneInfo("Europe/Madrid")
NOW = datetime(2026, 12, 10, 12, 0, tzinfo=timezone.utc)
SECRET = "server-only-session-secret"


def civil(day):
    return {"civilStartTime": {"date": {"year": 2026, "month": 12, "day": day}}}


class Store:
    def __init__(self, value="refresh"):
        self.value = value
        self.reads = 0

    def read_refresh_token(self):
        self.reads += 1
        return self.value

    def write_refresh_token(self, value):
        self.value = value


class Google:
    """Google de mentira: respuestas por tipo de dato, y qué se le ha pedido."""

    def __init__(self):
        self.requests = []
        self.answers = {}
        self.token = httpx.Response(200, json={"access_token": "acceso", "expires_in": 3600})

    def __call__(self, request):
        self.requests.append(request)
        if request.url.host == "oauth2.googleapis.com":
            return self.token() if callable(self.token) else self.token
        for key, answer in self.answers.items():
            if f"/{key}/" in request.url.path or request.url.path.endswith(f"/{key}"):
                return answer(request) if callable(answer) else httpx.Response(200, json=answer)
        return httpx.Response(200, json={})

    def count(self, text):
        return sum(text in str(request.url) for request in self.requests)


def build(google, store=None):
    client = GoogleClient(
        client_id="id",
        client_secret="secreto",
        http_client=httpx.Client(transport=httpx.MockTransport(google)),
        store=CachedTokenStore(store or Store()),
        sleep=lambda _: None,
    )
    return Sismo(client)


class SyncTest(unittest.TestCase):
    def setUp(self):
        self.google = Google()

    def sync(self, days=7):
        return build(self.google).sync(zone=MADRID, days=days, now=NOW)

    def test_joins_every_metric_in_one_record_per_day(self):
        self.google.answers = {
            "steps": {"rollupDataPoints": [{**civil(10), "steps": {"countSum": "6100"}}]},
            "distance": {"rollupDataPoints": [{**civil(10), "distance": {"millimetersSum": "4123000"}}]},
            "active-energy-burned": {
                "rollupDataPoints": [{**civil(10), "activeEnergyBurned": {"kcalSum": 412.6}}]
            },
            "active-zone-minutes": {
                "rollupDataPoints": [
                    {**civil(10), "activeZoneMinutes": {"sumInFatBurnHeartZone": "12", "sumInPeakHeartZone": "4"}}
                ]
            },
            "daily-resting-heart-rate": {
                "dataPoints": [
                    {"dailyRestingHeartRate": {"date": {"year": 2026, "month": 12, "day": 9}, "beatsPerMinute": "57"}}
                ]
            },
            "daily-sleep-temperature-derivations": {
                "dataPoints": [
                    {
                        "dailySleepTemperatureDerivations": {
                            "date": {"year": 2026, "month": 12, "day": 9},
                            "nightlyTemperatureCelsius": 34.1,
                            "baselineTemperatureCelsius": 33.8,
                        }
                    }
                ]
            },
        }
        result = self.sync()
        self.assertEqual(
            [
                {"date": "2026-12-09", "rest": 57.0, "skin": 0.3},
                {"date": "2026-12-10", "steps": 6100, "meters": 4123, "kcal": 413, "zone": [12, 0, 4]},
            ],
            result["days"],
        )
        self.assertEqual([], result["missing"])
        self.assertEqual("2026-12-04", result["from"])

    def test_night_keeps_stages_in_order_and_separates_the_nap(self):
        def session(start, end, asleep, **more):
            return {
                "sleep": {
                    "interval": {"startTime": start, "endTime": end},
                    "summary": {"minutesAsleep": str(asleep)},
                    **more,
                }
            }

        self.google.answers = {
            "sleep": {
                "dataPoints": [
                    session("2026-12-09T14:00:00Z", "2026-12-09T14:40:00Z", 35),
                    session(
                        "2026-12-08T22:30:00Z",
                        "2026-12-09T06:00:00Z",
                        420,
                        metadata={"mainSleep": True},
                        stages=[
                            {"type": "DEEP", "startTime": "2026-12-08T23:00:00Z", "endTime": "2026-12-09T00:00:00Z"},
                            {"type": "LIGHT", "startTime": "2026-12-08T22:30:00Z", "endTime": "2026-12-08T23:00:00Z"},
                        ],
                    ),
                ]
            }
        }
        nights = self.sync()["nights"]
        self.assertEqual(1, len(nights))
        night = nights[0]
        # 23:30 de la víspera a 07:00, hora de Madrid.
        self.assertEqual(("2026-12-09", -30, 420, 420), tuple(night[k] for k in ("date", "start", "end", "asleep")))
        self.assertEqual([["LIGHT", -30, 0], ["DEEP", 0, 60]], night["segments"])
        self.assertEqual({"LIGHT": 30, "DEEP": 60}, night["stages"])
        self.assertEqual([{"start": 900, "end": 940, "asleep": 35}], night["naps"])

    def test_one_failing_metric_is_reported_and_the_rest_arrive(self):
        self.google.answers = {
            "steps": {"rollupDataPoints": [{**civil(10), "steps": {"countSum": "10"}}]},
            "daily-vo2-max": lambda _: httpx.Response(400, json={"error": {"status": "INVALID_ARGUMENT"}}),
            "pairedDevices": lambda _: httpx.Response(403, json={"error": {"status": "PERMISSION_DENIED"}}),
        }
        result = self.sync()
        self.assertEqual(["vo2"], result["missing"])
        self.assertIsNone(result["device"])
        self.assertFalse(result["google"]["battery"])
        self.assertEqual(10, result["days"][0]["steps"])

    def test_device_never_carries_the_mac_address(self):
        self.google.answers = {
            "pairedDevices": {
                "pairedDevices": [
                    {
                        "deviceType": "TRACKER",
                        "deviceVersion": "Fitbit Air",
                        "batteryLevel": 71,
                        "lastSyncTime": "2026-12-10T11:50:00Z",
                        "macAddress": "AA:BB",
                    }
                ]
            }
        }
        self.assertEqual(
            {"name": "Fitbit Air", "battery": 71, "syncedAt": "2026-12-10T11:50:00Z"}, self.sync()["device"]
        )

    def test_nothing_arrives_when_every_core_metric_fails(self):
        broken = lambda _: httpx.Response(503, json={})
        self.google.answers = {"steps": broken, "sleep": broken, "daily-resting-heart-rate": broken}
        with self.assertRaises(GoogleError) as caught:
            self.sync()
        self.assertEqual("google_unavailable", caught.exception.code)

    def test_transient_failure_is_retried(self):
        calls = []

        def flaky(_):
            calls.append(1)
            if len(calls) == 1:
                return httpx.Response(503, json={})
            return httpx.Response(200, json={"rollupDataPoints": [{**civil(10), "steps": {"countSum": "10"}}]})

        self.google.answers = {"steps": flaky}
        self.assertEqual([], self.sync()["missing"])
        self.assertEqual(2, len(calls))


class DayTest(unittest.TestCase):
    def test_day_starts_the_evening_before_and_stops_now(self):
        google = Google()
        google.answers = {
            "heart-rate": {
                "rollupDataPoints": [
                    {
                        "startTime": "2026-12-10T08:00:00Z",
                        "heartRate": {"beatsPerMinuteAvg": 61.4, "beatsPerMinuteMin": 55, "beatsPerMinuteMax": 70},
                    },
                    {
                        "startTime": "2026-12-09T22:00:00Z",
                        "heartRate": {"beatsPerMinuteAvg": 52, "beatsPerMinuteMin": 50, "beatsPerMinuteMax": 54},
                    },
                    {"startTime": "2026-12-10T09:00:00Z"},
                ]
            },
            "steps": {"rollupDataPoints": [{"startTime": "2026-12-10T08:00:00Z", "steps": {"countSum": "300"}}]},
        }
        result = build(google).day(zone=MADRID, day=date(2026, 12, 10), now=NOW)
        self.assertEqual([[-60, 52, 50, 54], [540, 61, 55, 70]], result["pulse"])
        self.assertEqual([[540, 300]], result["steps"])
        body = next(r for r in google.requests if "heart-rate" in r.url.path).content.decode()
        self.assertIn("2026-12-09T17:00:00Z", body)
        self.assertIn("2026-12-10T12:00:00Z", body)
        self.assertIn('"300s"', body)


class TokenTest(unittest.TestCase):
    def test_access_token_is_reused_between_calls(self):
        google = Google()
        store = Store()
        sismo = build(google, store)
        sismo.sync(zone=MADRID, days=7, now=NOW)
        sismo.sync(zone=MADRID, days=7, now=NOW)
        self.assertEqual(1, google.count("oauth2"))
        self.assertEqual(1, store.reads)

    def test_revoked_permission_asks_to_reconnect(self):
        google = Google()
        google.token = lambda: httpx.Response(400, json={"error": "invalid_grant"})
        with self.assertRaises(ConnectionExpired):
            build(google).sync(zone=MADRID, days=7, now=NOW)
        self.assertEqual(1, google.count("oauth2"))

    def test_testing_project_reports_when_the_permission_ends(self):
        google = Google()
        google.token = httpx.Response(
            200, json={"access_token": "a", "expires_in": 3600, "refresh_token_expires_in": 604800}
        )
        result = build(google).sync(zone=MADRID, days=7, now=NOW)
        left = datetime.fromisoformat(result["google"]["expiresAt"]) - datetime.now(timezone.utc)
        self.assertAlmostEqual(7, left.total_seconds() / 86400, delta=0.01)

    def test_rejected_access_token_is_replaced_once(self):
        google = Google()
        google.answers = {"steps": lambda _: httpx.Response(401, json={})}
        with self.assertRaises(ConnectionExpired):
            build(google).sync(zone=MADRID, days=7, now=NOW)


class RoutesTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.google = Google()
        settings = AppSettings(
            google_client_id="id",
            google_client_secret="secreto",
            google_redirect_uri="https://x.run.app/oauth/google/callback",
            allowed_email="yo@example.com",
            app_signing_secret=SECRET,
        )

        class Auth:
            def complete_google_callback(self, *, code, state):
                return "ticket"

        app = create_app(
            settings=settings,
            refresh_token_store=Store(),
            auth_service=Auth(),
            sismo=build(self.google),
        )
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")

    async def asyncTearDown(self):
        await self.client.aclose()

    def header(self, age=0, email="yo@example.com"):
        now = int(time.time())
        claims = {
            "iss": DEFAULT_ISSUER,
            "aud": DEFAULT_AUDIENCE,
            "sub": "s",
            "email": email,
            "iat": now - age,
            "exp": now + 300,
            "scope": "dashboard",
        }
        return {"Authorization": f"Bearer {sign_token(claims, secret=SECRET)}"}

    async def test_needs_the_right_session(self):
        path = "/v2/sync?timezone=Europe/Madrid"
        self.assertEqual(401, (await self.client.get(path)).status_code)
        other = await self.client.get(path, headers=self.header(email="otro@example.com"))
        self.assertEqual(403, other.status_code)
        self.assertEqual([], self.google.requests)

    async def test_using_the_app_renews_the_session(self):
        path = "/v2/sync?timezone=Europe/Madrid&days=7"
        fresh = await self.client.get(path, headers=self.header())
        self.assertEqual(200, fresh.status_code)
        self.assertNotIn("X-Sismo-Session", fresh.headers)
        old = await self.client.get(path, headers=self.header(age=90000))
        claims = verify_token(old.headers["X-Sismo-Session"], secret=SECRET)
        self.assertGreater(claims["exp"], time.time() + 29 * 86400)

    async def test_expired_google_permission_is_a_409_the_app_can_fix(self):
        self.google.token = lambda: httpx.Response(400, json={"error": "invalid_grant"})
        response = await self.client.get("/v2/sync?timezone=Europe/Madrid", headers=self.header())
        self.assertEqual((409, "google_expired"), (response.status_code, response.json()["detail"]))

    async def test_bad_input_is_a_400(self):
        for path in ("/v2/sync?timezone=Marte/Olimpo", "/v2/day?timezone=Europe/Madrid&date=2999-01-01"):
            self.assertEqual(400, (await self.client.get(path, headers=self.header())).status_code)

    async def test_login_returns_to_the_app_that_started_it(self):
        for client, scheme in (("sismo", "sismo://"), ("", "fitbitair://")):
            started = await self.client.get(
                "/auth/google/start",
                params={"app_state": "a" * 20, "code_challenge": "b" * 43, "client": client},
            )
            body = started.json()
            self.assertNotIn("settings.readonly", body["authorizationUrl"])
            for query in ({"code": "c", "state": body["state"]}, {"error": "x", "state": body["state"]}):
                back = await self.client.get("/oauth/google/callback", params=query)
                self.assertTrue(back.headers["location"].startswith(scheme), back.headers["location"])

    async def test_battery_permission_is_only_asked_on_request(self):
        started = await self.client.get(
            "/auth/google/start",
            params={"app_state": "a" * 20, "code_challenge": "b" * 43, "client": "sismo", "device": "true"},
        )
        scope = parse_qs(urlparse(started.json()["authorizationUrl"]).query)["scope"][0]
        self.assertIn("googlehealth.settings.readonly", scope)


if __name__ == "__main__":
    unittest.main()
