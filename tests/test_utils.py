import logging

from raidbot.logsafe import RedactingFormatter
from raidbot.utils import (
    bech32_decode, bech32_encode, convert_bits, csv_safe, extract_x_links, format_duration,
    mention_html, normalize_x_handle, parse_duration, tweet_id_to_timestamp, validate_xion_address,
)


def make_xion(n_bytes: int) -> str:
    return bech32_encode("xion", convert_bits(list(range(1, n_bytes + 1)), 8, 5, True))


def test_bech32_known_vectors():
    # Valid examples from the bech32 specification (BIP-173).
    assert bech32_decode("A12UEL5L") is not None
    assert bech32_decode("abcdef1qpzry9x8gf2tvdw0s3jn54khce6mua7lmqqqxw") is not None
    assert bech32_decode("a12uel5m") is None  # checksum broken


def test_xion_address_valid_and_typos():
    for size in (20, 32):
        addr = make_xion(size)
        assert addr.startswith("xion1")
        assert validate_xion_address(addr) == addr
        assert validate_xion_address("  " + addr.upper() + " ") == addr
        # Change one character: checksum must fail.
        last = addr[-1]
        typo = addr[:-1] + ("q" if last != "q" else "p")
        assert validate_xion_address(typo) is None
    assert validate_xion_address(make_xion(32)[:-5]) is None
    assert validate_xion_address(bech32_encode("cosmos", convert_bits([1] * 20, 8, 5, True))) is None
    assert validate_xion_address(make_xion(16)) is None  # wrong length
    assert validate_xion_address("xion1notanaddress") is None
    assert validate_xion_address("") is None


def test_normalize_x_handle():
    for raw in ("@Alice_01", "Alice_01", " https://x.com/Alice_01 ", "x.com/Alice_01?s=21",
                "https://twitter.com/Alice_01/status/123", "https://mobile.twitter.com/@Alice_01"):
        assert normalize_x_handle(raw) == "Alice_01", raw
    for bad in ("", "@", "has space", "waytoolonghandle123", "https://x.com/home", "a-b"):
        assert normalize_x_handle(bad) is None, bad


def test_extract_x_links():
    text = ("look https://x.com/Burnt/status/1861234567890123456?s=20 and "
            "https://twitter.com/foo/status/1861234567890123457 plus "
            "https://x.com/i/web/status/1861234567890123458 and again "
            "https://fxtwitter.com/Burnt/status/1861234567890123456")
    assert extract_x_links(text) == [
        ("1861234567890123456", "https://x.com/Burnt/status/1861234567890123456"),
        ("1861234567890123457", "https://x.com/foo/status/1861234567890123457"),
        ("1861234567890123458", "https://x.com/i/web/status/1861234567890123458"),
    ]
    assert extract_x_links("https://x.com/Burnt") == []


def test_tweet_id_time():
    # 1212092628029698048 was posted 2019-12-31 19:26:16 UTC
    assert abs(tweet_id_to_timestamp("1212092628029698048") - 1577820376.0) < 2


def test_durations():
    assert parse_duration("60m") == 3600
    assert parse_duration("60") == 3600
    assert parse_duration("2h") == 7200
    assert parse_duration("1h30m") == 5400
    assert parse_duration("90min") == 5400
    for bad in ("", "abc", "0m", "25h", "m"):
        assert parse_duration(bad) is None, bad
    assert format_duration(45) == "45s"
    assert format_duration(134) == "2m 14s"
    assert format_duration(3900) == "1h 05m"


def test_mentions_and_csv():
    assert mention_html(1, "alice", "Alice") == "@alice"
    assert mention_html(42, None, "<Bob>") == '<a href="tg://user?id=42">&lt;Bob&gt;</a>'
    assert csv_safe("=HYPERLINK(1)") == "'=HYPERLINK(1)"
    assert csv_safe("alice") == "alice"


