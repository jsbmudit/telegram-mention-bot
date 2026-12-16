"""Bot logic that only needs the database: tag lists, reply matching,
summaries, leaderboard and CSV files. Kept apart from Telegram so it can be tested."""

import csv
import io
import time
from datetime import datetime, timezone

from .db import Database
from .utils import (
    chunk, csv_safe, format_duration, mention_html, minutes_left, plain_name, utc_str,
)
from .xapi import Reply

UNREGISTERED_LINE = "<b>UNREGISTERED USERS:</b> register with /register to get tracked for raids."
FAST_BONUS_SECONDS = 10 * 60


# ---------------------------------------------------------------- tagging

def build_tag_messages(db: Database, chat_id: int, batch_size: int = 5,
                       skip_user_ids: set[int] = frozenset()) -> list[str]:
    """Registered members first, then unregistered members with a reminder line."""
    registered, unregistered = [], []
    for m in db.list_members(chat_id):
        if m["user_id"] is not None and m["user_id"] in skip_user_ids:
            continue
        if m["user_id"] is None and not m["username"]:
            continue
        tag = mention_html(m["user_id"], m["username"], m["name"])
        (registered if m["registered"] else unregistered).append(tag)
    messages = [" ".join(batch) for batch in chunk(registered, batch_size)]
    messages += [UNREGISTERED_LINE + "\n" + " ".join(batch) for batch in chunk(unregistered, batch_size)]
    return messages


# ---------------------------------------------------------------- tracking

def record_replies(db: Database, raid, replies: list[Reply]) -> int:
    """Credit replies to registered members of the raid's group. Returns new count."""
    by_x_id, by_handle, handles = {}, {}, {}
    for m in db.list_members(raid["chat_id"]):
        if not m["registered"] or m["user_id"] is None:
            continue
        handles[m["user_id"]] = m["x_handle"]
        if m["x_user_id"]:
            by_x_id[m["x_user_id"]] = m["user_id"]
        if m["x_handle"]:
            by_handle[m["x_handle"].lower()] = (m["user_id"], m["x_user_id"])

    new = 0
    for r in replies:
        user_id = by_x_id.get(r.author_id)
        if user_id is None and r.author_username:
            match = by_handle.get(r.author_username.lower())
            if match and match[1] in (None, r.author_id):
                user_id = match[0]
                if match[1] is None:
                    # Registered before the X key was set: remember their X ID now.
                    db.set_x_user_id(user_id, r.author_id)
                    by_x_id[r.author_id] = user_id
        if user_id is None:
            continue  # not a registered member of this group
        handle = handles.get(user_id)
        url = f"https://x.com/{handle}/status/{r.tweet_id}" if handle else r.url
        if db.add_engagement(raid["id"], user_id, r.tweet_id, url, r.created_at):
            new += 1
    return new


# ---------------------------------------------------------------- summaries

def members_missing_x_id(db: Database, chat_id: int) -> list:
    """Registered members whose X account ID isn't known yet (they registered
    before the X key was set). Replies can only be matched by ID."""
    return [m for m in db.list_members(chat_id)
            if m["registered"] and m["user_id"] is not None and not m["x_user_id"] and m["x_handle"]]


def raid_summary_html(db: Database, raid, title: str, tracking_on: bool) -> str:
    lines = [f"<b>{title}</b>", f"Raid #{raid['raid_no']}: {raid['url']}"]
    if not tracking_on:
        lines.append("Comment tracking is off because no X API key is set.")
        return "\n".join(lines)

    members = db.list_members(raid["chat_id"])
    registered = [m for m in members if m["registered"]]
    unregistered_count = len(members) - len(registered)
    engaged = db.engagements(raid["id"])
    engaged_ids = {e["user_id"] for e in engaged}

    lines.append(f"Commented: {len(engaged)} of {len(registered)} registered members")
    if engaged:
        lines.append("")
        lines.append("<b>Fastest</b>")
        for i, e in enumerate(engaged[:5], 1):
            took = format_duration(e["replied_at"] - raid["started_at"])
            lines.append(f"{i}. {plain_name(e['username'], e['first_name'])}, {took}")

    # Only a number: nobody is named in public for missing a raid.
    missed = sum(1 for m in registered if m["user_id"] not in engaged_ids)
    if missed:
        lines.append("")
        lines.append(f"<b>Missed:</b> {missed} registered {'member' if missed == 1 else 'members'}")
    if unregistered_count:
        lines.append("")
        lines.append(f"{unregistered_count} members aren't registered, so they can't be tracked.")
    return "\n".join(lines)


