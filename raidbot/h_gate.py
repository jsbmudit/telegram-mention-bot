"""Vercenary onboarding: the join gate, the oath, numbers, /gate, /exempt, /mystats and the purge list.

- With /gate on, someone new who joins is muted and welcomed with a button to a private chat,
  where they register (if they haven't) and take the oath. Then they get a Vercenary number,
  are unmuted, and the group is told. Admins, ambassadors, exempt members and Vercenaries
  are left alone; ambassadors get the old welcome. After 24 hours without the oath they're
  reminded once in the group; after 48 hours they're removed (they can rejoin with the link).
- Members already in the group who register later are also sent through the oath.
- The purge list (people with no raid comments, and Vercenaries below 30% in the last
  2-week cycle) goes to admins privately, with a Remove button per person. Nothing is
  removed without an admin pressing it.
"""

import html
import json
import logging
import re
import time
from datetime import datetime, timezone

from telegram import ChatMember, ChatPermissions, InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ParseMode
from telegram.error import Forbidden, TelegramError
from telegram.ext import ContextTypes

from . import core, purge, raffle
from .common import (
    MEDIUM, SHORT, admin_ids, bot_link, get_cfg, get_db, is_admin, is_group, safe_delete, send_temp, tell_admin,
)
from .h_lock import FALLBACK_PERMISSIONS
from .utils import mention_html

log = logging.getLogger(__name__)

REMIND_AFTER = 24 * 3600
REMOVE_AFTER = 48 * 3600
OATH_PAYLOAD_RE = re.compile(r"^oath(-?\d+)?$")
_USERNAME_RE = re.compile(r"@([A-Za-z0-9_]{4,32})")
BUTTONS_PER_MESSAGE = 30

WELCOME = ("Welcome to the Verona Inner Syndicate {name} ⚔️\n"
           "Tap below to register and take the oath. You'll be able to chat once you're done.")
REMINDER = "{name}, you still need to take the oath before you can chat here. It only takes a minute 👇"

INTRO = ("Welcome to the Verona Inner Syndicate ⚔️\n"
         "Two quick steps and you're in. First, let's get you registered.\n\n"
         "No wallet connecting, nothing to sign, no links. I'll ask you two things, one at a time: "
         "your X username, then your Verona address.")

RULES = ("<b>How it works:</b>\n"
         "• We drop raids in the group. Each one stays open for 12 hrs\n"
         "• About 5 to 10 min a day is all it takes\n"
         "• Write your own replies, no bots or copy-paste\n"
         f"• Every 2 weeks, anyone below {purge.PURGE_BELOW}% participation is removed")

OATH = ("<b>The Vercenary Oath</b>\n"
        "I swear to:\n"
        "1. Carry the Verona name\n"
        "2. Write my own replies. No bots, no copy-paste\n"
        f"3. Show up. Below {purge.PURGE_BELOW}% participation and I'm out\n"
        "4. Keep what's said in the Syndicate, in the Syndicate")


def sworn_text(number: int) -> str:
    return (f"You're officially <b>Vercenary #{number}</b> ⚔️\n\n"
            "<b>About the weekly raffle:</b>\n"
            f"• Stay at {raffle.RULES_PERCENT}%+ participation and you're in\n"
            "• Every raid earns you tickets. Do it within the first 10 min for bonus tickets\n"
            "• The USDC pot grows as more Vercenaries stay active\n"
            f"• We draw on Mondays, once there have been at least {raffle.ROUND_MIN_RAIDS} raids that week, "
            "and we always post the results in the group, so you never need to ask. We've got you 🙏\n\n"
            "Type /mystats anytime to see where you stand. Now go say hi 👋")


def _oath_link(context: ContextTypes.DEFAULT_TYPE, chat_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[InlineKeyboardButton("⚔️ Take the oath", url=bot_link(context, f"oath{chat_id}"))]])


def _mention(db, user_id: int, username: str | None = None, name: str | None = None) -> str:
    if not username and not name:
        u = db.get_user(user_id)
        username, name = (u["username"], u["first_name"]) if u else (None, None)
    return mention_html(user_id, username, name)


# ---------------------------------------------------------------- muting

async def _mute(context: ContextTypes.DEFAULT_TYPE, chat_id: int, user_id: int) -> None:
    try:
        await context.bot.restrict_chat_member(chat_id, user_id, ChatPermissions.no_permissions(),
                                               use_independent_chat_permissions=True)
    except TelegramError as e:
        log.warning("Couldn't mute %s in chat %s (does the bot have the 'Ban users' right?): %s", user_id, chat_id, e)