def test_log_redaction():
    secret = "123456789:" + "fakeA" * 8  # not a real token
    fmt = RedactingFormatter([secret, "bearer-secret-xyz"], "%(message)s")
    rec = logging.LogRecord("t", logging.INFO, "", 0,
                            "url https://api.telegram.org/bot%s/getMe auth Bearer bearer-secret-xyz",
                            (secret,), None)
    out = fmt.format(rec)
    assert secret not in out and "bearer-secret-xyz" not in out
    # Even a token we weren't told about is caught by its shape.
    rec2 = logging.LogRecord("t", logging.INFO, "", 0, "987654321:" + "ZZZ-another" + "x" * 30, (), None)
    assert "ZZZ-another" not in fmt.format(rec2)


def test_reply_search_asks_for_no_author_profiles():
    """X may bill each returned profile as a user read, so the reply search must not ask for them."""
    import asyncio
    import httpx
    from raidbot.xapi import XClient

    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(dict(request.url.params))
        return httpx.Response(200, json={
            "data": [{"id": "9", "author_id": "111", "created_at": "2026-11-24T10:00:00.000Z"}],
            "meta": {"newest_id": "9", "result_count": 1},
        })

    async def run():
        client = XClient("unused")
        await client._client.aclose()
        client._client = httpx.AsyncClient(base_url="https://api.x.com/2", transport=httpx.MockTransport(handler))
        replies, newest = await client.search_replies("500", since_id="8")
        await client.close()
        return replies, newest

    replies, newest = asyncio.run(run())
    assert newest == "9" and replies[0].author_id == "111"
    assert "expansions" not in seen[0] and "user.fields" not in seen[0]
    assert seen[0]["since_id"] == "8"


def test_default_check_intervals(monkeypatch):
    from raidbot.config import load_config
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "x" * 10)  # placeholder, not a token
    for name in ("X_BEARER_TOKEN", "TRACK_INTERVAL_MINUTES", "LOCK_CHECK_INTERVAL_MINUTES", "FEED_INTERVAL_MINUTES"):
        monkeypatch.delenv(name, raising=False)
    cfg = load_config()
    assert cfg.track_interval == 60 and cfg.lock_check_interval == 60 and cfg.feed_interval == 60


def test_config_repr_hides_secrets(monkeypatch):
    from raidbot.config import load_config
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "tg-placeholder-123")  # placeholders, not tokens
    monkeypatch.setenv("X_BEARER_TOKEN", "x-placeholder-456")
    text = repr(load_config())
    assert "tg-placeholder-123" not in text and "x-placeholder-456" not in text


def test_checks_are_due_despite_small_timing_drift():
    from raidbot.utils import is_due
    # The job wakes every 60s; a check finished at 0.8s must still run at the next wake-up.
    assert is_due(0.8, 60, 60.0)
    assert not is_due(0.0, 60, 30.0)
    assert not is_due(0.0, 300, 240.0) and is_due(0.0, 300, 295.0)


def test_owner_and_backup_settings(monkeypatch):
    from raidbot.config import load_config
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "x" * 10)  # placeholder, not a token
    for name in ("BOT_OWNER_ID", "BACKUP_INTERVAL_HOURS"):
        monkeypatch.delenv(name, raising=False)
    cfg = load_config()
    assert cfg.owner_id is None and cfg.backup_interval == 24 * 3600
    monkeypatch.setenv("BOT_OWNER_ID", "123456789")
    monkeypatch.setenv("BACKUP_INTERVAL_HOURS", "6")
    cfg = load_config()
    assert cfg.owner_id == 123456789 and cfg.backup_interval == 6 * 3600
    monkeypatch.setenv("BOT_OWNER_ID", "not-a-number")
    monkeypatch.setenv("BACKUP_INTERVAL_HOURS", "0")
    cfg = load_config()
    assert cfg.owner_id is None and cfg.backup_interval == 3600  # at most once an hour


def test_minutes_left_and_progress_bar():
    from raidbot.utils import minutes_left, progress_bar
    assert minutes_left(30) == "under a minute"
    assert minutes_left(61) == "2 min" and minutes_left(1800) == "30 min"
    assert minutes_left(3600) == "1h" and minutes_left(3900) == "1h 5m"
    assert progress_bar(0, 10) == "⬜" * 10
    assert progress_bar(3, 10) == "🟩" * 3 + "⬜" * 7
    assert progress_bar(1, 3) == "🟩" * 3 + "⬜" * 7
    assert progress_bar(15, 10) == "🟩" * 10  # never more than full


