import hashlib
import io
import random

from PIL import Image

from raidbot import raffle, wheel
from raidbot.db import Database
from raidbot.utils import bech32_encode, convert_bits

CHAT = -100777
DAY = 86400


def wallet(n: int) -> str:
    return bech32_encode("xion", convert_bits([n] * 20, 8, 5, True))


def setup(tmp_path, raids=7, days_ago=8, name="r"):
    """Members u1..u5 registered, u6 not; `raids` raids spread over the last `days_ago` days."""
    db = Database(str(tmp_path / f"{name}.db"))
    db.ensure_group(CHAT, "Test")
    for i in range(1, 7):
        db.upsert_user_profile(i, f"u{i}", f"U{i}")
        db.upsert_member(CHAT, i, f"u{i}", f"U{i}")
        if i <= 5:
            db.register_user(i, f"u{i}", f"U{i}", f"x{i}", str(i), wallet(i))
    import time
    now = time.time()
    db.conn.execute("UPDATE users SET registered_at = ?", (now - 60 * DAY,))  # registered long before the round
    db.conn.execute("UPDATE members SET added_at = ?", (now - 60 * DAY,))  # and in the group that long
    out = []
    for n in range(raids):
        r = db.create_raid(CHAT, str(9000 + n), f"https://x.com/p/status/{9000 + n}", 1, 3600, n + 1)
        started = now - days_ago * DAY + n * (days_ago * DAY / max(1, raids))
        db.finish_raid(r["id"], "test")
        db.conn.execute("UPDATE raids SET started_at = ?, ends_at = ?, ended_at = ? WHERE id = ?",
                        (started, started + 3600, started + 3600, r["id"]))
        out.append(db.get_raid(r["id"]))
    db.conn.commit()
    return db, out


def join(db, raid, user, after=3000):
    db.add_engagement(raid["id"], user, f"t{user}-{raid['id']}", "u", raid["started_at"] + after)


def test_round_rules_and_minimum(tmp_path):
    from datetime import datetime, timezone

    def ts(*args):
        return datetime(*args, tzinfo=timezone.utc).timestamp()

    # 70% rounded down by default; the server can set another share.
    assert [raffle.min_raids_to_enter(n) for n in (7, 8, 10, 11, 12, 1)] == [4, 5, 7, 7, 8, 1]
    assert [raffle.min_raids_to_enter(n, 75) for n in (7, 8, 10, 12)] == [5, 6, 7, 9]

    now = ts(2026, 12, 16, 12)  # a Wednesday
    db = Database(str(tmp_path / "rounds.db"))
    db.ensure_group(CHAT, "Test")

    def finished_raids(start, count, every=DAY / 2):
        for i in range(count):
            r = db.create_raid(CHAT, str(7000 + len(db.list_raids(CHAT))), "https://x.com/p/status/1", 1, 3600, 1)
            db.finish_raid(r["id"], "test")
            st = start + i * every
            db.conn.execute("UPDATE raids SET started_at = ?, ended_at = ? WHERE id = ?", (st, st + 3600, r["id"]))
        db.conn.commit()

    # Last raffle on the previous Monday, 6 raids finished since: not enough raids.
    db.set_group(CHAT, "lb_reset_at", ts(2026, 12, 7, 14, 20))
    finished_raids(ts(2026, 12, 8), 6)
    s = raffle.round_status(db, CHAT, now)
    assert s.raids == 6 and not s.ready
    assert "6 of 7 raids done" in raffle.round_line(s) and "Join 70% of the raids" in raffle.round_line(s)

    # The 7th finishes: ready. A raffle that started at 2:20 PM still leaves next Monday 2 PM open.
    finished_raids(ts(2026, 12, 11), 1)
    s = raffle.round_status(db, CHAT, now)
    assert s.ready and s.min_raids_to_enter == 4 and "raffle is on Monday" in raffle.round_line(s)
    assert raffle.round_status(db, CHAT, now, percent=75).min_raids_to_enter == 5
    assert raffle.round_status(db, CHAT, ts(2026, 12, 14, 13, 30)).ready  # the Monday reminder time

    # Raids still running don't count yet; a raid that began before the last raffle but finished
    # after it counts in this round.
    db.create_raid(CHAT, "7999", "https://x.com/p/status/2", 1, 3600, 1)
    assert raffle.round_status(db, CHAT, now).raids == 7
    finished_raids(ts(2026, 12, 7, 10), 1)  # started before the raffle at 14:20...
    db.conn.execute("UPDATE raids SET ended_at = ? WHERE tweet_id = '7008'", (ts(2026, 12, 7, 22),))
    db.conn.commit()
    assert raffle.round_status(db, CHAT, now).raids == 8  # ...and finished after it

    # A raffle this week (Monday): the next one can only be next Monday, however many raids finish.
    db.set_group(CHAT, "lb_reset_at", ts(2026, 12, 14, 14, 20))
    finished_raids(ts(2026, 12, 15), 9, every=3600 * 3)
    s = raffle.round_status(db, CHAT, now)
    assert s.raids == 9 and not s.ready
    assert raffle.round_status(db, CHAT, ts(2026, 12, 21, 13, 30)).ready


