"""Lo que la app Sismo lee: un registro por día, las noches y el día por dentro."""

from __future__ import annotations

import logging
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from backend.app.google_client import ConnectionExpired, GoogleClient, GoogleError, PermissionMissing

logger = logging.getLogger(__name__)

MAX_DAYS = 90
STAGES = {"LIGHT", "DEEP", "REM", "AWAKE", "RESTLESS", "ASLEEP"}
# clave en la app -> (tipo, cuerpo en la respuesta, campo)
VITALS = {
    "rest": ("daily-resting-heart-rate", "dailyRestingHeartRate", "beatsPerMinute"),
    "hrv": (
        "daily-heart-rate-variability",
        "dailyHeartRateVariability",
        "averageHeartRateVariabilityMilliseconds",
    ),
    "oxygen": ("daily-oxygen-saturation", "dailyOxygenSaturation", "averagePercentage"),
    "breathing": ("daily-respiratory-rate", "dailyRespiratoryRate", "breathsPerMinute"),
    "vo2": ("daily-vo2-max", "dailyVo2Max", "vo2Max"),
}
CORE = ("steps", "sleep", "rest")


class Sismo:
    def __init__(self, google: GoogleClient):
        self.google = google

    def sync(self, *, zone: ZoneInfo, days: int, now: datetime | None = None) -> dict:
        now = (now or datetime.now(zone)).astimezone(zone)
        today = now.date()
        start, end = today - timedelta(days=days - 1), today + timedelta(days=1)
        jobs = {
            "steps": lambda: self.google.daily("steps", start, end),
            "meters": lambda: self.google.daily("distance", start, end),
            "kcal": lambda: self.google.daily("active-energy-burned", start, end),
            "zone": lambda: self.google.daily("active-zone-minutes", start, end),
            "sleep": lambda: self.google.points(
                "sleep", _civil("sleep.interval.civil_end_time", start, end), size=25, reconcile=True
            ),
            "workouts": lambda: self.google.points(
                "exercise", _civil("exercise.interval.civil_start_time", start, end), size=25
            ),
            "skin": lambda: self._vital("daily-sleep-temperature-derivations", start, end),
            "device": self.google.devices,
        }
        for key, (data_type, _, _) in VITALS.items():
            jobs[key] = lambda data_type=data_type: self._vital(data_type, start, end)

        found, failed = self._gather(jobs)
        if all(key in failed for key in CORE):
            raise failed[CORE[0]]

        table: dict[str, dict] = {}

        def put(day: str | None, key: str, value) -> None:
            if day and value is not None and start.isoformat() <= day <= today.isoformat():
                table.setdefault(day, {"date": day})[key] = value

        for point in found.get("steps", []):
            put(_civil_day(point), "steps", _int(_in(point, "steps", "countSum")))
        for point in found.get("meters", []):
            millimetres = _float(_in(point, "distance", "millimetersSum"))
            put(_civil_day(point), "meters", None if millimetres is None else round(millimetres / 1000))
        for point in found.get("kcal", []):
            kcal = _float(_in(point, "activeEnergyBurned", "kcalSum"))
            put(_civil_day(point), "kcal", None if kcal is None else round(kcal))
        for point in found.get("zone", []):
            value = point.get("activeZoneMinutes")
            if isinstance(value, dict):
                put(
                    _civil_day(point),
                    "zone",
                    [
                        _int(value.get(f"sumIn{name}HeartZone")) or 0
                        for name in ("FatBurn", "Cardio", "Peak")
                    ],
                )
        for key, (_, body, field) in VITALS.items():
            for point in found.get(key, []):
                record = point.get(body) or {}
                value = _float(record.get(field))
                put(_iso(record.get("date")), key, None if value is None else round(value, 1))
        for point in found.get("skin", []):
            record = point.get("dailySleepTemperatureDerivations") or {}
            night = _float(record.get("nightlyTemperatureCelsius"))
            usual = _float(record.get("baselineTemperatureCelsius"))
            if night is not None and usual is not None:
                put(_iso(record.get("date")), "skin", round(night - usual, 2))

        return {
            "today": today.isoformat(),
            "from": start.isoformat(),
            "updatedAt": now.isoformat(timespec="seconds"),
            "days": [table[day] for day in sorted(table)],
            "nights": _nights(found.get("sleep", []), zone, start, today),
            "workouts": _workouts(found.get("workouts", []), zone),
            "device": _device(found.get("device", [])),
            # La app conserva lo último que tenía de estos datos.
            "missing": sorted(key for key in failed if key != "device"),
            "google": {
                "expiresAt": self.google.expires_at,
                "battery": not isinstance(failed.get("device"), PermissionMissing),
            },
        }

    def day(self, *, zone: ZoneInfo, day: date, now: datetime | None = None) -> dict:
        """Pulso y pasos desde las 18:00 de la víspera hasta el final del día."""
        now = (now or datetime.now(zone)).astimezone(zone)
        start = datetime.combine(day - timedelta(days=1), time(18), tzinfo=zone)
        end = min(datetime.combine(day + timedelta(days=1), time(0), tzinfo=zone), now)
        if end <= start:
            raise ValueError("day is in the future")
        found, failed = self._gather(
            {
                "pulse": lambda: self.google.windows("heart-rate", start, end, 300),
                "steps": lambda: self.google.windows("steps", start, end, 900),
            }
        )
        if "pulse" in failed:
            raise failed["pulse"]
        pulse = []
        for point in found["pulse"]:
            value = point.get("heartRate") or {}
            numbers = [_float(value.get(f"beatsPerMinute{name}")) for name in ("Avg", "Min", "Max")]
            minute = _minute(point.get("startTime"), zone, day)
            if minute is not None and None not in numbers and numbers[0] > 0:
                pulse.append([minute, *(round(number) for number in numbers)])
        steps = []
        for point in found.get("steps", []):
            count = _int(_in(point, "steps", "countSum"))
            minute = _minute(point.get("startTime"), zone, day)
            if minute is not None and count:
                steps.append([minute, count])
        return {"date": day.isoformat(), "pulse": sorted(pulse), "steps": sorted(steps)}

    def _vital(self, data_type: str, start: date, end: date) -> list[dict]:
        name = data_type.replace("-", "_")
        return self.google.points(data_type, _civil(f"{name}.date", start, end), size=100)

    def _gather(self, jobs: dict) -> tuple[dict, dict]:
        self.google.connect()
        found, failed = {}, {}
        with ThreadPoolExecutor(max_workers=8) as pool:
            pending = {key: pool.submit(job) for key, job in jobs.items()}
            for key, future in pending.items():
                try:
                    found[key] = future.result()
                except GoogleError as exc:
                    failed[key] = exc
        for exc in failed.values():
            if isinstance(exc, ConnectionExpired):
                raise exc
        return found, failed


