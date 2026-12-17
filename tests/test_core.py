from raidbot import core
from raidbot.db import Database
from raidbot.utils import bech32_encode, convert_bits
from raidbot.xapi import Reply

CHAT = -100123


def wallet(n: int) -> str:
    return bech32_encode("xion", convert_bits([n] * 20, 8, 5, True))


def setup_db(tmp_path) -> Database:
    db = Database(str(tmp_path / "t.db"))
    db.ensure_group(CHAT, "Test")
    return db


def test_members_preload_then_link(tmp_path):
    db = setup_db(tmp_path)
    added, existing = db.add_usernames(CHAT, ["alice", "bob", "Alice"])
    assert (added, existing) == (2, 1)
    # alice speaks: the preloaded row gets her user_id, no duplicate.
    assert db.upsert_member(CHAT, 1, "alice", "Alice") is False
    rows = db.list_members(CHAT)
    assert len(rows) == 2
    assert {r["user_id"] for r in rows} == {1, None}
    # Someone with no username joins.
    assert db.upsert_member(CHAT, 3, None, "Carol") is True
    assert len(db.list_members(CHAT)) == 3
    db.remove_member(CHAT, 3)
    assert len(db.list_members(CHAT)) == 2


def test_tag_messages_registered_first(tmp_path):
    db = setup_db(tmp_path)
    for i in range(1, 9):
        db.upsert_user_profile(i, f"user{i}", f"U{i}")
        db.upsert_member(CHAT, i, f"user{i}", f"U{i}")
    for i in (2, 4, 6, 7, 8, 1):
        db.register_user(i, f"user{i}", f"U{i}", f"x{i}", str(1000 + i), wallet(i))
    db.upsert_member(CHAT, 99, None, "NoName")
    msgs = core.build_tag_messages(db, CHAT, 5)
    assert len(msgs) == 3
    assert "UNREGISTERED" not in msgs[0] and "UNREGISTERED" not in msgs[1]
    assert msgs[0].count("@") == 5 and msgs[1].count("@") == 1
    assert msgs[2].startswith(core.UNREGISTERED_LINE)
    assert "@user3" in msgs[2] and "@user5" in msgs[2] and 'tg://user?id=99' in msgs[2]


def test_record_replies_only_registered_group_members(tmp_path):
    db = setup_db(tmp_path)
    db.upsert_user_profile(1, "alice", "Alice")
    db.upsert_member(CHAT, 1, "alice", "Alice")
    db.register_user(1, "alice", "Alice", "AliceX", "111", wallet(1))
    db.upsert_user_profile(2, "bob", "Bob")
    db.upsert_member(CHAT, 2, "bob", "Bob")
    db.register_user(2, "bob", "Bob", "BobX", None, wallet(2))  # registered without X ID
    raid = db.create_raid(CHAT, "500", "https://x.com/p/status/500", 1, 12 * 3600, 10)
    t0 = raid["started_at"]
    replies = [
        Reply("601", "111", "AliceX", t0 + 120),
        Reply("602", "111", "AliceX", t0 + 60),     # earlier reply wins
        Reply("603", "222", "bobx", t0 + 900),      # matched by handle, X ID saved
        Reply("604", "999", "Outsider", t0 + 30),   # not in the group: ignored
    ]
    assert core.record_replies(db, raid, replies) == 2
    eng = {e["user_id"]: e for e in db.engagements(raid["id"])}
    assert eng[1]["reply_tweet_id"] == "602"
    assert eng[2]["reply_url"] == "https://x.com/BobX/status/603"  # built from the registered handle
    assert db.get_user(2)["x_user_id"] == "222"

    text = core.raid_summary_html(db, raid, "Done", tracking_on=True)
    assert "Commented: 2 of 2" in text and "alice, 1m 00s" in text

    data = core.raid_csv(db, CHAT, [raid]).decode("utf-8-sig")
    assert "https://x.com/AliceX" in data and wallet(1) in data and "1m 00s" in data


