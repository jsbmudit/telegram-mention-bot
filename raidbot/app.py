"""Builds the bot: handlers, background jobs and startup checks."""

import logging
import time

from telegram import BotCommand, BotCommandScopeAllGroupChats, BotCommandScopeAllPrivateChats, Update
from telegram.error import ChatMigrated, TelegramError
from telegram.ext import (
    AIORateLimiter, Application, CallbackQueryHandler, ChatMemberHandler, CommandHandler, ContextTypes,
    MessageHandler, filters,
)

from .common import delete_later, get_db, is_group, safe_delete
from .config import Config
from .db import Database
from .h_backup import backup_cmd, backup_job
from .h_feed import feed_job, feedoff_cmd, feedon_cmd, feeds_cmd
from .h_lock import finish_lock, lock_cmd, refresh_lock_notice, unlock_cmd
from .h_members import (
    addusers_cmd, inactive_cmd, members_cmd, on_migrate, on_chat_member, on_left_member, on_my_chat_member, on_new_members,
    removeuser_cmd, track_message, welcome_cmd,
)
from .h_raid import (
    TRIGGER_RE, all_cmd, end_raid, endraid_button, endraid_cmd, on_trigger_text, post_raid_update, raidall_cmd,
    refresh_ongoing_messages, tracking_job,
)
from .h_gate import (
    endpurge_cmd, exempt_cmd, finish_purge_button, gate_cmd, gate_job, mystats_cmd, oath_button, purge_button,
    purge_report_job, purge_watch_job, purged_by_hand_button, start_purge_button,
)
from .h_raffle import (
    ambassador_cmd, finish_interrupted_raffles, raffle_button, raffle_cmd, raffle_reminder_job, rafflerules_cmd,
    round_job,
)
from .h_register import build_register_handler, me_cmd, register_in_group
from .h_reports import (
    help_cmd, leaderboard_cmd, raidcsv_cmd, resetleaderboard_button, resetleaderboard_cmd, weekly_job,
)
from .h_settings import build_settings_handler, deltemplate_cmd, template_cmd, templates_cmd
from .xapi import XClient

log = logging.getLogger(__name__)

GROUP_COMMANDS = [
    BotCommand("register", "Link your X account and Verona address"),
    BotCommand("leaderboard", "Leaderboard since the last reset"),
    BotCommand("rafflerules", "How the raffle works"),
    BotCommand("mystats", "Your participation, zone and raffle status (sent privately)"),
    BotCommand("all", "Admins: tag everyone"),
    BotCommand("raidall", "Admins: tag everyone and post the raid"),
    BotCommand("endraid", "Admins: end a raid early"),
    BotCommand("raidlock", "Admins: lock chat, e.g. /raidlock 15 60m"),
    BotCommand("raidunlock", "Admins: unlock the chat"),
    BotCommand("addusers", "Admins: add @usernames to the tag list"),
    BotCommand("removeuser", "Admins: remove someone from the tag list"),
    BotCommand("members", "Admins: who is registered"),
    BotCommand("inactive", "Admins: who hasn't raided lately, e.g. /inactive 14"),
    BotCommand("settemplate", "Admins: set a raid template, e.g. /settemplate fun"),
    BotCommand("templates", "Admins: list raid templates"),
    BotCommand("template", "Admins: preview a template, e.g. /template fun"),
    BotCommand("deltemplate", "Admins: delete a template"),
    BotCommand("setgreet", "Admins: set the welcome message"),
    BotCommand("greet", "Admins: post the welcome message"),
    BotCommand("raidcsv", "Admins: get a raid report privately"),
    BotCommand("resetleaderboard", "Admins: start the leaderboard from zero"),
    BotCommand("raffle", "Admins: draw the raffle, e.g. /raffle 60"),
    BotCommand("ambassador", "Admins: leave someone out of raffles"),
    BotCommand("gate", "Admins: new members take the oath first (/gate on, /gate off)"),
    BotCommand("exempt", "Admins: let someone skip the oath"),
    BotCommand("endpurge", "Admins: finish a running purge"),
    BotCommand("feedon", "Admins: post an X account's posts here"),
    BotCommand("feedoff", "Admins: stop an X feed"),
    BotCommand("feeds", "Admins: list X feeds"),
    BotCommand("raidhelp", "All commands"),
]
PRIVATE_COMMANDS = [
    BotCommand("register", "Link your X account and Verona address"),
    BotCommand("me", "See what you registered"),
    BotCommand("rafflerules", "How the raffle works"),
    BotCommand("mystats", "Your participation, zone and raffle status"),
    BotCommand("cancel", "Stop registering"),
    BotCommand("raidhelp", "All commands"),
]