def _nights(points: list[dict], zone: ZoneInfo, start: date, today: date) -> list[dict]:
    by_day: dict[str, list[tuple[bool, int, dict]]] = {}
    for point in points:
        session = point.get("sleep") or {}
        interval = session.get("interval") or {}
        began, ended = _when(interval.get("startTime"), zone), _when(interval.get("endTime"), zone)
        if began is None or ended is None or ended <= began or not start <= ended.date() <= today:
            continue
        day = ended.date()
        segments = []
        for stage in session.get("stages") or []:
            kind = stage.get("type")
            first, last = _minute(stage.get("startTime"), zone, day), _minute(stage.get("endTime"), zone, day)
            if kind in STAGES and first is not None and last is not None and last > first:
                segments.append([kind, first, last])
        segments.sort(key=lambda item: item[1])
        summary = session.get("summary") or {}
        stages: dict[str, int] = {}
        for item in summary.get("stagesSummary") or []:
            if item.get("type") in STAGES and _int(item.get("minutes")):
                stages[item["type"]] = stages.get(item["type"], 0) + _int(item["minutes"])
        if not stages:
            for kind, first, last in segments:
                stages[kind] = stages.get(kind, 0) + last - first
        asleep = _int(summary.get("minutesAsleep"))
        if asleep is None:
            asleep = sum(stages.get(kind, 0) for kind in ("LIGHT", "DEEP", "REM", "ASLEEP"))
        metadata = session.get("metadata") or {}
        # La referencia dice mainSleep y el ejemplo de la propia guía, main.
        main = metadata.get("mainSleep") is True or metadata.get("main") is True
        by_day.setdefault(day.isoformat(), []).append(
            (
                main,
                asleep,
                {
                    "start": _offset(began, day),
                    "end": _offset(ended, day),
                    "endedAt": ended.isoformat(timespec="seconds"),
                    "asleep": asleep,
                    "awake": _int(summary.get("minutesAwake")) or stages.get("AWAKE", 0),
                    "latency": _int(summary.get("minutesToFallAsleep")) or 0,
                    "stages": stages,
                    "segments": segments,
                },
            )
        )
    nights = []
    for day in sorted(by_day):
        ranked = sorted(by_day[day], key=lambda item: item[:2], reverse=True)
        naps = [{key: nap[key] for key in ("start", "end", "asleep")} for _, _, nap in ranked[1:]]
        nights.append({"date": day, **ranked[0][2], "naps": sorted(naps, key=lambda nap: nap["start"])})
    return nights


