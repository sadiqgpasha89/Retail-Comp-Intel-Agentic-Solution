"""Five-field cron expressions (minute hour day month weekday) in UTC: ``*``, numbers, ranges, lists and steps."""

from datetime import datetime, timedelta
from typing import FrozenSet, List, Tuple

_RANGES = ((0, 59), (0, 23), (1, 31), (1, 12), (0, 7))


def _field(text: str, low: int, high: int) -> FrozenSet[int]:
    values = set()
    for part in text.split(","):
        base, slash, step_text = part.partition("/")
        step = int(step_text) if slash else 1
        if base == "*":
            start, end = low, high
        elif "-" in base:
            start, end = (int(v) for v in base.split("-", 1))
        else:
            start = int(base)
            end = high if slash else start
        if step < 1 or not low <= start <= end <= high:
            raise ValueError(f"Invalid cron field '{text}'")
        values.update(range(start, end + 1, step))
    return frozenset(values)


def parse_cron(expression: str) -> Tuple[List[FrozenSet[int]], bool, bool]:
    parts = expression.split()
    if len(parts) != 5:
        raise ValueError("A cron expression has five fields: minute hour day month weekday")
    fields = [_field(p, *r) for p, r in zip(parts, _RANGES)]
    fields[4] = frozenset(v % 7 for v in fields[4])  # 0 and 7 are both Sunday
    return fields, parts[2] != "*", parts[4] != "*"


def is_due(expression: str, after: datetime, now: datetime) -> bool:
    """True when a scheduled minute lies after `after` and at or before `now`. It looks back at most 31 days."""
    (minutes, hours, days, months, weekdays), day_set, weekday_set = parse_cron(expression)
    moment = now.replace(second=0, microsecond=0)
    earliest = max(after, now - timedelta(days=31))
    while moment > earliest:
        day_ok, weekday_ok = moment.day in days, moment.isoweekday() % 7 in weekdays
        # Cron rule: when both day fields are restricted, either one is enough.
        date_ok = (day_ok or weekday_ok) if day_set and weekday_set else (day_ok and weekday_ok)
        if moment.minute in minutes and moment.hour in hours and moment.month in months and date_ok:
            return True
        moment -= timedelta(minutes=1)
    return False