def test_raid_csv_layout(tmp_path):
    import csv
    import io
    db = setup_db(tmp_path)
    db.upsert_user_profile(1, "alice", "Alice")
    db.upsert_member(CHAT, 1, "alice", "Alice")
    db.register_user(1, "alice", "Alice", "AliceX", "111", wallet(1))
    db.upsert_member(CHAT, 2, None, "Carol")  # no Telegram username, not registered
    r1 = db.create_raid(CHAT, "501", "https://x.com/p/status/501", 1, 3600, 10)
    r2 = db.create_raid(CHAT, "502", "https://x.com/p/status/502", 1, 3600, 11)
    db.add_engagement(r1["id"], 1, "https://x.com/AliceX/status/9", "alice", r1["started_at"] + 90)

    rows = list(csv.reader(io.StringIO(core.raid_csv(db, CHAT, [r1]).decode("utf-8-sig"))))
    # Raid details appear once at the top, not on every row.
    assert rows[0] == ["raid_no", str(r1["raid_no"])]
    assert rows[1] == ["raid_link", "https://x.com/p/status/501"]
    assert rows[2][0] == "raid_started_utc" and rows[2][1].endswith("UTC")
    assert rows[3] == []
    assert rows[4] == core.RAID_CSV_HEADER
    assert "telegram_name" not in rows[4] and "x_handle" not in rows[4] and "x_profile" in rows[4]
    people = {r[0]: r for r in rows[5:]}
    assert people["alice"][1] == "https://x.com/AliceX" and people["alice"][4] == "yes"
    assert people["alice"][7] == "1m 30s"
    assert people["Carol"][1] == "" and people["Carol"][3] == "no"  # display name when no username
    assert len(rows) == 7

    # /raidcsv all: one block per raid, separated by a blank row.
    text = core.raid_csv(db, CHAT, [r1, r2]).decode("utf-8-sig")
    rows = list(csv.reader(io.StringIO(text)))
    assert [r for r in rows if r and r[0] == "raid_no"] == [["raid_no", str(r1["raid_no"])],
                                                            ["raid_no", str(r2["raid_no"])]]
    assert rows[7] == [] and rows[8] == ["raid_no", str(r2["raid_no"])]
    assert text.count("https://x.com/p/status/50") == 2


def test_leaderboard_points_and_streaks(tmp_path):
    import csv
    import io
    db = setup_db(tmp_path)
    for i in (1, 2, 3):
        db.upsert_user_profile(i, f"u{i}", f"U{i}")
        db.upsert_member(CHAT, i, f"u{i}", f"U{i}")
        db.register_user(i, f"u{i}", f"U{i}", f"x{i}", str(i), wallet(i))
    db.upsert_member(CHAT, 4, None, "Carol")  # never registered
    base = 1_700_000_000
    raids = []
    for n in range(1, 10):  # raids 1..9, 100 seconds apart; raid 9 is still running
        r = db.create_raid(CHAT, str(700 + n), f"https://x.com/p/status/{700 + n}", 1, 3600, n)
        if n < 9:
            db.finish_raid(r["id"], "test")
        db.conn.execute("UPDATE raids SET started_at = ?, ended_at = ? WHERE id = ?",
                        (base + n * 100, base + n * 100 + 50 if n < 9 else None, r["id"]))
        raids.append(db.get_raid(r["id"]))
    db.conn.commit()

    def join(user, n, after):
        r = raids[n - 1]
        db.add_engagement(r["id"], user, f"t{user}-{n}", "u", r["started_at"] + after)

    # u1: raids 1-5 in a row (raid 1 within 10 min), misses 6, then 7 and 8. Hasn't joined 9 yet.
    join(1, 1, 60)
    for n in (2, 3, 4, 5, 7, 8):
        join(1, n, 3000)
    # u2: only raid 6, within 10 minutes (exactly 10 min still counts).
    join(2, 6, 600)

    rows = core.leaderboard(db, CHAT)
    assert [r["user_id"] for r in rows] == [1, 2]
    u1, u2 = rows
    # 7 raids + 1 fast + streak bonus (2 for the run of 5, 1 for the run of 2) = 11.
    assert (u1["raids"], u1["fast"], u1["streak_bonus"], u1["points"]) == (7, 1, 3, 11)
    # The running raid they haven't joined yet doesn't break the streak.
    assert u1["streak"] == 2 and u1["best_streak"] == 5
    assert (u2["raids"], u2["fast"], u2["streak_bonus"], u2["points"], u2["streak"]) == (1, 1, 0, 2, 0)

    html_text = core.leaderboard_html(rows, 0, 9, "Leaderboard")
    assert "All raids so far · 9 raids" in html_text
    assert "1. u1: 11 pts, 7 raids, streak 2" in html_text and "2. u2: 2 pts, 1 raid, streak 0" in html_text
    assert core.SCORING_LINE in html_text

    # Summary CSV: everyone in the group, people with points first and ranked, then the rest with zeros.
    text = core.summary_csv(db, CHAT, rows, 0, 9).decode("utf-8-sig")
    out = list(csv.reader(io.StringIO(text)))
    assert out[0] == ["leaderboard_since", "the first raid"] and out[1] == ["raids_counted", "9"]
    assert out[4] == core.SUMMARY_CSV_HEADER
    people = out[5:]
    assert [p[1] for p in people] == ["u1", "u2", "u3", "Carol"]
    assert people[0] == ["1", "u1", "https://x.com/x1", wallet(1), "yes", "11", "7", "1", "3", "2", "5", "43m 00s", "no"]
    assert people[1][:3] == ["2", "u2", "https://x.com/x2"] and people[1][5] == "2"
    assert people[2] == ["", "u3", "https://x.com/x3", wallet(3), "yes", "0", "0", "0", "0", "0", "0", "", "no"]
    assert people[3][:5] == ["", "Carol", "", "", "no"]

    # After a reset, the raids that finished since then count (raid 6 finished just after it),
    # plus the running raid 9. u1 has raids 7 and 8 (one run of 2); u2 has raid 6.
    since = base + 650
    rows = core.leaderboard(db, CHAT, since)
    assert [(r["user_id"], r["points"], r["streak_bonus"]) for r in rows] == [(1, 3, 1), (2, 2, 0)]
    assert [r["raid_no"] for r in db.round_raids(CHAT, since)] == [6, 7, 8, 9]
    assert [r["raid_no"] for r in db.round_raids(CHAT, since, include_running=False)] == [6, 7, 8]
    assert "Since Nov 14 (UTC) · 4 raids" in core.leaderboard_html(rows, since, 4, "Leaderboard")
    assert core.leaderboard_html([], since, 0, "Leaderboard").endswith("No raid comments yet.")