def test_monday_reminder_window():
    from datetime import datetime, timezone
    from raidbot.h_raffle import reminder_due

    def ts(*args):
        return datetime(*args, tzinfo=timezone.utc).timestamp()
    assert not reminder_due(ts(2026, 12, 14, 13, 29))
    assert reminder_due(ts(2026, 12, 14, 13, 30)) and reminder_due(ts(2026, 12, 14, 18))
    assert not reminder_due(ts(2026, 12, 15, 13, 30))  # Tuesday


def test_entries_exclude_ambassadors_unregistered_and_low_attendance(tmp_path):
    db, raids = setup(tmp_path, raids=7, days_ago=8)
    for r in raids:          # u1: all 7, fast on every raid
        join(db, r, 1, after=60)
    for r in raids[:4]:      # u2: exactly 4 of 7 (the minimum at 65%)
        join(db, r, 2)
    for r in raids[:3]:      # u3: 3 of 7, not enough
        join(db, r, 3)
    for r in raids:          # u4: all 7, but an ambassador
        join(db, r, 4)
    db.set_ambassador(CHAT, 4, True)
    s = raffle.round_status(db, CHAT)
    people = raffle.entries(db, CHAT, s)
    assert [e.user_id for e in people] == [1, 2]
    # u1: 7 raids + 7 fast + 3 streak bonus = 17 tickets. u2: 4 raids + 2 streak bonus = 6.
    assert [e.tickets for e in people] == [17, 6]
    assert people[0].wallet == wallet(1) and people[0].x_handle == "x1"
    assert raffle.prize_capacity(people, 3) == 6
    db.set_ambassador(CHAT, 4, False)
    assert 4 in [e.user_id for e in raffle.entries(db, CHAT, s)]


def test_draw_removes_winning_ticket_and_caps_wins():
    people = [raffle.Entry(1, "a", 5, 7, None, None), raffle.Entry(2, "b", 3, 7, None, None),
              raffle.Entry(3, "c", 1, 7, None, None)]
    rand = "11d72c889284f7095bcd36402c007d5f0eb0bc5a4b68de464a467dd7c978d64a"
    draws = raffle.draw(people, rand, prizes=12, max_wins=2)
    # 3 people, max 2 wins each, but c has only 1 ticket: at most 5 prizes can be won.
    assert len(draws) == 5 == raffle.prize_capacity(people, 2)
    totals = [d.total for d in draws]
    assert totals[0] == 9
    wins = {}
    pool = raffle.ticket_pool(people)
    for d in draws:
        assert d.pool == pool and d.total == len(pool) and d.held == pool.count(d.user_id)
        # Anyone can redo each pick: sha256("R:k") mod tickets left.
        expect = int(hashlib.sha256(f"{rand}:{d.prize_no}".encode()).hexdigest(), 16) % len(pool)
        assert d.ticket == expect and pool[d.ticket] == d.user_id
        del pool[d.ticket]
        wins[d.user_id] = wins.get(d.user_id, 0) + 1
        if wins[d.user_id] == 2:
            pool = [u for u in pool if u != d.user_id]
    assert wins == {1: 2, 2: 2, 3: 1}
    # The same number always gives the same draw.
    assert [(d.user_id, d.ticket) for d in raffle.draw(people, rand, 12, 2)] == [(d.user_id, d.ticket) for d in draws]
    res = raffle.results(people, draws)
    assert [(e.user_id, n) for e, n in res] == [(1, 2), (2, 2), (3, 1)]


