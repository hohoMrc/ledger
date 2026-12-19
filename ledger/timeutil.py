"""All calendar logic in Asia/Taipei, independent of the host's local time zone.

Storage is UTC epoch seconds plus a precomputed Taipei `local_date` (YYYY-MM-DD), so
month queries are plain string ranges on local_date and never touch host time.
"""

from __future__ import annotations

import time
from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

TZ = ZoneInfo("Asia/Taipei")


def now_ts() -> int:
    return int(time.time())


def today_local() -> date:
    return datetime.now(TZ).date()


def local_date_of(ts: int) -> str:
    return datetime.fromtimestamp(ts, TZ).date().isoformat()


def ts_from_local(d: date, hour: int = 12, minute: int = 0) -> int:
    """Epoch seconds for a Taipei wall-clock time (noon by default: a manual entry
    only cares about the day)."""
    return int(datetime(d.year, d.month, d.day, hour, minute, tzinfo=TZ).timestamp())


def parse_mcp_datetime(value: str) -> int:
    """'2026-11-03 12:34:56 +0800' -> UTC epoch seconds."""
    return int(datetime.strptime(value, "%Y-%m-%d %H:%M:%S %z").timestamp())


def format_local(ts: int, fmt: str = "%Y-%m-%d %H:%M") -> str:
    return datetime.fromtimestamp(ts, TZ).strftime(fmt)


def month_key(d: date) -> str:
    return f"{d.year:04d}-{d.month:02d}"


def parse_month_key(key: str) -> tuple[int, int]:
    year, month = key.split("-")
    y, m = int(year), int(month)
    if not (1 <= m <= 12 and 2000 <= y <= 2100):
        raise ValueError(key)
    return y, m


def shift_month(year: int, month: int, delta: int) -> tuple[int, int]:
    index = year * 12 + (month - 1) + delta
    return index // 12, index % 12 + 1


def month_range(year: int, month: int) -> tuple[str, str]:
    """[start, end) as local_date strings, e.g. ('2026-12-01', '2027-01-01')."""
    ny, nm = shift_month(year, month, 1)
    return f"{year:04d}-{month:02d}-01", f"{ny:04d}-{nm:02d}-01"


def days_in_month(year: int, month: int) -> int:
    ny, nm = shift_month(year, month, 1)
    return (date(ny, nm, 1) - timedelta(days=1)).day


def utc_iso(ts: int) -> str:
    return datetime.fromtimestamp(ts, UTC).isoformat()
