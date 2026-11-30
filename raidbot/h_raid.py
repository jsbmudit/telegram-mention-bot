"""@all, @raidall, /endraid, polling X for replies, and ending raids."""

import asyncio
import html
import logging
import re
import sqlite3
import time

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Message, ReplyParameters, Update
from telegram.constants import ParseMode
from telegram.error import TelegramError
from telegram.ext import ContextTypes

from . import core
from .common import (
    MEDIUM, delete_later, get_cfg, get_db, get_x, is_admin, is_group, message_links, safe_delete,
    sender_key, tell_admin, tell_admin_id,
)
from .db import DEFAULT_TEMPLATE
from .utils import (
    X_STATUS_RE, format_duration, handle_from_post_url, is_due, render_template, valid_template_name,
)
from .xapi import XApiError, XRateLimited, author_batches, oembed_author

log = logging.getLogger(__name__)

# Used by @raidall when a group hasn't set any template yet.
BUILTIN_TEMPLATE = "🚨 <b>RAID TIME</b> 🚨\n\nGo like, repost and comment:\n{link}"

TRIGGER_RE = re.compile(r"(?<![\w@/])@(raidall|allraid|all)(?!\w)", re.IGNORECASE)
LINK_LOOKBACK = 24 * 3600


async def on_trigger_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """A group message containing @all, @raidall or @allraid."""
    msg = update.effective_message
    text = msg.text or msg.caption or ""
    m = TRIGGER_RE.search(text)
    if not m:
        return
    raid = m.group(1).lower() != "all"
    before, after = text[:m.start()], text[m.end():]
    await start_tagging(update, context, raid, after, pure_check=before)


async def all_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await start_tagging(update, context, False, " ".join(context.args or []))


async def raidall_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await start_tagging(update, context, True, " ".join(context.args or []))


def find_raid_link(context: ContextTypes.DEFAULT_TYPE, msg: Message) -> tuple[str, str] | None:
    """Link in the same message, then in the message it replies to, then the
    latest link this admin posted in the last 24 hours."""
    for source in (msg, msg.reply_to_message):
        links = message_links(source)
        if links:
            return links[-1]
    row = get_db(context).latest_link(msg.chat_id, sender_key(msg), time.time() - LINK_LOOKBACK)
    return (row["tweet_id"], row["url"]) if row else None


def pick_template(db, chat_id: int, words: list[str]):
    """Choose the template for @raidall. Returns (template row, remaining words, error).

    A template of None with no error means the group has no templates, so the
    built-in raid message is used.
    """
    templates = db.list_templates(chat_id)
    first = words[0].lower() if words else ""
    if first:
        tpl = db.get_template(chat_id, first)
        if tpl:
            return tpl, words[1:], None
        if len(words) == 1 and valid_template_name(first):
            if not templates:
                return None, words, (f"There's no template called {html.escape(first)}. Make it with "
                                     f"/settemplate {html.escape(first)}, or use @raidall on its own.")
            names = ", ".join(t["name"] for t in templates)
            return None, words, f"There's no template called {html.escape(first)}. Templates: {html.escape(names)}"
    if not templates:
        return None, words, None
    tpl = db.get_template(chat_id, DEFAULT_TEMPLATE)
    if tpl:
        return tpl, words, None
    if len(templates) == 1:
        return templates[0], words, None
    names = ", ".join(t["name"] for t in templates)
    return None, words, f"Which template? Use @raidall name. Templates: {html.escape(names)}"


