"""Raffle rules, kept apart from Telegram so they can be tested.

- A round runs from one raffle (or leaderboard reset) to the next. Only finished raids
  count: a raid counts in the round it finishes in, so one still running at a draw counts
  in the next round. Raffles are on Mondays: a round is ready once the last raffle was on
  an earlier Monday (or the round began before this week) and at least 7 raids finished.
- Anyone registered in the group who joined at least 70% of the round's raids (rounded
  down; RAFFLE_ENTRY_PERCENT changes it) is in the draw, except ambassadors. Someone who
  registered or joined the group during the round only counts the raids since then (plus
  any earlier raid they still commented on). Their points are their tickets.
- Each prize is one ticket drawn from the wheel. A winning ticket is taken off the
  wheel, and someone who has won the most a person can win has all their tickets taken off.
  Internally (never shown to members), whoever won 2+ prizes in the last raffle can win only 1.
- Winners come from a drand random number R. Tickets are numbered from 0 in the order
  the entry list is posted (most tickets first, then by Telegram user ID), each person's
  tickets together. For prize k (1, 2, ...): sha256("R:k") read as a number, modulo the
  tickets left, is the index of the winning ticket in what's left.
"""

import hashlib
import json
import time
from dataclasses import dataclass

from . import core
from .db import Database
from .utils import week_start

ROUND_MIN_RAIDS = 7
ROUND_MIN_DAYS = 7
ENTRY_PERCENT = 70  # the default; the server setting RAFFLE_ENTRY_PERCENT overrides it
RULES_PERCENT = 70  # what members are told, in the rules and everywhere else they can see
DRAW_HOUR_UTC = 14  # raffles are on Mondays at 2 PM UTC; admins are reminded 30 minutes before
DEFAULT_PRICE = 5
DEFAULT_MAX_WINS = 3
MAX_PRIZES = 30  # keeps a draw to a few minutes in the chat
# Internal, never shown to members: whoever won this many prizes in the last raffle can win
# at most LIMITED_MAX_WINS in the next one. Only admins see it (preview and winners CSV).
LIMIT_AFTER_WINS = 2
LIMITED_MAX_WINS = 1


@dataclass
class RoundStatus:
    since: float          # leaderboard reset time, 0 if never reset
    started_at: float     # when the round began (the reset, or the first raid)
    raids: int
    days: float
    ready: bool
    min_raids_to_enter: int
    percent: int = ENTRY_PERCENT


