"""/raffle, /ambassador, the live wheel draw and the "round complete" note to admins."""

import asyncio
import csv
import html
import io
import json
import logging
import math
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
from .utils import csv_safe, mention_html, week_start

log = logging.getLogger(__name__)

_USERNAME_RE = re.compile(r"@([A-Za-z0-9_]{4,32})")

# Each live spin plays once (its length times PLAY_WAIT, plus PLAY_EXTRA seconds for loading) before
# it's swapped for a still of the result: Telegram replays animations, so this stops it spinning forever.
PLAY_WAIT = 1.0
PLAY_EXTRA = 1.5
GAP_SECONDS = 2.5  # pause between spins
PREVIEW_LISTED = 100  # people listed by name in the admin's preview; the rest are counted
MESSAGE_LIMIT = 3800  # Telegram allows 4096 characters per message; keep some room

USAGE = ("Usage: /raffle 60\n"
         "That's $60 in $5 tickets, max 3 wins per person.\n"
         "Other amounts: /raffle 50 5 2 is $50 in $5 tickets, max 2 wins per person.")


def _running(context: ContextTypes.DEFAULT_TYPE) -> set:
    return context.bot_data.setdefault("raffles_running", set())


MAX_TOTAL = 10000  # dollars in one draw


def _number(text: str) -> float | None:
    """A dollar amount like 60, $60 or 2.5, rounded to cents; None if it isn't one."""
    try:
        value = float(text.strip().lstrip("$"))
    except ValueError:
        return None
    if not math.isfinite(value) or value <= 0 or value > MAX_TOTAL:
        return None
    return round(value, 2)


def parse_args(args: list[str]) -> tuple[float, float, int] | str:
    """(total, ticket price, max wins per person), or an error message."""
    if not args or len(args) > 3:
        return USAGE
    total = _number(args[0])
    price = _number(args[1]) if len(args) > 1 else raffle.DEFAULT_PRICE
    max_wins = args[2] if len(args) > 2 else str(raffle.DEFAULT_MAX_WINS)
    if total is None or price is None or not max_wins.isdigit() or int(max_wins) < 1:
        return USAGE
    if price < 0.01:
        return USAGE
    prizes = total / price
    if abs(prizes - round(prizes)) > 1e-6:
        return f"{raffle.money(total)} doesn't split into {raffle.money(price)} tickets. Try {raffle.money(price * max(1, int(prizes)))}."
    if round(prizes) > raffle.MAX_PRIZES:
        return f"That's {round(prizes)} prizes. The most in one draw is {raffle.MAX_PRIZES}."
    return total, price, int(max_wins)


def _blocked(db, chat_id: int, context) -> str | None:
    """Why a raffle can't be drawn right now, or None."""
    if chat_id in _running(context):
        return "A raffle is being drawn right now."
    status = raffle.round_status(db, chat_id, percent=get_cfg(context).raffle_entry_percent)
    if not status.ready:
        if status.raids < raffle.ROUND_MIN_RAIDS:
            return (f"Not yet: {status.raids} of {raffle.ROUND_MIN_RAIDS} raids have finished this round. "
                    "Raffles need at least 7 finished raids.")
        return "There's already been a raffle this week. The next one can be on Monday."
    if not raffle.entries(db, chat_id, status):
        return (f"Nobody qualifies yet: nobody joined at least {status.percent}% of the round's raids "
                f"({status.min_raids_to_enter} of {status.raids}, or of the raids since they registered).")
    return None


def _entry_lines(people: list[raffle.Entry], with_raids: bool = False, limit: int | None = None) -> list[str]:
    lines = []
    for i, e in enumerate(people[:limit] if limit else people, 1):
        extra = f" ({e.raids} of {e.counted} raids)" if with_raids else ""
        lines.append(f"{i}. {html.escape(e.name)}: {e.tickets} ticket{'' if e.tickets == 1 else 's'}{extra}")
    if limit and len(people) > limit:
        lines.append(f"and {len(people) - limit} more")
    return lines


def split_message(lines: list[str], limit: int = MESSAGE_LIMIT) -> list[str]:
    """Join lines into as few messages as fit Telegram's length limit, never splitting a line."""
    out, current = [], ""
    for line in lines:
        if current and len(current) + 1 + len(line) > limit:
            out.append(current)
            current = line
        else:
            current = f"{current}\n{line}" if current else line
    if current:
        out.append(current)
    return out


