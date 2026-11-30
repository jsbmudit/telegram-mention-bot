"""Minimal X API v2 client: look up accounts and read replies to a post.

The bearer token is sent only in a request header and is never logged.
Error messages carry the endpoint and status code, nothing else.
"""

import time
from dataclasses import dataclass
from datetime import datetime, timezone

import httpx

from .utils import tweet_id_to_timestamp


class XApiError(Exception):
    pass


class XNotFound(XApiError):
    pass


class XRateLimited(XApiError):
    def __init__(self, retry_at: float):
        super().__init__("X API rate limit reached")
        self.retry_at = retry_at


@dataclass
class Reply:
    tweet_id: str
    author_id: str
    author_username: str | None
    created_at: float

    @property
    def url(self) -> str:
        who = self.author_username or "i/web"
        return f"https://x.com/{who}/status/{self.tweet_id}"


def _parse_time(value: str | None, tweet_id: str) -> float:
    if value:
        try:
            return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
        except ValueError:
            pass
    return tweet_id_to_timestamp(tweet_id)


@dataclass
class PostAuthor:
    name: str | None
    username: str | None


async def oembed_author(tweet_id: str, handle: str | None = None) -> PostAuthor | None:
    """The post author's display name from X's public embed service. No API key needed."""
    post_url = f"https://twitter.com/{handle or 'i'}/status/{tweet_id}"
    try:
        async with httpx.AsyncClient(timeout=10.0, follow_redirects=True) as client:
            r = await client.get("https://publish.twitter.com/oembed",
                                 params={"url": post_url, "omit_script": "1"})
        if r.status_code != 200:
            return None
        data = r.json()
    except (httpx.HTTPError, ValueError):
        return None
    author_url = data.get("author_url") or ""
    username = author_url.rstrip("/").rsplit("/", 1)[-1] or None
    return PostAuthor(name=data.get("author_name") or None, username=username)


@dataclass
class Post:
    id: str
    text: str
    created_at: float
    photo_url: str | None = None
    kind: str = "post"  # post, reply, repost or quote


SEARCH_QUERY_LIMIT = 512  # X's longest recent-search query on self-serve plans


def _author_query(conversation_id: str, accounts: list[str]) -> str:
    """'conversation_id:123 is:reply (from:alice OR from:42)'. from: takes an X name or account ID."""
    return f"conversation_id:{conversation_id} is:reply (" + " OR ".join(f"from:{a}" for a in accounts) + ")"


def author_batches(conversation_id: str, accounts: list[str], limit: int = SEARCH_QUERY_LIMIT) -> list[list[str]]:
    """Split accounts into groups whose search query fits within X's length limit."""
    batches: list[list[str]] = []
    for account in accounts:
        if batches and len(_author_query(conversation_id, batches[-1] + [account])) <= limit:
            batches[-1].append(account)
        else:
            batches.append([account])
    return batches


def author_queries(conversation_id: str, accounts: list[str], limit: int = SEARCH_QUERY_LIMIT) -> list[str]:
    return [_author_query(conversation_id, b) for b in author_batches(conversation_id, accounts, limit)]