def test_old_single_template_becomes_default(tmp_path):
    path = str(tmp_path / "old.db")
    db = Database(path)
    db.ensure_group(CHAT, "Test")
    db.conn.execute("UPDATE groups SET template_html = 'Old raid {link}' WHERE chat_id = ?", (CHAT,))
    db.conn.commit()
    db.close()
    db = Database(path)  # reopening runs the upgrade
    assert db.get_template(CHAT, "default")["body_html"] == "Old raid {link}"
    assert db.get_group(CHAT)["template_html"] is None


def test_replies_matched_by_x_id_without_author_profiles(tmp_path):
    db = setup_db(tmp_path)
    db.upsert_user_profile(1, "alice", "Alice")
    db.upsert_member(CHAT, 1, "alice", "Alice")
    db.register_user(1, "alice", "Alice", "AliceX", "111", wallet(1))
    raid = db.create_raid(CHAT, "500", "https://x.com/p/status/500", 1, 3600, 10)
    replies = [Reply("701", "111", None, raid["started_at"] + 5), Reply("702", "999", None, raid["started_at"] + 6)]
    assert core.record_replies(db, raid, replies) == 1
    assert db.engagements(raid["id"])[0]["reply_url"] == "https://x.com/AliceX/status/701"


def test_feeds_get_pin_column_on_old_databases(tmp_path):
    import sqlite3
    path = str(tmp_path / "old_feeds.db")
    db = Database(path)
    db.close()
    conn = sqlite3.connect(path)  # make it look like a database from before 'pin' existed
    conn.execute("ALTER TABLE feeds DROP COLUMN pin")
    conn.execute("INSERT INTO feeds(chat_id, x_user_id, handle, mode, created_at) VALUES(?, '1', 'old', 'posts', 0)",
                 (CHAT,))
    conn.commit()
    conn.close()
    db = Database(path)  # reopening runs the upgrade
    assert db.feeds_for_chat(CHAT)[0]["pin"] == 0
    db.add_feed(CHAT, "1", "old", None, "posts", None, pin=True)
    assert db.feeds_for_chat(CHAT)[0]["pin"] == 1


