"""@all, @raidall, /endraid, polling X for replies, and ending raids."""

import asyncio
import html
import logging
import re
import sqlite3
import time

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Message, ReplyParameters, Update
from telegram.constants import ParseMode
from telegram.error import BadRequest, TelegramError
from telegram.ext import ContextTypes

from . import core
from .common import (
    MEDIUM, delete_later, get_cfg, get_db, get_x, is_admin, is_group, message_links, ongoing_shown, safe_delete,
    sender_key, tell_admin, tell_admin_id,
)
from .db import DEFAULT_TEMPLATE
from .utils import (
    X_STATUS_RE, format_duration, handle_from_post_url, is_due, render_template, valid_template_name,
)
from .xapi import Reply, XApiError, XRateLimited, oembed_author

log = logging.getLogger(__name__)

# Used by @raidall when a group hasn't set any template yet.
BUILTIN_TEMPLATE = "🚨 <b>RAID TIME</b> 🚨\n\nGo comment:\n{link}"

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
    db = get_db(context)
    db.ensure_group(msg.chat_id, update.effective_chat.title)
    words = X_STATUS_RE.sub(" ", args_text).split()

    template = None
    reply_post = None  # the admin's own message that is itself the raid post
    if raid:
        reply = msg.reply_to_message
        names_template = bool(words) and db.get_template(msg.chat_id, words[0]) is not None
        # Did the admin write their own words around "@raidall" (not just "@raidall <link>")?
        # A single word right after it ("@raidall fun <link>") is taken as a template name.
        before_words = X_STATUS_RE.sub(" ", pure_check).split() if pure_check else []
        template_try = len(words) == 1 and not before_words and valid_template_name(words[0].lower())
        own_words = pure_check is not None and bool(words or before_words) and not template_try
        if reply is not None and not names_template and not message_links(msg) and message_links(reply):
            # "@raidall" as a reply to a message with an X link: that message is the raid post.
            # Only "@raidall <template name>" posts a template instead.
            reply_post = reply
        elif own_words and not names_template and message_links(msg):
            # Their own message with the link and "@raidall" in it: that message is the raid post,
            # pinned as it is. No template is posted.
            reply_post = msg
        else:
            template, words, error = pick_template(db, msg.chat_id, words)
            if error:
                await tell_admin(context, msg, error)
                return

    # "@all" or "@raidall fun <link>" on its own is just a command: tidy it away.
    # If the admin wrote a real message around it, leave their message alone.
    if pure_check is not None and not words and not X_STATUS_RE.sub(" ", pure_check).split():
        delete_later(context, msg.chat_id, msg.message_id)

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


def _admin_id(started_by: int | None) -> int | None:
    """started_by is the group's own ID for anonymous admins, who can't be messaged privately,
    and empty for raids started by the X feed."""
    return started_by if started_by and started_by > 0 else None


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
    existing = db.active_raid_for_tweet(chat_id, tweet_id)
    if existing:
        # Usually the X feed already made this post a raid. Tags and the message still went out;
        # the comments are counted once, under the raid that's already running.
        await tell_admin_id(context, chat_id, _admin_id(started_by),
                            f"Raid #{existing['raid_no']} is already tracking this post, so I didn't start "
                            "a second one. Comments count there.", MEDIUM)
        return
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


async def start_feed_raid(context: ContextTypes.DEFAULT_TYPE, chat_id: int, tweet_id: str, url: str,
                          message_id: int):
    """A new post from a pinned X feed is a raid by itself: tracked like any raid, without tags.
    The feed has already posted and pinned it. Returns the raid, or None if one already tracks it."""
    db, cfg = get_db(context), get_cfg(context)
    if db.active_raid_for_tweet(chat_id, tweet_id):
        return None
    raid = db.create_raid(chat_id, tweet_id, url, None, cfg.raid_duration, message_id)
    if get_x(context):
        db.update_raid(raid["id"], conversation_id=tweet_id)  # a new post starts its own thread
    log.info("Raid #%s in chat %s started from the X feed", raid["raid_no"], chat_id)
    return raid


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
# The final check when a raid ends goes closer to "now" (X allows 10 seconds at the
# closest; 20 leaves room for clock differences), so last-moment comments still count.
FINAL_SEARCH_END_LAG = 20
# Each check also re-reads this much of the previous window, so a reply that X took
# longer than usual to make searchable is still caught. Duplicates are ignored.
SEARCH_OVERLAP = 30
# How many fetches one check may make to catch up on a very busy thread
# (each is up to 2,000 replies). Whatever is left is fetched on the next check.
CATCH_UP_ROUNDS, FINAL_CATCH_UP_ROUNDS = 3, 10


