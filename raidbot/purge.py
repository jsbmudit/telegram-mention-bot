"""Participation and the 2-week purge cycles, kept apart from Telegram so they can be tested.

- Cycles are 2 weeks long and end on purge Fridays at 1:30 PM UTC, when admins get the purge
  list, 30 minutes before the 2 PM purge. The first one ends on Friday 18 Dec 2026.
- Participation in a cycle is the share of its finished raids someone commented on. Only raids
  since they could take part count (they registered and were in the group), plus any earlier
  one they still commented on.
- Someone is judged at the end of a cycle only if they were a member for the whole cycle,
  so everyone gets at least 2 full weeks before they can be purged.
- Zones: 70% or more is safe and in the raffle, 50 to 70% is safe, 30 to 50% is a caution,
  and below 30% is on the purge list. Admins decide who is actually removed.
"""

import time
from dataclasses import dataclass
from datetime import datetime, timezone

from .db import Database

CYCLE_DAYS = 14
CYCLE_ANCHOR = datetime(2026, 12, 4, 13, 30, tzinfo=timezone.utc).timestamp()  # a Friday, 1:30 PM UTC
PURGE_HOUR_UTC = 14  # the purge itself is at 2 PM UTC
AUTO_FINISH_AFTER = 30 * 60  # a purge left without any action for this long finishes by itself
PURGE_BELOW = 30
CAUTION_BELOW = 50
RAFFLE_FROM = 70


def cycle_bounds(t: float) -> tuple[float, float]:
    """(start, end) of the 2-week cycle containing t."""
    length = CYCLE_DAYS * 86400
    n = (t - CYCLE_ANCHOR) // length
    start = CYCLE_ANCHOR + n * length
    return start, start + length


def last_finished_cycle(t: float) -> tuple[float, float] | None:
    """The most recent cycle that has ended, or None before the first one ends."""
    start, _ = cycle_bounds(t)
    if start <= CYCLE_ANCHOR:
        return None
    return start - CYCLE_DAYS * 86400, start


def next_purge(now: float) -> float:
    """The next purge Friday after a purge run at `now`. A purge run a little before the cycle ends
    (the list arrives at 1:30 PM UTC) still points to the Friday 2 weeks later, not to today."""
    _, end = cycle_bounds(now)
    if end - now < 7 * 86400:
        end += CYCLE_DAYS * 86400
    return end


def first_check(since: float, now: float) -> float:
    """When someone who could take part from `since` is next judged: at the end of the current cycle
    if they were in for all of it, otherwise at the end of their first full cycle."""
    start, end = cycle_bounds(now)
    if since <= start:
        return end
    s0, e0 = cycle_bounds(since)
    first_start = s0 if since <= s0 else e0
    return first_start + CYCLE_DAYS * 86400


def member_start(member) -> float:
    """When someone could start taking part: registered, and in the group."""
    return max(member["registered_at"] or 0, member["added_at"] or 0)


@dataclass
class Participation:
    joined: int
    counted: int

    @property
    def percent(self) -> float | None:
        return 100 * self.joined / self.counted if self.counted else None


def participation(db: Database, chat_id: int, user_id: int, start: float, end: float,
                  since: float = 0) -> Participation:
    """Raids that finished in [start, end): how many count for them (those started after `since`,
    when they could take part, plus any they commented on anyway) and how many they joined."""
    raids = db.finished_raids_between(chat_id, start, end)
    joined = db.joined_raid_ids(user_id, [r["id"] for r in raids])
    counted = sum(1 for r in raids if r["started_at"] >= since or r["id"] in joined)
    return Participation(len(joined), counted)


def zone(percent: float | None) -> str:
    if percent is None:
        return "no raids yet"
    if percent >= RAFFLE_FROM:
        return "safe, in the raffle"
    if percent >= CAUTION_BELOW:
        return "safe"
    if percent >= PURGE_BELOW:
        return "caution: you need to participate more"
    return "purge zone"


def zone_emoji(percent: float | None) -> str:
    if percent is None:
        return "⚪️"
    return "🟢" if percent >= CAUTION_BELOW else "🟡" if percent >= PURGE_BELOW else "🔴"


def below_threshold(db: Database, chat_id: int, start: float, end: float, skip_ids: set[int]) -> list[dict]:
    """Vercenaries below 30% in the cycle [start, end) who were members for all of it.
    Admins and ambassadors (skip_ids) are left out. Lowest first."""
    out = []
    ambassadors = db.ambassadors(chat_id)
    for m in db.list_members(chat_id):
        uid = m["user_id"]
        if uid is None or uid in skip_ids or uid in ambassadors:
            continue
        v = db.vercenary(uid)
        if not v or member_start(m) > start:
            continue
        p = participation(db, chat_id, uid, start, end, member_start(m))
        if p.percent is not None and p.percent < PURGE_BELOW:
            out.append({"user_id": uid, "username": m["username"], "name": m["name"], "number": v["number"],
                        "joined": p.joined, "counted": p.counted, "percent": p.percent})
    out.sort(key=lambda r: (r["percent"], r["number"]))
    return out


def now() -> float:
    return time.time()
