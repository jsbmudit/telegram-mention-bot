"""End-to-end test: the real bot handlers talking to a fake Telegram and a fake X.

Nothing here touches the network or a real group.
"""

import asyncio
import dataclasses
import itertools
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest
from telegram import Update
from telegram.ext import CallbackContext
from telegram.request import BaseRequest

from raidbot.app import build_app, delete_job, housekeeping_job
from raidbot.h_feed import feed_job
from raidbot.config import Config
from raidbot.h_raid import tracking_job
from raidbot.utils import bech32_encode, convert_bits
from raidbot.xapi import Post, PostAuthor, Reply

BOT_ID = 5000
ADMIN = {"id": 1, "is_bot": False, "first_name": "Admin", "username": "boss"}
ALICE = {"id": 11, "is_bot": False, "first_name": "Alice", "username": "alice"}
BOB = {"id": 12, "is_bot": False, "first_name": "Bob", "username": "bobby"}
NEWBIE = {"id": 13, "is_bot": False, "first_name": "Newbie"}
STRANGER = {"id": 14, "is_bot": False, "first_name": "Rando", "username": "rando"}
CHAT = {"id": -100777, "type": "supergroup", "title": "Raid Group"}
POST = "https://x.com/Burnt/status/1861234567890123456"
FAKE_TOKEN = "123456789:" + "fake" * 9  # not a real token


def wallet(n: int) -> str:
    return bech32_encode("xion", convert_bits([n] * 32, 8, 5, True))


class FakeTelegram(BaseRequest):
    def __init__(self):
        self.calls: list[tuple[str, dict]] = []
        self.files: list[bytes] = []
        self.ids = itertools.count(100)
        self.blocked: set[int] = set()  # users who never pressed Start: private messages to them fail

    @property
    def read_timeout(self):
        return 1.0

    async def initialize(self):
        pass

    async def shutdown(self):
        pass

    def of(self, method: str) -> list[dict]:
        return [p for m, p in self.calls if m == method]

    def texts(self) -> list[str]:
        return [p.get("text", "") for p in self.of("sendMessage")]

    def clear(self):
        self.calls.clear()

    async def do_request(self, url, method, request_data=None, **kwargs):
        name = url.rsplit("/", 1)[-1]
        params = dict(request_data.parameters) if request_data else {}
        if request_data and request_data.contains_files:
            for f in request_data.multipart_data.values():
                content = f[1] if isinstance(f, tuple) else f
                self.files.append(content)
        self.calls.append((name, params))
        if name == "banChatMember":  # like Telegram: a removed person is no longer a member
            self.not_members = getattr(self, "not_members", set()) | {int(params["user_id"])}
        if name == "editMessageText" and getattr(self, "fail_edit", False):
            return 400, json.dumps({"ok": False, "error_code": 400,
                                    "description": "Bad Request: message to edit not found"}).encode()
        if name.startswith("send") and int(params.get("chat_id", 0) or 0) in self.blocked:
            return 403, json.dumps({"ok": False, "error_code": 403,
                                    "description": "Forbidden: bot can't initiate conversation with a user"}).encode()
        return 200, json.dumps({"ok": True, "result": self.result(name, params)}).encode()

    def result(self, name: str, p: dict):
        if name == "getMe":
            return {"id": BOT_ID, "is_bot": True, "first_name": "Raid", "username": "raid_test_bot",
                    "can_join_groups": True, "can_read_all_group_messages": True,
                    "supports_inline_queries": False}
        if name in ("sendMessage", "sendDocument", "sendPhoto", "editMessageText", "editMessageReplyMarkup",
                    "sendAnimation", "editMessageMedia", "sendVideo"):
            chat_id = int(p.get("chat_id", CHAT["id"]))
            chat = CHAT if chat_id < 0 else {"id": chat_id, "type": "private", "first_name": "x"}
            msg_id = int(p["message_id"]) if "message_id" in p else next(self.ids)
            out = {"message_id": msg_id, "date": int(time.time()), "chat": chat,
                   "from": {"id": BOT_ID, "is_bot": True, "first_name": "Raid"}}
            if name == "sendPhoto":
                out["photo"] = [{"file_id": str(p.get("photo")), "file_unique_id": "u", "width": 1, "height": 1}]
                out["caption"] = p.get("caption", "")
            else:
                out["text"] = p.get("text", "")
            return out
        if name == "getChatMember":  # everyone asked about is a plain member, unless listed as gone
            uid = int(p["user_id"])
            status = "left" if uid in getattr(self, "not_members", set()) else "member"
            return {"status": status, "user": {"id": uid, "is_bot": False, "first_name": "Member",
                                               "username": f"member{uid}"}}
        if name == "getChatAdministrators":
            return [{"status": "creator", "user": ADMIN, "is_anonymous": False}]
        if name == "getChat":
            return {**CHAT, "accent_color_id": 0, "max_reaction_count": 11,
                    "accepted_gift_types": {"unlimited_gifts": False, "limited_gifts": False,
                                            "unique_gifts": False, "premium_subscription": False,
                                            "gifts_from_channels": False},
                    "permissions": {"can_send_messages": True, "can_send_photos": False}}
        return True


class FakeX:
    def __init__(self):
        self.replies: list[Reply] = []
        self.users = {"alicex": ("111", "AliceX"), "bobx": ("222", "BobX")}

    async def get_user(self, username):
        self.user_lookups = getattr(self, "user_lookups", 0) + 1
        return self.users.get(username.lower())

    async def get_conversation_id(self, tweet_id):
        return tweet_id

    timeline: list = []

    async def lookup_user(self, username):
        if username.lower() == "veronaofficial":
            return {"id": "4242", "username": "VeronaOfficial", "name": "Verona"}
        return None

    async def user_posts(self, user_id, since_id=None, include_all=False, max_results=100, max_pages=3):
        self.timeline_calls = getattr(self, "timeline_calls", 0) + 1
        posts = [p for p in self.timeline if include_all or p.kind in ("post", "quote")]
        if since_id:
            posts = [p for p in posts if int(p.id) > int(since_id)]
        return sorted(posts, key=lambda p: -int(p.id))[:max_results]

    async def get_post_info(self, tweet_id):
        self.post_info_calls = getattr(self, "post_info_calls", 0) + 1
        return tweet_id, PostAuthor(name="Andyyy", username="andyyy")

    cap = None          # set to model X's page limit: at most this many replies per fetch
    honor_end = False   # set to model end_time (test replies are usually timestamped "now")

    async def thread_replies(self, conversation_id, start_time=None, end_time=None, max_pages=20):
        """Like X: every reply in [start_time, end_time), newest first, without author names.
        With cap, only the newest `cap` come back and complete is False if there were more."""
        self.search_start = getattr(self, "search_start", []) + [start_time]
        self.search_end = getattr(self, "search_end", []) + [end_time]
        found = sorted((dataclasses.replace(r, author_username=None)  # real X's results carry no names
                        for r in self.replies
                        if (start_time is None or r.created_at >= start_time)
                        and (not self.honor_end or end_time is None or r.created_at < end_time)),
                       key=lambda r: -r.created_at)
        complete = self.cap is None or len(found) <= self.cap
        if self.cap is not None:
            found = found[:self.cap]
        self.returned = getattr(self, "returned", 0) + len(found)  # what X would bill for
        return found, complete

    async def close(self):
        pass


async def _no_oembed(tweet_id, handle=None):
    return None


class Harness:
    def __init__(self, tmp_path):
        import raidbot.h_raid
        raidbot.h_raid.oembed_author = _no_oembed  # never call the real X embed service in tests
        self.tg = FakeTelegram()
        cfg = Config(telegram_token=FAKE_TOKEN, x_bearer_token=None, db_path=str(tmp_path / "bot.db"),
                     track_interval=600, lock_check_interval=120)
        self.app = build_app(cfg, request=self.tg, rate_limit=False)
        self.x = FakeX()
        self.app.bot_data["x"] = self.x
        self.db = self.app.bot_data["db"]
        self.ids = itertools.count(1)
        self.ctx = None

    async def start(self):
        await self.app.initialize()
        self.ctx = CallbackContext(self.app)

    async def send(self, user, text, chat=CHAT, reply_to=None, edited=False, **extra):
        msg = {"message_id": next(self.ids), "date": int(time.time()), "chat": chat, "from": user, **extra}
        if "photo" not in extra:
            msg["text"] = text
        self.last_id = msg["message_id"]
        if text.startswith("/"):
            msg["entities"] = [{"type": "bot_command", "offset": 0, "length": len(text.split()[0])}]
        if reply_to:
            msg["reply_to_message"] = reply_to
        key = "edited_message" if edited else "message"
        if edited:
            msg["edit_date"] = int(time.time())
        await self.app.process_update(Update.de_json({"update_id": next(self.ids), key: msg}, self.app.bot))
        await self.settle()

    async def dm(self, user, text, **extra):
        await self.send(user, text, chat={"id": user["id"], "type": "private", "first_name": user["first_name"]},
                        **extra)

    async def press(self, user, data, chat):
        bot_msg = {"message_id": 1, "date": int(time.time()), "chat": chat,
                   "from": {"id": BOT_ID, "is_bot": True, "first_name": "Raid"}, "text": "x"}
        upd = {"update_id": next(self.ids),
               "callback_query": {"id": str(next(self.ids)), "from": user, "chat_instance": "c",
                                  "data": data, "message": bot_msg}}
        await self.app.process_update(Update.de_json(upd, self.app.bot))
        await self.settle()

    async def settle(self):
        for _ in range(5):
            tasks = [t for t in asyncio.all_tasks() if t is not asyncio.current_task() and not t.done()]
            if not tasks:
                return
            await asyncio.wait(tasks, timeout=2)

    async def register(self, user, x_handle, w):
        await self.dm(user, "/start register")
        await self.dm(user, x_handle)
        await self.dm(user, w)
        await self.press(user, "reg:ok", {"id": user["id"], "type": "private", "first_name": user["first_name"]})


def test_full_raid_flow(tmp_path):
    asyncio.run(_full_raid_flow(tmp_path))