async def raffle_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Checks everything, then asks the admin privately to confirm, showing who's in."""
    msg = update.effective_message
    if not is_group(update) or not await is_admin(context, msg.chat_id, msg):
        return
    parsed = parse_args(context.args or [])
    if isinstance(parsed, str):
        await tell_admin(context, msg, html.escape(parsed, quote=False), private_only=True)
        return
    total, price, max_wins = parsed
    db = get_db(context)
    db.ensure_group(msg.chat_id, update.effective_chat.title)
    problem = _blocked(db, msg.chat_id, context)
    if problem:
        await tell_admin(context, msg, problem, private_only=True)  # may mention the real minimum
        return
    status = raffle.round_status(db, msg.chat_id, percent=get_cfg(context).raffle_entry_percent)
    people = raffle.entries(db, msg.chat_id, status)
    prizes = round(total / price)
    tickets = sum(e.tickets for e in people)
    lines = [
        f"<b>Raffle: {raffle.money(total)}</b>",
        f"{prizes} prizes of {raffle.money(price)}, max {max_wins} wins ({raffle.money(price * max_wins)}) per person.",
        f"Round: {status.raids} finished raids. To enter: joined at least "
        f"{status.min_raids_to_enter} of them ({status.percent}%). Raids still running count next round. "
        "People who registered during the round only need that share of the raids since they registered. "
        "Ambassadors are left out.",
        "",
        f"<b>In the draw: {len(people)} {'person' if len(people) == 1 else 'people'}, {tickets} tickets</b>",
        *_entry_lines(people, with_raids=True, limit=PREVIEW_LISTED),
    ]
    limited = [e for e in people if raffle.win_limit(e, max_wins) < max_wins]
    if limited:
        lines += ["", f"🔒 <b>Max {raffle.LIMITED_MAX_WINS} win this time</b> (won {raffle.LIMIT_AFTER_WINS}+ "
                      "prizes last raffle). Only admins see this:",
                  *[f"• {html.escape(e.name)} (won {e.won_last})" for e in limited]]
    can_win = raffle.prize_capacity(people, max_wins)
    if can_win < prizes:
        lines += ["", f"⚠️ Only {can_win} prizes can be won with these people, so "
                      f"{raffle.money((prizes - can_win) * price)} would be left over."]
    lines += ["", "The draw runs live in the group (about "
                  f"{max(1, round(min(prizes, can_win) * (wheel.SPIN_SECONDS + wheel.HOLD_MS / 1000 + PLAY_EXTRA + GAP_SECONDS) / 60))} min). "
                  "When it's done, a new round starts."]
    buttons = InlineKeyboardMarkup([[
        InlineKeyboardButton("Start the draw",
                             callback_data=f"raffle:go:{msg.chat_id}:{total:.2f}:{price:.2f}:{max_wins}"),
        InlineKeyboardButton("Cancel", callback_data="raffle:no"),
    ]])
    await tell_admin(context, msg, "\n".join(lines), MEDIUM, private_only=True, reply_markup=buttons)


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
    chat_id, total, price, max_wins = int(parts[2]), round(float(parts[3]), 2), round(float(parts[4]), 2), int(parts[5])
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
             for e, n in winners[:wheel.CARD_LINES - 1]]
    if len(winners) > wheel.CARD_LINES - 1:
        lines.append(f"and {len(winners) - (wheel.CARD_LINES - 1)} more")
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
                    ids.append(await _send_quiet(context, chat_id, result))
            else:
                ids.append(await _send_quiet(context, chat_id, result))
        except TelegramError as e:
            log.warning("Couldn't post raffle spin %s in chat %s: %s", d.prize_no, chat_id, e)
            ids.append(await _send_quiet(context, chat_id, result))
        clips.append(clip)
        await asyncio.sleep(GAP_SECONDS)
    return [i for i in ids if i], (clips if clips and all(clips) else None)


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


async def _send_quiet(context, chat_id: int, text: str) -> int | None:
    """Send, and if it fails just log it: used where one failed message mustn't stop the draw."""
    try:
        return (await _send(context, chat_id, text)).message_id
    except TelegramError as e:
        log.warning("Couldn't post in chat %s: %s", chat_id, e)
        return None