async def start_tagging(update: Update, context: ContextTypes.DEFAULT_TYPE, raid: bool,
                        args_text: str = "", pure_check: str | None = None) -> None:
    msg = update.effective_message
    if not is_group(update) or not await is_admin(context, msg.chat_id, msg):
        return
    db, cfg = get_db(context), get_cfg(context)
    db.ensure_group(msg.chat_id, update.effective_chat.title)
    group = db.get_group(msg.chat_id)
    words = X_STATUS_RE.sub(" ", args_text).split()

    template = None
    reply_post = None  # the replied-to message, when it is itself the raid post
    if raid:
        reply = msg.reply_to_message
        names_template = bool(words) and db.get_template(msg.chat_id, words[0]) is not None
        if reply is not None and not names_template and not message_links(msg) and message_links(reply):
            # "@raidall" as a reply to a message with an X link: that message is the raid post.
            # Only "@raidall <template name>" posts a template instead.
            reply_post = reply
        else:
            template, words, error = pick_template(db, msg.chat_id, words)
            if error:
                await tell_admin(context, msg, error)
                return

    # "@all" or "@raidall fun <link>" on its own is just a command: tidy it away.
    # If the admin wrote a real message around it, leave their message alone.
    if pure_check is not None and not words and not X_STATUS_RE.sub(" ", pure_check).split():
        delete_later(context, msg.chat_id, msg.message_id)

    wait = group["last_tag_at"] + cfg.tag_cooldown - time.time()
    if wait > 0:
        await tell_admin(context, msg, f"Tagging is on cooldown. Try again in {format_duration(wait)}.")
        return

    link = None
    if raid:
        link = find_raid_link(context, msg)
        if not link:
            await tell_admin(
                context, msg,
                "I couldn't find an X post link. Post the link first, or put it in the same message as @raidall.",
            )
            return

    if not db.list_members(msg.chat_id):
        await tell_admin(context, msg, "I don't know any members yet. Add them with /addusers @name1 @name2.")
        if not raid:
            return

    db.set_group(msg.chat_id, "last_tag_at", time.time())
    # Tagging a big group takes a while because of Telegram's limits, so run it
    # in the background and keep answering other messages meanwhile.
    context.application.create_task(
        _run_tagging(context, msg.chat_id, sender_key(msg), link, template["name"] if template else None,
                     reply_post.message_id if reply_post else None,
                     bool(reply_post and reply_post.from_user and reply_post.from_user.id == context.bot.id)),
        update=update,
    )


async def _run_tagging(context: ContextTypes.DEFAULT_TYPE, chat_id: int, started_by: int,
                       link: tuple[str, str] | None, template_name: str | None,
                       raid_post_id: int | None = None, raid_post_by_bot: bool = False) -> None:
    locks = context.bot_data.setdefault("tag_locks", {})
    lock = locks.setdefault(chat_id, asyncio.Lock())
    async with lock:
        db, cfg = get_db(context), get_cfg(context)
        delete_at = time.time() + cfg.tag_delete_after
        for text in core.build_tag_messages(db, chat_id, cfg.batch_size, {context.bot.id}):
            try:
                sent = await context.bot.send_message(
                    chat_id, text, parse_mode=ParseMode.HTML, disable_web_page_preview=True
                )
                db.schedule_delete(chat_id, sent.message_id, delete_at, "tag")
            except TelegramError as e:
                log.warning("A tag batch failed in chat %s: %s", chat_id, e)
        if link and raid_post_id:
            await _raid_on_message(context, chat_id, started_by, link[0], link[1], raid_post_id, raid_post_by_bot)
        elif link:
            await _post_raid(context, chat_id, started_by, link[0], link[1], template_name)


async def lookup_author(context: ContextTypes.DEFAULT_TYPE, tweet_id: str, url: str):
    """Who posted the raid post: (conversation_id, display name, handle).

    The name comes from X's free embed service first. The paid X API is only
    used for the author when that fails, so a raid start normally costs one
    post read and no profile read.
    """
    conv, author = None, None
    x = get_x(context)
    author = await oembed_author(tweet_id, handle_from_post_url(url))
    if x:
        try:
            if author and author.name:
                conv = await x.get_conversation_id(tweet_id)
            else:
                conv, api_author = await x.get_post_info(tweet_id)
                author = api_author or author
        except XApiError as e:
            log.warning("Couldn't look up the raid post on X: %s", e)
    name = author.name if author else None
    handle = (author.username if author and author.username else None) or handle_from_post_url(url)
    return conv, name, handle


def _admin_id(started_by: int) -> int | None:
    """started_by is the group's own ID for anonymous admins, who can't be messaged privately."""
    return started_by if started_by > 0 else None


