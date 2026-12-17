"""The Vercenary onboarding: join gate, oath, numbers, purge list and /mystats, end to end."""

import asyncio
import json
import time

from raidbot import purge
from raidbot.h_gate import gate_job, purge_report_job

from tests.test_bot_flow import ADMIN, ALICE, BOB, CHAT, Harness, wallet

NINA = {"id": 21, "is_bot": False, "first_name": "Nina", "username": "nina_new"}
OMAR = {"id": 22, "is_bot": False, "first_name": "Omar", "username": "omar_new"}
DAVE = {"id": 23, "is_bot": False, "first_name": "Dave", "username": "dave_amb"}
EVE = {"id": 24, "is_bot": False, "first_name": "Eve", "username": "eve_old"}


def dm_chat(user):
    return {"id": user["id"], "type": "private", "first_name": user["first_name"]}


def perms(call) -> dict:
    p = call["permissions"]
    return json.loads(p) if isinstance(p, str) else p


def test_onboarding(tmp_path, monkeypatch):
    asyncio.run(_onboarding(tmp_path, monkeypatch))


async def _onboarding(tmp_path, monkeypatch):
    h = Harness(tmp_path)
    tg, db = h.tg, h.db
    await h.start()
    chat_id = CHAT["id"]
    h.x.users.update({"ninax": ("901", "NinaX"), "bobx": ("222", "BobX"), "evex": ("904", "EveX")})
    await h.send(ADMIN, "/addusers @alice @bobby")
    await h.send(ALICE, "gm")
    await h.send(BOB, "gm")
    await h.register(ALICE, "alicex", wallet(1))  # already registered before the gate

    # Marking people before they've joined: an ambassador and an exempt member.
    await h.send(ADMIN, "/ambassador @dave_amb")
    await h.send(ADMIN, "/exempt @eve_old")
    assert db.premarks(chat_id, "ambassador") == ["dave_amb"] and db.premarks(chat_id, "exempt") == ["eve_old"]

    # /gate on: everyone registered now is exempt.
    tg.clear()
    await h.send(ADMIN, "/gate on")
    assert db.get_group(chat_id)["gate_on"] == 1 and db.exempt(chat_id) == {11}
    assert any("Gate on" in t and "alice" in t for t in tg.texts())

    # A new member: muted, welcomed with the oath button, waiting.
    tg.clear()
    await h.send(ADMIN, "", new_chat_members=[NINA])
    mute = tg.of("restrictChatMember")
    assert len(mute) == 1 and int(mute[0]["user_id"]) == 21 and not perms(mute[0]).get("can_send_messages")
    welcome = next(p for p in tg.of("sendMessage") if "Welcome to the Verona Inner Syndicate" in p["text"])
    assert "@nina_new" in welcome["text"] and "take the oath" in welcome["text"]
    button = json.loads(welcome["reply_markup"]) if isinstance(welcome["reply_markup"], str) else welcome["reply_markup"]
    assert button["inline_keyboard"][0][0]["url"].endswith(f"start=oath{chat_id}")
    assert db.pending(chat_id, 21)["welcome_message_id"]

    # The pre-marked ambassador and exempt member aren't gated; the ambassador gets the old welcome.
    tg.clear()
    await h.send(ADMIN, "", new_chat_members=[DAVE])
    await h.send(ADMIN, "", new_chat_members=[EVE])
    assert tg.of("restrictChatMember") == []
    assert db.ambassadors(chat_id) == {23} and db.is_exempt(chat_id, 24)
    assert any("Registration is" in t or "Register" in t for t in tg.texts())  # the old welcome, for Dave
    assert not any("take the oath" in t for t in tg.texts())

    # Nina opens the private chat from the button: the intro, then one question at a time.
    tg.clear()
    await h.dm(NINA, f"/start oath{chat_id}")
    texts = tg.texts()
    assert any("Two quick steps" in t and "one at a time" in t for t in texts)
    assert any("First, your X username" in t for t in texts)
    tg.clear()
    await h.dm(NINA, "ninax")
    assert any("Now your Verona address" in t and "https://app.burnt.com/" in t for t in tg.texts())
    tg.clear()
    await h.dm(NINA, "not an address")
    assert any("isn't a valid Verona address" in t and "https://app.burnt.com/" in t for t in tg.texts())
    await h.dm(NINA, wallet(21))
    tg.clear()
    await h.press(NINA, "reg:ok", dm_chat(NINA))
    texts = [p["text"] for p in tg.of("sendMessage")]
    assert any("How it works" in t and "below 30% participation is removed" in t for t in texts)
    oath = next(p for p in tg.of("sendMessage") if "The Vercenary Oath" in p["text"])
    assert "Below 30% participation and I'm out" in oath["text"] and "oath:swear" in str(oath["reply_markup"])

    # "I swear": number #6, unmuted, the welcome removed, the group told.
    welcome_id = db.pending(chat_id, 21)["welcome_message_id"]
    tg.clear()
    await h.press(NINA, "oath:swear", dm_chat(NINA))
    assert db.vercenary(21)["number"] == 6 and db.pending(chat_id, 21) is None
    sworn = next(t for t in tg.texts() if "Vercenary #6" in t and "weekly raffle" in t)
    assert "Stay at 70%+" in sworn and "/mystats" in sworn
    unmute = tg.of("restrictChatMember")
    assert len(unmute) == 1 and perms(unmute[0]).get("can_send_messages")
    assert welcome_id in [int(p["message_id"]) for p in tg.of("deleteMessage")]
    assert any("@nina_new has taken the oath. Welcome, Vercenary #6" in t for t in tg.texts())
    # Pressing again doesn't give a second number.
    tg.clear()
    await h.press(NINA, "oath:swear", dm_chat(NINA))
    assert db.vercenary(21)["number"] == 6 and any("already taken the oath" in t for t in tg.texts())

    # Bob was in the group before the gate but not registered: after registering he takes the oath too.
    tg.clear()
    await h.register(BOB, "bobx", wallet(12))
    assert any("The Vercenary Oath" in t for t in tg.texts())
    tg.clear()
    await h.press(BOB, "oath:swear", dm_chat(BOB))
    assert db.vercenary(12)["number"] == 7
    assert tg.of("restrictChatMember") == []  # he was never muted
    assert any("@bobby has taken the oath. Welcome, Vercenary #7" in t for t in tg.texts())

    # Eva was in the group before the bot and never posted, so the bot hasn't seen her. When she
    # registers, Telegram confirms she's in the group, and she's sent to the oath too.
    eva = {"id": 26, "is_bot": False, "first_name": "Eva", "username": "eva_quiet"}
    h.x.users["evax"] = ("906", "EvaX")
    assert not db.is_member(chat_id, 26)
    tg.clear()
    await h.register(eva, "evax", wallet(26))
    assert any("The Vercenary Oath" in t for t in tg.texts()) and db.is_member(chat_id, 26)
    # Someone who isn't in any gated group just registers: no oath.
    stranger = {"id": 27, "is_bot": False, "first_name": "Sam", "username": "sam_out"}
    h.x.users["samx"] = ("907", "SamX")
    tg.not_members = {27}
    tg.clear()
    await h.register(stranger, "samx", wallet(27))
    assert not any("The Vercenary Oath" in t for t in tg.texts())

    # Omar never finishes: one reminder after 24 hours, removed after 48 (he can rejoin).
    await h.send(ADMIN, "", new_chat_members=[OMAR])
    db.conn.execute("UPDATE gate_pending SET joined_at = ? WHERE user_id = 22", (time.time() - 25 * 3600,))
    db.conn.commit()
    tg.clear()
    await gate_job(h.ctx)
    assert any("@omar_new, you still need to take the oath" in t for t in tg.texts())
    tg.clear()
    await gate_job(h.ctx)
    assert tg.of("sendMessage") == []  # only one reminder
    db.conn.execute("UPDATE gate_pending SET joined_at = ? WHERE user_id = 22", (time.time() - 49 * 3600,))
    db.conn.commit()
    tg.clear()
    await gate_job(h.ctx)
    assert [int(p["user_id"]) for p in tg.of("banChatMember")] == [22]
    assert [int(p["user_id"]) for p in tg.of("unbanChatMember")] == [22]  # so the invite link still works
    assert db.pending(chat_id, 22) is None and not db.is_member(chat_id, 22)
    assert len(tg.of("deleteMessage")) == 2  # his welcome and reminder

    # /mystats: answered privately; the command is tidied away in the group.
    tg.clear()
    await h.send(NINA, "/mystats")
    stats = next(p for p in tg.of("sendMessage") if int(p["chat_id"]) == 21)
    for part in ("Vercenary #6", "This cycle", "Raffle this round", "Leaderboard", "Next purge check"):
        assert part in stats["text"], part
    assert not any(int(p["chat_id"]) == chat_id for p in tg.of("sendMessage"))

    # The purge list. Pretend the first 2-week cycle finished 6 days ago, with 4 raids in it.
    # Nina (in the group the whole cycle) joined none: 0%. Bob joined 3 of 4: 75%.
    anchor = time.time() - 20 * 86400
    monkeypatch.setattr(purge, "CYCLE_ANCHOR", anchor)
    db.conn.execute("UPDATE members SET added_at = ? WHERE user_id IN (12, 21)", (anchor - 86400,))
    db.conn.execute("UPDATE users SET registered_at = ? WHERE user_id IN (12, 21)", (anchor - 86400,))
    for n in range(4):
        r = db.create_raid(chat_id, str(5000 + n), "https://x.com/p/status/1", 1, 3600, 1)
        db.finish_raid(r["id"], "test")
        started = anchor + (n + 1) * 86400
        db.conn.execute("UPDATE raids SET started_at = ?, ended_at = ? WHERE id = ?", (started, started + 3600, r["id"]))
        if n:
            db.add_engagement(r["id"], 12, f"b{n}", "u", started + 60)
    db.conn.commit()
    tg.clear()
    await h.send(ADMIN, "/inactive 30")
    report = "\n".join(p["text"] for p in tg.of("sendMessage") if int(p["chat_id"]) == ADMIN["id"])
    assert "Vercenaries below 30%" in report and "@nina_new #6: 0 of 4 raids (0%)" in report
    assert "@bobby #7" not in report
    buttons = [p for p in tg.of("sendMessage") if "Remove someone" in p["text"]]
    assert buttons and f"purge:{chat_id}:21" in str(buttons[0]["reply_markup"])

    assert any("Start purge" in str(p.get("reply_markup")) for p in tg.of("sendMessage"))

    # Remove only works during a purge, and only for admins.
    tg.clear()
    await h.press(ADMIN, f"purge:{chat_id}:21", dm_chat(ADMIN))
    assert tg.of("banChatMember") == [] and db.vercenary(21)
    await h.press(BOB, f"purgego:{chat_id}", dm_chat(BOB))
    assert db.get_group(chat_id)["purge_started_at"] is None

    # Someone added by username who never posted: no ID, so a "Purged by hand" button instead.
    db.add_usernames(chat_id, ["ghost_user"])
    db.conn.execute("UPDATE members SET added_at = ? WHERE username = 'ghost_user'", (anchor - 20 * 86400,))
    db.conn.commit()
    tg.clear()
    await h.send(ADMIN, "/inactive 30")
    assert any("purgeman:" in str(p.get("reply_markup")) and "ghost_user" in str(p.get("reply_markup"))
               for p in tg.of("sendMessage"))
    # Pat joins before the purge and is muted, waiting for the oath.
    pat = {"id": 28, "is_bot": False, "first_name": "Pat", "username": "pat_wait"}
    h.x.users["patx"] = ("908", "PatX")
    await h.send(ADMIN, "", new_chat_members=[pat])
    assert db.pending(chat_id, 28)

    # Start purge: the chat is locked and the group is told.
    tg.clear()
    await h.press(ADMIN, f"purgego:{chat_id}", dm_chat(ADMIN))
    locks = tg.of("setChatPermissions")
    assert len(locks) == 1 and not perms(locks[0]).get("can_send_messages")
    start = [p["text"] for p in tg.of("sendMessage") if int(p["chat_id"]) == chat_id]
    assert len(start) == 1 and "THE PURGE HAS BEGUN" in start[0] and "Purge #1" in start[0]
    assert db.get_group(chat_id)["purge_started_at"]
    # No /raidlock while a purge runs.
    tg.clear()
    await h.send(ADMIN, "/raidlock 5 30m")
    assert any("A purge is running" in t for t in tg.texts()) and tg.of("setChatPermissions") == []

    # Remove: she's out (she can rejoin), #6 is retired, and the group sees why, with her numbers.
    tg.clear()
    await h.press(BOB, f"purge:{chat_id}:21", dm_chat(BOB))
    assert tg.of("banChatMember") == []  # not an admin
    await h.press(ADMIN, f"purge:{chat_id}:21", dm_chat(ADMIN))
    assert [int(p["user_id"]) for p in tg.of("banChatMember")] == [21]
    assert [int(p["user_id"]) for p in tg.of("unbanChatMember")] == [21]
    assert db.vercenary(21) is None and not db.is_member(chat_id, 21)
    assert any("🧹 @nina_new has been purged: low participation (0 of 4 raids, 0%)" in t for t in tg.texts())
    # A second press (a double tap, or another admin's list) posts nothing more.
    tg.clear()
    await h.press(ADMIN, f"purge:{chat_id}:21", dm_chat(ADMIN))
    assert tg.of("banChatMember") == [] and not any("purged" in t for t in tg.texts())
    assert db.get_group(chat_id)["purge_removed"] == 1
    # Purging an exempt member clears it: if they come back, they take the oath.
    assert db.is_exempt(chat_id, 11)
    await h.press(ADMIN, f"purge:{chat_id}:11", dm_chat(ADMIN))
    assert not db.is_exempt(chat_id, 11)
    # "Purged by hand" announces someone the admin removed in Telegram, once.
    tg.clear()
    await h.press(ADMIN, f"purgeman:{chat_id}:ghost_user", dm_chat(ADMIN))
    assert any("🧹 @ghost_user has been purged: never registered" in t for t in tg.texts())
    await h.press(ADMIN, f"purgeman:{chat_id}:ghost_user", dm_chat(ADMIN))
    assert sum("ghost_user has been purged" in t for t in tg.texts()) == 1
    # Pat takes the oath during the purge: she can chat afterwards (not left muted like the locked chat).
    await h.dm(pat, f"/start oath{chat_id}")
    await h.dm(pat, "patx")
    await h.dm(pat, wallet(28))
    await h.press(pat, "reg:ok", dm_chat(pat))
    tg.clear()
    await h.press(pat, "oath:swear", dm_chat(pat))
    unmute = [p for p in tg.of("restrictChatMember") if int(p["user_id"]) == 28]
    assert len(unmute) == 1 and perms(unmute[0]).get("can_send_messages")
    assert tg.of("getChat") == []  # the permissions saved before the purge, not the locked chat's

    # Finish purge: the result and the next date, and the chat opens again.
    tg.clear()
    await h.press(ADMIN, f"purgeend:{chat_id}", dm_chat(ADMIN))
    done = [p["text"] for p in tg.of("sendMessage") if int(p["chat_id"]) == chat_id]
    assert len(done) == 1 and "THE PURGE IS COMPLETE" in done[0] and "3 members purged" in done[0]
    assert "Next purge:" in done[0] and "The chat is open again" in done[0]
    unlock = tg.of("setChatPermissions")
    assert len(unlock) == 1 and perms(unlock[0]).get("can_send_messages")
    assert tg.of("deleteMessage") == []  # nothing is deleted
    group = db.get_group(chat_id)
    assert group["purge_started_at"] is None and group["purges_done"] == 1

    # Left alone for 30 minutes, a purge finishes by itself.
    from raidbot.h_gate import purge_watch_job
    await h.press(ADMIN, f"purgego:{chat_id}", dm_chat(ADMIN))
    assert "Purge #2" in tg.texts()[-1]
    db.set_group(chat_id, "purge_last_action", time.time() - 31 * 60)
    tg.clear()
    await purge_watch_job(h.ctx)
    assert any("Nobody was purged this time" in t for t in tg.texts())
    assert any("finished by itself" in t for t in tg.texts())  # the admin is told privately
    assert db.get_group(chat_id)["purge_started_at"] is None

    # At the end of a cycle the admins get the list automatically, once.
    tg.clear()
    await purge_report_job(h.ctx)
    assert any("the purge is due at 2 PM UTC" in p["text"] for p in tg.of("sendMessage") if int(p["chat_id"]) == ADMIN["id"])
    tg.clear()
    await purge_report_job(h.ctx)
    assert tg.of("sendMessage") == []

    # Nina comes back (days later in real life) and swears again: a new number, #6 stays retired.
    h.app.bot_data["welcomed"].clear()  # the bot ignores a repeat join notice within 5 minutes
    tg.clear()
    await h.send(ADMIN, "", new_chat_members=[NINA])
    assert db.pending(chat_id, 21)
    await h.press(NINA, "oath:swear", dm_chat(NINA))
    assert db.vercenary(21)["number"] == 9  # #8 went to Pat, who swore during the purge

    # Admins joining are never gated.
    h.app.bot_data["welcomed"].clear()
    tg.clear()
    await h.send(ADMIN, "", new_chat_members=[ADMIN])
    assert db.pending(chat_id, ADMIN["id"]) is None and tg.of("restrictChatMember") == []

    # /gate off lets anyone still waiting chat.
    other = {"id": 25, "is_bot": False, "first_name": "Pat", "username": "pat_new"}
    await h.send(ADMIN, "", new_chat_members=[other])
    assert db.pending(chat_id, 25)
    tg.clear()
    await h.send(ADMIN, "/gate off")
    assert db.pending(chat_id, 25) is None and db.get_group(chat_id)["gate_on"] == 0
    assert any(perms(p).get("can_send_messages") for p in tg.of("restrictChatMember"))
    await h.app.shutdown()