def _workouts(points: list[dict], zone: ZoneInfo) -> list[dict]:
    found = []
    for point in points:
        exercise = point.get("exercise") or {}
        interval = exercise.get("interval") or {}
        began, ended = _when(interval.get("startTime"), zone), _when(interval.get("endTime"), zone)
        if began is None or ended is None or ended <= began:
            continue
        metrics = exercise.get("metricsSummary") or {}
        active = _seconds(exercise.get("activeDuration"))
        zones = metrics.get("heartRateZoneDurations") or {}
        found.append(
            {
                "date": began.date().isoformat(),
                "start": _offset(began, began.date()),
                "end": _offset(ended, began.date()),
                "type": str(exercise.get("exerciseType") or "OTHER"),
                "name": str(exercise.get("displayName") or ""),
                "minutes": round((active or (ended - began).total_seconds()) / 60),
                "kcal": round(_float(metrics.get("caloriesKcal")) or 0),
                "pulse": _int(metrics.get("averageHeartRateBeatsPerMinute")) or 0,
                "meters": round((_float(metrics.get("distanceMillimeters")) or 0) / 1000),
                "zones": [
                    round(_seconds(zones.get(f"{name}Time")) / 60)
                    for name in ("light", "moderate", "vigorous", "peak")
                ],
            }
        )
    return sorted(found, key=lambda item: (item["date"], item["start"]), reverse=True)


def _device(devices: list[dict]) -> dict | None:
    # Sin dirección MAC: a la app no le hace falta.
    trackers = [item for item in devices if item.get("deviceType") != "SCALE"] or devices
    if not trackers:
        return None
    newest = max(trackers, key=lambda item: str(item.get("lastSyncTime") or ""))
    return {
        "name": str(newest.get("deviceVersion") or ""),
        "battery": _int(newest.get("batteryLevel")),
        "syncedAt": newest.get("lastSyncTime"),
    }


def _civil(field: str, start: date, end: date) -> str:
    return f'{field} >= "{start.isoformat()}" AND {field} < "{end.isoformat()}"'


def _in(point: dict, body: str, field: str):
    value = point.get(body)
    return value.get(field) if isinstance(value, dict) else None


def _civil_day(point: dict) -> str | None:
    return _iso(_in(point, "civilStartTime", "date"))


def _iso(value) -> str | None:
    try:
        return date(int(value["year"]), int(value["month"]), int(value["day"])).isoformat()
    except (KeyError, TypeError, ValueError):
        return None


def _when(value, zone: ZoneInfo) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed.astimezone(zone) if parsed.tzinfo else None


def _offset(value: datetime, day: date) -> int:
    """Minutos de reloj desde las 00:00 de ese día; negativos si es la víspera."""
    return (value.date() - day).days * 1440 + value.hour * 60 + value.minute


def _minute(value, zone: ZoneInfo, day: date) -> int | None:
    parsed = _when(value, zone)
    return None if parsed is None else _offset(parsed, day)


def _float(value) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _int(value) -> int | None:
    number = _float(value)
    return None if number is None else round(number)


def _seconds(value) -> float:
    return (_float(value[:-1]) or 0.0) if isinstance(value, str) and value.endswith("s") else 0.0