async def _post_raid(context: ContextTypes.DEFAULT_TYPE, chat_id: int, started_by: int,
                     tweet_id: str, url: str, template_name: str | None) -> None:
    """Post the raid message from a template (or the built-in one), then start the raid."""
    from .h_settings import post_template

    db = get_db(context)
    if template_name is None:
        body, photo = BUILTIN_TEMPLATE, None
    else:
        tpl = db.get_template(chat_id, template_name)
        if not tpl:
            await tell_admin_id(context, chat_id, _admin_id(started_by),
                                f"The template {html.escape(template_name)} was deleted. Raid not posted.", MEDIUM)
            return
        body, photo = tpl["body_html"], tpl["photo_file_id"]
    conv, xname, xhandle = await lookup_author(context, tweet_id, url)
    text = render_template(body, url, xname, xhandle)
    try:
        main, _ = await post_template(context, chat_id, text, photo)
    except TelegramError as e:
        log.warning("Couldn't post the raid message in chat %s: %s", chat_id, e)
        await tell_admin_id(context, chat_id, _admin_id(started_by),
                            "I couldn't post the raid message. Check the template with /template.", MEDIUM)
        return
    await _start_raid(context, chat_id, started_by, tweet_id, url, conv, main.message_id)


async def _raid_on_message(context: ContextTypes.DEFAULT_TYPE, chat_id: int, started_by: int,
                           tweet_id: str, url: str, message_id: int, bot_message: bool = False) -> None:
    """Start a raid on a message the admin posted themselves. No template is posted."""
    x = get_x(context)
    conv = None
    if x:
        try:
            conv = await x.get_conversation_id(tweet_id)
        except XApiError as e:
            log.warning("Couldn't look up the raid post on X: %s", e)
    await _start_raid(context, chat_id, started_by, tweet_id, url, conv, message_id, bot_message)


async def _start_raid(context: ContextTypes.DEFAULT_TYPE, chat_id: int, started_by: int,
                      tweet_id: str, url: str, conv: str | None, message_id: int,
                      bot_message: bool = True) -> None:
    """Record the raid so replies are tracked, and pin its message with a notification."""
    db, cfg = get_db(context), get_cfg(context)
    raid = db.create_raid(chat_id, tweet_id, url, started_by, cfg.raid_duration, message_id)
    if not bot_message:
        db.update_raid(raid["id"], bot_message=0)
    if get_x(context):
        db.update_raid(raid["id"], conversation_id=conv or tweet_id)

    try:
        await context.bot.pin_chat_message(chat_id, message_id, disable_notification=False)
    except TelegramError as e:
        log.warning("Couldn't pin in chat %s: %s", chat_id, e)
        await tell_admin_id(context, chat_id, _admin_id(started_by),
                            "I couldn't pin the raid message. Give me the 'Pin messages' admin right.", MEDIUM)


# ---------------------------------------------------------------- tracking

RESOLVE_RETRY_SECONDS = 24 * 3600


async def resolve_x_ids(context: ContextTypes.DEFAULT_TYPE, chat_id: int) -> None:
    """Look up the X account ID of members who registered before the X key was
    set. One paid lookup per person, retried at most once a day if it fails."""
    x = get_x(context)
    db = get_db(context)
    tried = context.bot_data.setdefault("x_id_lookups", {})
    for m in core.members_missing_x_id(db, chat_id):
        if time.time() - tried.get(m["user_id"], 0) < RESOLVE_RETRY_SECONDS:
            continue
        tried[m["user_id"]] = time.time()
        try:
            found = await x.get_user(m["x_handle"])
        except XRateLimited:
            raise
        except XApiError as e:
            log.warning("Couldn't look up an X account ID: %s", e)
            continue
        if not found:
            continue
        # Never give one X account to two members.
        if db.x_owner(found[1], found[0]) in (None, m["user_id"]):
            try:
                db.set_x_user_id(m["user_id"], found[0])
            except sqlite3.IntegrityError:
                log.warning("Two members registered the same X account; skipping the second.")


# X's search only shows a post about 30 seconds after it's made, so each check
# looks up to this far back from now. Anything newer is picked up next time.
SEARCH_END_LAG = 30
# The final check when a raid ends goes almost as close to "now" as X allows (end_time
# must be at least 10 seconds in the past; 15 leaves room for clock differences),
# so last-second comments still count.
FINAL_SEARCH_END_LAG = 15