def test_personal_limit_takes_tickets_off_after_one_win():
    rand = "11d72c889284f7095bcd36402c007d5f0eb0bc5a4b68de464a467dd7c978d64a"
    people = [raffle.Entry(1, "a", 20, 7, None, None, max_wins=1, won_last=3),
              raffle.Entry(2, "b", 3, 7, None, None), raffle.Entry(3, "c", 2, 7, None, None)]
    draws = raffle.draw(people, rand, prizes=12, max_wins=3)
    wins = {}
    for d in draws:
        wins[d.user_id] = wins.get(d.user_id, 0) + 1
    # a has most tickets but can win only 1; b and c up to 3 (c has only 2 tickets).
    assert wins == {1: 1, 2: 3, 3: 2} and len(draws) == 6 == raffle.prize_capacity(people, 3)
    first_a = next(d.prize_no for d in draws if d.user_id == 1)
    assert all(1 not in d.pool for d in draws if d.prize_no > first_a)
    # A lower max for everyone still applies to them.
    assert raffle.win_limit(people[0], 3) == 1 and raffle.win_limit(people[1], 2) == 2


def test_last_raffle_winners_of_two_or_more_are_limited(tmp_path):
    import json
    db, raids = setup(tmp_path)
    for r in raids:
        for u in (1, 2, 3):
            join(db, r, u)
    s = raffle.round_status(db, CHAT)
    assert all(e.max_wins is None for e in raffle.entries(db, CHAT, s))  # no raffle yet

    def drawn(winners):
        db.save_raffle(chat_id=CHAT, drawn_at=1, round_since=0, raids=7, total=60, price=5, max_wins=3,
                       drand_round=1, randomness="ab", entries_json="[]", winners_json=json.dumps(winners))

    drawn([[1, 1], [2, 2], [3, 1], [4, 3], [5, 1]])  # u1 won 3, u2 and u3 won 1
    drawn([[1, 2], [2, 3], [3, 2]])                  # the last one: u2 won 2, u3 won 1
    people = {e.user_id: e for e in raffle.entries(db, CHAT, s)}
    # Only the last raffle counts: u2 is limited, u1 (3 wins two raffles ago) and u3 (1 win) aren't.
    assert (people[2].max_wins, people[2].won_last) == (1, 2)
    assert people[1].max_wins is None and people[3].max_wins is None


def test_limit_is_saved_so_a_restarted_draw_matches(tmp_path):
    import json
    from raidbot import h_raffle as hr
    db = Database(str(tmp_path / "rebuild.db"))
    rand = "11d72c889284f7095bcd36402c007d5f0eb0bc5a4b68de464a467dd7c978d64a"
    people = [raffle.Entry(1, "a", 20, 7, None, None, max_wins=1, won_last=2),
              raffle.Entry(2, "b", 5, 7, None, None)]
    draws = raffle.draw(people, rand, 6, 3)
    entries = [[e.user_id, e.tickets, e.name] + ([e.max_wins, e.won_last] if e.max_wins else []) for e in people]
    db.save_raffle(chat_id=CHAT, drawn_at=1, round_since=0, raids=7, total=30, price=5, max_wins=3,
                   drand_round=1, randomness=rand, entries_json=json.dumps(entries),
                   winners_json=json.dumps([[d.prize_no, d.user_id] for d in draws]))
    again_people, again, winners = hr.rebuild(db, db.last_raffle(CHAT))
    assert [(d.prize_no, d.user_id) for d in again] == [(d.prize_no, d.user_id) for d in draws]
    assert again_people[0].max_wins == 1 and again_people[0].won_last == 2
    # Members never see it: the public entry list looks the same as for anyone else.
    assert hr._entry_lines(again_people) == ["1. a: 20 tickets", "2. b: 5 tickets"]
    rows = hr.winners_csv(winners, 5).decode("utf-8-sig")
    assert "max 1 win (won 2 last raffle)" in rows


def test_wheel_lands_on_the_winning_ticket():
    owners = [1, 1, 1, 2, 2, 3]
    names = {1: "mudit", 2: "alok", 3: "a_very_long_username_indeed"}
    colors = {1: wheel.PALETTE[0], 2: wheel.PALETTE[1], 3: wheel.PALETTE[2]}
    gif, png = wheel.render_spin(owners, names, colors, 5, "RAFFLE DRAW  ·  Prize 1 of 1", random.Random(1))
    assert gif[:6] == b"GIF89a" and png[:8] == b"\x89PNG\r\n\x1a\n"
    anim = Image.open(io.BytesIO(gif))
    assert anim.n_frames == wheel.SPIN_FRAMES + 2
    # One person's tickets are spread out, never side by side when it can be avoided.
    order = wheel.scatter([1, 1, 1, 2, 2, 3, 4, 4], random.Random(3))
    seq = [[1, 1, 1, 2, 2, 3, 4, 4][i] for i in order]
    assert all(seq[i] != seq[(i + 1) % len(seq)] for i in range(len(seq)))
    # A wheel with one ticket still works.
    wheel.render_spin([7], {7: "solo"}, {7: wheel.PALETTE[0]}, 0, "x", random.Random(2))