async def _full_raid_flow(tmp_path):
    h = Harness(tmp_path)
    tg, db = h.tg, h.db
    await h.start()

    # 1. Admin preloads usernames. Non-admins can't.
    await h.send(STRANGER, "/addusers @hacker")
    assert not any("Added" in t for t in tg.texts())
    await h.send(ADMIN, "/addusers @alice @bobby @carol @daveo @erinn @frank @x")
    added = [p for p in tg.of("sendMessage") if "Added 6" in p["text"]]
    assert len(added) == 1 and "Skipped (not valid Telegram usernames): @x" in added[0]["text"]
    # Admin-only answers go to the admin privately, headed with the group's name.
    assert int(added[0]["chat_id"]) == ADMIN["id"] and added[0]["text"].startswith("<b>Raid Group</b>")

    # 2. Alice talks, so her preloaded row gets her user ID.
    await h.send(ALICE, "gm")
    assert any(m["user_id"] == 11 for m in db.list_members(CHAT["id"]))

    # 3. Alice registers privately: X link gets normalised, wallet checked, then confirmed.
    tg.clear()
    await h.dm(ALICE, "/start register")
    await h.dm(ALICE, "https://x.com/alicex")
    await h.dm(ALICE, "xion1notvalid")
    assert any("isn't a valid Verona address" in t for t in tg.texts())
    await h.dm(ALICE, wallet(1))
    await h.press(ALICE, "reg:ok", {"id": 11, "type": "private", "first_name": "Alice"})
    alice = db.get_user(11)
    assert alice["x_handle"] == "AliceX" and alice["x_user_id"] == "111" and alice["wallet"] == wallet(1)

    # Bob can't claim Alice's X account.
    tg.clear()
    await h.dm(BOB, "/register")
    await h.dm(BOB, "@AliceX")
    assert any("already registered by someone else" in t for t in tg.texts())
    await h.dm(BOB, "/cancel")

    # 4. Admin sets the raid template: typed in the group, then done in a private chat.
    tg.clear()
    await h.send(ADMIN, "/settemplate")
    prompts = tg.of("sendMessage")
    assert len(prompts) == 1 and int(prompts[0]["chat_id"]) == ADMIN["id"]
    assert "New template: default" in prompts[0]["text"]
    await h.dm(ADMIN, "no link here")  # one without {link} is refused
    assert db.get_template(CHAT["id"], "default") is None
    await h.dm(ADMIN, "RAID NOW {link} like and comment")
    assert "{link}" in db.get_template(CHAT["id"], "default")["body_html"]
    # Nothing about the setup was posted in the group.
    assert all(int(p["chat_id"]) == ADMIN["id"] for p in tg.of("sendMessage") + tg.of("sendPhoto"))

    # 5. Admin posts the link, then @raidall: tags (registered first), raid message, pin.
    await h.send(ADMIN, f"new post {POST}?s=20")
    tg.clear()
    await h.send(ADMIN, "@raidall")
    texts = tg.texts()
    assert "@alice" in texts[0] and "UNREGISTERED" not in texts[0]
    unreg = [t for t in texts if t.startswith("<b>UNREGISTERED USERS:</b>")]
    # The admin and the stranger were auto-added when they spoke: 7 unregistered, 2 batches of max 5.
    assert len(unreg) == 2 and "@bobby" in unreg[0] and "@frank" in unreg[1]
    assert all(t.count("@") <= 5 for t in texts[:-1])
    assert texts[-1] == f"RAID NOW {POST} like and comment"
    pins = tg.of("pinChatMessage")
    assert len(pins) == 1 and not pins[0].get("disable_notification")
    raid = db.latest_raid(CHAT["id"])
    assert raid["raid_no"] == 1 and raid["status"] == "active"
    tag_deletes = db.due_deletes(time.time() + 4 * 3600 + 5)
    assert len([d for d in tag_deletes if d["kind"] == "tag"]) == 3

    # 6. No cooldown: @all right after @raidall tags everyone again.
    # Edited messages and non-admins don't trigger tagging.
    tg.clear()
    await h.send(ADMIN, "@all")
    assert not any("cooldown" in t for t in tg.texts())
    assert any("@alice" in t for t in tg.texts())
    tg.clear()
    await h.send(ADMIN, "@all", edited=True)
    await h.send(STRANGER, "@all")
    assert tg.of("sendMessage") == []

    # 7. Tracking: Alice's reply counts, an outsider's doesn't.
    t0 = raid["started_at"]
    h.x.replies = [Reply("9001", "111", "AliceX", t0 + 75), Reply("9002", "777", "Outsider", t0 + 10)]
    await tracking_job(h.ctx)
    assert db.engagement_count(raid["id"]) == 1

    # 8. Lock until 2 comments. Bob registers and comments, lock opens on the next check.
    tg.clear()
    await h.send(ADMIN, "/raidlock 2 60m")
    perms = tg.of("setChatPermissions")
    assert len(perms) == 1 and "Chat locked" in tg.texts()[-1]
    await h.register(BOB, "bobx", wallet(2))
    assert db.get_user(12)["registered_at"]
    h.x.replies.append(Reply("9003", "222", "BobX", t0 + 400))
    # A minute passes before the next check.
    db.update_raid(raid["id"], last_checked_at=0, searched_until=db.get_raid(raid["id"])["searched_until"] - 60)
    tg.clear()
    await tracking_job(h.ctx)
    perms = tg.of("setChatPermissions")
    assert len(perms) == 1
    restored = perms[0]["permissions"]
    restored = json.loads(restored) if isinstance(restored, str) else restored
    assert restored.get("can_send_messages") is True and restored.get("can_send_photos") is False
    summary = tg.texts()[-1]
    # The raid keeps going, so the unlock message says so, without fastest/missed lists.
    assert summary.startswith("🔓 <b>CHAT UNLOCKED</b>\n🚨 <b>RAID STILL ONGOING</b> 🚨")
    assert "2 of 2 registered members have commented so far" in summary
    assert "🎯 Target hit: 2 members commented!" in summary and "the raid runs for another 12h" in summary
    assert "Fastest" not in summary and "Missed" not in summary and "time ran out" not in summary
    assert db.active_lock(CHAT["id"]) is None
    unlock_summary_id = db.lock_summaries_for_raid(raid["id"])[0]["summary_message_id"]
    assert unlock_summary_id

    # 9. /raidcsv: command deleted from the group, file sent privately to the admin.
    tg.clear()
    tg.files.clear()
    await h.send(ADMIN, "/raidcsv")
    assert tg.of("deleteMessage")
    docs = tg.of("sendDocument")
    assert len(docs) == 1 and int(docs[0]["chat_id"]) == ADMIN["id"]
    csv_text = b"".join(f if isinstance(f, bytes) else b"" for f in tg.files).decode("utf-8-sig", "ignore")
    assert "https://x.com/AliceX" in csv_text and wallet(1) in csv_text and "1m 15s" in csv_text
    assert csv_text.count(POST) == 1  # the raid link is listed once, not on every row

    # 10. A second raid can run alongside; /endraid then asks which one.
    db.set_group(CHAT["id"], "last_tag_at", 0)
    await h.send(ADMIN, "@raidall https://x.com/Burnt/status/1861234567890999999")
    assert len(db.active_raids(CHAT["id"])) == 2
    tg.clear()
    await h.send(ADMIN, "/endraid")
    choice = tg.of("sendMessage")[-1]
    assert choice.get("reply_markup") and int(choice["chat_id"]) == ADMIN["id"]  # buttons come privately
    await h.press(STRANGER, f"endraid:{raid['id']}", {"id": STRANGER["id"], "type": "private", "first_name": "Rando"})
    assert db.get_raid(raid["id"])["status"] == "active"  # non-admins can't use them
    await h.press(ADMIN, f"endraid:{raid['id']}", {"id": ADMIN["id"], "type": "private", "first_name": "Admin"})
    assert db.get_raid(raid["id"])["status"] == "ended"
    assert any("Raid #1 is over" in t for t in tg.texts())
    # The final summary replaces the earlier "Chat unlocked" summary.
    assert unlock_summary_id in [int(p["message_id"]) for p in tg.of("deleteMessage")]
    assert db.lock_summaries_for_raid(raid["id"]) == []

    # 11. Raids end on their own after 12 hours.
    db.conn.execute("UPDATE raids SET ends_at = 0 WHERE status = 'active'")
    db.conn.commit()
    await housekeeping_job(h.ctx)
    assert db.active_raids(CHAT["id"]) == []

    # 12. Welcome: posted on join, deleted as soon as the newcomer registers.
    tg.clear()
    await h.send(ADMIN, "", new_chat_members=[NEWBIE])
    welcome = [p for p in tg.of("sendMessage") if "Welcome" in p.get("text", "")]
    assert len(welcome) == 1 and "tg://user?id=13" in welcome[0]["text"]
    assert any(m["user_id"] == 13 for m in db.list_members(CHAT["id"]))
    tg.clear()
    h.x.users["newbiex_1"] = ("333", "NewbieX_1")
    await h.register(NEWBIE, "newbiex_1", wallet(3))
    assert tg.of("deleteMessage"), "welcome message should be deleted after registering"

    # 13. Leaving removes the member.
    await h.send(ADMIN, "", left_chat_member=NEWBIE)
    assert not any(m["user_id"] == 13 for m in db.list_members(CHAT["id"]))

    await h.app.shutdown()


def test_missing_token_message(tmp_path):
    env = {k: v for k, v in os.environ.items() if k not in ("TELEGRAM_BOT_TOKEN", "X_BEARER_TOKEN")}
    env["PYTHONPATH"] = str(Path(__file__).resolve().parents[1])
    r = subprocess.run([sys.executable, "-m", "raidbot"], cwd=tmp_path, env=env,
                       capture_output=True, text=True, timeout=60)
    assert r.returncode == 1
    assert "TELEGRAM_BOT_TOKEN is not set" in r.stderr
    assert "Traceback" not in r.stderr


def test_cleanup_and_named_templates(tmp_path):
    asyncio.run(_cleanup_and_named_templates(tmp_path))


def _scheduled(db, message_id):
    return db.conn.execute("SELECT * FROM scheduled_deletes WHERE message_id = ?", (message_id,)).fetchall()


async def _cleanup_and_named_templates(tmp_path):
    h = Harness(tmp_path)
    tg, db = h.tg, h.db
    await h.start()
    chat_id = CHAT["id"]

    # Admin commands and their names are removed from the chat a few seconds later.
    await h.send(ADMIN, "/addusers @alice @bobby")
    cmd_rows = _scheduled(db, h.last_id)
    assert cmd_rows and cmd_rows[0]["delete_at"] - time.time() < 5
    reply = [p for p in tg.of("sendMessage") if "Added" in p["text"]][0]
    # The bot's answer went to the admin privately, so there's nothing else to clean up in the group.
    assert int(reply["chat_id"]) == ADMIN["id"]
    assert [r["message_id"] for r in db.due_deletes(time.time() + 10 ** 6)] == [h.last_id]

    # An admin who never pressed Start gets the answer in the group for 15 seconds, with a hint.
    tg.blocked.add(ADMIN["id"])
    tg.clear()
    await h.send(ADMIN, "/removeuser @bobby")
    in_group = [p for p in tg.of("sendMessage") if int(p["chat_id"]) == chat_id]
    assert len(in_group) == 1 and "Removed 1" in in_group[0]["text"] and "Press Start on me" in in_group[0]["text"]
    waits = sorted(r["delete_at"] - time.time() for r in db.due_deletes(time.time() + 10 ** 6))
    assert len(waits) == 3 and 10 < waits[-1] <= 15
    # /settemplate can't start then: the group gets a short hint instead.
    tg.clear()
    await h.send(ADMIN, "/settemplate")
    assert any("Press Start" in p["text"] for p in tg.of("sendMessage") if int(p["chat_id"]) == chat_id)
    await h.dm(ADMIN, "Never saved {link}")
    assert db.get_template(chat_id, "default") is None
    tg.blocked.clear()
    await h.send(ADMIN, "/addusers @bobby")

    # A command for some other bot is left alone.
    await h.send(ADMIN, "/start@someotherbot")
    assert _scheduled(db, h.last_id) == []

    # /register: the prompt disappears when someone opens the bot through it.
    tg.clear()
    await h.send(ALICE, "/register")
    edits = tg.of("editMessageReplyMarkup")
    assert len(edits) == 1
    markup = edits[0]["reply_markup"]
    markup = json.loads(markup) if isinstance(markup, str) else markup
    url = markup["inline_keyboard"][0][0]["url"]
    payload = url.split("?start=")[1]
    prompt_id = int(edits[0]["message_id"])
    assert payload == f"reg{chat_id}_{prompt_id}"
    tg.clear()
    await h.dm(ALICE, f"/start {payload}")
    assert [int(p["message_id"]) for p in tg.of("deleteMessage")] == [prompt_id]
    await h.dm(ALICE, "/cancel")
    # A hand-made link can't make the bot delete other messages.
    tg.clear()
    await h.dm(ALICE, f"/start reg{chat_id}_5")
    assert tg.of("deleteMessage") == []
    await h.dm(ALICE, "/cancel")

    # Named template with an image and {xname}/{xprofile}.
    await h.send(ADMIN, "/settemplate fun")
    tg.clear()
    await h.dm(ADMIN, "", photo=[{"file_id": "PHOTO_FUN", "file_unique_id": "pf", "width": 9, "height": 9}],
               caption="Our dear friend {xname} is posting, show him how Verona bulls are! {link} {xprofile}")
    tpl = db.get_template(chat_id, "fun")
    assert tpl["photo_file_id"] == "PHOTO_FUN"
    # The preview is shown in the private chat, not the group.
    previews = tg.of("sendPhoto")
    assert previews and "Andyyy" in previews[0]["caption"] and int(previews[0]["chat_id"]) == ADMIN["id"]

    await h.send(ADMIN, "/settemplate")
    await h.dm(ADMIN, "Plain raid {link}")
    assert db.get_template(chat_id, "default")

    # /template name previews privately too.
    tg.clear()
    await h.send(ADMIN, "/template fun")
    assert [int(p["chat_id"]) for p in tg.of("sendMessage") + tg.of("sendPhoto")] == [ADMIN["id"], ADMIN["id"]]

    # /setgreet works the same way.
    tg.clear()
    await h.send(ADMIN, "/setgreet")
    await h.dm(ADMIN, "Welcome {name}!")
    assert db.get_group(chat_id)["welcome_html"] == "Welcome {name}!"
    assert all(int(p["chat_id"]) == ADMIN["id"] for p in tg.of("sendMessage"))

    # Unknown template name: a short error, nothing posted.
    tg.clear()
    await h.send(ADMIN, "@raidall nope")
    assert any("no template called nope" in t for t in tg.texts())
    assert tg.of("sendPhoto") == [] and tg.of("pinChatMessage") == []

    # @raidall fun <link>: tags, then the image with the filled-in caption, pinned.
    tg.clear()
    await h.send(ADMIN, "@raidall fun https://x.com/andyyy/status/1861234567890555555")
    trigger_id = h.last_id
    photos = tg.of("sendPhoto")
    assert len(photos) == 1 and photos[0]["photo"] == "PHOTO_FUN"
    caption = photos[0]["caption"]
    assert "Our dear friend Andyyy is posting" in caption
    assert "https://x.com/andyyy/status/1861234567890555555" in caption and "https://x.com/andyyy " not in caption
    assert "https://x.com/andyyy" in caption
    raid = db.latest_raid(chat_id)
    assert [int(p["message_id"]) for p in tg.of("pinChatMessage")] == [raid["message_id"]]
    # "@raidall fun <link>" on its own is a pure command, so it gets tidied away.
    assert _scheduled(db, trigger_id)

    # "@all" with a real message around it is left alone.
    db.set_group(chat_id, "last_tag_at", 0)
    await h.send(ADMIN, "@all gm fam, call in 10")
    assert _scheduled(db, h.last_id) == []

    # Lock notice is removed when the chat unlocks; the summary stays.
    tg.clear()
    await h.send(ADMIN, "/raidlock 5 30m")
    notice_id = db.active_lock(chat_id)["message_id"]
    assert notice_id
    tg.clear()
    await h.send(ADMIN, "/raidunlock")
    assert notice_id in [int(p["message_id"]) for p in tg.of("deleteMessage")]
    summary = tg.texts()[-1]
    assert "CHAT UNLOCKED" in summary and "RAID STILL ONGOING" in summary and "Unlocked by an admin" in summary
    assert all(r["message_id"] != notice_id for r in db.due_deletes(time.time() + 10 ** 6))

    # The fast delete job actually removes due messages.
    db.conn.execute("UPDATE scheduled_deletes SET delete_at = 0 WHERE kind = 'temp'")
    db.conn.commit()
    tg.clear()
    await delete_job(h.ctx)
    assert tg.of("deleteMessage")
    assert db.conn.execute("SELECT COUNT(*) FROM scheduled_deletes WHERE kind = 'temp'").fetchone()[0] == 0

    await h.app.shutdown()