async def _fetch_step(x, db, raid_id: int, conv: str, end: int) -> bool:
    """Fetch one window of replies and save them. True once everything up to `end` is fetched.

    Normally the window runs from where the last check ended (searched_until, minus a
    small overlap) to `end`. X sends the newest replies first and stops after its page
    limit; if a window has more than that, the oldest part is remembered as a gap
    ([searched_until, gap_end)) and fetched first next time, so nothing is ever skipped.
    """
    raid = db.get_raid(raid_id)
    s, gap, done = raid["searched_until"], raid["gap_end"], raid["done_until"]
    if gap is None and s is not None and s >= end:
        return True
    start = None if s is None else s - SEARCH_OVERLAP
    stop = gap if gap is not None else end
    if start is not None and stop <= start:  # nothing left in the gap
        db.update_raid(raid_id, searched_until=done, gap_end=None, done_until=None)
        return done >= end
    found, complete = await x.thread_replies(conv, start_time=start, end_time=stop)
    db.add_raid_replies(raid_id, found)
    if not complete and found:
        new_gap = int(min(r.created_at for r in found)) + 1
        if gap is None or new_gap < gap:
            db.update_raid(raid_id, gap_end=new_gap, done_until=done if gap is not None else end)
            return False
        # More replies in one second than X returns at once (practically impossible):
        # skip only the rest of that second and carry on with the older ones.
        log.warning("Raid #%s: more replies in one second than X returns at once.", raid["raid_no"])
        db.update_raid(raid_id, gap_end=gap - 1)
        return False
    if gap is not None:  # the gap is filled: everything up to done_until is fetched
        db.update_raid(raid_id, searched_until=done, gap_end=None, done_until=None)
        return done >= end
    db.update_raid(raid_id, searched_until=end)
    return True


async def _fetch_and_credit(context: ContextTypes.DEFAULT_TYPE, x, db, raid, conv: str,
                            final: bool = False) -> int:
    """Fetch every new reply under the raid post, save them all, and credit registered members.

    Each check covers the time since the last one, up to 30 seconds ago (with a small
    overlap), so nothing falls between checks. The first check has no start, so it
    gets the whole thread. If a fetch fails, the window doesn't move and it's tried
    again next time.

    Members are credited from every reply saved for the raid, not just the new
    ones, so someone who registers (or whose X account ID is found) mid-raid
    still gets credit for an earlier comment, without fetching anything again.
    """
    end = int(time.time()) - (FINAL_SEARCH_END_LAG if final else SEARCH_END_LAG)
    try:
        caught_up = False
        for _ in range(FINAL_CATCH_UP_ROUNDS if final else CATCH_UP_ROUNDS):
            if await _fetch_step(x, db, raid["id"], conv, end):
                caught_up = True
                break
        if final and not caught_up:
            log.warning("Raid #%s: the final check couldn't fetch every reply in time.", raid["raid_no"])
    finally:
        # Credit from everything saved, even if a fetch above failed partway.
        new = credit_saved_replies(db, raid)
    db.update_raid(raid["id"], last_checked_at=time.time())
    return new


