"""Shared time helpers (copied verbatim into reminders/ and scheduledmsg/ so each
cog stays self-contained when installed on its own)."""

from __future__ import annotations

import calendar
import re
from datetime import date, datetime, timedelta, timezone
from typing import List, Optional, Tuple

try:
    from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
except ImportError:  # pragma: no cover
    ZoneInfo = None  # type: ignore
    ZoneInfoNotFoundError = Exception  # type: ignore

UTC = timezone.utc
RECURRENCES = ("daily", "weekdays", "weekly", "monthly")
WEEKDAYS = {
    "mon": 0, "monday": 0, "tue": 1, "tues": 1, "tuesday": 1, "wed": 2, "wednesday": 2,
    "thu": 3, "thur": 3, "thurs": 3, "thursday": 3, "fri": 4, "friday": 4,
    "sat": 5, "saturday": 5, "sun": 6, "sunday": 6,
}

_UNIT_SECONDS = {
    "w": 604800, "week": 604800, "weeks": 604800, "wk": 604800, "wks": 604800,
    "d": 86400, "day": 86400, "days": 86400,
    "h": 3600, "hr": 3600, "hrs": 3600, "hour": 3600, "hours": 3600,
    "m": 60, "min": 60, "mins": 60, "minute": 60, "minutes": 60,
    "s": 1, "sec": 1, "secs": 1, "second": 1, "seconds": 1,
}
_REL_PART = re.compile(r"(\d+)\s*([a-z]+)")
_REL_FULL = re.compile(r"^(?:\d+\s*[a-z]+\s*)+$")
_CLOCK = re.compile(r"^(\d{1,2})(?::(\d{2}))?\s*(am|pm)?$")
_HHMM = re.compile(r"^(\d{2})(\d{2})$")


def utcnow() -> datetime:
    return datetime.now(UTC)


def parse_iso(value: str) -> datetime:
    """Parse a stored ISO timestamp. Legacy naive values are treated as UTC."""
    dt = datetime.fromisoformat(value)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def get_tz(name: Optional[str]):
    """Return a tzinfo for an IANA name, or None if unknown. 'UTC' always works."""
    if not name or name.upper() == "UTC":
        return UTC
    if ZoneInfo is None:
        return None
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        return None


def tz_name(tz) -> str:
    return getattr(tz, "key", None) or "UTC"


def _local_to_utc(d: date, hour: int, minute: int, tz) -> datetime:
    return datetime(d.year, d.month, d.day, hour, minute, tzinfo=tz).astimezone(UTC)


def _parse_clock(token: str, allow_hhmm: bool) -> Optional[Tuple[int, int]]:
    token = token.lower()
    m = _CLOCK.match(token)
    if m and (m.group(2) is not None or m.group(3) is not None):
        hour, minute, ampm = int(m.group(1)), int(m.group(2) or 0), m.group(3)
        if ampm:
            if not 1 <= hour <= 12:
                return None
            hour = (hour % 12) + (12 if ampm == "pm" else 0)
        if 0 <= hour < 24 and 0 <= minute < 60:
            return hour, minute
        return None
    if allow_hhmm:
        m = _HHMM.match(token)
        if m:
            hour, minute = int(m.group(1)), int(m.group(2))
            if 0 <= hour < 24 and 0 <= minute < 60:
                return hour, minute
    return None


def _parse_date(token: str, today: date) -> Optional[date]:
    token = token.lower()
    if token == "today":
        return today
    if token == "tomorrow":
        return today + timedelta(days=1)
    if token in WEEKDAYS:
        ahead = (WEEKDAYS[token] - today.weekday()) % 7
        return today + timedelta(days=ahead)
    for fmt in ("%Y-%m-%d",):
        try:
            return datetime.strptime(token, fmt).date()
        except ValueError:
            pass
    m = re.match(r"^(\d{1,2})/(\d{1,2})$", token)
    if m:  # MM/DD (kept for backwards compatibility)
        try:
            d = date(today.year, int(m.group(1)), int(m.group(2)))
        except ValueError:
            return None
        return d if d >= today else d.replace(year=today.year + 1)
    return None


def parse_relative(text: str) -> Optional[timedelta]:
    """'1d2h', '90m', '2 hours 30 minutes', '1w 3d'. Returns None if not relative."""
    text = text.strip().lower()
    if text.startswith("in "):
        text = text[3:]
    if not _REL_FULL.match(text):
        return None
    total = 0
    for num, unit in _REL_PART.findall(text):
        if unit not in _UNIT_SECONDS:
            return None
        total += int(num) * _UNIT_SECONDS[unit]
    return timedelta(seconds=total) if total > 0 else None