RAID_ONGOING_LINE = "🚨 <b>RAID STILL ONGOING</b> 🚨"


def _progress_line(db: Database, raid, tracking_on: bool) -> str:
    if not tracking_on:
        return "Comment tracking is off because no X API key is set."
    registered = sum(1 for m in db.list_members(raid["chat_id"]) if m["registered"])
    return f"💬 {db.engagement_count(raid['id'])} of {registered} registered members have commented so far"


def unlock_ongoing_html(db: Database, raid, lock, reason: str, now: float, tracking_on: bool) -> str:
    """Posted when a lock ends while its raid keeps running. Short on purpose:
    the fastest and missed lists only come in the final summary."""
    seconds = raid["ends_at"] - now
    runs = "the raid ends in under a minute" if seconds < 60 else f"the raid runs for another {minutes_left(seconds)}"
    if reason == "target reached":
        who = "member" if lock["target"] == 1 else "members"
        why = f"🎯 Target hit: {lock['target']} {who} commented! Keep it going, {runs}."
    elif reason == "time ran out":
        length = minutes_left(lock["ends_at"] - lock["started_at"])
        why = f"⏱ The {length} lock is over. Keep the comments coming, {runs}."
    elif reason == "unlocked by an admin":
        why = f"🔓 Unlocked by an admin. {runs[0].upper() + runs[1:]}."
    else:
        why = f"{runs[0].upper() + runs[1:]}."
    return "\n".join([
        "🔓 <b>CHAT UNLOCKED</b>",
        RAID_ONGOING_LINE,
        "",
        f"Raid #{raid['raid_no']}: {raid['url']}",
        _progress_line(db, raid, tracking_on),
        "",
        why,
    ])


def raid_update_html(db: Database, raid, now: float, tracking_on: bool) -> str:
    """The reminder posted every few hours while a raid runs (no tags, no names)."""
    return "\n".join([
        RAID_ONGOING_LINE,
        "",
        f"Raid #{raid['raid_no']} · {minutes_left(raid['ends_at'] - now)} left",
        raid["url"],
        "",
        _progress_line(db, raid, tracking_on),
        "",
        "Haven't commented yet? There's still time 👆",
    ])


# ---------------------------------------------------------------- inactive members

def inactive_members(db: Database, chat_id: int, since: float, skip_ids: set[int]) -> dict:
    """Who hasn't commented on any raid since `since`, for clearing out inactive members.

    People the bot first saw after `since` are listed apart as new: they haven't had the full
    time yet. People in `skip_ids` (admins, the bot) are left out.
    """
    last = db.last_raid_comments(chat_id)
    ambassadors = db.ambassadors(chat_id)
    out = {"raids": len(db.raids_since(chat_id, since)), "registered": [], "unregistered": [],
           "ambassadors": [], "new": []}
    for m in db.list_members(chat_id):
        uid = m["user_id"]
        if uid is not None and uid in skip_ids:
            continue
        if uid is not None and last.get(uid, 0) >= since:
            continue  # active
        person = {"user_id": uid, "username": m["username"], "name": m["name"], "last": last.get(uid)}
        if m["added_at"] > since:
            out["new"].append(person)
        elif uid in ambassadors:
            out["ambassadors"].append(person)
        elif m["registered"]:
            out["registered"].append(person)
        else:
            out["unregistered"].append(person)
    return out


# ---------------------------------------------------------------- leaderboard