def credit_saved_replies(db, raid) -> int:
    saved = [Reply(r["tweet_id"], r["author_id"], None, r["created_at"]) for r in db.raid_replies(raid["id"])]
    return core.record_replies(db, raid, saved)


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
    new = await _fetch_and_credit(context, x, db, raid, conv, final)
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
        await refresh_ongoing_messages(context, raid["id"], time.time())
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
    previous one and removes any earlier "Chat unlocked" message of the raid, so only
    one "raid still ongoing" message shows; the final summary removes the last.
    None is posted at or after the raid's end, since the final summary covers that.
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
    shown = ongoing_shown(context)
    shown[(raid["chat_id"], sent.message_id)] = text
    if raid["update_message_id"]:
        await safe_delete(context, raid["chat_id"], raid["update_message_id"])
        shown.pop((raid["chat_id"], raid["update_message_id"]), None)
    # The update has the newer count, so earlier "Chat unlocked" messages of this raid go.
    for done in db.lock_summaries_for_raid(raid["id"]):
        await safe_delete(context, raid["chat_id"], done["summary_message_id"])
        shown.pop((raid["chat_id"], done["summary_message_id"]), None)
        db.set_lock_summary(done["id"], None)


async def _edit_ongoing(context: ContextTypes.DEFAULT_TYPE, chat_id: int, message_id: int, text: str) -> bool:
    """Edit a "still ongoing" message in place, only if its text changed.
    False if the message is gone (deleted by someone), so it can be forgotten."""
    shown = ongoing_shown(context)
    key = (chat_id, message_id)
    if shown.get(key) == text:
        return True
    try:
        await context.bot.edit_message_text(text, chat_id=chat_id, message_id=message_id,
                                            parse_mode=ParseMode.HTML, disable_web_page_preview=True)
    except BadRequest as e:
        err = str(e).lower()
        if "not found" in err:
            shown.pop(key, None)
            return False
        if "not modified" not in err:
            log.info("Couldn't update a raid message in chat %s: %s", chat_id, e)
            return True
    except TelegramError as e:
        log.info("Couldn't update a raid message in chat %s: %s", chat_id, e)
        return True
    shown[key] = text
    return True


async def refresh_ongoing_messages(context: ContextTypes.DEFAULT_TYPE, raid_id: int, now: float) -> None:
    """Keep the comment count and time left current in the raid's "CHAT UNLOCKED / RAID STILL
    ONGOING" message and its latest "RAID STILL ONGOING" update, until the next update replaces
    them or the raid ends. Runs every minute; each message is only edited when its text changed."""
    db = get_db(context)
    raid = db.get_raid(raid_id)
    if not raid or raid["status"] != "active" or raid["ends_at"] <= now:
        return
    tracking_on = bool(get_x(context))
    for done in db.lock_summaries_for_raid(raid_id):
        text = core.unlock_ongoing_html(db, raid, done, done["end_reason"] or "", now, tracking_on)
        if not await _edit_ongoing(context, raid["chat_id"], done["summary_message_id"], text):
            db.set_lock_summary(done["id"], None)
    if raid["update_message_id"]:
        text = core.raid_update_html(db, raid, now, tracking_on)
        if not await _edit_ongoing(context, raid["chat_id"], raid["update_message_id"], text):
            # Forget it only if a newer update didn't replace it in the meantime.
            if db.get_raid(raid_id)["update_message_id"] == raid["update_message_id"]:
                db.update_raid(raid_id, update_message_id=None)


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
    credit_saved_replies(db, raid)  # in case the final check failed before crediting
    db.clear_raid_replies(raid["id"])  # only needed while the raid runs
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
    shown = ongoing_shown(context)
    for done in db.lock_summaries_for_raid(raid["id"]):
        await safe_delete(context, raid["chat_id"], done["summary_message_id"])
        shown.pop((raid["chat_id"], done["summary_message_id"]), None)
        db.set_lock_summary(done["id"], None)
    raid = db.get_raid(raid["id"])
    if raid["update_message_id"]:
        await safe_delete(context, raid["chat_id"], raid["update_message_id"])
        shown.pop((raid["chat_id"], raid["update_message_id"]), None)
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
