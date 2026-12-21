"""Timezone-aware UTC timestamps and clock/ISO-8601 deadline parsing."""

from __future__ import annotations

import datetime as dt
from zoneinfo import ZoneInfo


def utc_now_iso() -> str:
    """Return current UTC timestamp in ISO-8601 Z format."""
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_clock_or_iso(spec: str, tz: ZoneInfo, now: dt.datetime) -> dt.datetime:
    """Parse an HH:MM clock string or ISO-8601 datetime into a timezone-aware datetime."""
    raw = spec.strip()
    if len(raw) in (4, 5) and ":" in raw and "T" not in raw and "-" not in raw:
        hour_s, min_s = raw.split(":", 1)
        hour, minute = int(hour_s), int(min_s)
        local_now = now.astimezone(tz)
        candidate = local_now.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if candidate <= local_now:
            candidate += dt.timedelta(days=1)
        return candidate

    normalized = raw.replace("Z", "+00:00")
    parsed = dt.datetime.fromisoformat(normalized)
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=tz)
    return parsed.astimezone(tz)


def resolve_now(now_override: str | None, tz: ZoneInfo) -> dt.datetime:
    """Resolve current time in `tz`, honoring an optional test override."""
    if now_override:
        return parse_clock_or_iso(now_override, tz, dt.datetime.now(tz))
    return dt.datetime.now(tz)