STREAK_BONUS_EVERY = 2  # +1 point for every this many raids joined in a row
SCORING_LINE = "1 pt per raid, +1 within 10 min, +1 for every 2 raids in a row"


def leaderboard(db: Database, chat_id: int, since: float = 0, completed_only: bool = False) -> list[dict]:
    """Scores over the round that began at the last reset (`since`), best first: every raid that
    finished since then, plus the raids still running (not with completed_only, as for the raffle).
    A raid counts in the round it finishes in, so one still running at a raffle counts in the next.

    Points: 1 per raid joined, +1 for commenting within 10 minutes, and +1 for
    every 2 raids joined in a row. A missed raid restarts the run, so 5 in a row,
    a miss, then 2 more gives 2 + 1 streak points. A raid that is still running
    only counts once they've joined it: not having joined it yet breaks nothing.
    """
    raids = db.round_raids(chat_id, since, include_running=not completed_only)
    joined: list[tuple] = []  # (raid, {user_id: engagement}), oldest first
    scores: dict[int, dict] = {}
    for raid in raids:
        engaged = {e["user_id"]: e for e in db.engagements(raid["id"])}
        joined.append((raid, engaged))
        for e in engaged.values():
            s = scores.setdefault(e["user_id"], {
                "user_id": e["user_id"], "username": e["username"], "name": e["first_name"],
                "x_handle": e["x_handle"], "wallet": e["wallet"],
                "points": 0, "raids": 0, "fast": 0, "streak_bonus": 0,
                "streak": 0, "best_streak": 0, "total_time": 0.0,
            })
            took = max(0.0, e["replied_at"] - raid["started_at"])
            s["raids"] += 1
            s["total_time"] += took
            if took <= FAST_BONUS_SECONDS:
                s["fast"] += 1

    for s in scores.values():
        run = 0
        for raid, engaged in joined:
            if s["user_id"] in engaged:
                run += 1
                s["best_streak"] = max(s["best_streak"], run)
                if run % STREAK_BONUS_EVERY == 0:
                    s["streak_bonus"] += 1
            elif raid["status"] != "active":
                run = 0
        s["streak"] = run  # the run they're on right now
        s["points"] = s["raids"] + s["fast"] + s["streak_bonus"]

    rows = list(scores.values())
    rows.sort(key=lambda s: (-s["points"], -s["streak"], s["total_time"] / max(1, s["raids"])))
    return rows


def _since_text(since: float) -> str:
    return f"Since {datetime.fromtimestamp(since, timezone.utc):%b %d} (UTC)" if since else "All raids so far"


def _plural(n: int, word: str) -> str:
    return f"{n} {word}" if n == 1 else f"{n} {word}s"


def leaderboard_html(rows: list[dict], since: float, raid_count: int, title: str, limit: int = 10,
                     extra: str | None = None) -> str:
    """The top of the leaderboard. `extra` is a line shown at the bottom, like the raffle round."""
    lines = [f"🏆 <b>{title}</b>", f"{_since_text(since)} · {_plural(raid_count, 'raid')}", ""]
    if not rows:
        lines.append("No raid comments yet.")
        if extra:
            lines += ["", extra]
        return "\n".join(lines)
    for i, s in enumerate(rows[:limit], 1):
        lines.append(
            f"{i}. {plain_name(s['username'], s['name'])}: {_plural(s['points'], 'pt')}, "
            f"{_plural(s['raids'], 'raid')}, streak {s['streak']}"
        )
    lines += ["", f"<i>{SCORING_LINE}</i>"]
    if extra:
        lines += ["", extra]
    return "\n".join(lines)


# ---------------------------------------------------------------- CSV

RAID_CSV_HEADER = [
    "telegram_username", "x_profile", "verona_address", "registered", "raided",
    "reply_link", "reply_time_utc", "time_after_start",
]


def x_profile_link(handle: str | None) -> str:
    return f"https://x.com/{handle}" if handle else ""


def telegram_label(username: str | None, name: str | None) -> str:
    """The Telegram username, or the display name for people who don't have one."""
    return username or name or ""


