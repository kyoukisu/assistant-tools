"""CLI command handlers for `kit x` returning standard JSON CommandResult objects."""

from __future__ import annotations

from pathlib import Path
import sys
import time
from typing import Any

from assistant_tools.models import AppConfig, CommandResult
from assistant_tools.x.client import XClient
from assistant_tools.x.cookies import (
    default_cookie_cache_path,
    fetch_cookies_from_cdp,
    load_cookies,
    resolve_cdp_url,
    sync_cookies_from_cdp,
)
from assistant_tools.x.errors import XError
from assistant_tools.x.parser import normalize_list_id, normalize_tweet_id, normalize_user_identifier


def _validate_limit(limit: int, *, minimum: int = 1, name: str = "limit") -> int:
    if limit < minimum:
        raise XError("x_invalid_input", f"--{name} must be >= {minimum} (got {limit})", exit_code=2)
    return limit


def _ok(command: str, data: dict[str, Any], meta: dict[str, Any] | None = None) -> CommandResult:
    return CommandResult(
        ok=True,
        command=command,
        provider="x",
        data=data,
        error=None,
        meta=meta or {},
    )


def _client(config: AppConfig, *, cdp_url: str | None = None) -> XClient:
    return XClient(
        config.x,
        cdp_url_override=cdp_url,
        proxy=config.network.proxy or None,
    )


def auth_sync(config: AppConfig, *, cdp_url: str | None = None) -> CommandResult:
    bundle = sync_cookies_from_cdp(config.x, cdp_url_override=cdp_url)
    cache_path = default_cookie_cache_path(config.x)
    return _ok(
        "x.auth.sync",
        {
            "synced": True,
            "source": bundle.source,
            "cookie_count": bundle.cookie_count,
            "cache_path": str(cache_path),
        },
        {"cdp_url": resolve_cdp_url(config.x, cdp_url)},
    )


def auth_status(config: AppConfig, *, cdp_url: str | None = None, verify: bool = True) -> CommandResult:
    resolved_cdp = resolve_cdp_url(config.x, cdp_url)
    cache_path = default_cookie_cache_path(config.x)
    cdp_reachable = False
    cdp_has_session = False
    if resolved_cdp:
        try:
            cdp_cookies = fetch_cookies_from_cdp(resolved_cdp, timeout=2.0)
            cdp_reachable = True
            cdp_has_session = bool(cdp_cookies.get("auth_token") and cdp_cookies.get("ct0"))
        except XError:
            cdp_reachable = False

    bundle = load_cookies(config.x, cdp_url_override=cdp_url)
    age_seconds: int | None = None
    if bundle.fetched_at is not None:
        age_seconds = max(0, int(time.time() - bundle.fetched_at))

    data: dict[str, Any] = {
        "authenticated": True,
        "source": bundle.source,
        "stale_cache": bundle.stale_cache,
        "cookie_count": bundle.cookie_count,
        "cache_path": str(cache_path),
        "cache_age_seconds": age_seconds,
        "cdp_url": resolved_cdp or None,
        "cdp_reachable": cdp_reachable,
        "cdp_has_session": cdp_has_session,
    }
    if verify:
        client = XClient(config.x, cookies=bundle, cdp_url_override=cdp_url, proxy=config.network.proxy or None)
        data["account"] = client.fetch_me()
        active = client.cookie_bundle
        data["source"] = active.source
        data["stale_cache"] = active.stale_cache
        data["cookie_count"] = active.cookie_count
        if active.fetched_at is not None:
            data["cache_age_seconds"] = max(0, int(time.time() - active.fetched_at))
    return _ok("x.auth.status", data)


def me(config: AppConfig, *, full: bool = False) -> CommandResult:
    client = _client(config)
    profile = client.fetch_me(full=full)
    return _ok(
        "x.me",
        {"user": profile},
        {"auth_source": client.cookie_bundle.source, "stale_cache": client.cookie_bundle.stale_cache},
    )


def feed(
    config: AppConfig,
    *,
    feed_type: str = "for-you",
    limit: int = 20,
    cursor: str | None = None,
    full: bool = False,
) -> CommandResult:
    _validate_limit(limit)
    client = _client(config)
    tweets, next_cursor = client.fetch_feed(feed_type=feed_type, limit=limit, cursor=cursor, full=full)
    return _ok(
        "x.feed",
        {"tweets": tweets, "count": len(tweets), "next_cursor": next_cursor},
        {"type": feed_type, "limit": limit, "full": full},
    )


def search(
    config: AppConfig,
    *,
    query: str,
    tab: str = "top",
    limit: int = 20,
    cursor: str | None = None,
    full: bool = False,
) -> CommandResult:
    _validate_limit(limit)
    client = _client(config)
    if tab.lower() == "people":
        users, next_cursor = client.fetch_search_people(query, limit=limit, cursor=cursor, full=full)
        return _ok(
            "x.search",
            {"users": users, "count": len(users), "next_cursor": next_cursor},
            {"query": query, "tab": tab, "limit": limit, "full": full},
        )
    tweets, next_cursor = client.fetch_search(query, tab=tab, limit=limit, cursor=cursor, full=full)
    return _ok(
        "x.search",
        {"tweets": tweets, "count": len(tweets), "next_cursor": next_cursor},
        {"query": query, "tab": tab, "limit": limit, "full": full},
    )


