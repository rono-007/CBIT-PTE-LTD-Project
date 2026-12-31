from __future__ import annotations

from datetime import datetime, timedelta, timezone

HOTEL_OPEN_HOUR = 6
HOTEL_CLOSE_HOUR = 22

ARRIVAL_WAIT_LIMIT_MIN = 30
CLEANING_DEADLINE_MIN = 240
CLEANING_DURATION_MIN = 30
CLEANER_COUNT = 2

REPLY_DEADLINE_MIN = 120
SAFETY_REPLY_DEADLINE_MIN = 30
REPAIR_DEADLINE_MIN = 120
REPAIR_DURATION_MIN = 45
REPAIR_TECH_COUNT = 1

_CANONICAL_DATE = "2026-01-01"


def parse_hotel_time(value: str | datetime) -> datetime:
    """Parse an upstream hotel_time string into a timezone-aware UTC datetime."""
    if isinstance(value, datetime):
        if value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)

    raw = value.strip()
    if not raw:
        raise ValueError("Empty hotel_time")

    # Handle HH:MM or HH:MM:SS shorthand
    if len(raw) in (5, 8) and ":" in raw and "T" not in raw and "-" not in raw:
        parts = raw.split(":")
        hh = int(parts[0])
        mm = int(parts[1])
        ss = int(parts[2]) if len(parts) == 3 else 0
        return datetime.fromisoformat(f"{_CANONICAL_DATE}T{hh:02d}:{mm:02d}:{ss:02d}+00:00")

    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    dt = datetime.fromisoformat(raw)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def format_hotel_hhmm(value: str | datetime | None) -> str:
    if value is None:
        return "--:--"
    dt = parse_hotel_time(value)
    return dt.strftime("%H:%M")


def to_iso_utc(value: str | datetime) -> str:
    return parse_hotel_time(value).isoformat().replace("+00:00", "Z")


def add_hotel_minutes(value: str | datetime, minutes: float) -> datetime:
    return parse_hotel_time(value) + timedelta(minutes=minutes)


def hotel_minutes_between(earlier: str | datetime, later: str | datetime) -> float:
    return (parse_hotel_time(later) - parse_hotel_time(earlier)).total_seconds() / 60.0