async def _draw(context: ContextTypes.DEFAULT_TYPE, chat_id: int, total: float, price: float,
                max_wins: int, started_by: int) -> None:
    db = get_db(context)
    status = raffle.round_status(db, chat_id, percent=get_cfg(context).raffle_entry_percent)
    people = raffle.entries(db, chat_id, status)
    prizes = round(total / price)
    tickets = sum(e.tickets for e in people)
    rnd = drand.future_round(ahead=30)

    # 1. Who's in, and which public random number will decide it, before that number exists.
    #    The whole list is posted (over several messages if needed), so anyone can check the draw.
    lines = [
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
    ]
    for part in split_message(lines):
        await _send(context, chat_id, part)
    if time.time() >= drand.round_time(rnd) - 2:
        # Telegram held the announcement so long that the number may already be out: start again.
        await _send(context, chat_id, "⚠️ Telegram was too slow posting the list, so the draw is off. "
                                      "Nothing has changed. An admin can run /raffle again.")
        return

    try:
        randomness = await drand.fetch_round(rnd)
    except drand.DrandError as e:
        log.warning("Raffle in chat %s: %s", chat_id, e)
        await _send(context, chat_id, "⚠️ I couldn't get the random number from drand, so the draw is off. "
                                      "Nothing has changed. An admin can run /raffle again in a few minutes.")
        return

    # 2. Everything is decided now, from that number. Save it and start the next round before the
    #    show. If the bot stops before the results are out, it posts them when it's back.
    draws = raffle.draw(people, randomness, prizes, max_wins)
    winners = raffle.results(people, draws)
    standings = core.summary_csv(db, chat_id, *_standings(db, chat_id, status))
    now = time.time()
    raffle_id = db.save_raffle(
        chat_id=chat_id, drawn_at=now, round_since=status.since, raids=status.raids, total=total, price=price,
        max_wins=max_wins, drand_round=rnd, randomness=randomness,
        entries_json=json.dumps([[e.user_id, e.tickets, e.name] + ([e.max_wins, e.won_last] if e.max_wins else [])
                                 for e in people]),
        winners_json=json.dumps([[d.prize_no, d.user_id] for d in draws]), started_by=started_by,
    )
    db.set_group(chat_id, "lb_reset_at", now)
    db.set_group(chat_id, "lb_from_raid_no", 0)

    # 3. The show: live spins one by one. Then the spins are joined into one video for anyone
    #    who missed it, and the separate spin messages are removed so the chat stays clean.
    #    Whatever goes wrong here, the results below still go out.
    try:
        names = {e.user_id: e.name for e in people}
        colors = {e.user_id: wheel.PALETTE[i % len(wheel.PALETTE)] for i, e in enumerate(people)}
        opening, closing = _video_cards(people, winners, draws, total, price, max_wins, rnd)
        spin_ids, clips = await _show_spins(context, chat_id, draws, names, colors, price, randomness) \
            if draws else ([], None)
        if clips:
            await _post_replay(context, chat_id, clips, opening, closing, spin_ids)
    except Exception:
        log.exception("The raffle show in chat %s stopped early; posting the results anyway", chat_id)

    # 4. The results, and the details for paying the winners, privately to the admin.
    await _post_results(context, raffle_id, chat_id, people, draws, winners, total, price, max_wins, rnd,
                        started_by, now, standings)


def _results_text(winners, draws, total: float, price: float, rnd: int) -> str:
    given = len(draws) * price
    lines = ["🏆 <b>RAFFLE RESULTS</b> 🏆", ""]
    for e, n in winners:  # tagged, so winners get a notification
        lines.append(f"{mention_html(e.user_id, e.username, e.name)}: {n} win{'' if n == 1 else 's'} = "
                     f"{raffle.money(n * price)} ({e.tickets} ticket{'' if e.tickets == 1 else 's'})")
    lines += ["", f"{len(draws)} prizes, {raffle.money(given)} in total. Congrats to all the winners! 🎉"]
    if given < total:
        lines.append(f"{raffle.money(total - given)} wasn't won: everyone left had reached the max wins.")
    lines += ["", f"🎲 drand round #{rnd}",
              f"A new round starts now. Join at least {raffle.RULES_PERCENT}% of the raids to be in the next draw."]
    return "\n".join(lines)


