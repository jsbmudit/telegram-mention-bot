"""/raidlock and /raidunlock."""

import json
import logging
import time

from telegram import ChatPermissions, Update
from telegram.constants import ParseMode
from telegram.error import BadRequest, TelegramError
from telegram.ext import ContextTypes

from . import core
from .common import get_db, get_x, is_admin, is_group, ongoing_shown, safe_delete, tell_admin
from .utils import minutes_left, parse_duration, progress_bar

log = logging.getLogger(__name__)

USAGE = "Usage: /raidlock 15 60m\nThat locks the chat until 15 members comment on the raid, or for 60 minutes."

# Used only if Telegram didn't tell us the group's permissions before locking.
FALLBACK_PERMISSIONS = ChatPermissions(
    can_send_messages=True, can_send_audios=True, can_send_documents=True, can_send_photos=True,
    can_send_videos=True, can_send_video_notes=True, can_send_voice_notes=True, can_send_polls=True,
    can_send_other_messages=True, can_add_web_page_previews=True, can_invite_users=True,
)


async def lock_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.effective_message
    if not is_group(update) or not await is_admin(context, msg.chat_id, msg):
        return
    db = get_db(context)
    args = context.args or []
    if len(args) != 2 or not args[0].isdigit() or int(args[0]) < 1:
        await tell_admin(context, msg, USAGE)
        return
    target = int(args[0])
    duration = parse_duration(args[1])
    if not duration:
        await tell_admin(context, msg, "I didn't understand the time. Use something like 60m or 2h (max 24h).")
        return
    if db.active_lock(msg.chat_id):
        await tell_admin(context, msg, "The chat is already locked. Use /raidunlock first.")
        return
    group = db.get_group(msg.chat_id)
    if group and group["purge_started_at"]:
        await tell_admin(context, msg, "A purge is running. Finish it first (Finish purge, or /endpurge).")
        return
    raids = db.active_raids(msg.chat_id)
    if not raids:
        await tell_admin(context, msg, "There's no live raid. Start one with @raidall first.")
        return
    raid = raids[-1]  # the most recent live raid
    have = db.engagement_count(raid["id"])
    if have >= target:
        await tell_admin(context, msg, f"Raid #{raid['raid_no']} already has {have} comments, so there's nothing to lock for.")
        return

    try:
        chat = await context.bot.get_chat(msg.chat_id)
        prev = json.dumps(chat.permissions.to_dict()) if chat.permissions else None
        await context.bot.set_chat_permissions(
            msg.chat_id, ChatPermissions.no_permissions(), use_independent_chat_permissions=True
        )
    except TelegramError as e:
        log.warning("Couldn't lock chat %s: %s", msg.chat_id, e)
        await tell_admin(context, msg, "I couldn't lock the chat. Give me the 'Ban users' admin right and try again.")
        return

    lock = db.create_lock(msg.chat_id, raid["id"], target, duration, prev)
    text = lock_notice_text(raid, target, have, lock["ends_at"] - time.time(), bool(get_x(context)))
    try:
        notice = await context.bot.send_message(
            msg.chat_id, text, parse_mode=ParseMode.HTML, disable_web_page_preview=True
        )
        db.set_lock_message(lock["id"], notice.message_id)  # removed again when the chat unlocks
        _shown(context)[lock["id"]] = text
    except TelegramError as e:
        log.warning("Couldn't post lock notice in chat %s: %s", msg.chat_id, e)


def lock_notice_text(raid, target: int, have: int, seconds_left: float, tracking_on: bool) -> str:
    text = (
        f"🔒 <b>Chat locked</b> for raid #{raid['raid_no']}\n"
        f"It opens when {target} registered members have commented, or in "
        f"{minutes_left(seconds_left)}, whichever comes first.\n\n"
        f"Commented so far: <b>{min(have, target)} of {target}</b>\n"
        f"{progress_bar(have, target)}\n\n"
        f"Go comment: {raid['url']}"
    )
    if not tracking_on:
        text += "\n\nComment tracking is off (no X API key), so it will only open on the timer or with /raidunlock."
    return text


