"""/raidcsv, /leaderboard, /resetleaderboard, /raidhelp and the weekly leaderboard post."""

import html
import logging
import time
from datetime import timedelta

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, InputFile, Update
from telegram.constants import ParseMode
from telegram.error import Forbidden, TelegramError
from telegram.ext import ContextTypes

from . import core, raffle
from .common import (
    MEDIUM, ANONYMOUS_ADMIN_BOT_ID, admin_ids, bot_link, get_cfg, get_db, is_admin, is_group, reply_temp, safe_delete, tell_admin,
)
from .utils import utc_str, week_start

log = logging.getLogger(__name__)


async def raidcsv_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.effective_message
    if not is_group(update) or not await is_admin(context, msg.chat_id, msg):
        return
    await safe_delete(context, msg.chat_id, msg.message_id)
    db = get_db(context)
    arg = (context.args or [""])[0].lower()

    data = None
    if arg == "summary":
        rows, since, raid_count = standings(db, msg.chat_id)
        if not raid_count:
            await tell_admin(context, msg, "There are no raids on the leaderboard yet.")
            return
        data = core.summary_csv(db, msg.chat_id, rows, since, raid_count)
        raids, label = [], "leaderboard"
    elif arg == "all":
        raids = db.list_raids(msg.chat_id)
        label = "all"
    elif arg.isdigit():
        raid = db.get_raid_by_no(msg.chat_id, int(arg))
        raids = [raid] if raid else []
        label = f"raid{arg}"
    elif arg == "":
        raid = db.latest_raid(msg.chat_id)
        raids = [raid] if raid else []
        label = f"raid{raid['raid_no']}" if raid else ""
    else:
        await tell_admin(context, msg, "Usage: /raidcsv, /raidcsv 3, /raidcsv all or /raidcsv summary")
        return
    if data is None and not raids:
        await tell_admin(context, msg, "I couldn't find that raid.")
        return

    user = msg.from_user
    if msg.sender_chat or not user or user.id == ANONYMOUS_ADMIN_BOT_ID:
        await reply_temp(
            context, msg,
            "I can't send files to anonymous admins. Turn off 'Remain anonymous' and try again.", 30,
        )
        return

    title = (update.effective_chat.title or "group").replace(" ", "_")[:40]
    if data is None:
        data = core.raid_csv(db, msg.chat_id, raids)
    try:
        await context.bot.send_document(
            user.id, InputFile(data, filename=f"{title}_{label}.csv"),
            caption=f"Raid report for {update.effective_chat.title or 'your group'}",
        )
    except Forbidden:
        await reply_temp(
            context, msg,
            f'{user.mention_html()}, I can\'t message you yet. Open <a href="{bot_link(context)}">a chat with me</a>, '
            "press Start, then run /raidcsv again.",
        )
    except TelegramError as e:
        log.warning("Couldn't send CSV: %s", e)
        await reply_temp(context, msg, "Something went wrong sending the file. Try again.")


def standings(db, chat_id: int) -> tuple[list[dict], float, int]:
    """The leaderboard since the group's last reset: (rows, reset time or 0, raids counted)."""
    group = db.get_group(chat_id)
    since = group["lb_reset_at"] if group else 0
    return core.leaderboard(db, chat_id, since), since, len(db.round_raids(chat_id, since))


async def leaderboard_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.effective_message
    if not is_group(update):
        await msg.reply_text("Use /leaderboard inside your group.")
        return
    db = get_db(context)
    rows, since, raid_count = standings(db, msg.chat_id)
    extra = raffle.round_line(raffle.round_status(db, msg.chat_id, percent=get_cfg(context).raffle_entry_percent))
    await reply_temp(context, msg, core.leaderboard_html(rows, since, raid_count, "Leaderboard", extra=extra), MEDIUM)


def _raffled(raid, last_raffle) -> bool:
    """Did this raid already count in a raffle? A raid counts in the round it finishes in, so it was
    raffled if it finished before the last draw."""
    return raid["status"] == "ended" and (raid["ended_at"] or 0) < last_raffle["drawn_at"]