def test_x_feed_and_rose_names(tmp_path):
    asyncio.run(_x_feed_and_rose_names(tmp_path))


async def _x_feed_and_rose_names(tmp_path):
    h = Harness(tmp_path)
    tg, db = h.tg, h.db
    await h.start()
    chat_id = CHAT["id"]

    # Rose's /lock is not ours: the bot ignores it and doesn't delete it.
    tg.clear()
    await h.send(ADMIN, "/lock")
    assert tg.calls == [] and _scheduled(db, h.last_id) == []

    # Without the X key the feed explains what's missing.
    h.app.bot_data["x"] = None
    await h.send(ADMIN, "/feedon VeronaOfficial")
    assert any("needs the X API key" in t for t in tg.texts())
    h.app.bot_data["x"] = h.x

    # Turning it on starts from the newest post, so old posts aren't dumped in.
    h.x.timeline = [Post("1000", "old post", 0.0)]
    await h.send(ADMIN, "/feedon https://x.com/VeronaOfficial")
    feed = db.feeds_for_chat(chat_id)[0]
    assert feed["handle"] == "VeronaOfficial" and feed["since_id"] == "1000" and feed["mode"] == "posts"
    assert feed["pin"] == 0

    # New post with an image is forwarded; the reply is skipped in posts mode.
    h.x.timeline += [
        Post("1001", "gm Verona fam https://t.co/abc123", 0.0, "https://pbs.twimg.com/media/x.jpg", "post"),
        Post("1002", "@someone thanks!", 0.0, None, "reply"),
        Post("1003", "Big news <soon>", 0.0, None, "post"),
    ]
    tg.clear()
    await feed_job(h.ctx)
    photos = tg.of("sendPhoto")
    assert len(photos) == 1 and photos[0]["photo"] == "https://pbs.twimg.com/media/x.jpg"
    assert "gm Verona fam" in photos[0]["caption"] and "t.co" not in photos[0]["caption"]
    assert "https://x.com/VeronaOfficial/status/1001" in photos[0]["caption"]
    texts = tg.texts()
    assert len(texts) == 1 and "Big news &lt;soon&gt;" in texts[0] and "thanks" not in texts[0]
    assert tg.of("pinChatMessage") == []  # plain /feedon doesn't pin
    assert db.feeds_for_chat(chat_id)[0]["since_id"] == "1003"

    # Not due again yet; and once due, nothing is posted twice.
    calls = h.x.timeline_calls
    await feed_job(h.ctx)
    assert h.x.timeline_calls == calls
    db.conn.execute("UPDATE feeds SET last_checked_at = 0")
    db.conn.commit()
    tg.clear()
    await feed_job(h.ctx)
    assert tg.of("sendPhoto") == [] and tg.of("sendMessage") == []

    # 'all' mode includes replies.
    await h.send(ADMIN, "/feedon VeronaOfficial all")
    h.x.timeline.append(Post("1004", "@fan yes!", 0.0, None, "reply"))
    db.conn.execute("UPDATE feeds SET last_checked_at = 0")
    db.conn.commit()
    tg.clear()
    await feed_job(h.ctx)
    assert any("replied on X" in t and "@fan yes!" in t for t in tg.texts())

    # 'pin' pins every new post with a notification, and works together with 'all'.
    tg.clear()
    db.conn.execute("DELETE FROM scheduled_deletes")
    db.conn.commit()
    await h.send(ADMIN, "/feedon VeronaOfficial pin all")
    feed = db.feeds_for_chat(chat_id)[0]
    assert feed["pin"] == 1 and feed["mode"] == "all"
    assert any("pinned with a notification" in t for t in tg.texts())
    # The confirmation is only for the admin, so it goes to them privately. The only thing
    # left to clean up in the group is the /feedon command itself.
    confirm = [p for p in tg.of("sendMessage") if "X feed on" in p["text"]]
    assert len(confirm) == 1 and int(confirm[0]["chat_id"]) == ADMIN["id"]
    waits = [r[0] - time.time() for r in db.conn.execute("SELECT delete_at FROM scheduled_deletes")]
    assert len(waits) == 1 and 0 < waits[0] <= 5
    h.x.timeline += [Post("1005", "Pin me", 0.0, None, "post"),
                     Post("1006", "Pin me too", 0.0, "https://pbs.twimg.com/media/y.jpg", "post")]
    db.conn.execute("UPDATE feeds SET last_checked_at = 0")
    db.conn.commit()
    tg.clear()
    await feed_job(h.ctx)
    sent_ids = [m for m, _ in tg.calls if m in ("sendMessage", "sendPhoto")]
    assert sent_ids == ["sendMessage", "sendPhoto"]
    pins = tg.of("pinChatMessage")
    assert len(pins) == 2
    assert all(str(p.get("disable_notification", False)).lower() in ("false", "0") for p in pins)

    # Each new post from a pinned feed is a raid by itself: the pinned post is the raid message,
    # it's tracked like any raid, and nobody is tagged.
    raids = db.active_raids(chat_id)
    assert [r["tweet_id"] for r in raids] == ["1005", "1006"]
    assert [r["message_id"] for r in raids] == [int(p["message_id"]) for p in pins]
    assert all(r["conversation_id"] == r["tweet_id"] and r["started_by"] is None for r in raids)
    assert raids[0]["url"] == "https://x.com/VeronaOfficial/status/1005"
    assert "RAID:</b> like, repost and comment. Your comment earns raid points" in tg.of("sendMessage")[0]["text"]
    assert "RAID:" in tg.of("sendPhoto")[0]["caption"]
    assert not any("@alice" in t for t in tg.texts())  # no tags
    # Replies and reposts are posted and pinned, but aren't raids.
    h.x.timeline += [Post("1008", "@fan thanks!", 0.0, None, "reply"), Post("1009", "rt", 0.0, None, "repost")]
    db.conn.execute("UPDATE feeds SET last_checked_at = 0")
    db.conn.commit()
    tg.clear()
    await feed_job(h.ctx)
    assert len(tg.of("pinChatMessage")) == 2 and len(db.active_raids(chat_id)) == 2
    assert not any("RAID:" in t for t in tg.texts())
    # @raidall on a post the feed already made a raid doesn't start a second raid for it.
    h.x.timeline.append(Post("1861234567890000010", "Big launch", 0.0, None, "post"))
    db.conn.execute("UPDATE feeds SET last_checked_at = 0")
    db.conn.commit()
    await feed_job(h.ctx)
    assert len(db.active_raids(chat_id)) == 3
    tg.clear()
    await h.send(ADMIN, "@raidall https://x.com/VeronaOfficial/status/1861234567890000010")
    assert len(db.active_raids(chat_id)) == 3
    assert any("already tracking this post" in t for t in tg.texts())

    # /feeds shows that it pins.
    tg.clear()
    await h.send(ADMIN, "/feeds")
    assert any("@VeronaOfficial (everything, pinned)" in t for t in tg.texts())

    # Running /feedon again without 'pin' turns pinning off.
    await h.send(ADMIN, "/feedon VeronaOfficial")
    assert db.feeds_for_chat(chat_id)[0]["pin"] == 0
    h.x.timeline.append(Post("1861234567890000011", "No pin", 0.0, None, "post"))
    db.conn.execute("UPDATE feeds SET last_checked_at = 0")
    db.conn.commit()
    tg.clear()
    await feed_job(h.ctx)
    assert any("No pin" in t for t in tg.texts()) and tg.of("pinChatMessage") == []
    assert db.active_raid_for_tweet(chat_id, "1861234567890000011") is None  # not pinned, so not a raid

    # Unknown or repeated options get the usage message.
    for bad in ("/feedon VeronaOfficial pinn", "/feedon VeronaOfficial pin pin"):
        tg.clear()
        await h.send(ADMIN, bad)
        assert any("Usage: /feedon" in t for t in tg.texts())

    # /feeds lists it, /feedoff stops it.
    tg.clear()
    await h.send(ADMIN, "/feeds")
    assert any("@VeronaOfficial" in t for t in tg.texts())
    await h.send(ADMIN, "/feedoff @VeronaOfficial")
    assert db.feeds_for_chat(chat_id) == []

    await h.app.shutdown()


def test_cost_savers(tmp_path):
    asyncio.run(_cost_savers(tmp_path))


async def _cost_savers(tmp_path):
    import raidbot.h_raid as h_raid
    h = Harness(tmp_path)
    tg, db = h.tg, h.db
    await h.start()
    chat_id = CHAT["id"]

    # Bob registered before the X key existed: no X account ID stored.
    await h.send(BOB, "hi")
    db.register_user(BOB["id"], "bobby", "Bob", "BobX", None, wallet(5))
    db.save_template(chat_id, "default", "Raid {xname} {link}", None)

    # Raid start: the free embed lookup gives the name, so no paid profile read.
    async def free_name(tweet_id, handle=None):
        return PostAuthor(name="Verona", username="VeronaOfficial")
    h_raid.oembed_author = free_name
    await h.send(ADMIN, "@raidall https://x.com/VeronaOfficial/status/1861234567890777777")
    assert getattr(h.x, "post_info_calls", 0) == 0
    assert any("Raid Verona https://x.com/VeronaOfficial/status/1861234567890777777" in t for t in tg.texts())
    raid = db.latest_raid(chat_id)
    assert raid["conversation_id"] == "1861234567890777777"

    # First check looks Bob's X ID up once, then matches his reply by ID alone.
    h.x.replies = [Reply("9100", "222", None, raid["started_at"] + 42)]
    await tracking_job(h.ctx)
    assert db.get_user(BOB["id"])["x_user_id"] == "222"
    assert db.engagements(raid["id"])[0]["reply_url"] == "https://x.com/BobX/status/9100"
    lookups = h.x.user_lookups
    db.update_raid(raid["id"], last_checked_at=0)
    await tracking_job(h.ctx)
    assert h.x.user_lookups == lookups  # not looked up again

    await h.app.shutdown()


