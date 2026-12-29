"""NYSE session eligibility (full sessions only) and the bot's cycle times.

Holidays/early closes: NYSE published calendar for 2026-2027. An early-close
day is never eligible (the bot's last cycle and the test lifecycle need a
full session). Extend the tables before 2028.
"""
from __future__ import annotations

from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")
HOLIDAYS = {
    date(2026, 12, 25), date(2027, 1, 1), date(2027, 1, 18), date(2027, 2, 15), date(2027, 3, 26),
    date(2027, 5, 31), date(2027, 6, 18), date(2027, 7, 5), date(2027, 9, 6), date(2027, 11, 25),
    date(2027, 12, 24),
}
EARLY_CLOSE = {date(2026, 11, 27), date(2026, 12, 24), date(2027, 11, 26)}
LAST_CYCLE = time(15, 30)          # bot cron 0,30 9-15 ET


def eligible(d: date) -> bool:
    return d.weekday() < 5 and d not in HOLIDAYS and d not in EARLY_CLOSE


def slot_dt(d: date, hhmm: str) -> datetime:
    h, m = map(int, hhmm.split(":"))
    return datetime.combine(d, time(h, m), tzinfo=ET)


def next_cycle_after(t: datetime) -> datetime:
    """The bot's next :00/:30 cycle strictly after t (ET)."""
    lt = t.astimezone(ET)
    base = lt.replace(second=0, microsecond=0)
    add = 30 - (base.minute % 30)
    return base + timedelta(minutes=add)


def until_utc_str(dt: datetime) -> str:
    """'until=' value for the bot's request: YYYYMMDDTHHMMZ."""
    from datetime import timezone
    return dt.astimezone(timezone.utc).strftime("%Y%m%dT%H%MZ")