async def _unmute(context: ContextTypes.DEFAULT_TYPE, chat_id: int, user_id: int) -> None:
    """Back to what everyone in the group may do: the permissions from before a purge or a /raidlock
    if one is on (during those the group's own permissions are "nothing", which would keep them muted)."""
    db = get_db(context)
    lock = db.active_lock(chat_id)
    group = db.get_group(chat_id)
    perms = None
    if group and group["purge_started_at"]:
        saved = group["purge_prev_permissions"]
        perms = ChatPermissions.de_json(json.loads(saved), context.bot) if saved else FALLBACK_PERMISSIONS
    elif lock and lock["prev_permissions"]:
        perms = ChatPermissions.de_json(json.loads(lock["prev_permissions"]), context.bot)
    if perms is None:
        try:
            perms = (await context.bot.get_chat(chat_id)).permissions
        except TelegramError:
            perms = None
    try:
        await context.bot.restrict_chat_member(chat_id, user_id, perms or FALLBACK_PERMISSIONS,
                                               use_independent_chat_permissions=True)
    except TelegramError as e:
        log.warning("Couldn't unmute %s in chat %s: %s", user_id, chat_id, e)


async def _remove(context: ContextTypes.DEFAULT_TYPE, chat_id: int, user_id: int) -> bool:
    """Remove someone in a way that lets them rejoin with the invite link (a kick, not a ban)."""
    try:
        await context.bot.ban_chat_member(chat_id, user_id)
        await context.bot.unban_chat_member(chat_id, user_id, only_if_banned=True)
        return True
    except TelegramError as e:
        log.warning("Couldn't remove %s from chat %s: %s", user_id, chat_id, e)
        return False


async def _clear_pending(context: ContextTypes.DEFAULT_TYPE, row) -> None:
    for message_id in (row["welcome_message_id"], row["reminder_message_id"]):
        if message_id:
            await safe_delete(context, row["chat_id"], message_id)
    get_db(context).remove_pending(row["chat_id"], row["user_id"])


# ---------------------------------------------------------------- joining

async def handle_join(context: ContextTypes.DEFAULT_TYPE, chat_id: int, user) -> str | None:
    """Decide what happens when someone joins a group. None: the gate is off, do the usual.
    "welcome": an ambassador, post the usual welcome. "done": handled (or nothing to do)."""
    db = get_db(context)
    group = db.get_group(chat_id)
    if not group or not group["gate_on"]:
        return None
    db.apply_premarks(chat_id, user.id, user.username)
    if user.id in await admin_ids(context, chat_id):
        return "done"
    if user.id in db.ambassadors(chat_id):
        return "welcome"
    if db.is_exempt(chat_id, user.id) or db.vercenary(user.id) or db.pending(chat_id, user.id):
        return "done"
    await _mute(context, chat_id, user.id)
    sent = None
    try:
        sent = await context.bot.send_message(
            chat_id, WELCOME.format(name=mention_html(user.id, user.username, user.full_name)),
            parse_mode=ParseMode.HTML, reply_markup=_oath_link(context, chat_id),
        )
    except TelegramError as e:
        log.warning("Couldn't post the oath welcome in chat %s: %s", chat_id, e)
    db.add_pending(chat_id, user.id, sent.message_id if sent else None)
    return "done"


async def on_left(context: ContextTypes.DEFAULT_TYPE, chat_id: int, user_id: int) -> None:
    """Someone left (or was removed): their welcome and reminder go too."""
    row = get_db(context).pending(chat_id, user_id)
    if row:
        await _clear_pending(context, row)


async def gate_job(context: ContextTypes.DEFAULT_TYPE) -> None:
    """Runs every few minutes: reminds people who haven't taken the oath after 24 hours (once,
    in the group) and removes them after 48 hours, in a way that lets them rejoin later."""
    db = get_db(context)
    now = time.time()
    for row in db.all_pending():
        age = now - row["joined_at"]
        if age >= REMOVE_AFTER:
            await _remove(context, row["chat_id"], row["user_id"])
            await _clear_pending(context, row)
            db.remove_member(row["chat_id"], row["user_id"])
            log.info("Removed %s from chat %s: no oath within 48 hours", row["user_id"], row["chat_id"])
        elif age >= REMIND_AFTER and not row["reminded_at"]:
            sent = None
            try:
                sent = await context.bot.send_message(
                    row["chat_id"], REMINDER.format(name=_mention(db, row["user_id"])),
                    parse_mode=ParseMode.HTML, reply_markup=_oath_link(context, row["chat_id"]),
                )
            except TelegramError as e:
                log.warning("Couldn't post the oath reminder in chat %s: %s", row["chat_id"], e)
            db.set_pending_reminder(row["chat_id"], row["user_id"], sent.message_id if sent else None)


# ---------------------------------------------------------------- the oath, in the private chat

