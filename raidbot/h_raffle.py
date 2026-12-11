"""/raffle, /ambassador, the live wheel draw and the "round complete" note to admins."""

import asyncio
import csv
import html
import io
import json
import logging
import random
import re
import time

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, InputFile, InputMediaPhoto, Update
from telegram.constants import ParseMode
from telegram.error import TelegramError
from telegram.ext import ContextTypes

from . import core, drand, raffle, wheel
from .common import (
    MEDIUM, admin_ids, get_cfg, get_db, is_admin, is_group, safe_delete, tell_admin, tell_admin_id,
)
from .utils import csv_safe

log = logging.getLogger(__name__)

_USERNAME_RE = re.compile(r"@([A-Za-z0-9_]{4,32})")

# Each live spin plays once (its length times PLAY_WAIT, plus PLAY_EXTRA seconds for loading) before
# it's swapped for a still of the result: Telegram replays animations, so this stops it spinning forever.
PLAY_WAIT = 1.0
PLAY_EXTRA = 1.5
GAP_SECONDS = 2.5  # pause between spins
MAX_LISTED = 40  # entries listed by name in the group; the rest are counted

USAGE = ("Usage: /raffle 60\n"
         "That's $60 in $5 tickets, max 3 wins per person.\n"
         "Other amounts: /raffle 50 5 2 is $50 in $5 tickets, max 2 wins per person.")


def _running(context: ContextTypes.DEFAULT_TYPE) -> set:
    return context.bot_data.setdefault("raffles_running", set())


def _number(text: str) -> float | None:
    try:
        value = float(text.strip().lstrip("$"))
    except ValueError:
        return None
    return value if value > 0 else None


def parse_args(args: list[str]) -> tuple[float, float, int] | str:
    """(total, ticket price, max wins per person), or an error message."""
    if not args or len(args) > 3:
        return USAGE
    total = _number(args[0])
    price = _number(args[1]) if len(args) > 1 else raffle.DEFAULT_PRICE
    max_wins = args[2] if len(args) > 2 else str(raffle.DEFAULT_MAX_WINS)
    if total is None or price is None or not max_wins.isdigit() or int(max_wins) < 1:
        return USAGE
    prizes = total / price
    if abs(prizes - round(prizes)) > 1e-9:
        return f"{raffle.money(total)} doesn't split into {raffle.money(price)} tickets. Try {raffle.money(price * max(1, int(prizes)))}."
    if round(prizes) > raffle.MAX_PRIZES:
        return f"That's {round(prizes)} prizes. The most in one draw is {raffle.MAX_PRIZES}."
    return total, price, int(max_wins)


def _blocked(db, chat_id: int, context) -> str | None:
    """Why a raffle can't be drawn right now, or None."""
    if chat_id in _running(context):
        return "A raffle is being drawn right now."
    live = db.active_raids(chat_id)
    if live:
        nums = ", ".join(f"#{r['raid_no']}" for r in live)
        return f"Raid {nums} is still running. Wait for it to end (or use /endraid), so everyone's points are final."
    status = raffle.round_status(db, chat_id, percent=get_cfg(context).raffle_entry_percent)
    if not status.ready:
        day = min(raffle.ROUND_MIN_DAYS, int(status.days) + 1)
        return (f"The round isn't complete yet: {status.raids} of {raffle.ROUND_MIN_RAIDS} raids, "
                f"day {day} of {raffle.ROUND_MIN_DAYS}. A round needs at least "
                f"{raffle.ROUND_MIN_DAYS} days and {raffle.ROUND_MIN_RAIDS} raids.")
    if not raffle.entries(db, chat_id, status):
        return (f"Nobody qualifies yet: nobody joined at least {status.percent}% of the round's raids "
                f"({status.min_raids_to_enter} of {status.raids}, or of the raids since they registered).")
    return None


def _entry_lines(people: list[raffle.Entry], with_raids: bool = False) -> list[str]:
    lines = []
    for i, e in enumerate(people[:MAX_LISTED], 1):
        extra = f" ({e.raids} of {e.counted} raids)" if with_raids else ""
        lines.append(f"{i}. {html.escape(e.name)}: {e.tickets} ticket{'' if e.tickets == 1 else 's'}{extra}")
    if len(people) > MAX_LISTED:
        lines.append(f"and {len(people) - MAX_LISTED} more")
    return lines