def min_raids_to_enter(raids: int, percent: int = ENTRY_PERCENT) -> int:
    return max(1, raids * percent // 100)  # rounded down. 70%: 4 of 7, 5 of 8, 7 of 10


def round_status(db: Database, chat_id: int, now: float | None = None,
                 percent: int = ENTRY_PERCENT) -> RoundStatus:
    """Where the raffle round stands. Only finished raids count. It's ready for a raffle once it
    began before this week's Monday (so there's at most one raffle a week, on Mondays or later)
    and at least 7 raids have finished in it."""
    now = now or time.time()
    group = db.get_group(chat_id)
    since = group["lb_reset_at"] if group else 0
    raids = db.round_raids(chat_id, since, include_running=False)
    started = since or (raids[0]["started_at"] if raids else now)
    days = max(0.0, now - started) / 86400
    ready = len(raids) >= ROUND_MIN_RAIDS and week_start(started) < week_start(now)
    return RoundStatus(since, started, len(raids), days, ready, min_raids_to_enter(len(raids), percent), percent)


def round_line(status: RoundStatus) -> str:
    """One line about the round, for the leaderboard."""
    if status.ready:
        return f"🎡 {status.raids} raids done this round: the raffle is on Monday at 2 PM UTC!"
    return (f"🎡 Raffle round: {min(status.raids, ROUND_MIN_RAIDS)} of {ROUND_MIN_RAIDS} raids done. "
            f"We draw on Mondays at 2 PM UTC once 7 raids are done. Join {RULES_PERCENT}% of the raids to enter.")


@dataclass
class Entry:
    user_id: int
    name: str        # Telegram username or name, never pinging
    tickets: int
    raids: int       # raids they joined this round
    x_handle: str | None
    wallet: str | None
    counted: int = 0  # the round's raids that count for them: all of them, or those since they registered
    username: str | None = None  # their Telegram username, to tag them in the results
    max_wins: int | None = None  # their own lower limit this draw (won a lot last raffle), or None
    won_last: int = 0            # prizes they won in the last raffle, when that limits them


def raids_counted(raids: list, registered_at: float | None, joined: set) -> int:
    """How many of the round's raids count for someone: those that started after they registered,
    plus any earlier one they still commented on. Someone registered before the round gets them all."""
    since = registered_at or 0
    return sum(1 for r in raids if r["started_at"] >= since or r["id"] in joined)


def entries(db: Database, chat_id: int, status: RoundStatus) -> list[Entry]:
    """Everyone in the draw, most tickets first. Registered members of the group who joined
    enough of the raids that count for them, except ambassadors."""
    rows = {r["user_id"]: r for r in core.leaderboard(db, chat_id, status.since, completed_only=True)}
    raids = db.round_raids(chat_id, status.since, include_running=False)
    joined_by: dict[int, set] = {}
    for r in raids:
        for e in db.engagements(r["id"]):
            joined_by.setdefault(e["user_id"], set()).add(r["id"])
    ambassadors = db.ambassadors(chat_id)
    out = []
    for m in db.list_members(chat_id):
        uid = m["user_id"]
        if uid is None or not m["registered"] or uid in ambassadors or uid not in rows:
            continue
        r = rows[uid]
        # Raids count from when they could take part here: registered, and in this group.
        start = max(m["registered_at"] or 0, m["added_at"] or 0)
        counted = raids_counted(raids, start, joined_by.get(uid, set()))
        if r["raids"] < min_raids_to_enter(counted, status.percent) or r["points"] < 1:
            continue
        out.append(Entry(uid, m["username"] or m["name"] or "member", r["points"], r["raids"],
                         m["x_handle"], m["wallet"], counted, m["username"]))
    out.sort(key=lambda e: (-e.tickets, e.user_id))
    last = last_raffle_wins(db, chat_id)
    for e in out:
        if last.get(e.user_id, 0) >= LIMIT_AFTER_WINS:
            e.max_wins, e.won_last = LIMITED_MAX_WINS, last[e.user_id]
    return out


def last_raffle_wins(db: Database, chat_id: int) -> dict[int, int]:
    """Prizes each person won in the group's last raffle."""
    row = db.last_raffle(chat_id)
    wins: dict[int, int] = {}
    for _, uid in json.loads(row["winners_json"]) if row else []:
        wins[uid] = wins.get(uid, 0) + 1
    return wins


def win_limit(e: Entry, max_wins: int) -> int:
    """The most this person can win in a draw with this max."""
    return min(max_wins, e.max_wins) if e.max_wins else max_wins


def prize_capacity(people: list[Entry], max_wins: int) -> int:
    """How many prizes can be won at most: nobody wins more than their limit or more than their tickets."""
    return sum(min(e.tickets, win_limit(e, max_wins)) for e in people)


@dataclass
class Draw:
    prize_no: int
    user_id: int
    ticket: int              # index of the winning ticket among those left
    pool: list[int]          # owner of each ticket left on the wheel for this spin
    held: int                # winner's tickets on the wheel for this spin
    total: int               # all tickets on the wheel for this spin


def ticket_pool(people: list[Entry]) -> list[int]:
    return [e.user_id for e in people for _ in range(e.tickets)]


def pick(randomness: str, prize_no: int, tickets_left: int) -> int:
    digest = hashlib.sha256(f"{randomness}:{prize_no}".encode()).hexdigest()
    return int(digest, 16) % tickets_left


def draw(people: list[Entry], randomness: str, prizes: int, max_wins: int) -> list[Draw]:
    """All the draws, decided up front from the random number. Stops early if the wheel runs out."""
    pool = ticket_pool(people)
    limits = {e.user_id: win_limit(e, max_wins) for e in people}
    wins: dict[int, int] = {}
    out = []
    for k in range(1, prizes + 1):
        if not pool:
            break
        idx = pick(randomness, k, len(pool))
        uid = pool[idx]
        out.append(Draw(k, uid, idx, list(pool), pool.count(uid), len(pool)))
        del pool[idx]
        wins[uid] = wins.get(uid, 0) + 1
        if wins[uid] >= limits[uid]:
            pool = [u for u in pool if u != uid]
    return out


def results(people: list[Entry], draws: list[Draw]) -> list[tuple[Entry, int]]:
    """(entry, wins) for each winner, most wins first, then in entry order."""
    by_id = {e.user_id: e for e in people}
    wins: dict[int, int] = {}
    for d in draws:
        wins[d.user_id] = wins.get(d.user_id, 0) + 1
    order = {e.user_id: i for i, e in enumerate(people)}
    return sorted(((by_id[u], n) for u, n in wins.items()), key=lambda x: (-x[1], order[x[0].user_id]))


def money(amount: float) -> str:
    """$60, $2.5, $1234.56: dollars and cents, without trailing zeros."""
    return "$" + f"{amount:.2f}".rstrip("0").rstrip(".")


def rules_html() -> str:
    """The raffle rules for members (/rafflerules)."""
    return "\n".join([
        "🎡 <b>RAFFLE RULES</b>",
        "",
        "<b>Earn tickets</b>",
        "Comment on raids to earn points. 1 point = 1 ticket:",
        "• 1 point per raid",
        "• +1 if you comment within 10 minutes",
        "• +1 for every 2 raids in a row",
        "More tickets, better odds.",
        "",
        "<b>Rounds</b>",
        f"We draw on Mondays at 2 PM UTC, once at least {ROUND_MIN_RAIDS} raids have finished since the last "
        "draw. Then everyone restarts at zero. A raid still running at the draw counts in the next round.",
        "",
        "<b>Who can enter</b>",
        "• Register with /register (X account and Verona address)",
        f"• Comment on at least {RULES_PERCENT}% of the round's raids (joined mid-round? only raids since you "
        "registered count)",
        "• Ambassadors are not eligible for the raffle",
        "",
        "<b>Prizes</b>",
        f"Prize pool announced at each draw. Each prize is a {money(DEFAULT_PRICE)} ticket drawn from the wheel, "
        f"and that ticket comes off. Max {DEFAULT_MAX_WINS} wins ({money(DEFAULT_PRICE * DEFAULT_MAX_WINS)}) "
        "per person, paid to your Verona address.",
        "",
        "<b>Fair draw</b>",
        "Winners come from drand, a public random number nobody controls, admins included. The bot names the "
        "number before it exists, so nobody knows the winners early and anyone can check them.",
        "",
        "Your points: /leaderboard",
    ])