def raid_csv(db: Database, chat_id: int, raids) -> bytes:
    """One block per raid: the raid's details once at the top, then a row per member."""
    members = db.list_members(chat_id)
    buf = io.StringIO()
    w = csv.writer(buf)
    for i, raid in enumerate(raids):
        if i:
            w.writerow([])
        w.writerow(["raid_no", raid["raid_no"]])
        w.writerow(["raid_link", csv_safe(raid["url"])])
        w.writerow(["raid_started_utc", utc_str(raid["started_at"])])
        w.writerow([])
        w.writerow(RAID_CSV_HEADER)
        engaged = {e["user_id"]: e for e in db.engagements(raid["id"])}
        seen = set()
        people = []
        for m in members:
            people.append((m["user_id"], m["username"], m["name"], m["x_handle"], m["wallet"], m["registered"]))
            seen.add(m["user_id"])
        for uid, e in engaged.items():  # commented but has since left the group
            if uid not in seen:
                people.append((uid, e["username"], e["first_name"], e["x_handle"], e["wallet"], 1))
        for uid, username, name, x_handle, wallet, registered in people:
            e = engaged.get(uid) if uid is not None else None
            w.writerow([csv_safe(v) for v in (
                telegram_label(username, name), x_profile_link(x_handle), wallet or "",
                "yes" if registered else "no",
                "yes" if e else "no",
                e["reply_url"] if e else "",
                utc_str(e["replied_at"]) if e else "",
                format_duration(e["replied_at"] - raid["started_at"]) if e else "",
            )])
    return buf.getvalue().encode("utf-8-sig")  # BOM so Excel reads it as UTF-8


SUMMARY_CSV_HEADER = [
    "rank", "telegram_username", "x_profile", "verona_address", "registered", "points",
    "raids_joined", "fast_bonus", "streak_bonus", "current_streak", "best_streak", "avg_reply_time",
    "ambassador",
]


def summary_csv(db: Database, chat_id: int, rows: list[dict], since: float, raid_count: int) -> bytes:
    """The whole leaderboard since the last reset: one row per person in the group.

    People with points come first, ranked. Then everyone else in the group with zeros,
    registered or not, so it's clear who hasn't joined any raid.
    """
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["leaderboard_since", utc_str(since) if since else "the first raid"])
    w.writerow(["raids_counted", raid_count])
    w.writerow(["scoring", SCORING_LINE])
    w.writerow([])
    w.writerow(SUMMARY_CSV_HEADER)
    members = db.list_members(chat_id)
    registered = {m["user_id"]: m["registered"] for m in members if m["user_id"] is not None}
    ambassadors = db.ambassadors(chat_id)
    scored = set()
    for i, s in enumerate(rows, 1):
        scored.add(s["user_id"])
        w.writerow([csv_safe(v) for v in (
            i, telegram_label(s["username"], s["name"]), x_profile_link(s["x_handle"]), s["wallet"] or "",
            "yes" if registered.get(s["user_id"], 1) else "no",  # left the group since: they were registered
            s["points"], s["raids"], s["fast"], s["streak_bonus"], s["streak"], s["best_streak"],
            format_duration(s["total_time"] / s["raids"]) if s["raids"] else "",
            "yes" if s["user_id"] in ambassadors else "no",
        )])
    rest = [m for m in members if m["user_id"] is None or m["user_id"] not in scored]
    rest.sort(key=lambda m: (not m["registered"], (m["username"] or m["name"] or "").lower()))
    for m in rest:
        w.writerow([csv_safe(v) for v in (
            "", telegram_label(m["username"], m["name"]), x_profile_link(m["x_handle"]), m["wallet"] or "",
            "yes" if m["registered"] else "no", 0, 0, 0, 0, 0, 0, "",
            "yes" if m["user_id"] in ambassadors else "no",
        )])
    return buf.getvalue().encode("utf-8-sig")  # BOM so Excel reads it as UTF-8


def now() -> float:
    return time.time()