def tweet(
    config: AppConfig,
    *,
    target: str,
    limit: int = 20,
    cursor: str | None = None,
    full: bool = False,
) -> CommandResult:
    _validate_limit(limit, minimum=0, name="replies")
    tweet_id = normalize_tweet_id(target)
    client = _client(config)
    focal, ancestors, replies, next_cursor = client.fetch_tweet_detail(
        tweet_id,
        replies_limit=limit,
        cursor=cursor,
        full=full,
    )
    payload: dict[str, Any] = {
        "tweet": focal,
        "replies": replies,
        "reply_count": len(replies),
        "next_cursor": next_cursor,
    }
    if ancestors:
        payload["ancestors"] = ancestors
    return _ok(
        "x.tweet",
        payload,
        {"tweet_id": tweet_id, "replies_limit": limit, "full": full},
    )


def user(config: AppConfig, *, target: str, full: bool = False) -> CommandResult:
    ident = normalize_user_identifier(target)
    client = _client(config)
    profile = client.fetch_user(ident, full=full)
    return _ok("x.user", {"user": profile}, {"target": ident, "full": full})


def user_tweets(
    config: AppConfig,
    *,
    target: str,
    limit: int = 20,
    cursor: str | None = None,
    full: bool = False,
    include_replies: bool = False,
    no_retweets: bool = False,
) -> CommandResult:
    _validate_limit(limit)
    ident = normalize_user_identifier(target)
    client = _client(config)
    user_id = client.resolve_user_id(ident)
    tweets, next_cursor = client.fetch_user_tweets(
        user_id,
        limit=limit,
        cursor=cursor,
        full=full,
        include_replies=include_replies,
        no_retweets=no_retweets,
    )
    return _ok(
        "x.user-tweets",
        {"user_id": user_id, "tweets": tweets, "count": len(tweets), "next_cursor": next_cursor},
        {
            "target": ident,
            "limit": limit,
            "full": full,
            "include_replies": include_replies,
            "no_retweets": no_retweets,
        },
    )


def user_likes(
    config: AppConfig,
    *,
    target: str | None = None,
    limit: int = 20,
    cursor: str | None = None,
    full: bool = False,
) -> CommandResult:
    _validate_limit(limit)
    client = _client(config)
    if target:
        ident = normalize_user_identifier(target)
        user_id = client.resolve_user_id(ident)
    else:
        profile = client.fetch_me()
        ident = str(profile.get("handle") or profile["id"])
        user_id = str(profile["id"])
    tweets, next_cursor = client.fetch_user_likes(user_id, limit=limit, cursor=cursor, full=full)
    return _ok(
        "x.user-likes",
        {"user_id": user_id, "tweets": tweets, "count": len(tweets), "next_cursor": next_cursor},
        {"target": ident, "limit": limit, "full": full},
    )


def followers(
    config: AppConfig,
    *,
    target: str,
    limit: int = 20,
    cursor: str | None = None,
    full: bool = False,
) -> CommandResult:
    _validate_limit(limit)
    ident = normalize_user_identifier(target)
    client = _client(config)
    user_id = client.resolve_user_id(ident)
    users, next_cursor = client.fetch_followers(user_id, limit=limit, cursor=cursor, full=full)
    return _ok(
        "x.followers",
        {"user_id": user_id, "users": users, "count": len(users), "next_cursor": next_cursor},
        {"target": ident, "limit": limit},
    )


def following(
    config: AppConfig,
    *,
    target: str,
    limit: int = 20,
    cursor: str | None = None,
    full: bool = False,
) -> CommandResult:
    _validate_limit(limit)
    ident = normalize_user_identifier(target)
    client = _client(config)
    user_id = client.resolve_user_id(ident)
    users, next_cursor = client.fetch_following(user_id, limit=limit, cursor=cursor, full=full)
    return _ok(
        "x.following",
        {"user_id": user_id, "users": users, "count": len(users), "next_cursor": next_cursor},
        {"target": ident, "limit": limit},
    )


def bookmarks(
    config: AppConfig,
    *,
    limit: int = 20,
    cursor: str | None = None,
    full: bool = False,
) -> CommandResult:
    _validate_limit(limit)
    client = _client(config)
    tweets, next_cursor = client.fetch_bookmarks(limit=limit, cursor=cursor, full=full)
    return _ok(
        "x.bookmarks",
        {"tweets": tweets, "count": len(tweets), "next_cursor": next_cursor},
        {"limit": limit, "full": full},
    )


def lists(config: AppConfig) -> CommandResult:
    client = _client(config)
    items = client.fetch_lists()
    return _ok("x.lists", {"lists": items, "count": len(items)})