def test_backups(tmp_path):
    asyncio.run(_backups(tmp_path))


async def _backups(tmp_path):
    import dataclasses
    from raidbot.h_backup import LAST_BACKUP_KEY, backup_job

    h = Harness(tmp_path)
    tg, db = h.tg, h.db
    await h.start()
    chat_id = CHAT["id"]
    # Some data worth keeping: a member, a registration, a template and a welcome message.
    await h.send(ADMIN, "/addusers @alice")
    await h.send(ALICE, "gm")
    await h.register(ALICE, "alicex", wallet(1))
    db.save_template(chat_id, "default", "RAID {link}", None)
    db.set_group(chat_id, "welcome_html", "Hi {name}")

    # No owner set: /backup tells the person their ID so they can set it, and sends nothing.
    tg.clear()
    tg.files.clear()
    await h.dm(ADMIN, "/backup")
    assert any(f"BOT_OWNER_ID={ADMIN['id']}" in t for t in tg.texts()) and tg.of("sendDocument") == []
    await backup_job(h.ctx)
    assert tg.of("sendDocument") == []  # automatic backups are off too

    h.app.bot_data["cfg"] = dataclasses.replace(h.app.bot_data["cfg"], owner_id=ADMIN["id"])

    # Someone else can't get a backup.
    tg.clear()
    await h.dm(ALICE, "/backup")
    assert any("Only the bot's owner" in t for t in tg.texts()) and tg.of("sendDocument") == []
    # /backup in a group: the command is removed, nothing is posted there, and only the owner
    # gets the file, privately.
    await h.send(ALICE, "/backup")
    assert tg.of("sendDocument") == [] and _scheduled(db, h.last_id)
    tg.files.clear()
    await h.send(ADMIN, "/backup")
    assert _scheduled(db, h.last_id)
    docs = tg.of("sendDocument")
    assert len(docs) == 1 and int(docs[0]["chat_id"]) == ADMIN["id"]
    assert all(int(p["chat_id"]) != chat_id for p in tg.of("sendMessage") + docs)
    tg.clear()

    # The owner gets the database file privately, with a short summary.
    await h.dm(ADMIN, "/backup")
    docs = tg.of("sendDocument")
    assert len(docs) == 1 and int(docs[0]["chat_id"]) == ADMIN["id"]
    assert "Registered people: 1" in docs[0]["caption"] and "Templates: 1" in docs[0]["caption"]
    data = next(f for f in tg.files if isinstance(f, bytes) and f.startswith(b"SQLite format 3"))

    # It just ran, so the automatic one isn't due yet.
    tg.clear()
    await backup_job(h.ctx)
    assert tg.of("sendDocument") == []
    # Once a day has passed it is sent automatically, and only once.
    db.set_state(LAST_BACKUP_KEY, str(time.time() - 25 * 3600))
    await backup_job(h.ctx)
    await backup_job(h.ctx)
    docs = tg.of("sendDocument")
    assert len(docs) == 1 and "Automatic backup" in docs[0]["caption"]

    # If the owner can't be reached, it doesn't crash and waits an hour before trying again.
    db.set_state(LAST_BACKUP_KEY, "0")
    tg.blocked.add(ADMIN["id"])
    tg.clear()
    await backup_job(h.ctx)
    await backup_job(h.ctx)
    assert len(tg.of("sendDocument")) == 1  # one failed attempt, no retry straight away
    assert db.get_state(LAST_BACKUP_KEY) == "0"
    await h.app.shutdown()

    # Restoring: a bot started on the backup file has everything back.
    restored = tmp_path / "restored.db"
    restored.write_bytes(data)
    from raidbot.db import Database
    db2 = Database(str(restored))
    alice = db2.get_user(11)
    assert alice["x_handle"] == "AliceX" and alice["wallet"] == wallet(1)
    assert db2.get_template(chat_id, "default")["body_html"] == "RAID {link}"
    assert db2.get_group(chat_id)["welcome_html"] == "Hi {name}"
    assert any(m["user_id"] == 11 for m in db2.list_members(chat_id))
    db2.close()


def test_raidall_as_reply_and_without_templates(tmp_path):
    asyncio.run(_raidall_as_reply_and_without_templates(tmp_path))


async def _raidall_as_reply_and_without_templates(tmp_path):
    h = Harness(tmp_path)
    tg, db = h.tg, h.db
    await h.start()
    chat_id = CHAT["id"]
    await h.send(ADMIN, "/addusers @alice @bobby")
    await h.send(ALICE, "gm")
    await h.register(ALICE, "alicex", wallet(1))
    assert db.list_templates(chat_id) == []  # no template set in this group

    def raid_msg(text):
        return {"message_id": h.last_id, "date": int(time.time()), "chat": CHAT, "from": ADMIN, "text": text}

    def group_texts():
        return [p["text"] for p in tg.of("sendMessage") if int(p["chat_id"]) == chat_id]

    # The admin posts their own raid message, then replies to it with @raidall.
    link1 = "https://x.com/Burnt/status/1861234567890777777"
    await h.send(ADMIN, f"Raid this one fam, drop your best replies 👇 {link1}")
    own = raid_msg(f"Raid this one fam, drop your best replies 👇 {link1}")
    tg.clear()
    await h.send(ADMIN, "@raidall", reply_to=own)
    texts = group_texts()
    assert texts and all("RAID TIME" not in t for t in texts)  # only tags: no template posted
    assert any("@alice" in t for t in texts)
    raid = db.latest_raid(chat_id)
    assert raid["tweet_id"] == "1861234567890777777" and raid["message_id"] == own["message_id"]
    assert raid["status"] == "active"
    # The admin's own message is pinned with a notification.
    pins = tg.of("pinChatMessage")
    assert [int(p["message_id"]) for p in pins] == [own["message_id"]] and not pins[0].get("disable_notification")

    # It's tracked like any raid and shows up in /raidcsv.
    h.x.replies = [Reply("9101", "111", None, raid["started_at"] + 40)]
    await tracking_job(h.ctx)
    assert db.engagement_count(raid["id"]) == 1
    tg.files.clear()
    await h.send(ADMIN, "/raidcsv")
    csv_text = b"".join(f for f in tg.files if isinstance(f, bytes)).decode("utf-8-sig", "ignore")
    assert link1 in csv_text and "https://x.com/AliceX" in csv_text

    # @all as a reply still only tags: no raid.
    db.set_group(chat_id, "last_tag_at", 0)
    raids_before = len(db.list_raids(chat_id))
    await h.send(ADMIN, "Look at this https://x.com/Burnt/status/1861234567890888888")
    other = raid_msg("Look at this https://x.com/Burnt/status/1861234567890888888")
    tg.clear()
    await h.send(ADMIN, "@all", reply_to=other)
    assert group_texts() and tg.of("pinChatMessage") == []
    assert len(db.list_raids(chat_id)) == raids_before

    # No template and not a reply: the built-in raid message is posted and pinned.
    db.set_group(chat_id, "last_tag_at", 0)
    link2 = "https://x.com/Burnt/status/1861234567890999000"
    tg.clear()
    await h.send(ADMIN, f"@raidall {link2}")
    builtin = [t for t in group_texts() if "RAID TIME" in t]
    assert len(builtin) == 1 and link2 in builtin[0]
    assert "Go comment:" in builtin[0] and "like" not in builtin[0] and "repost" not in builtin[0]
    assert db.latest_raid(chat_id)["tweet_id"] == "1861234567890999000" and len(tg.of("pinChatMessage")) == 1

    # A template name that doesn't exist gets a private hint, and nothing starts.
    db.set_group(chat_id, "last_tag_at", 0)
    raids_before = len(db.list_raids(chat_id))
    tg.clear()
    await h.send(ADMIN, f"@raidall fun {link2}")
    hint = [p for p in tg.of("sendMessage") if "no template called fun" in p["text"]]
    assert len(hint) == 1 and int(hint[0]["chat_id"]) == ADMIN["id"]
    assert len(db.list_raids(chat_id)) == raids_before

    # The admin's own message with "@raidall" and the link in it: that message is the raid,
    # pinned as it is, and kept. No template is posted.
    db.set_group(chat_id, "last_tag_at", 0)
    link3 = "https://x.com/NeoSoulAI/status/1861234567890444000"
    tg.clear()
    await h.send(ADMIN, f"Big partnership news, go comment! @raidall {link3}")
    own_id = h.last_id
    raid = db.latest_raid(chat_id)
    assert raid["tweet_id"] == "1861234567890444000" and raid["message_id"] == own_id and raid["bot_message"] == 0
    assert [int(p["message_id"]) for p in tg.of("pinChatMessage")] == [own_id]
    assert not any("RAID TIME" in t for t in group_texts())
    assert db.find_scheduled(chat_id, own_id, "temp") is None  # their message stays
    # Words before "@raidall" count as their own message too.
    db.set_group(chat_id, "last_tag_at", 0)
    tg.clear()
    await h.send(ADMIN, f"@raidall {link3.replace('444000', '444001')} new collab, let's go")
    assert db.latest_raid(chat_id)["message_id"] == h.last_id and not any("RAID TIME" in t for t in group_texts())

    # With templates set, a plain reply (even with extra words) still uses the admin's message...
    db.save_template(chat_id, "default", "DEFAULT {link}", None)
    db.save_template(chat_id, "fun", "FUN {link}", None)
    link3 = "https://x.com/Burnt/status/1861234567890999111"
    await h.send(ADMIN, f"New one {link3}")
    own3 = raid_msg(f"New one {link3}")
    db.set_group(chat_id, "last_tag_at", 0)
    tg.clear()
    await h.send(ADMIN, "@raidall let's go fam", reply_to=own3)
    assert all("DEFAULT" not in t and "FUN" not in t for t in group_texts())
    assert db.latest_raid(chat_id)["message_id"] == own3["message_id"]
    # ...and "@raidall fun" as a reply posts the fun template with the replied link.
    db.set_group(chat_id, "last_tag_at", 0)
    tg.clear()
    await h.send(ADMIN, "@raidall fun", reply_to=own3)
    assert any(t == f"FUN {link3}" for t in group_texts())

    await h.app.shutdown()


def test_lock_notice_updates_live(tmp_path):
    asyncio.run(_lock_notice_updates_live(tmp_path))


async def _lock_notice_updates_live(tmp_path):
    h = Harness(tmp_path)
    tg, db = h.tg, h.db
    await h.start()
    chat_id = CHAT["id"]
    await h.send(ADMIN, "/addusers @alice @bobby")
    await h.send(ALICE, "gm")
    await h.register(ALICE, "alicex", wallet(1))
    await h.send(ADMIN, f"@raidall {POST}")
    raid = db.latest_raid(chat_id)

    tg.clear()
    await h.send(ADMIN, "/raidlock 3 30m")
    notice = next(p for p in tg.of("sendMessage") if "Chat locked" in p["text"])
    assert "Commented so far: <b>0 of 3</b>" in notice["text"] and "30 min" in notice["text"]
    assert "⬜" * 10 in notice["text"]
    notice_id = db.active_lock(chat_id)["message_id"]

    # A registered member comments: the same message is edited with the new count.
    # A spam reply is fetched with everything else, but never counted.
    h.x.replies = [Reply("9201", "111", None, raid["started_at"] + 30),
                   Reply("9202", "666", "spambot", raid["started_at"] + 31)]
    db.update_raid(raid["id"], last_checked_at=0)
    tg.clear()
    await tracking_job(h.ctx)
    assert db.engagement_count(raid["id"]) == 1
    edits = tg.of("editMessageText")
    assert len(edits) == 1 and int(edits[0]["message_id"]) == notice_id
    assert "Commented so far: <b>1 of 3</b>" in edits[0]["text"] and "🟩🟩🟩⬜" in edits[0]["text"]
    assert not any("Chat locked" in p.get("text", "") for p in tg.of("sendMessage"))  # no new message

    # Nothing changed: no edit, so Telegram isn't called for nothing.
    tg.clear()
    await housekeeping_job(h.ctx)
    assert tg.of("editMessageText") == []

    # As time passes, the time left is kept current.
    db.conn.execute("UPDATE locks SET ends_at = ? WHERE active = 1", (time.time() + 90,))
    db.conn.commit()
    await housekeeping_job(h.ctx)
    edits = tg.of("editMessageText")
    assert len(edits) == 1 and "2 min" in edits[0]["text"] and "1 of 3" in edits[0]["text"]

    # When the lock ends, the notice is removed as before.
    tg.clear()
    await h.send(ADMIN, "/raidunlock")
    assert notice_id in [int(p["message_id"]) for p in tg.of("deleteMessage")]
    await h.app.shutdown()