def test_raid_replies_are_saved_once_in_time_order(tmp_path):
    db = setup_db(tmp_path)
    raid = db.create_raid(CHAT, "500", "https://x.com/p/status/500", 1, 3600, 10)
    db.add_raid_replies(raid["id"], [Reply("2", "111", None, 20.0), Reply("1", "222", None, 10.0)])
    db.add_raid_replies(raid["id"], [Reply("2", "111", None, 20.0)])  # fetched again: not duplicated
    rows = db.raid_replies(raid["id"])
    assert [r["tweet_id"] for r in rows] == ["1", "2"] and rows[0]["author_id"] == "222"
    other = db.create_raid(CHAT, "501", "https://x.com/p/status/501", 1, 3600, 11)
    assert db.raid_replies(other["id"]) == []  # kept per raid


def test_final_summary_shows_missed_as_a_number_only(tmp_path):
    db = setup_db(tmp_path)
    for i, name in ((1, "alice"), (2, "bob"), (3, "carol"), (4, "dave")):
        db.upsert_user_profile(i, name, name.title())
        db.upsert_member(CHAT, i, name, name.title())
        db.register_user(i, name, name.title(), f"{name}x", str(100 + i), wallet(i))
    db.upsert_member(CHAT, 9, "eve", "Eve")  # not registered
    raid = db.create_raid(CHAT, "500", "https://x.com/p/status/500", 1, 3600, 10)
    db.add_engagement(raid["id"], 1, "a1", "https://x.com/alicex/status/a1", raid["started_at"] + 60)
    text = core.raid_summary_html(db, raid, "Raid #1 is over", tracking_on=True)
    assert "Commented: 1 of 4 registered members" in text
    assert "<b>Missed:</b> 3 registered members" in text
    assert not any(n in text for n in ("bob", "carol", "dave", "Bob", "Carol", "Dave"))  # nobody named
    assert "alice" in text  # the fastest are still celebrated
    db.add_engagement(raid["id"], 2, "b1", "u", raid["started_at"] + 90)
    db.add_engagement(raid["id"], 3, "c1", "u", raid["started_at"] + 99)
    assert "<b>Missed:</b> 1 registered member\n" in core.raid_summary_html(db, raid, "T", True) + "\n"


def test_group_upgrade_moves_everything(tmp_path):
    db = setup_db(tmp_path)
    new = -1009999
    db.upsert_user_profile(1, "alice", "Alice")
    db.upsert_member(CHAT, 1, "alice", "Alice")
    db.register_user(1, "alice", "Alice", "AliceX", "111", wallet(1))
    db.add_usernames(CHAT, ["bob"])  # someone added by username, not seen yet
    db.save_template(CHAT, "default", "RAID {link}", None)
    db.set_group(CHAT, "lb_reset_at", 123.0)
    db.set_ambassador(CHAT, 1, True)
    raid = db.create_raid(CHAT, "500", "https://x.com/p/status/500", 1, 3600, 10)
    db.add_engagement(raid["id"], 1, "t", "u", raid["started_at"] + 5)
    db.set_state(f"rules_message:{CHAT}", "77")
    # The new group already spoke once before the upgrade note arrived: alice is in both.
    db.ensure_group(new, "Test")
    db.upsert_member(new, 1, "alice", "Alice")

    assert db.migrate_chat(CHAT, new) is True
    assert db.get_group(CHAT) is None and db.get_group(new)["lb_reset_at"] == 123.0
    assert db.list_members(CHAT) == []
    assert {(m["user_id"], m["username"]) for m in db.list_members(new)} == {(None, "bob"), (1, "alice")}
    assert db.get_template(new, "default") and db.ambassadors(new) == {1}
    assert db.latest_raid(new)["id"] == raid["id"] and db.engagement_count(raid["id"]) == 1
    assert db.get_state(f"rules_message:{new}") == "77" and db.get_state(f"rules_message:{CHAT}") is None
    # Running it again (Telegram sends the note in both groups) changes nothing.
    assert db.migrate_chat(CHAT, new) is False


def test_reset_from_a_raid_keeps_earlier_raids_out(tmp_path):
    db = setup_db(tmp_path)
    raids = [db.create_raid(CHAT, str(800 + n), "https://x.com/p/status/1", 1, 3600, n) for n in range(1, 4)]
    # Raids 1 and 2 (tests) are still running when the leaderboard is set to count from raid 3.
    db.set_group(CHAT, "lb_reset_at", raids[2]["started_at"])
    db.set_group(CHAT, "lb_from_raid_no", 3)
    for r in raids:
        db.finish_raid(r["id"], "test")
    assert [r["raid_no"] for r in db.round_raids(CHAT, raids[2]["started_at"])] == [3]