def test_cycles_and_zones():
    start, end = purge.cycle_bounds(purge.CYCLE_ANCHOR + 3 * 86400)
    assert start == purge.CYCLE_ANCHOR and end == purge.CYCLE_ANCHOR + 14 * 86400
    assert purge.last_finished_cycle(purge.CYCLE_ANCHOR + 86400) is None
    assert purge.last_finished_cycle(purge.CYCLE_ANCHOR + 15 * 86400) == (start, end)
    # In for the whole cycle: checked at its end. Joined mid-cycle: at the end of their first full one.
    assert purge.first_check(purge.CYCLE_ANCHOR - 1, purge.CYCLE_ANCHOR + 86400) == end
    assert purge.first_check(purge.CYCLE_ANCHOR + 3 * 86400, purge.CYCLE_ANCHOR + 4 * 86400) == end + 14 * 86400
    # The next purge after one run on a purge Friday is 2 weeks later, also if run a bit before 1:30 PM.
    friday = purge.CYCLE_ANCHOR + 14 * 86400
    assert purge.next_purge(friday + 30 * 60) == friday + 14 * 86400
    assert purge.next_purge(friday - 15 * 60) == friday + 14 * 86400
    assert purge.next_purge(friday + 3 * 86400) == friday + 14 * 86400
    assert [purge.zone(p) for p in (90, 70, 60, 50, 40, 30, 10)] == [
        "safe, in the raffle", "safe, in the raffle", "safe", "safe", "caution: you need to participate more",
        "caution: you need to participate more", "purge zone"]