def test_whole_thread_fetched_once_and_late_credit(tmp_path):
    asyncio.run(_whole_thread_fetched_once_and_late_credit(tmp_path))


async def _whole_thread_fetched_once_and_late_credit(tmp_path):
    import types
    import raidbot.h_raid as h_raid
    from raidbot.xapi import XRateLimited
    h = Harness(tmp_path)
    db, x = h.db, h.x
    await h.start()
    chat_id = CHAT["id"]
    await h.send(ADMIN, "/addusers @alice @bobby")
    await h.send(ALICE, "gm")
    await h.send(BOB, "gm")
    await h.register(ALICE, "alicex", wallet(1))
    await h.send(ADMIN, f"@raidall {POST}")
    raid = db.latest_raid(chat_id)
    old = time.time() - 3600  # comments made before the first check

    # A clock for the raid checks that moves forward a minute per check, like the real one.
    offset = [0]
    real_time = time.time
    h_raid.time = types.SimpleNamespace(time=lambda: real_time() + offset[0])
    now = h_raid.time.time

    async def check():
        offset[0] += 60
        db.update_raid(raid["id"], last_checked_at=0)
        x.search_start, x.search_end, x.returned = [], [], 0
        await tracking_job(h.ctx)

    try:
        # First check: the whole thread (no start time). Everything is fetched and saved, spam too,
        # but only Alice (registered) is counted. Bob commented but hasn't registered yet.
        x.replies = [Reply("9001", "111", None, old), Reply("9500", "666", "spambot", old),
                     Reply("9100", "222", None, old)]
        await check()
        assert x.search_start == [None] and x.returned == 3
        assert abs(x.search_end[0] - (now() - 30)) < 2  # up to 30 seconds ago
        assert db.engagement_count(raid["id"]) == 1 and len(db.raid_replies(raid["id"])) == 3
        first_end = x.search_end[0]

        # Next minute: only the new window (plus 30 seconds of overlap) is asked for,
        # so the earlier replies aren't fetched (or billed) again.
        await check()
        assert x.search_start == [first_end - 30] and x.returned == 0

        # Bob registers: his earlier comment is counted from the saved replies, nothing fetched again.
        await h.register(BOB, "bobx", wallet(2))
        await check()
        assert x.returned == 0 and db.engagement_count(raid["id"]) == 2

        # A member whose X account ID wasn't known: counted as soon as the ID is found.
        db.upsert_user_profile(13, "newbie", "Newbie")
        db.upsert_member(chat_id, 13, "newbie", "Newbie")
        db.register_user(13, "newbie", "Newbie", "newbiex", None, wallet(3))
        x.replies.append(Reply("9600", "333", None, now() - 45))
        await check()
        assert x.returned == 1 and db.engagement_count(raid["id"]) == 2  # fetched, but no ID to match yet
        db.set_x_user_id(13, "333")
        await check()
        assert x.returned == 0 and db.engagement_count(raid["id"]) == 3  # matched from what was saved

        # A failed fetch doesn't move the window; the next check fetches the missed time once.
        before = db.get_raid(raid["id"])["searched_until"]
        real_search = x.thread_replies

        async def broken(*args, **kwargs):
            raise XRateLimited(now() + 60)

        x.thread_replies = broken
        x.replies.append(Reply("9700", "999", None, now() + 10))
        try:
            await check()
        finally:
            x.thread_replies = real_search
        assert db.get_raid(raid["id"])["searched_until"] == before
        h.app.bot_data["x_paused_until"] = 0
        await check()
        assert x.search_start == [before - 30] and x.returned == 1

        # A comment X only made searchable after its window was checked: the overlap still catches it.
        db.upsert_user_profile(14, "rando", "Rando")
        db.upsert_member(chat_id, 14, "rando", "Rando")
        db.register_user(14, "rando", "Rando", "randox", "444", wallet(4))
        last_end = db.get_raid(raid["id"])["searched_until"]
        x.replies.append(Reply("9800", "444", None, last_end - 10))  # made inside the last window, shown late
        await check()
        assert db.engagement_count(raid["id"]) == 4

        # The final check when the raid ends goes up to 20 seconds ago, and saved replies are cleared.
        offset[0] += 60
        x.search_end = []
        await h.send(ADMIN, "/endraid")
        assert x.search_end and abs(x.search_end[-1] - (now() - 20)) < 2
        assert db.get_raid(raid["id"])["status"] == "ended" and db.raid_replies(raid["id"]) == []
    finally:
        h_raid.time = time
    await h.app.shutdown()


def test_raid_updates_and_unlock_message(tmp_path):
    asyncio.run(_raid_updates_and_unlock_message(tmp_path))


async def _raid_updates_and_unlock_message(tmp_path):
    h = Harness(tmp_path)
    tg, db = h.tg, h.db
    await h.start()
    chat_id = CHAT["id"]
    await h.send(ADMIN, "/addusers @alice @bobby")
    await h.send(ALICE, "gm")
    await h.register(ALICE, "alicex", wallet(1))
    await h.send(ADMIN, f"@raidall {POST}")
    raid = db.latest_raid(chat_id)
    db.add_engagement(raid["id"], 11, "9001", "https://x.com/AliceX/status/9001", raid["started_at"] + 20)

    # Lock times out while the raid keeps going: "raid still ongoing", the lock length and time left.
    await h.send(ADMIN, "/raidlock 5 30m")
    # 31 minutes pass: move the lock's start and end back together.
    db.conn.execute("UPDATE locks SET started_at = started_at - 1860, ends_at = ends_at - 1860 WHERE active = 1")
    db.conn.commit()
    tg.clear()
    await housekeeping_job(h.ctx)
    msg = [t for t in tg.texts() if "CHAT UNLOCKED" in t]
    assert len(msg) == 1
    assert "RAID STILL ONGOING" in msg[0] and "1 of 1 registered members have commented so far" in msg[0]
    assert "⏱ The 30 min lock is over. Keep the comments coming, the raid runs for another 12h." in msg[0]
    assert "Fastest" not in msg[0] and "Missed" not in msg[0]

    def age(hours):
        """Pretend the raid started this many hours ago (it still lasts 12 hours)."""
        started = time.time() - hours * 3600
        db.conn.execute("UPDATE raids SET started_at = ?, ends_at = ? WHERE id = ?",
                        (started, started + 12 * 3600, raid["id"]))
        db.conn.commit()

    def updates():
        return [p for p in tg.of("sendMessage") if p["text"].startswith("🚨 <b>RAID STILL ONGOING</b>")]

    # Before 4 hours: nothing.
    age(3.9)
    tg.clear()
    await housekeeping_job(h.ctx)
    assert updates() == []

    unlock_id = db.lock_summaries_for_raid(raid["id"])[0]["summary_message_id"]
    assert unlock_id

    # At 4 hours: one update, as a reply to the raid's pinned message, with the link and count. No tags.
    # It also removes the earlier "Chat unlocked" message, so only one "still ongoing" message shows.
    age(4.01)
    tg.clear()
    await housekeeping_job(h.ctx)
    first = updates()
    assert len(first) == 1
    assert unlock_id in [int(p["message_id"]) for p in tg.of("deleteMessage")]
    assert db.lock_summaries_for_raid(raid["id"]) == []
    text = first[0]["text"]
    assert f"Raid #1 · 8h left" in text and POST in text
    assert "1 of 1 registered members have commented so far" in text
    assert text.endswith("Haven't commented yet? There's still time 👆") and "@" not in text.replace(POST, "")
    reply = first[0]["reply_parameters"]
    reply = json.loads(reply) if isinstance(reply, str) else reply
    assert reply["message_id"] == raid["message_id"]
    first_id = db.get_raid(raid["id"])["update_message_id"]
    assert first_id

    # Same 4-hour slot again: nothing new.
    tg.clear()
    await housekeeping_job(h.ctx)
    assert updates() == []

    # A lock that ends after the 4-hour update: its unlock message stays until the next update.
    await h.send(ADMIN, "/raidlock 5 30m")
    db.conn.execute("UPDATE locks SET started_at = started_at - 1860, ends_at = ends_at - 1860 WHERE active = 1")
    db.conn.commit()
    await housekeeping_job(h.ctx)
    second_unlock = db.lock_summaries_for_raid(raid["id"])[0]["summary_message_id"]

    # At 8 hours: a new update, and the 4-hour one and that unlock message are deleted.
    age(8.01)
    tg.clear()
    await housekeeping_job(h.ctx)
    assert second_unlock in [int(p["message_id"]) for p in tg.of("deleteMessage")]
    assert len(updates()) == 1 and "4h left" in updates()[0]["text"]
    assert first_id in [int(p["message_id"]) for p in tg.of("deleteMessage")]
    second_id = db.get_raid(raid["id"])["update_message_id"]

    # Near the end (11h59m): no update at 12 hours, the final summary covers it.
    age(11.98)
    tg.clear()
    await housekeeping_job(h.ctx)
    assert updates() == []

    # The raid ends: the final summary has the full details and removes the last update.
    age(12.01)
    tg.clear()
    await housekeeping_job(h.ctx)
    final = [t for t in tg.texts() if "Raid #1 is over" in t]
    assert len(final) == 1 and "Fastest" in final[0]
    assert second_id in [int(p["message_id"]) for p in tg.of("deleteMessage")]
    assert db.get_raid(raid["id"])["update_message_id"] is None
    await h.app.shutdown()


def test_ongoing_messages_update_live(tmp_path):
    asyncio.run(_ongoing_messages_update_live(tmp_path))


async def _ongoing_messages_update_live(tmp_path):
    h = Harness(tmp_path)
    tg, db = h.tg, h.db
    await h.start()
    chat_id = CHAT["id"]
    await h.send(ADMIN, "/addusers @alice @bobby")
    await h.send(ALICE, "gm")
    await h.register(ALICE, "alicex", wallet(1))
    await h.register(BOB, "bobx", wallet(2))
    await h.send(ADMIN, f"@raidall {POST}")
    raid = db.latest_raid(chat_id)

    # Alice's comment opens the lock: "CHAT UNLOCKED / RAID STILL ONGOING" with 1 of 2.
    await h.send(ADMIN, "/raidlock 1 30m")
    h.x.replies = [Reply("9301", "111", None, raid["started_at"] + 30)]
    db.update_raid(raid["id"], last_checked_at=0)
    tg.clear()
    await tracking_job(h.ctx)
    unlock = next(p for p in tg.of("sendMessage") if "CHAT UNLOCKED" in p["text"])
    assert "1 of 2 registered members have commented so far" in unlock["text"]
    unlock_id = db.lock_summaries_for_raid(raid["id"])[0]["summary_message_id"]

    # Nothing changed: no edit.
    tg.clear()
    await housekeeping_job(h.ctx)
    assert tg.of("editMessageText") == []

    # Bob comments: the same message is edited with the new count, and the reason stays.
    # (A minute passes: the next check's window starts a little earlier.)
    h.x.replies.append(Reply("9302", "222", None, time.time() - 60))
    db.update_raid(raid["id"], last_checked_at=0, searched_until=int(time.time()) - 90)
    tg.clear()
    await tracking_job(h.ctx)
    edits = tg.of("editMessageText")
    assert len(edits) == 1 and int(edits[0]["message_id"]) == unlock_id
    assert "2 of 2 registered members have commented so far" in edits[0]["text"]
    assert "🎯 Target hit: 1 member commented!" in edits[0]["text"]
    assert not any("CHAT UNLOCKED" in t for t in tg.texts())  # no new message

    # Time passes: the time left is kept current too.
    db.conn.execute("UPDATE raids SET ends_at = ? WHERE id = ?", (time.time() + 3 * 3600 + 90, raid["id"]))
    db.conn.commit()
    tg.clear()
    await housekeeping_job(h.ctx)
    edits = tg.of("editMessageText")
    assert len(edits) == 1 and "the raid runs for another 3h 2m" in edits[0]["text"]

    # The 4-hour update replaces it and is itself kept current until the next one.
    started = time.time() - 4.01 * 3600
    db.conn.execute("UPDATE raids SET started_at = ?, ends_at = ? WHERE id = ?",
                    (started, started + 12 * 3600, raid["id"]))
    db.conn.commit()
    tg.clear()
    await housekeeping_job(h.ctx)
    assert unlock_id in [int(p["message_id"]) for p in tg.of("deleteMessage")]
    assert tg.of("editMessageText") == []  # just posted, nothing to change yet
    update_id = db.get_raid(raid["id"])["update_message_id"]
    db.conn.execute("UPDATE raids SET ends_at = ends_at - 600 WHERE id = ?", (raid["id"],))
    db.conn.commit()
    tg.clear()
    await housekeeping_job(h.ctx)
    edits = tg.of("editMessageText")
    assert len(edits) == 1 and int(edits[0]["message_id"]) == update_id
    assert "Raid #1 · 7h 50m left" in edits[0]["text"] and "2 of 2 registered" in edits[0]["text"]

    # Someone deleted the update by hand: it's forgotten, not retried every minute.
    tg.fail_edit = True
    db.conn.execute("UPDATE raids SET ends_at = ends_at - 600 WHERE id = ?", (raid["id"],))
    db.conn.commit()
    await housekeeping_job(h.ctx)
    assert db.get_raid(raid["id"])["update_message_id"] is None
    tg.fail_edit = False

    # After the raid ends nothing is edited any more.
    await h.send(ADMIN, "/endraid")
    tg.clear()
    await housekeeping_job(h.ctx)
    assert tg.of("editMessageText") == []
    await h.app.shutdown()