async def _post_results(context, raffle_id: int, chat_id: int, people, draws, winners, total: float, price: float,
                        max_wins: int, rnd: int, started_by: int | None, drawn_at: float,
                        standings: bytes | None = None, note: str | None = None) -> None:
    """The winners card with the results, then the files for paying the winners, privately to the
    admin who started it. Marked as sent, so it's never posted twice."""
    db = get_db(context)
    text = _results_text(winners, draws, total, price, rnd)
    if note:
        text = note + "\n\n" + text
    _, closing = _video_cards(people, winners, draws, total, price, max_wins, rnd)
    card = io.BytesIO()
    closing.save(card, format="PNG")
    posted = False
    try:  # the winners card, with the results as its caption when they fit (Telegram allows 1024 characters)
        await context.bot.send_photo(chat_id, card.getvalue(), caption=text if len(text) <= 1000 else None,
                                     parse_mode=ParseMode.HTML)
        posted = True
        if len(text) > 1000:
            for part in split_message(text.split("\n")):
                await _send_quiet(context, chat_id, part)
    except TelegramError as e:
        log.warning("Couldn't post the winners card in chat %s: %s", chat_id, e)
        for part in split_message(text.split("\n")):
            posted = bool(await _send_quiet(context, chat_id, part)) or posted
    if posted:
        db.mark_raffle_results_sent(raffle_id)
    else:  # tried again within the hour
        log.warning("Raffle %s: the results couldn't be posted in chat %s; will try again", raffle_id, chat_id)

    group = db.get_group(chat_id)
    title = (group["title"] if group and group["title"] else "your group")
    name = title.replace(" ", "_")[:40]
    day = time.strftime("%Y-%m-%d", time.gmtime(drawn_at))
    files = [(winners_csv(winners, price), f"{name}_raffle_winners_{day}.csv",
              f"Raffle winners in {title}: what to pay and where. Total {raffle.money(len(draws) * price)}.")]
    if standings:
        files.append((standings, f"{name}_leaderboard_until_{day}.csv", f"Final leaderboard of the round in {title}."))
    for admin_id in [started_by] if started_by else [a for a in await admin_ids(context, chat_id) if a != context.bot.id]:
        for data, filename, caption in files:
            try:
                await context.bot.send_document(admin_id, InputFile(data, filename=filename), caption=caption)
            except TelegramError as e:
                log.info("Couldn't send raffle files to admin %s: %s", admin_id, e)


def rebuild(db, row) -> tuple[list[raffle.Entry], list[raffle.Draw], list]:
    """A saved raffle's entries, draws and winners, worked out again from its drand number."""
    people = []
    for item in json.loads(row["entries_json"]):
        uid, tickets = item[0], item[1]
        user = db.get_user(uid)
        name = item[2] if len(item) > 2 else ((user["username"] or user["first_name"]) if user else None)
        people.append(raffle.Entry(uid, name or "member", tickets, 0,
                                   user["x_handle"] if user else None, user["wallet"] if user else None,
                                   0, user["username"] if user else None,
                                   item[3] if len(item) > 3 else None, item[4] if len(item) > 4 else 0))
    draws = raffle.draw(people, row["randomness"], round(row["total"] / row["price"]), row["max_wins"])
    return people, draws, raffle.results(people, draws)


async def finish_interrupted_raffles(context: ContextTypes.DEFAULT_TYPE) -> None:
    """If the bot stopped in the middle of a draw, its results were never posted. Post them now:
    the winners were already decided and saved, so they're worked out again exactly the same."""
    db = get_db(context)
    for row in db.raffles_without_results():
        if row["chat_id"] in _running(context):
            continue  # being drawn right now
        people, draws, winners = rebuild(db, row)
        if [[d.prize_no, d.user_id] for d in draws] != json.loads(row["winners_json"]):
            log.error("Raffle %s: the saved winners don't match a fresh draw; not posting", row["id"])
            db.mark_raffle_results_sent(row["id"])
            continue
        log.info("Posting the results of raffle %s, which was interrupted", row["id"])
        await _post_results(
            context, row["id"], row["chat_id"], people, draws, winners, row["total"], row["price"], row["max_wins"],
            row["drand_round"], row["started_by"], row["drawn_at"],
            note="The live draw was cut short (the bot restarted), but the winners were already decided. "
                 "Here are the results:",
        )