# Every command this bot answers in groups. These get removed from the chat
# a few seconds after they're sent, so the group stays clean.
OUR_GROUP_COMMANDS = {c.command for c in GROUP_COMMANDS} | {
    "allraid", "cancel", "me", "deltemplate", "templates", "backup",
}


async def cleanup_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Runs before everything else for group commands: schedule the command for deletion."""
    msg = update.effective_message
    if not is_group(update) or not msg or not msg.text or not msg.text.startswith("/"):
        return
    word = msg.text.split()[0][1:]
    name, _, target = word.partition("@")
    if target and target.lower() != (context.bot.username or "").lower():
        return  # a command for a different bot
    if name.lower() in OUR_GROUP_COMMANDS:
        delete_later(context, msg.chat_id, msg.message_id)


async def delete_job(context: ContextTypes.DEFAULT_TYPE) -> None:
    """Runs every few seconds: deletes messages whose time is up."""
    db = get_db(context)
    for row in db.due_deletes(time.time()):
        await safe_delete(context, row["chat_id"], row["message_id"])
        db.remove_scheduled(row["id"])


async def housekeeping_job(context: ContextTypes.DEFAULT_TYPE) -> None:
    """Runs every minute: raid and lock timers, cleanup."""
    db = get_db(context)
    now = time.time()
    for raid in db.active_raids():
        if raid["ends_at"] <= now:
            await end_raid(context, raid, "12 hours passed")
        else:
            await post_raid_update(context, raid, now)
            await refresh_ongoing_messages(context, raid["id"], now)  # keeps the count and time left current
    for lock in db.active_locks():
        if lock["ends_at"] <= now:
            await finish_lock(context, lock, "time ran out")
        else:
            await refresh_lock_notice(context, lock)  # keeps the time left current
    db.prune_links(now - 7 * 24 * 3600)


async def on_error(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    err = context.error
    if isinstance(err, ChatMigrated) and isinstance(update, Update) and update.effective_chat:
        # The group was upgraded and the bot missed Telegram's note about it: move its data now.
        if get_db(context).migrate_chat(update.effective_chat.id, err.new_chat_id):
            log.info("Group %s moved to %s (found when sending failed)", update.effective_chat.id, err.new_chat_id)
        return
    log.error("Error while handling an update", exc_info=err)


async def post_init(app: Application) -> None:
    try:
        await app.bot.set_my_commands(GROUP_COMMANDS, scope=BotCommandScopeAllGroupChats())
        await app.bot.set_my_commands(PRIVATE_COMMANDS, scope=BotCommandScopeAllPrivateChats())
    except TelegramError as e:
        log.warning("Couldn't set the command menu: %s", e)
    me = await app.bot.get_me()
    log.info("Logged in as @%s", me.username)
    if app.bot_data.get("x") is None:
        log.warning("X_BEARER_TOKEN is not set: raids will run but comments won't be tracked.")
    if not app.bot_data["cfg"].owner_id:
        log.warning("BOT_OWNER_ID is not set: automatic backups are off.")


async def post_shutdown(app: Application) -> None:
    x = app.bot_data.get("x")
    if x:
        await x.close()
    db = app.bot_data.get("db")
    if db:
        db.close()


def build_app(cfg: Config, request=None, rate_limit: bool = True) -> Application:
    builder = Application.builder().token(cfg.telegram_token).post_init(post_init).post_shutdown(post_shutdown)
    if rate_limit:
        builder = builder.rate_limiter(AIORateLimiter(max_retries=3))
    if request is not None:  # used by tests to fake Telegram
        builder = builder.request(request).get_updates_request(request)
    else:
        # Telegram is sometimes slow to answer. The default 5 seconds is too short: a message
        # Telegram did post could be taken as failed, so the bot never learns its ID and can't
        # delete or replace it later. Uploads (raffle videos) get longer still.
        builder = (builder.connect_timeout(15).read_timeout(30).write_timeout(30).pool_timeout(15)
                   .media_write_timeout(180))
    app = builder.build()
    app.bot_data["cfg"] = cfg
    app.bot_data["db"] = Database(cfg.db_path)
    app.bot_data["x"] = XClient(cfg.x_bearer_token) if cfg.x_bearer_token else None

    # Only new messages: editing an old "@all" must not tag everyone again.
    new_msg = filters.UpdateType.MESSAGE
    groups = filters.ChatType.GROUPS & new_msg
    private = filters.ChatType.PRIVATE & new_msg

    # Group -3 runs before anything else: a group upgraded to a supergroup gets a new ID.
    app.add_handler(MessageHandler(filters.StatusUpdate.MIGRATE, on_migrate), group=-3)
    # Group -2: tidy away our commands a few seconds after they're sent.
    app.add_handler(MessageHandler(groups & filters.COMMAND, cleanup_command), group=-2)
    # Group -1 sees every group message first, to keep the member list and links current.
    app.add_handler(MessageHandler(groups & ~filters.StatusUpdate.ALL, track_message), group=-1)

    app.add_handler(build_register_handler())
    app.add_handler(build_settings_handler())

    app.add_handler(MessageHandler(filters.StatusUpdate.NEW_CHAT_MEMBERS, on_new_members))
    app.add_handler(MessageHandler(filters.StatusUpdate.LEFT_CHAT_MEMBER, on_left_member))
    app.add_handler(ChatMemberHandler(on_chat_member, ChatMemberHandler.CHAT_MEMBER))
    app.add_handler(ChatMemberHandler(on_my_chat_member, ChatMemberHandler.MY_CHAT_MEMBER))

    commands = {
        "all": all_cmd, "raidall": raidall_cmd, "allraid": raidall_cmd, "endraid": endraid_cmd,
        "raidlock": lock_cmd, "raidunlock": unlock_cmd, "addusers": addusers_cmd, "removeuser": removeuser_cmd,
        "members": members_cmd, "inactive": inactive_cmd, "template": template_cmd, "templates": templates_cmd,
        "deltemplate": deltemplate_cmd, "feedon": feedon_cmd, "feedoff": feedoff_cmd, "feeds": feeds_cmd, "greet": welcome_cmd, "raidcsv": raidcsv_cmd,
        "resetleaderboard": resetleaderboard_cmd, "raffle": raffle_cmd, "ambassador": ambassador_cmd,
        "gate": gate_cmd, "exempt": exempt_cmd, "endpurge": endpurge_cmd,
    }
    for name, fn in commands.items():
        app.add_handler(CommandHandler(name, fn, filters=groups))
    app.add_handler(CommandHandler("register", register_in_group, filters=groups))
    app.add_handler(CommandHandler("me", me_cmd, filters=private))
    app.add_handler(CommandHandler("backup", backup_cmd, filters=private | groups))
    app.add_handler(CommandHandler("leaderboard", leaderboard_cmd))
    app.add_handler(CommandHandler("rafflerules", rafflerules_cmd))
    app.add_handler(CommandHandler("mystats", mystats_cmd))
    app.add_handler(CommandHandler("raidhelp", help_cmd))
    app.add_handler(CommandHandler("help", help_cmd, filters=private))  # no clash with other bots in private
    app.add_handler(CallbackQueryHandler(endraid_button, pattern=r"^endraid:\d+$"))
    app.add_handler(CallbackQueryHandler(resetleaderboard_button, pattern=r"^lbreset:(-?\d+(:\d+)?|no)$"))
    app.add_handler(CallbackQueryHandler(oath_button, pattern=r"^oath:swear$"))
    app.add_handler(CallbackQueryHandler(purge_button, pattern=r"^purge:-?\d+:\d+$"))
    app.add_handler(CallbackQueryHandler(start_purge_button, pattern=r"^purgego:-?\d+$"))
    app.add_handler(CallbackQueryHandler(purged_by_hand_button, pattern=r"^purgeman:-?\d+:[A-Za-z0-9_]{4,32}$"))
    app.add_handler(CallbackQueryHandler(finish_purge_button, pattern=r"^purgeend:-?\d+$"))
    app.add_handler(CallbackQueryHandler(raffle_button, pattern=r"^raffle:(no|go:-?\d+:[\d.]+:[\d.]+:\d+)$"))

    trigger = filters.Regex(TRIGGER_RE) | filters.CaptionRegex(TRIGGER_RE)
    app.add_handler(MessageHandler(groups & trigger & ~filters.COMMAND, on_trigger_text))

    app.add_error_handler(on_error)

    jq = app.job_queue
    jq.run_repeating(delete_job, interval=5, first=5, name="deletes")
    jq.run_repeating(housekeeping_job, interval=60, first=10, name="housekeeping")
    jq.run_repeating(tracking_job, interval=60, first=30, name="tracking")
    jq.run_repeating(feed_job, interval=60, first=45, name="feeds")
    jq.run_repeating(weekly_job, interval=3600, first=60, name="weekly")
    jq.run_repeating(round_job, interval=3600, first=90, name="raffle_round")
    jq.run_repeating(raffle_reminder_job, interval=300, first=100, name="raffle_reminder")
    jq.run_repeating(gate_job, interval=300, first=110, name="gate")
    jq.run_repeating(purge_report_job, interval=300, first=120, name="purge_report")
    jq.run_repeating(purge_watch_job, interval=60, first=50, name="purge_watch")
    jq.run_once(finish_interrupted_raffles, when=20, name="raffle_results_after_restart")
    jq.run_repeating(backup_job, interval=600, first=120, name="backup")
    return app


def run(cfg: Config) -> None:
    app = build_app(cfg)
    app.run_polling(allowed_updates=Update.ALL_TYPES)