async def oath_groups(context: ContextTypes.DEFAULT_TYPE, user_id: int) -> list[int]:
    """Gated groups where this person still has to take the oath: they're waiting there, or they're a
    member who isn't an admin, an ambassador, exempt or already a Vercenary."""
    db = get_db(context)
    if db.vercenary(user_id):
        return []
    out = [r["chat_id"] for r in db.pending_for_user(user_id)]
    for group in db.gated_groups():
        chat_id = group["chat_id"]
        if chat_id in out or not await _in_group(context, chat_id, user_id):
            continue
        if user_id in db.ambassadors(chat_id) or db.is_exempt(chat_id, user_id):
            continue
        if user_id in await admin_ids(context, chat_id):
            continue
        out.append(chat_id)
    return out


async def _in_group(context: ContextTypes.DEFAULT_TYPE, chat_id: int, user_id: int) -> bool:
    """Is this person in the group? The member list only has people the bot has seen, so for
    anyone else (say, someone who was in the group before the bot and never posted) ask Telegram."""
    db = get_db(context)
    if db.is_member(chat_id, user_id):
        return True
    try:
        m = await context.bot.get_chat_member(chat_id, user_id)
    except Exception as e:  # not in the group, or Telegram couldn't say
        log.info("Couldn't check whether %s is in chat %s: %s", user_id, chat_id, e)
        return False
    if m.status in (ChatMember.MEMBER, ChatMember.ADMINISTRATOR, ChatMember.OWNER) or (
            m.status == ChatMember.RESTRICTED and m.is_member):
        db.upsert_member(chat_id, user_id, m.user.username, m.user.full_name)
        return True
    return False


async def send_rules_and_oath(context: ContextTypes.DEFAULT_TYPE, user_id: int) -> None:
    """Steps 2 and 3 in the private chat: the rules, then the oath with its button."""
    row = get_db(context).vercenary(user_id)
    if row:
        await context.bot.send_message(user_id, f"You've already taken the oath: you're Vercenary #{row['number']} ⚔️")
        return
    await context.bot.send_message(user_id, RULES, parse_mode=ParseMode.HTML)
    await context.bot.send_message(user_id, OATH, parse_mode=ParseMode.HTML, reply_markup=InlineKeyboardMarkup(
        [[InlineKeyboardButton("⚔️ I swear", callback_data="oath:swear")]]))


