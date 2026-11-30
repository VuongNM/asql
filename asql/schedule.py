"""When a PERSIST table is due, and whether what it waits for is fresh.

    PERSIST x DAILY AT 07:30    due from 07:30 each day (and it catches up if a run was missed)
    PERSIST x AFTER a DAILY     due as soon as everything it waits for is newer than x
    PERSIST x DAILY             due once a day, at the first refresh of the day

What x waits for: the tables in AFTER, plus every scheduled table its query reads.
"""
from __future__ import annotations

import datetime
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple

Built = Dict[str, Optional[datetime.datetime]]


@dataclass
class Status:
    state: str  # "fresh" | "due" | "waiting" | "stale"
    why: str
    old: List[Tuple[str, Optional[datetime.datetime]]] = field(default_factory=list)


def built_times(state: Dict[str, tuple]) -> Built:
    """Runner state rows -> {table: when it was last written}."""
    out: Built = {}
    for model, row in state.items():
        try:
            out[model] = datetime.datetime.fromisoformat(row[1])
        except (TypeError, ValueError):
            out[model] = None
    return out


def slot(at: int, now: datetime.datetime) -> datetime.datetime:
    """The latest scheduled moment that is not in the future."""
    today = now.replace(hour=at // 60, minute=at % 60, second=0, microsecond=0)
    return today if now >= today else today - datetime.timedelta(days=1)


def stamp(t: Optional[datetime.datetime]) -> str:
    return t.strftime("%Y-%m-%d %H:%M") if t else "never"


def _list(old) -> str:
    return ", ".join("%s (last written %s)" % (name, stamp(t)) for name, t in old)


def status(step, now: datetime.datetime, built: Built, scheduled: Dict[str, Optional[int]]) -> Status:
    """What a refresh at `now` should do with one scheduled PERSIST.

    `scheduled` maps every scheduled table to its time of day (minutes), or None.
    """
    p = step.persist
    mine = built.get(step.label)
    waits = [d for d in step.deps if d in step.after or d in scheduled]

    if p.at is not None:
        due_at = slot(p.at, now)
        if mine is not None and mine >= due_at:
            return Status("fresh", "written %s" % stamp(mine))

        def needed_since(d: str) -> datetime.datetime:
            """An input with a time of its own counts from that time, not from midnight:
            a write at 01:00 does not stand in for the 07:00 run that failed."""
            start = due_at.replace(hour=0, minute=0)
            at = scheduled.get(d)
            return max(start, slot(at, due_at)) if at is not None and at <= p.at else start

        old = [(d, built.get(d)) for d in waits if built.get(d) is None or built[d] < needed_since(d)]
        if old:
            return Status("stale", "%s %s not refreshed on %s" % (
                _list(old), "was" if len(old) == 1 else "were", due_at.strftime("%Y-%m-%d")), old)
        return Status("due", "due since %s" % stamp(due_at))

    if not waits:
        midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
        if mine is not None and mine >= midnight:
            return Status("fresh", "written %s" % stamp(mine))
        return Status("due", "not written yet today")

    behind = [(d, built.get(d)) for d in waits
              if built.get(d) is None or (mine is not None and built[d] <= mine)]
    if not behind:
        return Status("due", "%s %s refreshed" % (", ".join(waits), "was" if len(waits) == 1 else "were"))
    if mine is not None and mine.date() >= now.date():
        return Status("fresh", "written %s" % stamp(mine))
    return Status("waiting", "for " + _list(behind), behind)