def parse_when(
    tokens: List[str],
    tz,
    *,
    allow_hhmm: bool = False,
    bare_minutes: bool = False,
    now: Optional[datetime] = None,
) -> Tuple[Optional[datetime], int]:
    """Parse a time from the front of ``tokens``.

    Returns ``(utc_datetime, tokens_consumed)`` or ``(None, 0)``.
    Times of day are interpreted in ``tz``.
    """
    now = now or utcnow()
    if not tokens:
        return None, 0
    local_today = now.astimezone(tz).date()

    # Relative: greedily take as many tokens as still form a relative expression.
    # Handles "2h", "1d2h", "2 hours", "in 2 hours 30 minutes".
    best = (None, 0)
    for n in range(1, min(len(tokens), 8) + 1):
        delta = parse_relative(" ".join(tokens[:n]))
        if delta:
            best = (now + delta, n)
    if best[0]:
        return best

    if bare_minutes and re.fullmatch(r"\d+", tokens[0]) and not (allow_hhmm and len(tokens[0]) == 4):
        mins = int(tokens[0])
        if mins > 0:
            return now + timedelta(minutes=mins), 1

    # "<date> <clock>"  e.g. "2026-12-25 09:00", "tomorrow 9am", "friday 17:30", "12/25 14:00"
    if len(tokens) >= 2:
        d = _parse_date(tokens[0], local_today)
        clock = _parse_clock(tokens[1], allow_hhmm)
        if d and clock:
            dt = _local_to_utc(d, *clock, tz)
            if tokens[0].lower() in WEEKDAYS and dt <= now:
                dt = _local_to_utc(d + timedelta(days=7), *clock, tz)
            return (dt, 2) if dt > now else (None, 0)

    # "<clock>" alone → next occurrence of that time of day
    clock = _parse_clock(tokens[0], allow_hhmm)
    if clock:
        dt = _local_to_utc(local_today, *clock, tz)
        if dt <= now:
            dt = _local_to_utc(local_today + timedelta(days=1), *clock, tz)
        return dt, 1

    # "<date>" alone ("tomorrow", "friday") → 09:00 local
    d = _parse_date(tokens[0], local_today)
    if d:
        dt = _local_to_utc(d, 9, 0, tz)
        if dt <= now and tokens[0].lower() in WEEKDAYS:
            dt = _local_to_utc(d + timedelta(days=7), 9, 0, tz)
        if dt > now:
            return dt, 1

    return None, 0


def next_occurrence(dt: datetime, recurring: str, tz) -> datetime:
    """Next occurrence, keeping the same local wall-clock time across DST changes."""
    local = dt.astimezone(tz)
    d, hh, mm = local.date(), local.hour, local.minute
    if recurring == "daily":
        d += timedelta(days=1)
    elif recurring == "weekdays":
        d += timedelta(days=1)
        while d.weekday() >= 5:
            d += timedelta(days=1)
    elif recurring == "weekly":
        d += timedelta(weeks=1)
    elif recurring == "monthly":
        year, month = (d.year + 1, 1) if d.month == 12 else (d.year, d.month + 1)
        d = date(year, month, min(d.day, calendar.monthrange(year, month)[1]))
    else:
        return dt
    return _local_to_utc(d, hh, mm, tz)


def advance_past(dt: datetime, recurring: str, tz, now: Optional[datetime] = None) -> datetime:
    """Advance a recurring time until it is in the future (skips missed runs)."""
    now = now or utcnow()
    for _ in range(10000):
        dt = next_occurrence(dt, recurring, tz)
        if dt > now:
            return dt
    return dt


def drop_tokens(text: str, n: int) -> str:
    """Remove the first ``n`` whitespace-separated tokens, preserving the rest verbatim
    (newlines and formatting included)."""
    for _ in range(n):
        text = text.lstrip()
        parts = re.split(r"\s", text, maxsplit=1)
        text = parts[1] if len(parts) > 1 else ""
    return text.strip()


FORMAT_HELP = (
    "**Relative:** `30m`, `2h`, `1d2h`, `2 hours`, `in 3 days`\n"
    "**Time of day:** `14:00`, `2pm`, `9:30am`\n"
    "**Day + time:** `tomorrow 9am`, `friday 17:00`, `2026-12-25 09:00`, `12/25 14:00` (MM/DD)\n"
    "**Day only:** `tomorrow`, `monday` (defaults to 09:00)"
)