async def oath_button(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Step 4: "I swear". They get a number, are let in, and the group is told."""
    query = update.callback_query
    user = query.from_user
    db = get_db(context)
    u = db.get_user(user.id)
    if not u or not u["registered_at"]:
        await query.answer("Register first: send /register", show_alert=True)
        return
    already = db.vercenary(user.id)
    groups = await oath_groups(context, user.id)
    number = db.swear(user.id)
    await query.answer()
    try:
        await query.message.edit_text(OATH + "\n\n✅ <b>Sworn</b>", parse_mode=ParseMode.HTML)
    except TelegramError:
        pass
    if already:
        await context.bot.send_message(user.id, f"You've already taken the oath: you're Vercenary #{number} ⚔️")
        return
    await context.bot.send_message(user.id, sworn_text(number), parse_mode=ParseMode.HTML)
    log.info("%s took the oath: Vercenary #%s", user.id, number)
    for chat_id in groups:
        row = db.pending(chat_id, user.id)
        if row:
            await _unmute(context, chat_id, user.id)
            await _clear_pending(context, row)
        try:
            await context.bot.send_message(
                chat_id, f"{mention_html(user.id, user.username, user.full_name)} has taken the oath. "
                         f"Welcome, Vercenary #{number} ⚔️", parse_mode=ParseMode.HTML)
        except TelegramError as e:
            log.warning("Couldn't announce the oath in chat %s: %s", chat_id, e)


# ---------------------------------------------------------------- admin commands

async def gate_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/gate on, /gate off, /gate: the join gate for this group."""
    msg = update.effective_message
    if not is_group(update) or not await is_admin(context, msg.chat_id, msg):
        return
    db = get_db(context)
    db.ensure_group(msg.chat_id, update.effective_chat.title)
    arg = (context.args or [""])[0].lower()
    if arg == "on":
        db.set_group(msg.chat_id, "gate_on", 1)
        # Everyone registered right now is one of the existing members: they don't need the oath.
        ambassadors = db.ambassadors(msg.chat_id)
        exempted = []
        for m in db.list_members(msg.chat_id):
            if m["user_id"] and m["registered"] and m["user_id"] not in ambassadors and not db.vercenary(m["user_id"]):
                if db.set_exempt(msg.chat_id, m["user_id"], True):
                    exempted.append(html.escape(m["username"] or m["name"] or "member"))
        text = ("<b>Gate on.</b> New members are muted until they register and take the oath.\n"
                "Admins, ambassadors and exempt members aren't gated.")
        if exempted:
            text += f"\n\nMarked as exempt (already registered): {', '.join(exempted)}"
        await tell_admin(context, msg, text, MEDIUM)
    elif arg == "off":
        db.set_group(msg.chat_id, "gate_on", 0)
        let_in = 0
        for row in db.all_pending():
            if row["chat_id"] == msg.chat_id:
                await _unmute(context, msg.chat_id, row["user_id"])
                await _clear_pending(context, row)
                let_in += 1
        await tell_admin(context, msg, "<b>Gate off.</b> New members can chat straight away again."
                         + (f" {let_in} waiting member{'' if let_in == 1 else 's'} can chat now." if let_in else ""))
    else:
        group = db.get_group(msg.chat_id)
        waiting = sum(1 for r in db.all_pending() if r["chat_id"] == msg.chat_id)
        state = "on" if group and group["gate_on"] else "off"
        await tell_admin(context, msg, f"The gate is <b>{state}</b>. Waiting for the oath: {waiting}. "
                                       f"Exempt: {len(db.exempt(msg.chat_id))}.\nUse /gate on or /gate off.")


async def exempt_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/exempt @a @b, /exempt remove @a, /exempt: members the gate leaves alone without the oath.
    Works before someone has joined too: they're marked when they join."""
    msg = update.effective_message
    if not is_group(update) or not await is_admin(context, msg.chat_id, msg):
        return
    db = get_db(context)
    args = context.args or []
    remove = bool(args) and args[0].lower() in ("remove", "off", "delete")
    names = _USERNAME_RE.findall(" ".join(args))
    lines, now_marked, later = [], [], []
    for name in names:
        uid = db.find_member_id(msg.chat_id, name)
        if uid is not None:
            db.set_exempt(msg.chat_id, uid, not remove)
            now_marked.append(name)
        else:
            db.premark(msg.chat_id, name, "exempt", not remove)
            later.append(name)
    reply = msg.reply_to_message
    if not names and reply and reply.from_user and not reply.from_user.is_bot:
        db.set_exempt(msg.chat_id, reply.from_user.id, not remove)
        now_marked.append(reply.from_user.username or reply.from_user.first_name)
    if now_marked:
        lines.append(("No longer exempt: " if remove else "Exempt now: ") + ", ".join(html.escape(n) for n in now_marked))
    if later:
        lines.append(("Unmarked: " if remove else "Will be exempt when they join: ")
                     + ", ".join("@" + html.escape(n) for n in later))
    labels = {m["user_id"]: (m["username"] or m["name"] or "member") for m in db.list_members(msg.chat_id)}
    current = sorted(labels.get(u, str(u)) for u in db.exempt(msg.chat_id))
    waiting = db.premarks(msg.chat_id, "exempt")
    lines.append(f"<b>Exempt ({len(current)}):</b> " + (", ".join(html.escape(n) for n in current) or "nobody"))
    if waiting:
        lines.append("<b>Marked, not joined yet:</b> " + ", ".join("@" + html.escape(n) for n in waiting))
    await tell_admin(context, msg, "\n".join(lines), MEDIUM)


# ---------------------------------------------------------------- the purge list

def _date(ts: float) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%b %d")


def build_purge_report(db, chat_id: int, days: int, skip: set[int], now: float):
    """The lines of the purge list and the people who can be removed with a button."""
    from .h_members import _people  # the same name formatting as before
    found = core.inactive_members(db, chat_id, now - days * 86400, skip)
    removable = []
    lines = [f"<b>Inactive in the last {days} days</b>",
             f"{found['raids']} raid{'' if found['raids'] == 1 else 's'} in that time. Nobody below commented "
             "on any of them. Admins are left out."]
    sections = [("Registered, no raid comments", found["registered"], True),
                ("Not registered (can't be tracked)", found["unregistered"], False),
                ("Ambassadors, no raid comments", found["ambassadors"], True)]
    total = 0
    for title, people, with_last in sections:
        if people:
            total += len(people)
            lines += ["", f"<b>{title} ({len(people)})</b>", *_people(people, now, with_last)]
            removable += [p for p in people if p["user_id"] or p["username"]]
    if not total:
        lines += ["", "Nobody was completely inactive. 🎉"]
    if found["new"]:
        lines += ["", f"<b>New in the last {days} days, not counted yet ({len(found['new'])})</b>",
                  *_people(found["new"], now)]

    cycle = purge.last_finished_cycle(now)
    if cycle:
        start, end = cycle
        low = purge.below_threshold(db, chat_id, start, end, skip)
        lines += ["", f"<b>Vercenaries below {purge.PURGE_BELOW}% ({_date(start)} to {_date(end - 1)}): {len(low)}</b>"]
        for p in low:
            lines.append(f"{mention_html(p['user_id'], p['username'], p['name'])} #{p['number']}: "
                         f"{p['joined']} of {p['counted']} raids ({p['percent']:.0f}%)")
        if not low:
            lines.append("Nobody. 🎉")
        known = {p["user_id"] for p in removable}
        removable += [p for p in low if p["user_id"] not in known]
    else:
        _, end = purge.cycle_bounds(now)
        lines += ["", f"<b>Vercenaries below {purge.PURGE_BELOW}%:</b> the first 2-week cycle ends {_date(end)}."]
    return lines, removable


def _remove_buttons(db, chat_id: int, people: list[dict]) -> list[InlineKeyboardMarkup]:
    rows = []
    for p in people:
        label = p["username"] and "@" + p["username"] or p["name"] or "member"
        v = db.vercenary(p["user_id"]) if p["user_id"] else None
        if v:
            label += f" #{v['number']}"
        if p["user_id"]:
            rows.append([InlineKeyboardButton(f"Remove {label}", callback_data=f"purge:{chat_id}:{p['user_id']}")])
        else:  # known only by username: Telegram won't let a bot remove them, so it's done by hand
            rows.append([InlineKeyboardButton(f"Purged by hand: {label}",
                                              callback_data=f"purgeman:{chat_id}:{p['username']}")])
    return [InlineKeyboardMarkup(rows[i:i + BUTTONS_PER_MESSAGE]) for i in range(0, len(rows), BUTTONS_PER_MESSAGE)]


async def send_purge_report(context: ContextTypes.DEFAULT_TYPE, chat_id: int, days: int, admin_id: int,
                            title: str | None = None) -> bool:
    """The purge list, privately: a Start purge button, the list, and a Remove button per person.
    False if it couldn't be sent."""
    from .h_raffle import split_message
    db = get_db(context)
    skip = set(await admin_ids(context, chat_id)) | {context.bot.id}
    lines, removable = build_purge_report(db, chat_id, days, skip, time.time())
    header = f"<b>{html.escape(title)}</b>\n" if title else ""
    try:
        for i, part in enumerate(split_message(lines)):
            await context.bot.send_message(admin_id, (header if i == 0 else "") + part, parse_mode=ParseMode.HTML,
                                           disable_web_page_preview=True)
        if removable:
            await context.bot.send_message(
                admin_id, "Ready? Starting the purge locks the chat and announces it. Then press Remove for "
                          "each person (the group sees each one), and Finish purge when you're done.",
                reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton(
                    "🧹 Start purge", callback_data=f"purgego:{chat_id}")]]))
        for markup in _remove_buttons(db, chat_id, removable):
            await context.bot.send_message(
                admin_id, "Remove someone from the group (one at a time; they can rejoin with the invite link). "
                          "\"Purged by hand\" is for people I only know by username: Telegram won't let me remove "
                          "them, so remove them yourself in Telegram, then press it to announce it.",
                reply_markup=markup)
    except TelegramError as e:
        log.info("Couldn't send the purge list to %s: %s", admin_id, e)
        return False
    return True