async def raffle_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Checks everything, then asks the admin privately to confirm, showing who's in."""
    msg = update.effective_message
    if not is_group(update) or not await is_admin(context, msg.chat_id, msg):
        return
    parsed = parse_args(context.args or [])
    if isinstance(parsed, str):
        await tell_admin(context, msg, html.escape(parsed, quote=False))
        return
    total, price, max_wins = parsed
    db = get_db(context)
    db.ensure_group(msg.chat_id, update.effective_chat.title)
    problem = _blocked(db, msg.chat_id, context)
    if problem:
        await tell_admin(context, msg, problem)
        return
    status = raffle.round_status(db, msg.chat_id, percent=get_cfg(context).raffle_entry_percent)
    people = raffle.entries(db, msg.chat_id, status)
    prizes = round(total / price)
    tickets = sum(e.tickets for e in people)
    lines = [
        f"<b>Raffle: {raffle.money(total)}</b>",
        f"{prizes} prizes of {raffle.money(price)}, max {max_wins} wins ({raffle.money(price * max_wins)}) per person.",
        f"Round: {status.raids} raids over {int(status.days)} days. To enter: joined at least "
        f"{status.min_raids_to_enter} of them ({status.percent}%, the rules say {raffle.RULES_PERCENT}%). "
        "People who registered during the round only need that share of the raids since they registered. "
        "Ambassadors are left out.",
        "",
        f"<b>In the draw: {len(people)} {'person' if len(people) == 1 else 'people'}, {tickets} tickets</b>",
        *_entry_lines(people, with_raids=True),
    ]
    can_win = raffle.prize_capacity(people, max_wins)
    if can_win < prizes:
        lines += ["", f"⚠️ Only {can_win} prizes can be won with these people, so "
                      f"{raffle.money((prizes - can_win) * price)} would be left over."]
    lines += ["", "The draw runs live in the group (about "
                  f"{max(1, round(min(prizes, can_win) * (wheel.SPIN_SECONDS + wheel.HOLD_MS / 1000 + PLAY_EXTRA + GAP_SECONDS) / 60))} min). "
                  "When it's done, a new round starts."]
    buttons = InlineKeyboardMarkup([[
        InlineKeyboardButton("Start the draw", callback_data=f"raffle:go:{msg.chat_id}:{total:g}:{price:g}:{max_wins}"),
        InlineKeyboardButton("Cancel", callback_data="raffle:no"),
    ]])
    await tell_admin(context, msg, "\n".join(lines), MEDIUM, reply_markup=buttons)