def x_time(ts: float) -> str:
    """Seconds since 1970 as the time format X's search wants."""
    return datetime.fromtimestamp(int(ts), timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class XClient:
    def __init__(self, bearer_token: str, base_url: str = "https://api.x.com/2"):
        self._client = httpx.AsyncClient(
            base_url=base_url,
            headers={"Authorization": f"Bearer {bearer_token}"},
            timeout=20.0,
        )

    async def close(self) -> None:
        await self._client.aclose()

    async def _get(self, path: str, params: dict) -> dict:
        try:
            r = await self._client.get(path, params=params)
        except httpx.HTTPError as e:
            raise XApiError(f"network error calling X ({type(e).__name__})") from None
        if r.status_code == 429:
            reset = r.headers.get("x-rate-limit-reset")
            retry_at = float(reset) if reset and reset.isdigit() else time.time() + 15 * 60
            raise XRateLimited(retry_at)
        if r.status_code == 404:
            raise XNotFound(path.split("/")[1] if "/" in path else path)
        if r.status_code in (401, 403):
            raise XApiError(f"X refused the request (status {r.status_code}). Check X_BEARER_TOKEN and your plan.")
        if r.status_code >= 400:
            raise XApiError(f"X API returned status {r.status_code}")
        try:
            return r.json()
        except ValueError:
            raise XApiError("X API returned something that isn't JSON") from None

    async def get_user(self, username: str) -> tuple[str, str] | None:
        """Look up an account. Returns (x_user_id, exact_username) or None if it doesn't exist."""
        try:
            data = await self._get(f"/users/by/username/{username}", {})
        except XNotFound:
            return None
        user = data.get("data")
        if not user:
            return None
        return str(user["id"]), user["username"]

    async def lookup_user(self, username: str) -> dict | None:
        """{'id', 'username', 'name'} for an account, or None if it doesn't exist."""
        try:
            data = await self._get(f"/users/by/username/{username}", {"user.fields": "name"})
        except XNotFound:
            return None
        user = data.get("data")
        if not user:
            return None
        return {"id": str(user["id"]), "username": user["username"], "name": user.get("name")}

    async def user_posts(self, user_id: str, since_id: str | None = None, include_all: bool = False,
                         max_results: int = 100, max_pages: int = 3) -> list[Post]:
        """An account's newest posts (newest first). Without include_all, replies
        and reposts are left out."""
        params = {
            "max_results": max(5, min(100, max_results)),
            "tweet.fields": "created_at,note_tweet,referenced_tweets,attachments",
            "expansions": "attachments.media_keys",
            "media.fields": "type,url,preview_image_url",
        }
        if since_id:
            params["since_id"] = since_id
        if not include_all:
            params["exclude"] = "replies,retweets"
        posts: list[Post] = []
        for _ in range(max_pages):
            data = await self._get(f"/users/{user_id}/tweets", params)
            media = {m["media_key"]: m for m in (data.get("includes") or {}).get("media", [])}
            for t in data.get("data") or []:
                text = (t.get("note_tweet") or {}).get("text") or t.get("text") or ""
                refs = {r.get("type") for r in t.get("referenced_tweets") or []}
                kind = ("repost" if "retweeted" in refs else "reply" if "replied_to" in refs
                        else "quote" if "quoted" in refs else "post")
                photo = None
                for key in (t.get("attachments") or {}).get("media_keys", []):
                    m = media.get(key) or {}
                    photo = m.get("url") or m.get("preview_image_url")
                    if photo:
                        break
                posts.append(Post(str(t["id"]), text, _parse_time(t.get("created_at"), str(t["id"])), photo, kind))
            token = (data.get("meta") or {}).get("next_token")
            if not token or max_results < 100:
                break
            params["pagination_token"] = token
        return posts

    async def get_post_info(self, tweet_id: str) -> tuple[str | None, PostAuthor | None]:
        """(conversation_id, author) for a post, in one request."""
        try:
            data = await self._get(f"/tweets/{tweet_id}", {
                "tweet.fields": "conversation_id,author_id",
                "expansions": "author_id",
                "user.fields": "name,username",
            })
        except XNotFound:
            return None, None
        tweet = data.get("data") or {}
        users = (data.get("includes") or {}).get("users") or []
        author = None
        for u in users:
            if u.get("id") == tweet.get("author_id"):
                author = PostAuthor(name=u.get("name"), username=u.get("username"))
        return tweet.get("conversation_id"), author

    async def get_conversation_id(self, tweet_id: str) -> str | None:
        try:
            data = await self._get(f"/tweets/{tweet_id}", {"tweet.fields": "conversation_id"})
        except XNotFound:
            return None
        tweet = data.get("data") or {}
        return tweet.get("conversation_id")

    async def search_replies(self, conversation_id: str, since_id: str | None = None,
                             max_pages: int = 10, authors: list[str] | None = None,
                             start_time: float | None = None, end_time: float | None = None,
                             ) -> tuple[list[Reply], str | None]:
        """Replies in the post's thread. Returns (replies, newest_id).

        With authors (X names or account IDs), only replies from those accounts
        are fetched, so X only bills for those posts and spam is never read.
        start_time (included) and end_time (excluded) limit it to a time window.
        Uses recent search, which covers 7 days, plenty for a 12 hour raid.
        """
        if authors is None:
            return await self._search(f"conversation_id:{conversation_id} is:reply", since_id, max_pages,
                                      start_time, end_time)
        replies: list[Reply] = []
        newest_id = None
        for query in author_queries(conversation_id, authors):
            found, newest = await self._search(query, since_id, max_pages, start_time, end_time)
            replies += found
            if newest and (newest_id is None or int(newest) > int(newest_id)):
                newest_id = newest
        return replies, newest_id

    async def _search(self, query: str, since_id: str | None, max_pages: int,
                      start_time: float | None = None, end_time: float | None = None,
                      ) -> tuple[list[Reply], str | None]:
        # No author profiles are requested: X may bill each profile as a user
        # read. Replies are matched to members by X account ID instead.
        params = {
            "query": query,
            "max_results": 100,
            "tweet.fields": "author_id,created_at,conversation_id",
        }
        if since_id:
            params["since_id"] = since_id
        if start_time is not None:
            params["start_time"] = x_time(start_time)
        if end_time is not None:
            params["end_time"] = x_time(end_time)
        replies: list[Reply] = []
        newest_id = None
        for _ in range(max_pages):
            data = await self._get("/tweets/search/recent", params)
            meta = data.get("meta") or {}
            if newest_id is None and meta.get("newest_id"):
                newest_id = meta["newest_id"]
            for t in data.get("data") or []:
                replies.append(
                    Reply(
                        tweet_id=str(t["id"]),
                        author_id=str(t["author_id"]),
                        author_username=None,
                        created_at=_parse_time(t.get("created_at"), str(t["id"])),
                    )
                )
            token = meta.get("next_token")
            if not token:
                break
            params["next_token"] = token
        return replies, newest_id