# ---------------------------------------------------------------- the purge itself

PURGE_START = ("🧹 <b>THE PURGE HAS BEGUN</b> 🧹\n"
               "Purge #{number} · The chat is locked until it's over.\n\n"
               "Every 2 weeks we remove anyone who isn't showing up for raids. If you're still here when it "
               "ends, you made the cut ⚔️")


def _purge_date(ts: float) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%A, %b %d").replace(" 0", " ")


def purge_end_text(removed: int, now: float) -> str:
    next_end = purge.next_purge(now)
    result = (f"{removed} member{'' if removed == 1 else 's'} purged. Everyone still here made the cut ⚔️"
              if removed else "Nobody was purged this time. Everyone made the cut ⚔️")
    return ("✅ <b>THE PURGE IS COMPLETE</b>\n"
            f"{result}\n\n"
            f"Next purge: {_purge_date(next_end)}. Stay above {purge.PURGE_BELOW}% participation to stay in.\n"
            "The chat is open again.")


def purge_reason(db, chat_id: int, user_id: int, now: float) -> str:
    """Why someone is being purged, for the group: their numbers if they're a Vercenary below 30%
    last cycle, otherwise not registered or no raids in the last 2 weeks."""
    member = next((m for m in db.list_members(chat_id) if m["user_id"] == user_id), None)
    cycle = purge.last_finished_cycle(now)
    if member and db.vercenary(user_id) and cycle and purge.member_start(member) <= cycle[0]:
        p = purge.participation(db, chat_id, user_id, cycle[0], cycle[1], purge.member_start(member))
        if p.percent is not None and p.percent < purge.PURGE_BELOW:
            return f"low participation ({p.joined} of {p.counted} raids, {p.percent:.0f}%)"
    if not member or not member["registered"]:
        return "never registered"
    last = db.last_raid_comments(chat_id).get(user_id)
    if not last or last < now - purge.CYCLE_DAYS * 86400:
        return "no raids in the last 2 weeks"
    return "low participation"