async def raffle_button(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    parts = query.data.split(":")
    if parts[1] == "no":
        await query.answer("Cancelled.")
        try:
            await query.message.delete()
        except TelegramError:
            pass
        return
    chat_id, total, price, max_wins = int(parts[2]), float(parts[3]), float(parts[4]), int(parts[5])
    if not await is_admin(context, chat_id, user_id=query.from_user.id):
        await query.answer("Only admins can start a raffle.", show_alert=True)
        return
    db = get_db(context)
    problem = _blocked(db, chat_id, context)  # things may have changed since the admin asked
    if problem:
        await query.answer()
        try:
            await query.message.edit_text(html.escape(problem, quote=False))
        except TelegramError:
            pass
        return
    await query.answer()
    _running(context).add(chat_id)
    try:
        await query.message.edit_text("🎡 Starting the draw in the group now.")
    except TelegramError:
        pass
    context.application.create_task(
        _run_draw(context, chat_id, total, price, max_wins, query.from_user.id), update=update,
    )


def _spin(draw: raffle.Draw, names: dict, colors: dict, prizes: int, randomness: str) -> wheel.Spin:
    rng = random.Random(f"{randomness}:wheel:{draw.prize_no}")  # only where slices sit on the wheel
    return wheel.Spin(draw.pool, names, colors, draw.ticket, f"RAFFLE DRAW  ·  Prize {draw.prize_no} of {prizes}", rng)


def _make_clip(draw: raffle.Draw, names: dict, colors: dict, prizes: int, randomness: str):
    """One spin to post live: (media, still, seconds, is_video). An MP4 clip, which also goes into
    the replay video at the end, or a GIF if video can't be made on this machine."""
    try:
        clip, png, seconds = wheel.spin_clip(_spin(draw, names, colors, prizes, randomness))
        return clip, png, seconds, True
    except wheel.VideoError as e:
        log.warning("Couldn't make the spin as video, using a GIF: %s", e)
    s = _spin(draw, names, colors, prizes, randomness)  # same layout: the wheel's randomness is seeded
    gif, png = wheel.render_spin(s.owners, s.names, s.colors, s.win_ticket, s.title, s.rng)
    return gif, png, wheel.SPIN_SECONDS + wheel.HOLD_MS / 1000, False


async def _make_clip_async(*args):
    try:
        return await asyncio.to_thread(_make_clip, *args)
    except Exception:  # never let a drawing problem stop the draw: the result is posted as text
        log.exception("Couldn't draw the raffle wheel")
        return None


async def _run_draw(context: ContextTypes.DEFAULT_TYPE, chat_id: int, total: float, price: float,
                    max_wins: int, started_by: int) -> None:
    try:
        await _draw(context, chat_id, total, price, max_wins, started_by)
    except Exception:
        log.exception("The raffle in chat %s failed", chat_id)
        await tell_admin_id(context, chat_id, started_by, "Something went wrong during the raffle. Check the logs.")
    finally:
        _running(context).discard(chat_id)


def _video_cards(people, winners, draws, total: float, price: float, max_wins: int, rnd: int):
    tickets = sum(e.tickets for e in people)
    opening = wheel.card("RAFFLE DRAW", [
        f"{raffle.money(total)} up for grabs",
        f"{len(draws)} prize{'' if len(draws) == 1 else 's'} of {raffle.money(price)}",
        f"Max {max_wins} wins per person", "",
        f"{len(people)} {'person' if len(people) == 1 else 'people'} · {tickets} tickets",
    ], f"drand round #{rnd}")
    lines = [f"{wheel.short(e.name, 16)}: {n} win{'' if n == 1 else 's'} = {raffle.money(n * price)}"
             for e, n in winners[:18]]
    if len(winners) > 18:
        lines.append(f"and {len(winners) - 18} more")
    closing = wheel.card("WINNERS", lines, "Congrats to all the winners!")
    return opening, closing


async def _show_spins(context, chat_id: int, draws, names, colors, price: float, randomness: str):
    """The live draw: one spin per message, each swapped for a still of its result once it has played.
    The next spin is made while this one is on screen.
    Returns (message IDs of the spins, the MP4 clips for the replay video or None if any spin wasn't one)."""
    prizes = len(draws)
    ids, clips = [], []
    pending = asyncio.ensure_future(_make_clip_async(draws[0], names, colors, prizes, randomness))
    for i, d in enumerate(draws):
        made = await pending
        if i + 1 < len(draws):
            pending = asyncio.ensure_future(_make_clip_async(draws[i + 1], names, colors, prizes, randomness))
        result = (f"🏆 Prize {d.prize_no} of {prizes}: <b>{html.escape(names[d.user_id])}</b> wins "
                  f"{raffle.money(price)}\n{d.held} ticket{'' if d.held == 1 else 's'} out of {d.total}")
        clip = None
        try:
            if made:
                media, png, seconds, is_video = made
                sent = await context.bot.send_animation(
                    chat_id, InputFile(media, filename=f"raffle_{d.prize_no}.{'mp4' if is_video else 'gif'}"),
                    caption=f"🎡 Prize {d.prize_no} of {prizes}: {raffle.money(price)}",
                    width=wheel.W, height=wheel.H, duration=round(seconds),
                )
                ids.append(sent.message_id)
                clip = media if is_video else None
                await asyncio.sleep(seconds * PLAY_WAIT + PLAY_EXTRA)  # let it play once, then stop it looping
                try:
                    await context.bot.edit_message_media(
                        InputMediaPhoto(png, caption=result, parse_mode=ParseMode.HTML),
                        chat_id=chat_id, message_id=sent.message_id,
                    )
                except TelegramError as e:
                    log.info("Couldn't swap the wheel for its result: %s", e)
                    ids.append((await _send(context, chat_id, result)).message_id)
            else:
                ids.append((await _send(context, chat_id, result)).message_id)
        except TelegramError as e:
            log.warning("Couldn't post raffle spin %s in chat %s: %s", d.prize_no, chat_id, e)
            ids.append((await _send(context, chat_id, result)).message_id)
        clips.append(clip)
        await asyncio.sleep(GAP_SECONDS)
    return ids, (clips if clips and all(clips) else None)


async def _post_replay(context, chat_id: int, clips: list[bytes], opening, closing, spin_ids: list[int]) -> bool:
    """Join the spins into one video, post it, then remove the separate spin messages.
    Nothing is removed unless the video was posted."""
    note = None
    try:
        note = await _send(context, chat_id, "🎬 Putting all the spins into one video, for anyone who missed it...")
    except TelegramError:
        pass
    try:
        first, seconds = await asyncio.to_thread(wheel.card_clip, opening, wheel.OPENING_MS)
        last, end_seconds = await asyncio.to_thread(wheel.card_clip, closing, wheel.CLOSING_MS)
        video = await asyncio.to_thread(wheel.join_clips, [first, *clips, last])
    except Exception:
        log.exception("Couldn't make the raffle replay video in chat %s", chat_id)
        video = None
    posted = False
    if video:
        try:
            await context.bot.send_video(
                chat_id, InputFile(video, filename="raffle_draw.mp4"), width=wheel.W, height=wheel.H,
                supports_streaming=True, parse_mode=ParseMode.HTML,
                caption=f"🎬 <b>The whole draw</b>: all {len(clips)} spins in one video.",
            )
            posted = True
        except TelegramError as e:
            log.warning("Couldn't post the raffle replay video in chat %s: %s", chat_id, e)
    if note:
        await safe_delete(context, chat_id, note.message_id)
    if posted:
        for message_id in spin_ids:
            await safe_delete(context, chat_id, message_id)
    return posted


async def _send(context, chat_id: int, text: str):
    return await context.bot.send_message(chat_id, text, parse_mode=ParseMode.HTML, disable_web_page_preview=True)


async def _draw(context: ContextTypes.DEFAULT_TYPE, chat_id: int, total: float, price: float,
                max_wins: int, started_by: int) -> None:
    db = get_db(context)
    status = raffle.round_status(db, chat_id, percent=get_cfg(context).raffle_entry_percent)
    people = raffle.entries(db, chat_id, status)
    prizes = round(total / price)
    tickets = sum(e.tickets for e in people)
    rnd = drand.future_round()

    # 1. Who's in, and which public random number will decide it, before that number exists.
    await _send(context, chat_id, "\n".join([
        "🎡 <b>RAFFLE TIME</b> 🎡",
        "",
        f"{raffle.money(total)} up for grabs: {prizes} prizes of {raffle.money(price)}. "
        f"Max {max_wins} wins ({raffle.money(price * max_wins)}) per person.",
        f"In the draw: everyone below joined enough of this round's {status.raids} raids. "
        "Every point is a ticket, and every win takes that ticket off the wheel. Rules: /rafflerules",
        "",
        f"<b>{len(people)} {'person' if len(people) == 1 else 'people'}, {tickets} tickets</b>",
        *_entry_lines(people),
        "",
        f"🎲 The winners come from drand round #{rnd}, a public random number that doesn't exist yet. "
        f"Anyone can check it: {drand.round_url(rnd)}",
    ]))

    try:
        randomness = await drand.fetch_round(rnd)
    except drand.DrandError as e:
        log.warning("Raffle in chat %s: %s", chat_id, e)
        await _send(context, chat_id, "⚠️ I couldn't get the random number from drand, so the draw is off. "
                                      "Nothing has changed. An admin can run /raffle again in a few minutes.")
        return

    # 2. Everything is decided now, from that number. Save it and start the next round
    #    before the show, so the result stands even if the bot restarts mid-draw.
    draws = raffle.draw(people, randomness, prizes, max_wins)
    winners = raffle.results(people, draws)
    standings = core.summary_csv(db, chat_id, *_standings(db, chat_id, status))
    now = time.time()
    db.save_raffle(
        chat_id=chat_id, drawn_at=now, round_since=status.since, raids=status.raids, total=total, price=price,
        max_wins=max_wins, drand_round=rnd, randomness=randomness,
        entries_json=json.dumps([[e.user_id, e.tickets] for e in people]),
        winners_json=json.dumps([[d.prize_no, d.user_id] for d in draws]), started_by=started_by,
    )
    db.set_group(chat_id, "lb_reset_at", now)

    # 3. The show: live spins one by one. Then the spins are joined into one video for anyone
    #    who missed it, and the separate spin messages are removed so the chat stays clean.
    names = {e.user_id: e.name for e in people}
    colors = {e.user_id: wheel.PALETTE[i % len(wheel.PALETTE)] for i, e in enumerate(people)}
    opening, closing = _video_cards(people, winners, draws, total, price, max_wins, rnd)
    spin_ids, clips = await _show_spins(context, chat_id, draws, names, colors, price, randomness) if draws else ([], None)
    if clips:
        await _post_replay(context, chat_id, clips, opening, closing, spin_ids)

    # 4. The results, and the details for paying the winners, privately to the admin.
    given = len(draws) * price
    lines = ["🏆 <b>RAFFLE RESULTS</b> 🏆", ""]
    for e, n in winners:
        lines.append(f"{html.escape(e.name)}: {n} win{'' if n == 1 else 's'} = {raffle.money(n * price)} "
                     f"({e.tickets} ticket{'' if e.tickets == 1 else 's'})")
    lines += ["", f"{len(draws)} prizes, {raffle.money(given)} in total. Congrats to all the winners! 🎉"]
    if given < total:
        lines.append(f"{raffle.money(total - given)} wasn't won: everyone left had reached the max wins.")
    lines += ["", f"🎲 drand round #{rnd}",
              f"A new round starts now. Join at least {raffle.RULES_PERCENT}% of the raids to be in the next draw."]
    text = "\n".join(lines)
    card = io.BytesIO()
    closing.save(card, format="PNG")
    try:  # the winners card, with the results as its caption when they fit (Telegram allows 1024 characters)
        await context.bot.send_photo(chat_id, card.getvalue(), caption=text if len(text) <= 1000 else None,
                                     parse_mode=ParseMode.HTML)
        if len(text) > 1000:
            await _send(context, chat_id, text)
    except TelegramError as e:
        log.warning("Couldn't post the winners card in chat %s: %s", chat_id, e)
        await _send(context, chat_id, text)

    group = db.get_group(chat_id)
    title = (group["title"] if group and group["title"] else "your group")
    name = title.replace(" ", "_")[:40]
    day = time.strftime("%Y-%m-%d", time.gmtime(now))
    for data, filename, caption in (
        (winners_csv(winners, price), f"{name}_raffle_winners_{day}.csv",
         f"Raffle winners in {title}: what to pay and where. Total {raffle.money(given)}."),
        (standings, f"{name}_leaderboard_until_{day}.csv", f"Final leaderboard of the round in {title}."),
    ):
        try:
            await context.bot.send_document(started_by, InputFile(data, filename=filename), caption=caption)
        except TelegramError as e:
            log.info("Couldn't send raffle files to admin %s: %s", started_by, e)


def _standings(db, chat_id: int, status: raffle.RoundStatus):
    return core.leaderboard(db, chat_id, status.since), status.since, status.raids


WINNERS_CSV_HEADER = ["telegram_username", "x_profile", "verona_address", "wins", "amount_usd", "tickets"]


def winners_csv(winners: list[tuple[raffle.Entry, int]], price: float) -> bytes:
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(WINNERS_CSV_HEADER)
    for e, n in winners:
        w.writerow([csv_safe(v) for v in (
            e.name, core.x_profile_link(e.x_handle), e.wallet or "", n, f"{n * price:g}", e.tickets,
        )])
    return buf.getvalue().encode("utf-8-sig")


async def rafflerules_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """For everyone. In a group the rules stay until someone asks again; then the older copy
    is removed, so only one copy is ever in the chat."""
    msg = update.effective_message
    if not is_group(update):
        await msg.reply_text(raffle.rules_html(), parse_mode=ParseMode.HTML)
        return
    db = get_db(context)
    key = f"rules_message:{msg.chat_id}"
    try:
        sent = await context.bot.send_message(msg.chat_id, raffle.rules_html(), parse_mode=ParseMode.HTML,
                                              disable_web_page_preview=True)
    except TelegramError as e:
        log.warning("Couldn't post the raffle rules in chat %s: %s", msg.chat_id, e)
        return
    previous = db.get_state(key)
    db.set_state(key, str(sent.message_id))
    if previous and not await safe_delete(context, msg.chat_id, int(previous)):
        log.warning("Couldn't remove the earlier raffle rules (message %s) in chat %s", previous, msg.chat_id)


# ---------------------------------------------------------------- ambassadors

async def ambassador_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/ambassador @a @b adds, /ambassador remove @a removes, /ambassador on its own lists them.
    Replying /ambassador to someone's message works too."""
    msg = update.effective_message
    if not is_group(update) or not await is_admin(context, msg.chat_id, msg):
        return
    db = get_db(context)
    args = context.args or []
    remove = bool(args) and args[0].lower() in ("remove", "off", "delete")
    targets, unknown = {}, []
    for name in _USERNAME_RE.findall(" ".join(args)):
        uid = db.find_member_id(msg.chat_id, name)
        if uid is None:
            unknown.append(name)
        else:
            targets[uid] = name
    reply = msg.reply_to_message
    if not targets and not unknown and reply and reply.from_user and not reply.from_user.is_bot:
        targets[reply.from_user.id] = reply.from_user.username or reply.from_user.first_name

    lines = []
    for uid, name in targets.items():
        db.set_ambassador(msg.chat_id, uid, not remove)
    if targets:
        names = ", ".join(html.escape(n) for n in targets.values())
        lines.append(f"Removed from ambassadors: {names}." if remove else
                     f"Ambassadors added: {names}. They still earn points but aren't in raffles.")
    if unknown:
        lines.append("I haven't seen " + ", ".join("@" + html.escape(n) for n in unknown) +
                     " in this group yet. They need to send a message here first.")
    if not targets and not unknown and args and not remove:
        lines.append("Usage: /ambassador @name, /ambassador remove @name, or /ambassador to list them.")
    current = db.ambassadors(msg.chat_id)
    labels = {m["user_id"]: (m["username"] or m["name"] or "member") for m in db.list_members(msg.chat_id)}
    listed = ", ".join(html.escape(labels.get(u, str(u))) for u in sorted(current, key=lambda u: labels.get(u, "").lower()))
    lines.append(f"<b>Ambassadors ({len(current)}):</b> {listed}" if current else
                 "No ambassadors set. Add them with /ambassador @name.")
    await tell_admin(context, msg, "\n".join(lines), MEDIUM)


# ---------------------------------------------------------------- round complete

async def round_job(context: ContextTypes.DEFAULT_TYPE) -> None:
    """Runs every hour. Once a round is complete, tells the group's admins privately, once."""
    db = get_db(context)
    for group in db.all_groups():
        chat_id = group["chat_id"]
        status = raffle.round_status(db, chat_id, percent=get_cfg(context).raffle_entry_percent)
        if not status.ready or group["round_notified_for"] == status.since:
            continue
        db.set_group(chat_id, "round_notified_for", status.since)
        title = html.escape(group["title"] or "your group")
        text = (f"<b>{title}</b>\n🎡 The raid round is complete: {status.raids} raids over {int(status.days)} days.\n"
                "Run /raffle 60 in the group when people are around to watch. "
                "I'll show you privately who qualifies before anything is posted.")
        for admin_id in await admin_ids(context, chat_id):
            if admin_id == context.bot.id:
                continue
            try:
                await context.bot.send_message(admin_id, text, parse_mode=ParseMode.HTML)
            except TelegramError:
                pass  # this admin hasn't pressed Start on the bot