async def resetleaderboard_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Asks the admin to confirm first, since a reset can't be undone from the bot."""
    msg = update.effective_message
    if not is_group(update) or not await is_admin(context, msg.chat_id, msg):
        return
    db = get_db(context)
    db.ensure_group(msg.chat_id, update.effective_chat.title)
    args = context.args or []
    if args and not args[0].lstrip("#").isdigit():
        await tell_admin(context, msg, "Usage: /resetleaderboard to start from zero, or /resetleaderboard 4 "
                                       "to count from raid #4 onwards.")
        return
    if args:
        # Count from a given raid: earlier raids (like test raids) stop counting, later ones stay.
        raid = db.get_raid_by_no(msg.chat_id, int(args[0].lstrip("#")))
        if not raid:
            await tell_admin(context, msg, f"There's no raid #{html.escape(args[0].lstrip('#'))} in this group.")
            return
        last = db.last_raffle(msg.chat_id)
        if last and _raffled(raid, last):
            await tell_admin(context, msg, f"Raid #{raid['raid_no']} is from before the last raffle "
                                           f"({utc_str(last['drawn_at'])[:10]}). Those raids were already raffled, "
                                           "so they can't count again.")
            return
        n = raid["raid_no"]
        earlier = f"Raids #1 to #{n - 1} stop counting. " if n > 2 else "Raid #1 stops counting. " if n == 2 else ""
        text = (f"<b>Count the leaderboard from raid #{n}?</b>\n"
                f"{earlier}Raid #{n} (started {utc_str(raid['started_at'])[:10]}) and every raid after it count, "
                f"and the raffle round starts from raid #{n}. Everyone's points are worked out again from those raids.\n"
                "Nothing is deleted: /raidcsv still has every raid. I'll send you the current standings as a CSV first.")
        data = f"lbreset:{msg.chat_id}:{n}"
    else:
        text = ("<b>Reset the leaderboard?</b>\n"
                "Everyone starts again from 0 points and 0 streak. Only raids that finish after the reset count.\n"
                "Nothing is deleted: /raidcsv still has every past raid. I'll send you the final standings "
                "as a CSV first.")
        live = db.active_raids(msg.chat_id)
        if live:
            nums = ", ".join(f"#{r['raid_no']}" for r in live)
            text += f"\n\nRaid {nums} is running now. It counts on the new leaderboard when it finishes."
        data = f"lbreset:{msg.chat_id}"
    buttons = InlineKeyboardMarkup([[
        InlineKeyboardButton("Yes, reset", callback_data=data),
        InlineKeyboardButton("Cancel", callback_data="lbreset:no"),
    ]])
    await tell_admin(context, msg, text, MEDIUM, reply_markup=buttons)