async def start_purge_button(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """🧹 Start purge: lock the chat, announce it, and give the admin the Finish button."""
    query = update.callback_query
    chat_id = int(query.data.split(":")[1])
    if not await is_admin(context, chat_id, user_id=query.from_user.id):
        await query.answer("Only admins can start a purge.", show_alert=True)
        return
    db = get_db(context)
    group = db.get_group(chat_id)
    if group["purge_started_at"]:
        await query.answer("A purge is already running.", show_alert=True)
        return
    lock = db.active_lock(chat_id)
    if lock:
        raid = db.get_raid(lock["raid_id"])
        await query.answer(f"The chat is locked for raid #{raid['raid_no'] if raid else '?'}. "
                           "Unlock it with /raidunlock first.", show_alert=True)
        return
    try:
        chat = await context.bot.get_chat(chat_id)
        prev = json.dumps(chat.permissions.to_dict()) if chat.permissions else None
        await context.bot.set_chat_permissions(chat_id, ChatPermissions.no_permissions(),
                                               use_independent_chat_permissions=True)
    except TelegramError as e:
        log.warning("Couldn't lock chat %s for the purge: %s", chat_id, e)
        await query.answer("I couldn't lock the chat. Do I have the 'Ban users' right?", show_alert=True)
        return
    now = time.time()
    for field, value in (("purge_started_at", now), ("purge_started_by", query.from_user.id),
                         ("purge_last_action", now), ("purge_prev_permissions", prev), ("purge_removed", 0)):
        db.set_group(chat_id, field, value)
    await query.answer("The purge has started.")
    try:
        await context.bot.send_message(chat_id, PURGE_START.format(number=(group["purges_done"] or 0) + 1),
                                       parse_mode=ParseMode.HTML)
    except TelegramError as e:
        log.warning("Couldn't announce the purge in chat %s: %s", chat_id, e)
    try:
        await query.message.edit_text("🧹 The purge is running and the chat is locked. Press Remove for each person, "
                                      "then Finish purge. It finishes by itself after 30 minutes without a Remove.",
                                      reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton(
                                          "✅ Finish purge", callback_data=f"purgeend:{chat_id}")]]))
    except TelegramError:
        pass


async def finish_purge(context: ContextTypes.DEFAULT_TYPE, chat_id: int, automatic: bool = False) -> bool:
    """End a running purge: announce the result and the next date, and unlock the chat. Nothing is deleted."""
    db = get_db(context)
    group = db.get_group(chat_id)
    if not group or not group["purge_started_at"]:
        return False
    perms = FALLBACK_PERMISSIONS
    if group["purge_prev_permissions"]:
        perms = ChatPermissions.de_json(json.loads(group["purge_prev_permissions"]), context.bot)
    try:
        await context.bot.set_chat_permissions(chat_id, perms, use_independent_chat_permissions=True)
    except TelegramError as e:
        log.warning("Couldn't unlock chat %s after the purge: %s", chat_id, e)
        return False  # still running: the next check tries again
    removed = group["purge_removed"] or 0
    started_by = group["purge_started_by"]
    for field, value in (("purge_started_at", None), ("purge_started_by", None), ("purge_last_action", None),
                         ("purge_prev_permissions", None), ("purge_removed", 0),
                         ("purges_done", (group["purges_done"] or 0) + 1)):
        db.set_group(chat_id, field, value)
    try:
        await context.bot.send_message(chat_id, purge_end_text(removed, time.time()), parse_mode=ParseMode.HTML)
    except TelegramError as e:
        log.warning("Couldn't announce the end of the purge in chat %s: %s", chat_id, e)
    if automatic and started_by:
        try:
            await context.bot.send_message(started_by, "The purge finished by itself after 30 minutes without a "
                                                       "Remove, and the chat is open again.")
        except TelegramError:
            pass
    return True