def test_raid_updates_catch_up_once_and_can_be_off(tmp_path):
    asyncio.run(_raid_updates_catch_up_once_and_can_be_off(tmp_path))


async def _raid_updates_catch_up_once_and_can_be_off(tmp_path):
    import dataclasses
    h = Harness(tmp_path)
    tg, db = h.tg, h.db
    await h.start()
    await h.send(ADMIN, "/addusers @alice")
    await h.send(ADMIN, f"@raidall {POST}")
    raid = db.latest_raid(CHAT["id"])
    started = time.time() - 9 * 3600  # the bot was offline through the 4h and 8h marks
    db.conn.execute("UPDATE raids SET started_at = ?, ends_at = ? WHERE id = ?", (started, started + 12 * 3600, raid["id"]))
    db.conn.commit()
    tg.clear()
    await housekeeping_job(h.ctx)
    await housekeeping_job(h.ctx)
    assert sum(p["text"].startswith("🚨 <b>RAID STILL ONGOING</b>") for p in tg.of("sendMessage")) == 1  # just one
    assert db.get_raid(raid["id"])["updates_sent"] == 2

    # RAID_UPDATE_HOURS=0 turns the updates off.
    h.app.bot_data["cfg"] = dataclasses.replace(h.app.bot_data["cfg"], raid_update_interval=0)
    db.update_raid(raid["id"], updates_sent=0)
    tg.clear()
    await housekeeping_job(h.ctx)
    assert not any(p["text"].startswith("🚨 <b>RAID STILL ONGOING</b>") for p in tg.of("sendMessage"))
    await h.app.shutdown()


def test_raid_update_edge_cases(tmp_path):
    asyncio.run(_raid_update_edge_cases(tmp_path))


async def _raid_update_edge_cases(tmp_path):
    from raidbot.h_raid import post_raid_update
    h = Harness(tmp_path)
    tg, db = h.tg, h.db
    await h.start()
    chat_id = CHAT["id"]
    await h.send(ADMIN, "/addusers @alice")

    def age(raid_id, hours):
        started = time.time() - hours * 3600
        db.conn.execute("UPDATE raids SET started_at = ?, ends_at = ? WHERE id = ?",
                        (started, started + 12 * 3600, raid_id))
        db.conn.commit()

    def updates():
        return [p for p in tg.of("sendMessage") if p["text"].startswith("🚨 <b>RAID STILL ONGOING</b>")]

    # A raid on a member's own message: updates are NOT replies to it (that would notify them each time).
    link = "https://x.com/Burnt/status/1861234567890444444"
    await h.send(ALICE, f"look {link}")
    alices = {"message_id": h.last_id, "date": int(time.time()), "chat": CHAT, "from": ALICE, "text": f"look {link}"}
    await h.send(ADMIN, "@raidall", reply_to=alices)
    raid = db.latest_raid(chat_id)
    assert raid["bot_message"] == 0
    age(raid["id"], 4.01)
    tg.clear()
    await housekeeping_job(h.ctx)
    assert len(updates()) == 1 and "reply_parameters" not in updates()[0]

    # An update for a raid that has just ended is not posted.
    stale = db.get_raid(raid["id"])
    db.update_raid(raid["id"], updates_sent=0)
    db.finish_raid(raid["id"], "test")
    tg.clear()
    await post_raid_update(h.ctx, stale, stale["started_at"] + 8.01 * 3600)
    assert updates() == []

    # If the final summary can't be posted, the "still ongoing" messages still come down.
    db.set_group(chat_id, "last_tag_at", 0)
    await h.send(ADMIN, "@raidall https://x.com/Burnt/status/1861234567890555000")
    raid2 = db.latest_raid(chat_id)
    assert raid2["bot_message"] == 1
    age(raid2["id"], 4.01)
    await housekeeping_job(h.ctx)
    update_id = db.get_raid(raid2["id"])["update_message_id"]
    assert update_id
    tg.blocked.add(chat_id)  # sending to the group fails
    tg.clear()
    try:
        await h.send(ADMIN, "/endraid")
    finally:
        tg.blocked.discard(chat_id)
    assert db.get_raid(raid2["id"])["status"] == "ended"
    assert update_id in [int(p["message_id"]) for p in tg.of("deleteMessage")]
    await h.app.shutdown()


def test_unlock_wording_edge_cases(tmp_path):
    from raidbot import core
    from raidbot.db import Database
    db = Database(str(tmp_path / "w.db"))
    db.ensure_group(-1, "T")
    raid = db.create_raid(-1, "5", "https://x.com/p/status/5", 1, 3600, 1)
    now = time.time()
    lock = {"target": 1, "started_at": now - 600, "ends_at": now}
    assert "Target hit: 1 member commented!" in core.unlock_ongoing_html(db, raid, lock, "target reached", now, True)
    late = raid["ends_at"] - 30
    text = core.unlock_ongoing_html(db, raid, lock, "unlocked by an admin", late, True)
    assert "Unlocked by an admin. The raid ends in under a minute." in text and "another under" not in text
    db.close()


def test_busy_thread_never_loses_replies(tmp_path):
    asyncio.run(_busy_thread_never_loses_replies(tmp_path))


async def _busy_thread_never_loses_replies(tmp_path):
    """X returns at most a page limit of replies per fetch, newest first. A window with more than
    that is finished on later fetches (oldest part first), so no comment is ever skipped."""
    import types
    import raidbot.h_raid as h_raid
    h = Harness(tmp_path)
    db, x = h.db, h.x
    await h.start()
    chat_id = CHAT["id"]
    await h.send(ADMIN, f"@raidall {POST}")
    raid = db.latest_raid(chat_id)
    # 20 registered members, each with one comment spread over the last hour.
    for i in range(20):
        uid = 100 + i
        db.upsert_user_profile(uid, f"m{i}", f"M{i}")
        db.upsert_member(chat_id, uid, f"m{i}", f"M{i}")
        db.register_user(uid, f"m{i}", f"M{i}", f"mx{i}", str(5000 + i), wallet(10 + i))
    base = int(time.time()) - 3600  # X's times are whole seconds
    x.replies = [Reply(str(7000 + i), str(5000 + i), None, base + i * 60) for i in range(20)]
    x.cap, x.honor_end = 3, True  # only 3 replies per fetch, like a page limit

    offset = [0]
    real_time = time.time
    h_raid.time = types.SimpleNamespace(time=lambda: real_time() + offset[0])
    try:
        checks = 0
        while db.engagement_count(raid["id"]) < 20 and checks < 10:
            offset[0] += 60
            db.update_raid(raid["id"], last_checked_at=0)
            await tracking_job(h.ctx)
            checks += 1
        # A few fetches per check, 3 replies each (each fetch re-reads the oldest second, in case
        # several replies share it): all 20 arrive within a few checks and none is skipped.
        assert db.engagement_count(raid["id"]) == 20 and checks <= 5
        assert len(db.raid_replies(raid["id"])) == 20
        after = db.get_raid(raid["id"])
        assert after["gap_end"] is None and after["searched_until"] is not None  # caught up

        # New comments after catching up are fetched normally.
        x.replies.append(Reply("7999", "5000", None, h_raid.time.time() - 40))
        offset[0] += 60
        db.update_raid(raid["id"], last_checked_at=0)
        await tracking_job(h.ctx)
        assert "7999" in [r["tweet_id"] for r in db.raid_replies(raid["id"])]
    finally:
        h_raid.time = time
    await h.app.shutdown()


def test_final_check_failure_still_credits_and_same_second_overflow(tmp_path):
    asyncio.run(_final_check_failure_still_credits(tmp_path))


async def _final_check_failure_still_credits(tmp_path):
    from raidbot.xapi import XRateLimited
    h = Harness(tmp_path)
    db, x = h.db, h.x
    await h.start()
    chat_id = CHAT["id"]
    await h.send(ADMIN, f"@raidall {POST}")
    raid = db.latest_raid(chat_id)
    for i in range(6):
        uid = 200 + i
        db.upsert_user_profile(uid, f"f{i}", f"F{i}")
        db.upsert_member(chat_id, uid, f"f{i}", f"F{i}")
        db.register_user(uid, f"f{i}", f"F{i}", f"fx{i}", str(6000 + i), wallet(30 + i))
    base = int(time.time()) - 3600
    x.replies = [Reply(str(8000 + i), str(6000 + i), None, base + i * 60) for i in range(6)]
    x.cap, x.honor_end = 3, True

    # The final check (at /endraid) gets the newest 3, then X fails on the next fetch.
    real = x.thread_replies
    calls = []

    async def fails_second_time(*args, **kwargs):
        calls.append(1)
        if len(calls) == 2:
            raise XRateLimited(time.time() + 60)
        return await real(*args, **kwargs)

    x.thread_replies = fails_second_time
    try:
        await h.send(ADMIN, "/endraid")
    finally:
        x.thread_replies = real
    # The 3 replies fetched before the failure were credited, not thrown away with the saved replies.
    assert db.get_raid(raid["id"])["status"] == "ended"
    assert db.engagement_count(raid["id"]) == 3 and db.raid_replies(raid["id"]) == []

    # More replies in one second than X returns at once: only that second's extras are skipped,
    # older replies are still fetched.
    db.set_group(chat_id, "last_tag_at", 0)
    await h.send(ADMIN, "@raidall https://x.com/Burnt/status/1861234567890666666")
    raid2 = db.latest_raid(chat_id)
    same = base + 1000
    x.replies = [Reply(str(8100 + i), str(6000 + i), None, same) for i in range(5)] + \
                [Reply("8199", "6005", None, base)]
    db.update_raid(raid2["id"], last_checked_at=0)
    for _ in range(3):
        db.update_raid(raid2["id"], last_checked_at=0)
        await tracking_job(h.ctx)
    ids = {r["tweet_id"] for r in db.raid_replies(raid2["id"])}
    assert "8199" in ids and len(ids) >= 4  # the older reply arrived; at most 2 same-second extras skipped
    await h.app.shutdown()


def test_leaderboard_summary_csv_and_reset(tmp_path):
    asyncio.run(_leaderboard_summary_csv_and_reset(tmp_path))