def list_tweets(
    config: AppConfig,
    *,
    list_id: str,
    limit: int = 20,
    cursor: str | None = None,
    full: bool = False,
) -> CommandResult:
    _validate_limit(limit)
    resolved_id = normalize_list_id(list_id)
    client = _client(config)
    tweets, next_cursor = client.fetch_list_tweets(resolved_id, limit=limit, cursor=cursor, full=full)
    return _ok(
        "x.list-tweets",
        {"list_id": resolved_id, "tweets": tweets, "count": len(tweets), "next_cursor": next_cursor},
        {"limit": limit, "full": full},
    )


def news(config: AppConfig, *, limit: int = 20) -> CommandResult:
    _validate_limit(limit)
    client = _client(config)
    stories = client.fetch_news(limit=limit)
    return _ok("x.news", {"stories": stories, "count": len(stories)}, {"limit": limit})


def post(
    config: AppConfig,
    *,
    text: str = "",
    text_file: str | None = None,
    reply_to: str | None = None,
    quote: str | None = None,
    media: list[Path] | None = None,
) -> CommandResult:
    if text_file is not None:
        if text.strip():
            raise XError("x_invalid_input", "Provide either positional text or --text-file, not both", exit_code=2)
        if text_file == "-":
            raw_text = sys.stdin.read()
        else:
            path = Path(text_file).expanduser()
            if not path.is_file():
                raise XError("x_invalid_input", f"Text file not found: {path}", exit_code=2)
            raw_text = path.read_text(encoding="utf-8")
    else:
        raw_text = text

    cleaned = raw_text.strip()
    media_list = list(media or [])
    if not cleaned and not media_list:
        raise XError("x_invalid_input", "Post requires text, --text-file, or at least one --media file", exit_code=2)
    if len(media_list) > 4:
        raise XError("x_invalid_input", "X allows at most 4 media attachments per post", exit_code=2)
    reply_id = normalize_tweet_id(reply_to) if reply_to else None
    quote_id = normalize_tweet_id(quote) if quote else None
    if reply_id and quote_id:
        raise XError("x_invalid_input", "Cannot combine --reply-to and --quote in one post", exit_code=2)
    client = _client(config)
    created = client.create_tweet(
        cleaned,
        reply_to_id=reply_id,
        quote_tweet_id=quote_id,
        media_paths=media_list,
    )
    return _ok("x.post", created, {"reply_to": reply_id, "quote": quote_id})


def delete(config: AppConfig, *, target: str) -> CommandResult:
    tweet_id = normalize_tweet_id(target)
    client = _client(config)
    client.delete_tweet(tweet_id)
    return _ok("x.delete", {"deleted": True, "id": tweet_id})


def like(config: AppConfig, *, target: str) -> CommandResult:
    tweet_id = normalize_tweet_id(target)
    client = _client(config)
    already = client.like_tweet(tweet_id)
    data: dict[str, Any] = {"liked": True, "id": tweet_id}
    if already:
        data["already_done"] = True
    return _ok("x.like", data)


def unlike(config: AppConfig, *, target: str) -> CommandResult:
    tweet_id = normalize_tweet_id(target)
    client = _client(config)
    client.unlike_tweet(tweet_id)
    return _ok("x.unlike", {"liked": False, "id": tweet_id})


def retweet(config: AppConfig, *, target: str) -> CommandResult:
    tweet_id = normalize_tweet_id(target)
    client = _client(config)
    already = client.retweet(tweet_id)
    data: dict[str, Any] = {"retweeted": True, "id": tweet_id}
    if already:
        data["already_done"] = True
    return _ok("x.retweet", data)


def unretweet(config: AppConfig, *, target: str) -> CommandResult:
    tweet_id = normalize_tweet_id(target)
    client = _client(config)
    client.unretweet(tweet_id)
    return _ok("x.unretweet", {"retweeted": False, "id": tweet_id})


def bookmark(config: AppConfig, *, target: str) -> CommandResult:
    tweet_id = normalize_tweet_id(target)
    client = _client(config)
    already = client.bookmark_tweet(tweet_id)
    data: dict[str, Any] = {"bookmarked": True, "id": tweet_id}
    if already:
        data["already_done"] = True
    return _ok("x.bookmark", data)


def unbookmark(config: AppConfig, *, target: str) -> CommandResult:
    tweet_id = normalize_tweet_id(target)
    client = _client(config)
    client.unbookmark_tweet(tweet_id)
    return _ok("x.unbookmark", {"bookmarked": False, "id": tweet_id})


def follow(config: AppConfig, *, target: str) -> CommandResult:
    ident = normalize_user_identifier(target)
    client = _client(config)
    user_id = client.resolve_user_id(ident)
    client.follow_user(user_id)
    return _ok("x.follow", {"following": True, "user_id": user_id, "target": ident})


def unfollow(config: AppConfig, *, target: str) -> CommandResult:
    ident = normalize_user_identifier(target)
    client = _client(config)
    user_id = client.resolve_user_id(ident)
    client.unfollow_user(user_id)
    return _ok("x.unfollow", {"following": False, "user_id": user_id, "target": ident})