async def _search_member_replies(context: ContextTypes.DEFAULT_TYPE, x, db, raid, conv: str,
                                 final: bool = False) -> int:
    """Fetch replies from the group's registered members who aren't counted yet, and credit them.

    Only those members' replies are asked for (by X account ID, or registered name
    if the ID isn't known), so X never returns or bills anyone else's.

    Every batch searches the same time window, so nothing slips between batches:
    - members already searched for this raid: from where the last check ended
      (searched_until) up to now, so nothing is fetched or billed twice;
    - members new to this raid (just registered, or after a restart): the whole
      thread up to now, once, so a reply from before they registered still counts.
    Each batch is credited as soon as it arrives, so one failed search doesn't
    lose the others. The window only moves forward once every batch succeeded.
    """
    accounts = core.accounts_to_watch(db, raid)
    watched_all = context.bot_data.setdefault("raid_watched", {})
    watched = watched_all.setdefault(raid["id"], set())
    end = int(time.time()) - (FINAL_SEARCH_END_LAG if final else SEARCH_END_LAG)
    start = raid["searched_until"]
    known = [a for a in accounts if a.lower() in watched and start is not None and start < end]
    fresh = [a for a in accounts if a.lower() not in watched or start is None]
    new = 0
    for group, since in ((known, start), (fresh, None)):
        for batch in author_batches(conv, group):
            found, _ = await x.search_replies(conv, authors=batch, start_time=since, end_time=end)
            new += core.record_replies(db, raid, found)  # credited right away
            if since is None:
                watched.update(a.lower() for a in batch)
    if start is None or end > start:
        db.update_raid(raid["id"], searched_until=end)
    db.update_raid(raid["id"], last_checked_at=time.time())
    return new


async def poll_raid(context: ContextTypes.DEFAULT_TYPE, raid, final: bool = False) -> None:
    """Fetch new replies for one raid and credit registered members."""
    x = get_x(context)
    if not x:
        return
    db = get_db(context)
    raid = db.get_raid(raid["id"])
    conv = raid["conversation_id"]
    if not conv:
        try:
            conv = await x.get_conversation_id(raid["tweet_id"]) or raid["tweet_id"]
        except XApiError:
            conv = raid["tweet_id"]
        db.update_raid(raid["id"], conversation_id=conv)
    await resolve_x_ids(context, raid["chat_id"])
    new = await _search_member_replies(context, x, db, raid, conv, final)
    if new:
        log.info("Raid #%s in chat %s: %s new member comments", raid["raid_no"], raid["chat_id"], new)


async def tracking_job(context: ContextTypes.DEFAULT_TYPE) -> None:
    """Runs every minute. Checks each live raid when it's due."""
    x = get_x(context)
    if not x:
        return
    if time.time() < context.bot_data.get("x_paused_until", 0):
        return
    db, cfg = get_db(context), get_cfg(context)
    for raid in db.active_raids():
        lock = db.lock_for_raid(raid["id"])
        interval = cfg.lock_check_interval if lock else cfg.track_interval
        if not is_due(raid["last_checked_at"], interval, time.time()):
            continue
        try:
            await poll_raid(context, raid)
        except XRateLimited as e:
            context.bot_data["x_paused_until"] = e.retry_at
            log.warning("X rate limit hit. Pausing checks for %s.", format_duration(e.retry_at - time.time()))
            return
        except XApiError as e:
            log.warning("Checking raid #%s failed: %s", raid["raid_no"], e)
            db.update_raid(raid["id"], last_checked_at=time.time())
            continue
        if lock and db.engagement_count(raid["id"]) >= lock["target"]:
            from .h_lock import finish_lock
            await finish_lock(context, lock, "target reached")
        elif lock:
            from .h_lock import refresh_lock_notice
            await refresh_lock_notice(context, lock)


# ---------------------------------------------------------------- updates while a raid runs