def test_whole_draw_as_one_video():
    owners = [1, 1, 2]
    names, colors = {1: "mudit", 2: "alok"}, {1: wheel.PALETTE[0], 2: wheel.PALETTE[1]}
    spins = [wheel.Spin(owners, names, colors, 0, "Prize 1 of 2", random.Random(1)),
             wheel.Spin([1, 2], names, colors, 1, "Prize 2 of 2", random.Random(2))]
    opening = wheel.card("RAFFLE DRAW", ["$10 up for grabs", "2 prizes of $5"], "drand round #1")
    closing = wheel.card("WINNERS", ["mudit: 1 win = $5", "alok: 1 win = $5"])
    video, seconds = wheel.render_video(spins, opening, closing)
    assert video[4:8] == b"ftyp"  # an MP4 file
    per_spin = (wheel.SPIN_FRAMES + 1) * wheel.FRAME_MS / 1000 + wheel.HOLD_MS / 1000
    assert abs(seconds - (wheel.OPENING_MS / 1000 + 2 * per_spin + wheel.CLOSING_MS / 1000)) < 0.2
    # The joined file really is that long: every clip made it in.
    import re
    import subprocess
    import tempfile
    with tempfile.NamedTemporaryFile(suffix=".mp4") as fh:
        fh.write(video)
        fh.flush()
        info = subprocess.run([wheel.ffmpeg_exe(), "-hide_banner", "-i", fh.name], capture_output=True, text=True).stderr
    h, m, sec = re.search(r"Duration: (\d+):(\d+):([\d.]+)", info).groups()
    assert abs(int(h) * 3600 + int(m) * 60 + float(sec) - seconds) < 0.3


def test_joining_mid_round_only_counts_raids_since_registering(tmp_path):
    import time
    db, raids = setup(tmp_path, raids=8, days_ago=8)  # one raid a day
    # u5 registers on day 4: raids 5 to 8 count for them (4 raids). They join 3 of those: 3 of 4 is enough.
    db.conn.execute("UPDATE users SET registered_at = ? WHERE user_id = 5", (raids[4]["started_at"] - 60,))
    db.conn.commit()
    for r in raids[5:]:
        join(db, r, 5)
    # u1 was registered all along: 3 of 8 isn't enough (65% of 8 is 5).
    for r in raids[5:]:
        join(db, r, 1)
    s = raffle.round_status(db, CHAT)
    people = {e.user_id: e for e in raffle.entries(db, CHAT, s)}
    assert set(people) == {5}
    assert (people[5].raids, people[5].counted) == (3, 4)
    # A raid from before they registered that they still commented on counts for them too.
    join(db, raids[2], 5)
    people = {e.user_id: e for e in raffle.entries(db, CHAT, s)}
    assert (people[5].raids, people[5].counted) == (4, 5)
    assert raffle.raids_counted(raids, None, set()) == 8
    assert raffle.raids_counted(raids, time.time(), set()) == 0


def test_joining_the_group_mid_round_counts_from_joining(tmp_path):
    # Registered long ago (in another group), but only joined this group on day 4.
    db, raids = setup(tmp_path, raids=8, days_ago=8)
    db.conn.execute("UPDATE members SET added_at = ? WHERE user_id = 5", (raids[4]["started_at"] - 60,))
    db.conn.commit()
    for r in raids[5:]:
        join(db, r, 5)
    people = {e.user_id: e for e in raffle.entries(db, CHAT, raffle.round_status(db, CHAT))}
    assert (people[5].raids, people[5].counted) == (3, 4)


def test_amounts():
    from raidbot.h_raffle import parse_args, split_message
    assert parse_args(["60"]) == (60, 5, 3) and parse_args(["$50", "5", "2"]) == (50, 5, 2)
    assert parse_args(["2.5", "0.5"]) == (2.5, 0.5, 3)
    for bad in (["inf"], ["nan"], ["1e6"], ["-5"], ["0"], ["60", "0.001"], ["60", "5", "0"], ["abc"]):
        assert isinstance(parse_args(bad), str), bad
    assert "doesn't split" in parse_args(["62"])
    assert [raffle.money(v) for v in (60, 2.5, 1234.56, 0.1)] == ["$60", "$2.5", "$1234.56", "$0.1"]
    parts = split_message([f"line {i} " + "x" * 50 for i in range(300)], limit=1000)
    assert len(parts) > 1 and all(len(p) <= 1000 for p in parts)
    assert sum(p.count("line ") for p in parts) == 300