def test_author_queries_stay_within_x_limit():
    from raidbot.xapi import SEARCH_QUERY_LIMIT, author_queries
    assert author_queries("123", ["alice", "bob"]) == ["conversation_id:123 is:reply (from:alice OR from:bob)"]
    handles = [f"member{n:07d}xyz"[:15] for n in range(60)]  # 60 handles of the longest allowed length
    queries = author_queries("2127469353553789027", handles)
    assert len(queries) > 1
    assert all(len(q) <= SEARCH_QUERY_LIMIT for q in queries)
    assert all(q.startswith("conversation_id:2127469353553789027 is:reply (") and q.endswith(")") for q in queries)
    found = [t for q in queries for t in q[q.index("(") + 1:-1].split(" OR ")]
    assert found == [f"from:{h}" for h in handles]  # every handle exactly once, in order
    assert author_queries("1", []) == []


def test_reply_search_for_members_only():
    """With authors, X is asked only for those accounts' replies, in batches, without since_id."""
    import asyncio
    import httpx
    from raidbot.xapi import XClient

    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        params = dict(request.url.params)
        seen.append(params)
        n = len(seen)
        return httpx.Response(200, json={
            "data": [{"id": str(100 + n), "author_id": str(n), "created_at": "2026-11-24T10:00:00.000Z"}],
            "meta": {"newest_id": str(100 + n), "result_count": 1},
        })

    async def run():
        client = XClient("unused")
        await client._client.aclose()
        client._client = httpx.AsyncClient(base_url="https://api.x.com/2", transport=httpx.MockTransport(handler))
        handles = [f"h{n:014d}" for n in range(40)]
        result = await client.search_replies("500", since_id="8", authors=handles)
        await client.close()
        return result

    replies, newest = asyncio.run(run())
    assert len(seen) >= 2 and len(replies) == len(seen)  # one search per batch
    assert all("from:" in p["query"] and "is:reply" in p["query"] and len(p["query"]) <= 512 for p in seen)
    assert all("expansions" not in p and "user.fields" not in p for p in seen)
    assert newest == str(100 + len(seen))  # the newest across all batches


def test_search_window_is_sent_to_x():
    import asyncio
    import httpx
    from raidbot.xapi import XClient, author_batches, x_time

    assert x_time(1764528000) == "2025-11-30T18:40:00Z"
    assert author_batches("1", ["a", "b"]) == [["a", "b"]] and author_batches("1", []) == []
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(dict(request.url.params))
        return httpx.Response(200, json={"meta": {"result_count": 0}})

    async def run():
        client = XClient("unused")
        await client._client.aclose()
        client._client = httpx.AsyncClient(base_url="https://api.x.com/2", transport=httpx.MockTransport(handler))
        await client.search_replies("500", authors=["101", "BobX"], start_time=1764528000, end_time=1764528060)
        await client.search_replies("500", authors=["101"], end_time=1764528060)
        await client.close()

    asyncio.run(run())
    assert seen[0]["query"] == "conversation_id:500 is:reply (from:101 OR from:BobX)"
    assert seen[0]["start_time"] == "2025-11-30T18:40:00Z" and seen[0]["end_time"] == "2025-11-30T18:41:00Z"
    assert "start_time" not in seen[1] and "since_id" not in seen[1]


def test_raid_update_setting(monkeypatch):
    from raidbot.config import load_config
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "x" * 10)  # placeholder, not a token
    monkeypatch.delenv("RAID_UPDATE_HOURS", raising=False)
    assert load_config().raid_update_interval == 4 * 3600
    monkeypatch.setenv("RAID_UPDATE_HOURS", "3")
    assert load_config().raid_update_interval == 3 * 3600
    monkeypatch.setenv("RAID_UPDATE_HOURS", "0")
    assert load_config().raid_update_interval == 0