async def _leaderboard_summary_csv_and_reset(tmp_path):
    import csv
    import io
    from raidbot.h_reports import weekly_job

    h = Harness(tmp_path)
    tg, db = h.tg, h.db
    await h.start()
    chat_id = CHAT["id"]
    admin_dm = {"id": ADMIN["id"], "type": "private", "first_name": "Admin"}
    await h.send(ADMIN, "/addusers @alice @bobby")
    await h.send(ALICE, "gm")
    await h.register(ALICE, "alicex", wallet(1))
    for n in range(2):  # two raids in a row for Alice, both within 10 minutes
        db.set_group(chat_id, "last_tag_at", 0)
        await h.send(ADMIN, f"@raidall https://x.com/someone/status/{1861234567890000000 + n}")
        raid = db.latest_raid(chat_id)
        db.add_engagement(raid["id"], 11, f"r{n}", "u", raid["started_at"] + 30)
        await h.send(ADMIN, "/endraid")

    # /leaderboard: 2 raids + 2 fast + 1 for two in a row = 5.
    tg.clear()
    await h.send(ALICE, "/leaderboard")
    board = tg.texts()[-1]
    assert "All raids so far · 2 raids" in board and "1. alice: 5 pts, 2 raids, streak 2" in board

    # /raidcsv summary: sent privately, everyone in the group listed.
    tg.clear()
    tg.files.clear()
    await h.send(ADMIN, "/raidcsv summary")
    docs = tg.of("sendDocument")
    assert len(docs) == 1 and int(docs[0]["chat_id"]) == ADMIN["id"]
    rows = list(csv.reader(io.StringIO(tg.files[-1].decode("utf-8-sig"))))
    names = [r[1] for r in rows[5:]]
    assert names[0] == "alice" and rows[5][5] == "5" and "bobby" in names

    # A non-admin can't reset, and nothing is reset until the admin confirms.
    tg.clear()
    await h.send(ALICE, "/resetleaderboard")
    assert not any("Reset the leaderboard" in t for t in tg.texts())
    await h.send(ADMIN, "/resetleaderboard")
    ask = next(p for p in tg.of("sendMessage") if "Reset the leaderboard?" in p["text"])
    assert int(ask["chat_id"]) == ADMIN["id"]  # asked privately
    assert db.get_group(chat_id)["lb_reset_at"] == 0
    await h.press(ADMIN, "lbreset:no", admin_dm)
    assert db.get_group(chat_id)["lb_reset_at"] == 0
    await h.press(ALICE, f"lbreset:{chat_id}", {"id": 11, "type": "private", "first_name": "Alice"})
    assert db.get_group(chat_id)["lb_reset_at"] == 0

    # Confirmed: the admin gets the final standings, then everyone starts from zero.
    tg.clear()
    tg.files.clear()
    await h.press(ADMIN, f"lbreset:{chat_id}", admin_dm)
    assert db.get_group(chat_id)["lb_reset_at"] > 0
    assert any("Leaderboard reset" in p.get("text", "") for p in tg.of("editMessageText"))
    assert len(tg.of("sendDocument")) == 1 and "alice" in tg.files[-1].decode("utf-8-sig")
    tg.clear()
    await h.send(ALICE, "/leaderboard")
    assert "0 raids" in tg.texts()[-1] and "No raid comments yet." in tg.texts()[-1]
    # Past raids are still in the full report.
    tg.clear()
    tg.files.clear()
    await h.send(ADMIN, "/raidcsv all")
    assert tg.files and tg.files[-1].decode("utf-8-sig").count("raid_no") == 2

    # A new raid after the reset counts. The Monday post shows the standings since the reset,
    # and admins get the full summary CSV.
    db.set_group(chat_id, "last_tag_at", 0)
    await h.send(ADMIN, "@raidall https://x.com/someone/status/1861234567890009999")
    raid = db.latest_raid(chat_id)
    db.add_engagement(raid["id"], 11, "r3", "u", raid["started_at"] + 900)
    db.set_group(chat_id, "last_lb_week", "2000-01-01")
    tg.clear()
    tg.files.clear()
    await weekly_job(h.ctx)
    post = next(t for t in tg.texts() if "Weekly leaderboard" in t)
    assert "Since " in post and "1 raid" in post and "1. alice: 1 pt, 1 raid, streak 1" in post
    assert len(tg.of("sendDocument")) == 1 and "telegram_username" in tg.files[-1].decode("utf-8-sig")

    # /resetleaderboard 2: count from raid #2 (say raid #1 was a test). Raids 2 and 3 count again.
    tg.clear()
    await h.send(ADMIN, "/resetleaderboard 99")
    assert any("There's no raid #99" in t for t in tg.texts())
    await h.send(ADMIN, "/resetleaderboard 2")
    ask = next(p for p in tg.of("sendMessage") if "Count the leaderboard from raid #2?" in p["text"])
    assert "Raid #1 stops counting" in ask["text"]
    await h.press(ADMIN, f"lbreset:{chat_id}:2", admin_dm)
    assert db.get_group(chat_id)["lb_reset_at"] == db.get_raid_by_no(chat_id, 2)["started_at"]
    tg.clear()
    await h.send(ALICE, "/leaderboard")
    assert "2 raids" in tg.texts()[-1] and "1. alice: 4 pts, 2 raids, streak 2" in tg.texts()[-1]
    await h.app.shutdown()


@pytest.mark.parametrize("video_ok", [True, False])
def test_raffle_live_draw(tmp_path, monkeypatch, video_ok):
    asyncio.run(_raffle_live_draw(tmp_path, monkeypatch, video_ok))


async def _raffle_live_draw(tmp_path, monkeypatch, video_ok):
    import csv
    import io
    import raidbot.drand
    import raidbot.h_raffle as hr
    from raidbot import raffle

    import raidbot.wheel
    monkeypatch.setattr(hr, "PLAY_WAIT", 0)
    monkeypatch.setattr(hr, "PLAY_EXTRA", 0)
    monkeypatch.setattr(hr, "GAP_SECONDS", 0)
    made, joined = [], []

    # The real video and GIF drawing are tested on their own; fakes keep this test quick.
    def fake_clip(spin):
        made.append(spin)
        if not video_ok:
            raise raidbot.wheel.VideoError("no encoder")
        return b"\x00\x00\x00\x18ftypmp42 clip%d" % len(made), b"\x89PNG still", 7.4
    monkeypatch.setattr(raidbot.wheel, "spin_clip", fake_clip)
    monkeypatch.setattr(raidbot.wheel, "card_clip", lambda img, ms: (b"\x00\x00\x00\x18ftypmp42 card", ms / 1000))

    def fake_join(clips):
        joined.append(clips)
        return b"\x00\x00\x00\x18ftypmp42 whole draw"
    monkeypatch.setattr(raidbot.wheel, "join_clips", fake_join)

    def fake_gif(owners, names, colors, win_ticket, title, rng):
        return b"GIF89a fake", b"\x89PNG fake"
    monkeypatch.setattr(raidbot.wheel, "render_spin", fake_gif)
    monkeypatch.setattr(raidbot.drand, "future_round", lambda now=None, ahead=15: 4242)
    monkeypatch.setattr(raidbot.drand, "round_time", lambda rnd: time.time() + 30)  # still to come
    rand = "11d72c889284f7095bcd36402c007d5f0eb0bc5a4b68de464a467dd7c978d64a"
    asked = []

    async def fake_fetch(rnd, wait_up_to=90):
        asked.append(rnd)
        return rand
    monkeypatch.setattr(raidbot.drand, "fetch_round", fake_fetch)

    h = Harness(tmp_path)
    tg, db = h.tg, h.db
    await h.start()
    chat_id = CHAT["id"]
    admin_dm = {"id": ADMIN["id"], "type": "private", "first_name": "Admin"}
    await h.send(ADMIN, "/addusers @alice @bobby")
    await h.send(ALICE, "gm")
    await h.send(BOB, "gm")
    await h.register(ALICE, "alicex", wallet(1))
    await h.register(BOB, "bobx", wallet(2))
    db.conn.execute("UPDATE users SET registered_at = ?", (time.time() - 30 * 86400,))  # before the round
    db.conn.execute("UPDATE members SET added_at = ?", (time.time() - 30 * 86400,))  # in the group as long
    db.conn.commit()

    # Not ready: no raids yet. The admin is told privately why.
    tg.clear()
    await h.send(ADMIN, "/raffle 60")
    assert any("Not yet: 0 of 7 raids have finished" in t for t in tg.texts())

    # 7 raids over 8 days. Alice joins all of them, Bob 5 (the minimum is 5 of 7).
    raids = []
    for n in range(7):
        db.set_group(chat_id, "last_tag_at", 0)
        await h.send(ADMIN, f"@raidall https://x.com/someone/status/{1861234567890000000 + n}")
        raid = db.latest_raid(chat_id)
        started = time.time() - 8 * 86400 + n * 86400
        db.conn.execute("UPDATE raids SET started_at = ?, ends_at = ? WHERE id = ?",
                        (started, started + 3600, raid["id"]))
        db.conn.commit()
        raids.append(db.get_raid(raid["id"]))
        db.add_engagement(raid["id"], 11, f"a{n}", "u", started + 60)
        if n < 5:
            db.add_engagement(raid["id"], 12, f"b{n}", "u", started + 3000)
        if n < 6:
            await h.send(ADMIN, "/endraid")

    # Only finished raids count: with raid #7 still running there are only 6.
    tg.clear()
    await h.send(ADMIN, "/raffle 60")
    assert any("Not yet: 6 of 7 raids have finished" in t for t in tg.texts())
    await h.send(ADMIN, "/endraid")

    # Mondays from 1:30 PM UTC, admins are reminded once that the raffle is due.
    monkeypatch.setattr(hr, "reminder_due", lambda now: False)
    tg.clear()
    await hr.raffle_reminder_job(h.ctx)
    assert tg.of("sendMessage") == []  # not Monday 1:30 PM yet
    monkeypatch.setattr(hr, "reminder_due", lambda now: True)
    await hr.raffle_reminder_job(h.ctx)
    note = [p for p in tg.of("sendMessage") if "raffle is due at 2 PM UTC" in p["text"]]
    assert len(note) == 1 and int(note[0]["chat_id"]) == ADMIN["id"] and "7 raids finished" in note[0]["text"]
    tg.clear()
    await hr.raffle_reminder_job(h.ctx)
    assert tg.of("sendMessage") == []  # once a week

    # The leaderboard says the raffle is coming.
    tg.clear()
    await h.send(ALICE, "/leaderboard")
    assert "7 raids done this round: the raffle is on Monday at 2 PM UTC" in tg.texts()[-1]

    # /rafflerules: for everyone, says 70%. It stays in the chat until someone asks again;
    # then the older copy is removed, so there's only ever one.
    tg.clear()
    await h.send(ALICE, "/rafflerules")
    rules = tg.of("sendMessage")[-1]
    assert int(rules["chat_id"]) == chat_id and "RAFFLE RULES" in rules["text"]
    assert "Comment on at least 70% of the round's raids" in rules["text"] and "Mondays at 2 PM UTC" in rules["text"]
    assert "that ticket comes off" in rules["text"]
    assert "Ambassadors are not eligible for the raffle" in rules["text"]
    first_rules = int(db.get_state(f"rules_message:{chat_id}"))
    assert not any(d["message_id"] == first_rules for d in db.due_deletes(time.time() + 10 ** 9))  # no timer
    tg.clear()
    await h.send(BOB, "/rafflerules")
    assert first_rules in [int(p["message_id"]) for p in tg.of("deleteMessage")]
    assert int(db.get_state(f"rules_message:{chat_id}")) != first_rules
    tg.clear()
    await h.dm(ALICE, "/rafflerules")
    assert "RAFFLE RULES" in tg.texts()[-1]

    # Ambassadors: Bob is made one, then taken off again.
    tg.clear()
    await h.send(ADMIN, "/ambassador @bobby @nobody_here")
    reply = tg.texts()[-1]
    assert "Ambassadors added: bobby" in reply and "@nobody_here: I haven't seen them here yet" in reply
    assert db.premarks(chat_id, "ambassador") == ["nobody_here"]  # marked when they join
    assert db.ambassadors(chat_id) == {12}
    await h.send(ADMIN, "/ambassador remove @bobby")
    assert db.ambassadors(chat_id) == set()

    # Bad amounts get a clear answer.
    tg.clear()
    await h.send(ADMIN, "/raffle 62")
    assert any("doesn't split into $5 tickets" in t for t in tg.texts())

    # /raffle 60: the admin sees privately who's in before anything is posted in the group.
    tg.clear()
    await h.send(ADMIN, "/raffle 60")
    ask = next(p for p in tg.of("sendMessage") if "<b>Raffle: $60</b>" in p["text"])
    assert int(ask["chat_id"]) == ADMIN["id"]
    assert "12 prizes of $5, max 3 wins ($15) per person" in ask["text"]
    assert "joined at least 4 of them (70%)" in ask["text"]
    # Alice: 7 raids + 7 fast + 3 streak = 17 tickets. Bob: 5 raids + 2 streak = 7.
    assert "1. alice: 17 tickets (7 of 7 raids)" in ask["text"] and "2. bobby: 7 tickets (5 of 7 raids)" in ask["text"]
    assert "Only 6 prizes can be won" in ask["text"] and "$30 would be left over" in ask["text"]
    assert not any(int(p["chat_id"]) == chat_id for p in tg.of("sendMessage"))

    # Internal limit: had Alice won 2 prizes in the last raffle, she could win only 1 now. Only the
    # admin's preview says so.
    db.save_raffle(chat_id=chat_id, drawn_at=1, round_since=0, raids=7, total=10, price=5, max_wins=3,
                   drand_round=1, randomness="ab", entries_json="[]", winners_json="[[1, 11], [2, 11]]")
    tg.clear()
    await h.send(ADMIN, "/raffle 60")
    ask = next(p for p in tg.of("sendMessage") if "<b>Raffle: $60</b>" in p["text"])
    assert int(ask["chat_id"]) == ADMIN["id"]
    assert "Max 1 win this time" in ask["text"] and "• alice (won 2)" in ask["text"]
    assert "Only 4 prizes can be won" in ask["text"]
    assert not any(int(p["chat_id"]) == chat_id for p in tg.of("sendMessage"))
    db.conn.execute("DELETE FROM raffles")
    db.conn.commit()

    # Only an admin can start it.
    await h.press(ALICE, f"raffle:go:{chat_id}:60:5:3", {"id": 11, "type": "private", "first_name": "Alice"})
    assert db.raffles(chat_id) == []

    # Started: the entry list and drand round go out first, then one spin per prize.
    tg.clear()
    tg.files.clear()
    await h.press(ADMIN, f"raffle:go:{chat_id}:60:5:3", admin_dm)
    group_msgs = [p["text"] for p in tg.of("sendMessage") if int(p["chat_id"]) == chat_id]
    intro = group_msgs[0]
    assert "RAFFLE TIME" in intro and "drand round #4242" in intro and "24 tickets" in intro
    # The group is told the rules' 75%, never the real (lower) minimum.
    assert "joined enough of this round's 7 raids" in intro and "/rafflerules" in intro
    assert "4 of" not in intro and "65%" not in intro
    assert asked == [4242]
    # Only 6 prizes can be won (3 each). The first wheel has all 24 tickets, and each win takes one off.
    assert len(made) == 6
    assert len(made[0].owners) == 24 and made[0].title.endswith("Prize 1 of 6")
    assert all(len(b.owners) < len(a.owners) for a, b in zip(made, made[1:]))

    # Live: one spin per message, each swapped for a still of its result once it has played.
    spins = tg.of("sendAnimation")
    swaps = tg.of("editMessageMedia")
    assert len(spins) == 6 and len(swaps) == 6
    first = swaps[0]["media"]
    first = json.loads(first) if isinstance(first, str) else first
    assert "Prize 1 of 6" in first["caption"] and "tickets out of 24" in first["caption"]
    spin_ids = [int(p["message_id"]) for p in swaps]
    deleted = [int(p["message_id"]) for p in tg.of("deleteMessage")]
    if video_ok:
        # Then all spins in one video (opening card, the 6 clips in order, winners card),
        # and only after it's posted are the separate spin messages removed.
        assert len(joined) == 1 and len(joined[0]) == 8 and joined[0][1].endswith(b"clip1")
        assert sum(1 for f in tg.files if bytes(f[4:8]) == b"ftyp") >= 7  # 6 live clips + the whole draw
        assert len(tg.of("sendVideo")) == 1
        assert any("Putting all the spins into one video" in t for t in group_msgs)
        assert all(i in deleted for i in spin_ids)
    else:
        # No video on this machine: the spins are GIFs, there's no replay video, and they stay.
        assert sum(1 for f in tg.files if bytes(f[:6]) == b"GIF89a") == 6
        assert joined == [] and tg.of("sendVideo") == []
        assert not any(i in deleted for i in spin_ids)
    # Last, the winners card with the results.
    card = tg.of("sendPhoto")[-1]
    assert int(card["chat_id"]) == chat_id
    results = card["caption"]
    assert "RAFFLE RESULTS" in results
    # Winners are tagged, so they get a notification.
    assert "@alice: 3 wins = $15 (17 tickets)" in results and "@bobby: 3 wins = $15 (7 tickets)" in results
    assert "$30 wasn't won" in results and "drand round #4242" in results

    # Saved for checking later, and a new round has started.
    saved = db.raffles(chat_id)
    assert len(saved) == 1 and saved[0]["randomness"] == rand and saved[0]["drand_round"] == 4242
    assert json.loads(saved[0]["entries_json"]) == [[11, 17, "alice"], [12, 7, "bobby"]]
    assert saved[0]["results_sent_at"]  # posted, so it won't be posted again after a restart
    assert db.get_group(chat_id)["lb_reset_at"] > 0
    assert raffle.round_status(db, chat_id).raids == 0

    # The admin gets the winners (what to pay and where) and the round's final leaderboard.
    docs = tg.of("sendDocument")
    assert len(docs) == 2 and all(int(d["chat_id"]) == ADMIN["id"] for d in docs)
    winners = list(csv.reader(io.StringIO(bytes(tg.files[-2]).decode("utf-8-sig"))))
    assert winners[0] == hr.WINNERS_CSV_HEADER
    assert winners[1] == ["alice", "https://x.com/AliceX", wallet(1), "3", "15", "17", ""]
    assert winners[2][0] == "bobby" and winners[2][4] == "15"

    # The next /raffle has to wait for a new round.
    tg.clear()
    await h.send(ADMIN, "/raffle 60")
    assert any("Not yet: 0 of 7 raids have finished" in t for t in tg.texts())

    # Raids from before the raffle can't be brought back with /resetleaderboard N.
    tg.clear()
    await h.send(ADMIN, "/resetleaderboard 3")
    assert any("from before the last raffle" in t for t in tg.texts())
    assert not any("Count the leaderboard from raid #3?" in t for t in tg.texts())

    # If the bot had restarted mid-draw, the results would be posted when it's back, exactly the same.
    db.conn.execute("UPDATE raffles SET results_sent_at = NULL")
    db.conn.commit()
    tg.clear()
    tg.files.clear()
    await hr.finish_interrupted_raffles(h.ctx)
    card = tg.of("sendPhoto")[-1]
    assert "cut short" in card["caption"] and "@alice: 3 wins = $15 (17 tickets)" in card["caption"]
    assert len(tg.of("sendDocument")) == 1 and int(tg.of("sendDocument")[0]["chat_id"]) == ADMIN["id"]
    tg.clear()
    await hr.finish_interrupted_raffles(h.ctx)
    assert tg.of("sendPhoto") == []  # only once
    await h.app.shutdown()