async def post_raid_update(context: ContextTypes.DEFAULT_TYPE, raid, now: float) -> None:
    """Every few hours (4 by default) post "raid still ongoing" with the link and the count so far.

    Posted as a reply to the raid's message, with no tags. Each update replaces the
    previous one, and the final summary removes the last. None is posted at or after
    the raid's end, since the final summary covers that.
    """
    every = get_cfg(context).raid_update_interval
    if not every:
        return
    due = int((now - raid["started_at"]) // every)
    if due <= raid["updates_sent"] or raid["started_at"] + due * every >= raid["ends_at"]:
        return
    db = get_db(context)
    raid = db.get_raid(raid["id"])
    if raid["status"] != "active":
        return  # ended in the meantime: the final summary covers it
    db.update_raid(raid["id"], updates_sent=due)  # recorded first, so a failure is never retried every minute
    text = core.raid_update_html(db, raid, now, tracking_on=bool(get_x(context)))
    # Reply to the raid message only if the bot posted it: replying to a member's own
    # message would notify them every time.
    reply = (ReplyParameters(raid["message_id"], allow_sending_without_reply=True)
             if raid["message_id"] and raid["bot_message"] else None)
    try:
        sent = await context.bot.send_message(raid["chat_id"], text, parse_mode=ParseMode.HTML,
                                              disable_web_page_preview=True, reply_parameters=reply)
    except TelegramError as e:
        log.warning("Couldn't post the raid update in chat %s: %s", raid["chat_id"], e)
        return
    if db.get_raid(raid["id"])["status"] != "active":
        await safe_delete(context, raid["chat_id"], sent.message_id)  # the raid ended while sending
        return
    # Save the new update first, then remove the old one, so a raid ending in between
    # always finds (and deletes) the newest update.
    db.update_raid(raid["id"], update_message_id=sent.message_id)
    if raid["update_message_id"]:
        await safe_delete(context, raid["chat_id"], raid["update_message_id"])


# ---------------------------------------------------------------- ending

async def end_raid(context: ContextTypes.DEFAULT_TYPE, raid, reason: str) -> None:
    db = get_db(context)
    raid = db.get_raid(raid["id"])
    if raid["status"] != "active":
        return
    if get_x(context):
        try:
            await poll_raid(context, raid, final=True)  # one last check, right up to the end
        except XApiError as e:
            log.warning("Final check for raid #%s failed: %s", raid["raid_no"], e)
    if not db.finish_raid(raid["id"], reason):
        return
    context.bot_data.get("raid_watched", {}).pop(raid["id"], None)
    lock = db.lock_for_raid(raid["id"])
    if lock:
        from .h_lock import finish_lock
        await finish_lock(context, lock, "the raid ended", post_summary=False)
    title = f"Raid #{raid['raid_no']} is over ({reason})"
    text = core.raid_summary_html(db, raid, title, tracking_on=bool(get_x(context)))
    try:
        await context.bot.send_message(
            raid["chat_id"], text, parse_mode=ParseMode.HTML, disable_web_page_preview=True
        )
    except TelegramError as e:
        log.warning("Couldn't post the raid summary in chat %s: %s", raid["chat_id"], e)
    # The raid is over, so the "Chat unlocked" summaries and the latest "raid still
    # ongoing" update come down, even if the final summary couldn't be posted.
    for done in db.lock_summaries_for_raid(raid["id"]):
        await safe_delete(context, raid["chat_id"], done["summary_message_id"])
        db.set_lock_summary(done["id"], None)
    raid = db.get_raid(raid["id"])
    if raid["update_message_id"]:
        await safe_delete(context, raid["chat_id"], raid["update_message_id"])
        db.update_raid(raid["id"], update_message_id=None)


async def endraid_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.effective_message
    if not is_group(update) or not await is_admin(context, msg.chat_id, msg):
        return
    raids = get_db(context).active_raids(msg.chat_id)
    if not raids:
        await tell_admin(context, msg, "No raid is running right now.")
        return
    if len(raids) == 1:
        await end_raid(context, raids[0], "ended by an admin")
        return
    buttons = [
        [InlineKeyboardButton(
            f"Raid #{r['raid_no']}, started {format_duration(time.time() - r['started_at'])} ago",
            callback_data=f"endraid:{r['id']}",
        )]
        for r in raids
    ]
    await tell_admin(context, msg, "More than one raid is running. Which one should end?", MEDIUM,
                     reply_markup=InlineKeyboardMarkup(buttons))


async def endraid_button(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    # The buttons are usually in the admin's private chat, so the group comes from the raid itself.
    query = update.callback_query
    raid = get_db(context).get_raid(int(query.data.split(":")[1]))
    if not raid or not await is_admin(context, raid["chat_id"], user_id=query.from_user.id):
        await query.answer("Only admins can end a raid.", show_alert=True)
        return
    await query.answer()
    try:
        await query.message.delete()
    except TelegramError:
        pass
    await end_raid(context, raid, "ended by an admin")
