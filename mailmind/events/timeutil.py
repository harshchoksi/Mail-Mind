from __future__ import annotations

from datetime import datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo


def parse_window(spec: str) -> tuple[time, time] | None:
    """'22:00-07:00' -> (22:00, 07:00). Empty string disables quiet hours."""
    spec = (spec or "").strip()
    if not spec:
        return None
    a, b = spec.split("-")
    ha, ma = (int(x) for x in a.split(":"))
    hb, mb = (int(x) for x in b.split(":"))
    return time(ha, ma), time(hb, mb)


def quiet_end(now_utc: datetime, tz: str, spec: str) -> datetime | None:
    """If `now` is inside quiet hours return the UTC instant they end, else None. Handles windows that cross midnight."""
    win = parse_window(spec)
    if not win:
        return None
    start, end = win
    zone = ZoneInfo(tz)
    local = now_utc.astimezone(zone)
    t = local.time()
    inside = (start <= t < end) if start < end else (t >= start or t < end)
    if not inside:
        return None
    end_day = local.date() if (start < end or t < end) else local.date() + timedelta(days=1)
    return datetime.combine(end_day, end, tzinfo=zone).astimezone(timezone.utc)


def local_date_and_hour(now_utc: datetime, tz: str) -> tuple[str, int]:
    local = now_utc.astimezone(ZoneInfo(tz))
    return local.date().isoformat(), local.hour