async def resetleaderboard_button(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    # The buttons are usually in the admin's private chat, so the group comes from the button itself.
    query = update.callback_query
    parts = query.data.split(":")
    choice = parts[1]
    if choice == "no":
        await query.answer("Cancelled.")
        try:
            await query.message.delete()
        except TelegramError:
            pass
        return
    chat_id = int(choice)
    if not await is_admin(context, chat_id, user_id=query.from_user.id):
        await query.answer("Only admins can reset the leaderboard.", show_alert=True)
        return
    await query.answer()
    db = get_db(context)
    group = db.get_group(chat_id)
    rows, since, raid_count = standings(db, chat_id)
    data = core.summary_csv(db, chat_id, rows, since, raid_count)
    now = time.time()
    title = group["title"] if group and group["title"] else "your group"
    from_raid = db.get_raid_by_no(chat_id, int(parts[2])) if len(parts) > 2 else None
    if len(parts) > 2 and not from_raid:
        await query.message.edit_text("That raid doesn't exist any more. Nothing changed.")
        return
    last = db.last_raffle(chat_id)
    if from_raid and last and _raffled(from_raid, last):  # a raffle happened since the ask
        await query.message.edit_text(f"Raid #{from_raid['raid_no']} is from before the last raffle, so it can't "
                                      "count again. Nothing changed.")
        return
    db.set_group(chat_id, "lb_reset_at", from_raid["started_at"] if from_raid else now)
    db.set_group(chat_id, "lb_from_raid_no", from_raid["raid_no"] if from_raid else 0)
    done = (f"The leaderboard now counts from raid #{from_raid['raid_no']}." if from_raid else
            "Leaderboard reset. Raids from now on count toward the new one.")
    try:
        await query.message.edit_text(f"<b>{html.escape(title)}</b>\n{done}", parse_mode=ParseMode.HTML)
    except TelegramError:
        pass
    if raid_count:
        name = (title).replace(" ", "_")[:40]
        try:
            await context.bot.send_document(
                query.from_user.id, InputFile(data, filename=f"{name}_leaderboard_until_{utc_str(now)[:10]}.csv"),
                caption=f"Final leaderboard for {title} before the reset ({raid_count} raids).",
            )
        except TelegramError as e:
            log.info("Couldn't send the final leaderboard to admin %s: %s", query.from_user.id, e)


async def weekly_job(context: ContextTypes.DEFAULT_TYPE) -> None:
    """Runs every hour. Once a week, on Monday (UTC), posts the leaderboard since the last
    reset, and sends admins the full summary CSV."""
    db = get_db(context)
    this_week = week_start(time.time())
    last_week = this_week - timedelta(days=7)
    key = last_week.date().isoformat()
    for group in db.all_groups():
        if group["last_lb_week"] == key:
            continue
        db.set_group(group["chat_id"], "last_lb_week", key)
        chat_id = group["chat_id"]
        rows, since, raid_count = standings(db, chat_id)
        if not rows:
            continue
        round_info = raffle.round_line(raffle.round_status(db, chat_id, percent=get_cfg(context).raffle_entry_percent))
        try:
            await context.bot.send_message(
                chat_id, core.leaderboard_html(rows, since, raid_count, "Weekly leaderboard", extra=round_info),
                parse_mode=ParseMode.HTML,
            )
        except TelegramError as e:
            log.warning("Couldn't post leaderboard in chat %s: %s", chat_id, e)
            continue
        data = core.summary_csv(db, chat_id, rows, since, raid_count)
        name = (group["title"] or "group").replace(" ", "_")[:40]
        day = this_week.date().isoformat()
        for admin_id in await admin_ids(context, chat_id):
            if admin_id == context.bot.id:
                continue
            try:
                await context.bot.send_document(
                    admin_id, InputFile(data, filename=f"{name}_leaderboard_{day}.csv"),
                    caption=f"Leaderboard for {group['title'] or 'your group'} as of {day}, with Verona addresses.",
                )
            except TelegramError:
                pass  # this admin hasn't pressed Start on the bot


HELP_TEXT = """<b>Raid bot commands</b>

<b>Everyone</b>
/register: link your X account and Verona address (in a private chat with me)
/me: see what you registered (private chat)
/leaderboard: the leaderboard since the last reset
Points: 1 per raid, +1 if you comment within 10 min, +1 for every 2 raids in a row
/rafflerules: how the raffle works
/mystats: your participation, zone, raffle status and Vercenary number (sent privately)

<b>Admins</b>: I answer your commands in a private chat, so press Start on me once.

<b>Admins: tagging and raids</b>
@all: tag everyone (tags delete after 4h)
@raidall: tag everyone, then post and pin the default raid message
@raidall fun: same, using the template called fun
Reply @raidall to your own message with an X link: tag everyone, pin your message and track it as a raid
/endraid: end a raid early
/raidlock 15 60m: lock the chat until 15 members comment, or for 60 min
/raidunlock: unlock the chat

<b>Admins: templates</b>
/settemplate: set the default raid template
/settemplate fun: set a template called fun (I ask for it privately; send a photo with caption to attach an image)
/templates: list all templates
/template fun: preview a template
/deltemplate fun: delete a template
Variables: {link} {xname} {xhandle} {xprofile}

<b>Admins: X feed</b>
/feedon VeronaOfficial: post that account's new X posts here
/feedon VeronaOfficial all: also include replies and reposts
/feedon VeronaOfficial pin: also pin each new post, and make each new post a raid (no tags). Works with all too
/feedoff VeronaOfficial: stop it
/feeds: list feeds in this group

<b>Admins: setup</b>
/addusers @a @b: add people to the tag list
/removeuser @a: remove someone from the tag list
/members: who is and isn't registered (sent privately)
/inactive 14: the purge list (no raids in 14 days, plus Vercenaries below 30% last cycle), sent privately with Start purge and a Remove button per person. Purges are every other Friday at 2 PM UTC
/endpurge: finish a running purge (or press Finish purge)
/setgreet: set the welcome message (use {name})
/greet: post the welcome message

<b>Admins: reports</b> (sent to you privately)
/raidcsv: the latest raid. /raidcsv 3: raid 3. /raidcsv all: every raid
/raidcsv summary: everyone's points, raids and streaks since the last reset
/resetleaderboard: start the leaderboard from zero (asks you to confirm)
/resetleaderboard 4: count the leaderboard from raid #4 on (to leave out test raids)

<b>Admins: raffle</b>
/raffle 60: draw $60 in $5 tickets, max 3 wins each, live on a wheel (shows you who's in first)
/raffle 50 5 2: $50 in $5 tickets, max 2 wins each
Raffles are on Mondays at 2 PM UTC once 7 raids have finished since the last one (you get a reminder at 1:30). Points = tickets. Rules for members: /rafflerules
/ambassador @name: leave someone out of raffles and the oath (works before they join). /ambassador remove @name. /ambassador: list

<b>Admins: onboarding</b>
/gate on: new members are muted until they register and take the oath. /gate off. /gate: status
/exempt @name: let someone skip the oath (works before they join). /exempt remove @name. /exempt: list

<b>Bot owner</b> (in a private chat with me)
/backup: get a copy of all the bot's data now (it's also sent automatically every day)"""


async def help_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.effective_message
    if is_group(update):
        await reply_temp(context, msg, HELP_TEXT, MEDIUM)
    else:
        await msg.reply_text(HELP_TEXT, parse_mode=ParseMode.HTML)