def _standings(db, chat_id: int, status: raffle.RoundStatus):
    return core.leaderboard(db, chat_id, status.since, completed_only=True), status.since, status.raids


WINNERS_CSV_HEADER = ["telegram_username", "x_profile", "verona_address", "wins", "amount_usd", "tickets",
                      "limited"]


def winners_csv(winners: list[tuple[raffle.Entry, int]], price: float) -> bytes:
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(WINNERS_CSV_HEADER)
    for e, n in winners:
        w.writerow([csv_safe(v) for v in (
            e.name, core.x_profile_link(e.x_handle), e.wallet or "", n, raffle.money(n * price)[1:], e.tickets,
            f"max {e.max_wins} win (won {e.won_last} last raffle)" if e.max_wins else "",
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
        try:  # at least shrink the old copy to a pointer to the new one
            await context.bot.edit_message_text("📌 The raffle rules are in the newer message below.",
                                                chat_id=msg.chat_id, message_id=int(previous))
        except TelegramError:
            pass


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
        # Not seen in the group yet (often not joined yet): marked by username, applied when they join.
        for name in unknown:
            db.premark(msg.chat_id, name, "ambassador", not remove)
        names = ", ".join("@" + html.escape(n) for n in unknown)
        lines.append(f"Unmarked: {names}." if remove else
                     f"{names}: I haven't seen them here yet. They'll be marked as ambassadors when they join.")
    if not targets and not unknown and args and not remove:
        lines.append("Usage: /ambassador @name, /ambassador remove @name, or /ambassador to list them.")
    current = db.ambassadors(msg.chat_id)
    labels = {m["user_id"]: (m["username"] or m["name"] or "member") for m in db.list_members(msg.chat_id)}
    listed = ", ".join(html.escape(labels.get(u, str(u))) for u in sorted(current, key=lambda u: labels.get(u, "").lower()))
    lines.append(f"<b>Ambassadors ({len(current)}):</b> {listed}" if current else
                 "No ambassadors set. Add them with /ambassador @name.")
    waiting = db.premarks(msg.chat_id, "ambassador")
    if waiting:
        lines.append("<b>Marked, not joined yet:</b> " + ", ".join("@" + html.escape(n) for n in waiting))
    await tell_admin(context, msg, "\n".join(lines), MEDIUM)


# ---------------------------------------------------------------- round complete

async def round_job(context: ContextTypes.DEFAULT_TYPE) -> None:
    """Runs every hour: posts the results of any raffle that was cut short."""
    await finish_interrupted_raffles(context)


def reminder_due(now: float) -> bool:
    """Mondays from 1:30 PM UTC (30 minutes before the 2 PM draw) to the end of the day."""
    t = time.gmtime(now)
    return t.tm_wday == 0 and (t.tm_hour, t.tm_min) >= (raffle.DRAW_HOUR_UTC - 1, 30)


async def raffle_reminder_job(context: ContextTypes.DEFAULT_TYPE) -> None:
    """Runs every few minutes. On Mondays from 1:30 PM UTC, if the round is ready (the last raffle
    was on an earlier Monday and at least 7 raids have finished), reminds the group's admins
    privately, once. If it isn't ready, nothing is sent and it waits for next Monday."""
    now = time.time()
    if not reminder_due(now):
        return
    db = get_db(context)
    this_week = week_start(now).timestamp()
    for group in db.all_groups():
        chat_id = group["chat_id"]
        if group["round_notified_for"] == this_week:
            continue
        status = raffle.round_status(db, chat_id, now, percent=get_cfg(context).raffle_entry_percent)
        if not status.ready:
            continue
        db.set_group(chat_id, "round_notified_for", this_week)
        title = html.escape(group["title"] or "your group")
        text = (f"<b>{title}</b>\n🎡 The raffle is due at 2 PM UTC: {status.raids} raids finished this round.\n"
                "Run /raffle &lt;amount&gt; in the group when you're ready (for example /raffle 60). "
                "I'll show you privately who qualifies before anything is posted.")
        for admin_id in await admin_ids(context, chat_id):
            if admin_id == context.bot.id:
                continue
            try:
                await context.bot.send_message(admin_id, text, parse_mode=ParseMode.HTML)
            except TelegramError:
                pass  # this admin hasn't pressed Start on the bot