def _shown(context: ContextTypes.DEFAULT_TYPE) -> dict:
    """What each lock notice currently says, so it's only edited when something changed."""
    return context.bot_data.setdefault("lock_notice_text", {})


async def refresh_lock_notice(context: ContextTypes.DEFAULT_TYPE, lock) -> None:
    """Keep the lock notice's comment count and time left up to date. Edits it in place, only on change."""
    if not lock["message_id"]:
        return
    db = get_db(context)
    raid = db.get_raid(lock["raid_id"])
    if not raid:
        return
    text = lock_notice_text(raid, lock["target"], db.engagement_count(raid["id"]),
                            lock["ends_at"] - time.time(), bool(get_x(context)))
    shown = _shown(context)
    if shown.get(lock["id"]) == text:
        return
    try:
        await context.bot.edit_message_text(text, chat_id=lock["chat_id"], message_id=lock["message_id"],
                                            parse_mode=ParseMode.HTML, disable_web_page_preview=True)
    except BadRequest as e:
        if "not modified" not in str(e).lower():
            log.info("Couldn't update the lock notice in chat %s: %s", lock["chat_id"], e)
    except TelegramError as e:
        log.info("Couldn't update the lock notice in chat %s: %s", lock["chat_id"], e)
        return
    shown[lock["id"]] = text


async def unlock_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.effective_message
    if not is_group(update) or not await is_admin(context, msg.chat_id, msg):
        return
    lock = get_db(context).active_lock(msg.chat_id)
    if not lock:
        await tell_admin(context, msg, "The chat isn't locked.")
        return
    await finish_lock(context, lock, "unlocked by an admin")


async def finish_lock(context: ContextTypes.DEFAULT_TYPE, lock, reason: str, post_summary: bool = True) -> None:
    db = get_db(context)
    chat_id = lock["chat_id"]
    perms = FALLBACK_PERMISSIONS
    if lock["prev_permissions"]:
        perms = ChatPermissions.de_json(json.loads(lock["prev_permissions"]), context.bot)
    try:
        await context.bot.set_chat_permissions(chat_id, perms, use_independent_chat_permissions=True)
    except TelegramError as e:
        log.warning("Couldn't unlock chat %s: %s", chat_id, e)
        try:
            await context.bot.send_message(chat_id, "I couldn't unlock the chat. An admin needs to restore permissions by hand.")
        except TelegramError:
            pass
        return  # keep the lock active so the next check retries
    if not db.finish_lock(lock["id"], reason):
        return
    _shown(context).pop(lock["id"], None)
    if lock["message_id"]:
        await safe_delete(context, chat_id, lock["message_id"])
    raid = db.get_raid(lock["raid_id"])
    if post_summary and raid and raid["status"] == "active":
        # The raid keeps going: say so clearly. Fastest/missed lists wait for the final summary.
        text = core.unlock_ongoing_html(db, raid, lock, reason, time.time(), tracking_on=bool(get_x(context)))
    elif post_summary and raid:
        title = f"Chat unlocked: {reason}"
        text = core.raid_summary_html(db, raid, title, tracking_on=bool(get_x(context)))
    else:
        text = f"<b>Chat unlocked:</b> {reason}."
    try:
        sent = await context.bot.send_message(chat_id, text, parse_mode=ParseMode.HTML, disable_web_page_preview=True)
    except TelegramError as e:
        log.warning("Couldn't post unlock message in chat %s: %s", chat_id, e)
        return
    if post_summary and raid:
        db.set_lock_summary(lock["id"], sent.message_id)  # removed when the raid's final summary is posted
        if raid["status"] == "active":
            ongoing_shown(context)[(chat_id, sent.message_id)] = text  # kept up to date while the raid runs