async def finish_purge_button(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    chat_id = int(query.data.split(":")[1])
    if not await is_admin(context, chat_id, user_id=query.from_user.id):
        await query.answer("Only admins can finish a purge.", show_alert=True)
        return
    if not get_db(context).get_group(chat_id)["purge_started_at"]:
        await query.answer("There's no purge running.")
        return
    done = await finish_purge(context, chat_id)
    await query.answer("The purge is complete." if done else "I couldn't unlock the chat. Try again.",
                       show_alert=not done)
    if done:
        try:
            await query.message.edit_text("✅ The purge is complete and the chat is open again.")
        except TelegramError:
            pass


async def endpurge_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/endpurge in the group: the same as Finish purge, in case the button is lost."""
    msg = update.effective_message
    if not is_group(update) or not await is_admin(context, msg.chat_id, msg):
        return
    if not await finish_purge(context, msg.chat_id):
        await tell_admin(context, msg, "There's no purge running.")


async def purge_watch_job(context: ContextTypes.DEFAULT_TYPE) -> None:
    """Runs every minute: a purge left 30 minutes without a Remove finishes by itself, so the
    chat never stays locked by accident."""
    db = get_db(context)
    now = time.time()
    for group in db.all_groups():
        last = group["purge_last_action"] or group["purge_started_at"]
        if group["purge_started_at"] and now - last >= purge.AUTO_FINISH_AFTER:
            await finish_purge(context, group["chat_id"], automatic=True)


async def purge_button(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """One Remove button, during a purge: removes that person (they can rejoin with the link), retires
    their number, and tells the group why."""
    query = update.callback_query
    _, chat_id, user_id = query.data.split(":")
    chat_id, user_id = int(chat_id), int(user_id)
    if not await is_admin(context, chat_id, user_id=query.from_user.id):
        await query.answer("Only admins can remove people.", show_alert=True)
        return
    if user_id in await admin_ids(context, chat_id):
        await query.answer("That's an admin; remove them by hand if you really mean to.", show_alert=True)
        return
    db = get_db(context)
    group = db.get_group(chat_id)
    if not group or not group["purge_started_at"]:
        await query.answer("Start the purge first (🧹 Start purge), so the group sees it.", show_alert=True)
        return
    if not await _in_group(context, chat_id, user_id):
        # Already removed (a second press, another admin's list) or they left: nothing to announce.
        await query.answer("They're already out of the group.", show_alert=True)
        await _drop_button(query)
        return
    now = time.time()
    reason = purge_reason(db, chat_id, user_id, now)
    member = next((m for m in db.list_members(chat_id) if m["user_id"] == user_id), None)
    name = mention_html(user_id, member["username"], member["name"]) if member else _mention(db, user_id)
    if not await _remove(context, chat_id, user_id):
        await query.answer("I couldn't remove them. Do I have the 'Ban users' right?", show_alert=True)
        return
    number = db.retire_vercenary(user_id)
    db.remove_member(chat_id, user_id)
    db.set_exempt(chat_id, user_id, False)  # if they come back, they take the oath like anyone new
    row = db.pending(chat_id, user_id)
    if row:
        await _clear_pending(context, row)
    await _announce_purged(context, chat_id, name, reason)
    await query.answer("Removed" + (f": Vercenary #{number} retired" if number else ""))
    await _drop_button(query)


async def _announce_purged(context: ContextTypes.DEFAULT_TYPE, chat_id: int, name: str, reason: str) -> None:
    db = get_db(context)
    group = db.get_group(chat_id)
    db.set_group(chat_id, "purge_removed", (group["purge_removed"] or 0) + 1)
    db.set_group(chat_id, "purge_last_action", time.time())
    try:
        await context.bot.send_message(chat_id, f"🧹 {name} has been purged: {reason}", parse_mode=ParseMode.HTML)
    except TelegramError as e:
        log.warning("Couldn't announce a purge in chat %s: %s", chat_id, e)


async def _drop_button(query) -> None:
    """Take the pressed button off the list, so it can't be pressed again."""
    markup = query.message.reply_markup
    keep = [r for r in (markup.inline_keyboard if markup else []) if r[0].callback_data != query.data]
    try:
        if keep:
            await query.message.edit_reply_markup(InlineKeyboardMarkup(keep))
        else:
            await query.message.edit_text("Everyone on this list who you removed is out.")
    except TelegramError:
        pass


async def purged_by_hand_button(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """For someone known only by username: the admin removed them in Telegram; this announces it."""
    query = update.callback_query
    _, chat_id, username = query.data.split(":", 2)
    chat_id = int(chat_id)
    if not await is_admin(context, chat_id, user_id=query.from_user.id):
        await query.answer("Only admins can do this.", show_alert=True)
        return
    db = get_db(context)
    group = db.get_group(chat_id)
    if not group or not group["purge_started_at"]:
        await query.answer("Start the purge first (🧹 Start purge), so the group sees it.", show_alert=True)
        return
    if not db.remove_unseen_member(chat_id, username):
        await query.answer("Already done, or they've posted since: run /inactive again to get a normal "
                           "Remove button for them.", show_alert=True)
        await _drop_button(query)
        return
    db.premark(chat_id, username, "exempt", False)
    await _announce_purged(context, chat_id, "@" + html.escape(username), "never registered")
    await query.answer("Announced. Make sure you've removed them in Telegram.")
    await _drop_button(query)


async def purge_report_job(context: ContextTypes.DEFAULT_TYPE) -> None:
    """Runs every few minutes. When a 2-week cycle ends (purge Fridays, 1:30 PM UTC), every admin of a
    gated group gets the purge list once, 30 minutes before the 2 PM purge."""
    db = get_db(context)
    cycle = purge.last_finished_cycle(time.time())
    if not cycle:
        return
    _, end = cycle
    for group in db.gated_groups():
        if group["purge_report_for"] == end:
            continue
        db.set_group(group["chat_id"], "purge_report_for", end)
        for admin_id in await admin_ids(context, group["chat_id"]):
            if admin_id != context.bot.id:
                await send_purge_report(context, group["chat_id"], purge.CYCLE_DAYS, admin_id,
                                        f"{group['title'] or 'Your group'}: the purge is due at 2 PM UTC")


# ---------------------------------------------------------------- /mystats

def stats_text(db, chat_id: int, title: str, user_id: int, now: float, percent: int = raffle.ENTRY_PERCENT) -> str:
    """Where someone stands in one group."""
    member = next((m for m in db.list_members(chat_id) if m["user_id"] == user_id), None)
    lines = [f"<b>{html.escape(title)}</b>"]
    v = db.vercenary(user_id)
    is_amb = user_id in db.ambassadors(chat_id)
    if v:
        lines.append(f"⚔️ Vercenary #{v['number']}")
    elif is_amb:
        lines.append("⭐ Ambassador")
    if not member or not member["registered"]:
        lines.append("You're not registered yet. Send /register so your raids get tracked.")
        return "\n".join(lines)

    since = purge.member_start(member)
    start, end = purge.cycle_bounds(now)
    p = purge.participation(db, chat_id, user_id, start, end, since)
    pct = p.percent
    lines.append(f"📅 This cycle ({_date(start)} to {_date(end - 1)}): "
                 + (f"{p.joined} of {p.counted} raids, {pct:.0f}% {purge.zone_emoji(pct)} {purge.zone(pct)}"
                    if pct is not None else "no finished raids yet"))

    status = raffle.round_status(db, chat_id, now, percent=percent)
    if is_amb:
        lines.append("🎟 Raffle: ambassadors aren't in the raffle")
    else:
        raids = db.round_raids(chat_id, status.since, include_running=False)
        joined = db.joined_raid_ids(user_id, [r["id"] for r in raids])
        counted = sum(1 for r in raids if r["started_at"] >= since or r["id"] in joined)
        need = raffle.min_raids_to_enter(counted, status.percent) if counted else 0
        rows = {r["user_id"]: r for r in core.leaderboard(db, chat_id, status.since, completed_only=True)}
        tickets = rows[user_id]["points"] if user_id in rows else 0
        if counted and len(joined) >= need and tickets:
            lines.append(f"🎟 Raffle this round: you're in with {tickets} ticket{'' if tickets == 1 else 's'} "
                         f"({len(joined)} of {counted} finished raids)")
        elif counted:
            lines.append(f"🎟 Raffle this round: not in yet, {len(joined)} of {counted} finished raids "
                         f"(you need {raffle.RULES_PERCENT}%)")
        else:
            lines.append("🎟 Raffle this round: no finished raids yet")

    board = core.leaderboard(db, chat_id, status.since)
    rank = next((i for i, r in enumerate(board, 1) if r["user_id"] == user_id), None)
    if rank:
        r = board[rank - 1]
        lines.append(f"🏆 Leaderboard: #{rank} of {len(board)}, {r['points']} points, streak {r['streak']}")
    else:
        lines.append("🏆 Leaderboard: no points yet this round")

    if not is_amb:
        judged_at = purge.first_check(since, now)
        days = max(0, int((judged_at - now) // 86400))
        when = "today" if days == 0 else f"in {days} day{'' if days == 1 else 's'}"
        lines.append(f"🧹 Next purge check: {when} ({_purge_date(judged_at)}, 2 PM UTC)"
                     + ("" if since <= start else ", your first one, 2 weeks after you joined"))
    return "\n".join(lines)


async def mystats_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/mystats: always answered in the private chat. Typed in a group, the command is tidied away."""
    msg = update.effective_message
    user = update.effective_user
    if not user or user.is_bot:
        return
    db = get_db(context)
    chats = [(g["chat_id"], g["title"] or "Your group") for g in db.all_groups() if db.is_member(g["chat_id"], user.id)]
    if is_group(update) and update.effective_chat.id not in [c for c, _ in chats]:
        chats.append((update.effective_chat.id, update.effective_chat.title or "This group"))
    if not chats:
        text = "I don't see you in any raid group yet."
    else:
        percent = get_cfg(context).raffle_entry_percent
        text = "\n\n".join(stats_text(db, c, t, user.id, time.time(), percent) for c, t in chats)
    try:
        await context.bot.send_message(user.id, text, parse_mode=ParseMode.HTML)
    except Forbidden:
        if is_group(update):
            await send_temp(context, msg.chat_id,
                            f'{mention_html(user.id, user.username, user.full_name)}, <a href="{bot_link(context)}">'
                            "open a chat with me</a> and press Start, then send /mystats there.", SHORT)
    except TelegramError as e:
        log.info("Couldn't send stats to %s: %s", user.id, e)