def test_inactive_members(tmp_path):
    asyncio.run(_inactive_members(tmp_path))


async def _inactive_members(tmp_path):
    h = Harness(tmp_path)
    tg, db = h.tg, h.db
    await h.start()
    chat_id = CHAT["id"]
    dave = {"id": 15, "is_bot": False, "first_name": "Dave", "username": "dave_amb"}
    newbie = {"id": 16, "is_bot": False, "first_name": "Nina", "username": "nina_new"}
    await h.send(ADMIN, "/addusers @alice @bobby @carol_x")
    h.x.users["davex"] = ("333", "DaveX")
    for u, handle in ((ALICE, "alicex"), (BOB, "bobx"), (dave, "davex")):
        await h.send(u, "gm")
        await h.register(u, handle, wallet(u["id"]))
    assert all(m["registered"] for m in db.list_members(chat_id) if m["user_id"] in (11, 12, 15))
    await h.send(ADMIN, "/ambassador @dave_amb")
    # Everyone so far has been in the group for a month.
    db.conn.execute("UPDATE members SET added_at = ?", (time.time() - 30 * 86400,))
    db.conn.commit()
    await h.send(newbie, "hi")  # joined today

    # No raids yet: nothing to go on.
    tg.clear()
    await h.send(ADMIN, "/inactive")
    assert any("no raids in the last 14 days" in t for t in tg.texts())

    # An old raid 20 days ago (Bob commented) and a recent one (Alice commented).
    for days_ago, user in ((20, 12), (2, 11)):
        db.set_group(chat_id, "last_tag_at", 0)
        await h.send(ADMIN, f"@raidall https://x.com/someone/status/{1861234567890000000 + days_ago}")
        raid = db.latest_raid(chat_id)
        started = time.time() - days_ago * 86400
        db.conn.execute("UPDATE raids SET started_at = ?, ends_at = ? WHERE id = ?", (started, started + 3600, raid["id"]))
        db.conn.commit()
        db.add_engagement(raid["id"], user, f"r{days_ago}", "u", started + 60)
        await h.send(ADMIN, "/endraid")

    tg.clear()
    await h.send(ADMIN, "/inactive 14")
    report = next(p for p in tg.of("sendMessage") if "Inactive in the last 14 days" in p["text"])
    text = report["text"]
    assert int(report["chat_id"]) == ADMIN["id"]  # sent privately
    assert "1 raid in that time" in text
    assert "<b>Registered, no raid comments (1)</b>\n@bobby (last raid 20d ago)" in text
    assert "<b>Not registered (can't be tracked) (1)</b>\n@carol_x" in text
    assert "<b>Ambassadors, no raid comments (1)</b>\n@dave_amb (never)" in text
    assert "not counted yet (1)</b>\n@nina_new" in text
    assert "@alice" not in text and "@boss" not in text  # active, and an admin

    # Looking back 30 days, Bob's comment counts and he's active.
    tg.clear()
    await h.send(ADMIN, "/inactive 30")
    text = next(p["text"] for p in tg.of("sendMessage") if "Inactive in the last 30 days" in p["text"])
    assert "@bobby" not in text and "2 raids in that time" in text
    tg.clear()
    await h.send(ADMIN, "/inactive soon")
    assert any("Usage: /inactive" in t for t in tg.texts())

    # An admin the bot can't message privately: the list never goes to the group (it would ping everyone).
    tg.blocked.add(ADMIN["id"])
    tg.clear()
    await h.send(ADMIN, "/inactive 14")
    group_texts = [p["text"] for p in tg.of("sendMessage") if int(p["chat_id"]) == chat_id]
    assert any("only send this list privately" in t for t in group_texts)
    assert not any("@bobby" in t or "@carol_x" in t for t in group_texts)
    tg.blocked.discard(ADMIN["id"])

    # A big group: the list is split over several messages, each within Telegram's limit.
    db.add_usernames(chat_id, [f"lurker_{i:03d}_with_a_long_name" for i in range(300)])
    db.conn.execute("UPDATE members SET added_at = ? WHERE username LIKE 'lurker%'", (time.time() - 30 * 86400,))
    db.conn.commit()
    tg.clear()
    await h.send(ADMIN, "/inactive 14")
    parts = [p["text"] for p in tg.of("sendMessage") if int(p["chat_id"]) == ADMIN["id"]]
    assert len(parts) >= 3 and all(len(t) < 4096 for t in parts)
    assert sum(t.count("@lurker_") for t in parts) == 300
    await h.app.shutdown()


def test_group_upgrade_note_moves_data(tmp_path):
    asyncio.run(_group_upgrade_note_moves_data(tmp_path))


async def _group_upgrade_note_moves_data(tmp_path):
    h = Harness(tmp_path)
    db = h.db
    await h.start()
    await h.send(ADMIN, "/addusers @alice")
    await h.send(ALICE, "gm")
    new_chat = {"id": -100555, "type": "supergroup", "title": "Raid Group"}
    # Telegram's note in the old group says where it moved to.
    await h.send(ADMIN, "", migrate_to_chat_id=new_chat["id"])
    assert db.list_members(CHAT["id"]) == [] and db.get_group(CHAT["id"]) is None
    assert any(m["user_id"] == 11 for m in db.list_members(new_chat["id"]))
    # The matching note in the new group finds nothing left to move.
    await h.send(ADMIN, "", chat=new_chat, migrate_from_chat_id=CHAT["id"])
    assert any(m["user_id"] == 11 for m in db.list_members(new_chat["id"]))
    await h.app.shutdown()
