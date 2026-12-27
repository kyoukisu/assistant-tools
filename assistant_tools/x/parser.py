"""Parsing, normalization, and text-weight helpers for X GraphQL responses."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from datetime import datetime, timezone
import re
from typing import Any
import unicodedata
from urllib.parse import quote, urlparse

from assistant_tools.x.errors import XError
from assistant_tools.x.graphql import CREATE_NOTE_TWEET_OPERATION, CREATE_TWEET_OPERATION

STANDARD_TWEET_WEIGHT_LIMIT = 280
_TRANSFORMED_URL_LENGTH = 23
_WEIGHT_ONE_RANGES = (
    (0x0000, 0x10FF),
    (0x2000, 0x200D),
    (0x2010, 0x201F),
    (0x2032, 0x2037),
)
_COMMON_TLDS = (
    "com|org|net|edu|gov|mil|int|io|co|ai|app|dev|me|tv|gg|xyz|info|biz|tech|cloud|"
    "news|live|shop|store|site|online|blog|page|link|so|sh|to|ly|gl|be|de|uk|fr|jp|"
    "cn|kr|ca|au|in|br|es|it|nl|se|ch|ru|pl|tw|hk|sg|eu|us|nz|id|vn|th|mx|ar|cl|za|"
    "pro|club|top|icu|vip|cc|fm|im|is|la|vc|ws|ag|am|at|cz|dk|fi|gr|hu|ie|il|no|pt|"
    "ro|sk|tr|ua|ac|pub|run|bot|fun|wtf|lol|new|now|one|art|inc|nyc|ooo|tel|xxx"
)
_PROTOCOL_URL = r"(?<![\w@])https?://[^\s<>{}\[\]\"']+"
_BARE_URL = (
    r"(?<![\w@/.#])"
    r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+"
    rf"(?:{_COMMON_TLDS}|xn--[a-z0-9-]{{2,59}})"
    r"(?![\w@])"
    r"(?::\d{1,5})?(?:[/?#][^\s<>{}\[\]\"']*)?"
)
_URL_RE = re.compile(rf"(?:{_PROTOCOL_URL}|{_BARE_URL})", re.IGNORECASE)
_TRAILING_URL_PUNCTUATION = ".,!?:;'\""
_EMOJI_BASE_RANGES = (
    (0x2190, 0x21FF),
    (0x2300, 0x23FF),
    (0x25AA, 0x25FE),
    (0x2600, 0x27BF),
    (0x2934, 0x2935),
    (0x2B05, 0x2B55),
    (0x1F000, 0x1FAFF),
    (0x1FC00, 0x1FFFF),
)
_EMOJI_BASES = {0x203C, 0x2049, 0x2122, 0x2139, 0x3030, 0x303D, 0x3297, 0x3299}
_TEXT_DEFAULT_EMOJI_BASES = {0x00A9, 0x00AE}

_STATUS_URL_RE = re.compile(r"/(?:status|statuses)/(\d+)")
_LIST_URL_RE = re.compile(r"/lists/(\d+)")
_HANDLE_RE = re.compile(r"^[A-Za-z0-9_]{1,30}$")


def normalize_tweet_id(value: str) -> str:
    raw = value.strip()
    if raw.isdigit():
        return raw
    match = _STATUS_URL_RE.search(raw)
    if match:
        return match.group(1)
    raise XError(
        "x_invalid_input",
        f"Invalid tweet ID or URL: {value!r}",
        exit_code=2,
        hint="Pass a numeric tweet ID or an x.com/<user>/status/<id> URL.",
    )


def normalize_list_id(value: str) -> str:
    raw = value.strip()
    if raw.isdigit():
        return raw
    match = _LIST_URL_RE.search(raw)
    if match:
        return match.group(1)
    raise XError(
        "x_invalid_input",
        f"Invalid list ID or URL: {value!r}",
        exit_code=2,
        hint="Pass a numeric X List ID or an https://x.com/i/lists/<id> URL.",
    )


def normalize_user_identifier(value: str) -> str:
    raw = value.strip()
    if raw.startswith(("http://", "https://")):
        parsed = urlparse(raw)
        segments = [seg for seg in parsed.path.split("/") if seg]
        if segments and segments[0].lower() not in ("i", "home", "search", "explore", "settings"):
            raw = segments[0]
    raw = raw.lstrip("@").strip()
    if raw.isdigit() or _HANDLE_RE.match(raw):
        return raw
    raise XError(
        "x_invalid_input",
        f"Invalid user handle, ID, or URL: {value!r}",
        exit_code=2,
        hint="Pass @handle, handle, numeric user ID, or https://x.com/<handle>.",
    )


def deep_get(data: Any, *keys: Any) -> Any:
    current = data
    for key in keys:
        if isinstance(key, int):
            if isinstance(current, list) and 0 <= key < len(current):
                current = current[key]
            else:
                return None
        elif isinstance(current, dict):
            current = current.get(key)
        else:
            return None
    return current


def parse_int(value: Any, default: int = 0) -> int:
    if value is None or isinstance(value, bool):
        return default
    try:
        text = str(value).replace(",", "").strip()
        if not text:
            return default
        num = float(text)
        if num != num or num in (float("inf"), float("-inf")):
            return default
        return int(num)
    except (TypeError, ValueError, OverflowError):
        return default


def _opt_str(value: Any) -> str | None:
    return value if isinstance(value, str) and value else None


def _opt_bool(value: Any) -> bool | None:
    return value if isinstance(value, bool) else None


def _format_iso_timestamp(raw: Any) -> str:
    text = str(raw or "").strip()
    if not text:
        return ""
    try:
        dt = datetime.strptime(text, "%a %b %d %H:%M:%S %z %Y").astimezone(timezone.utc)
        return dt.strftime("%Y-%m-%dT%H:%M:%SZ")
    except ValueError:
        return text


def _clean_tweet_text(
    text: str,
    actual_data: dict[str, Any],
    actual_legacy: dict[str, Any],
    *,
    quoted_id: str | None = None,
) -> tuple[str, list[str]]:
    """Expand t.co URLs in text and strip redundant trailing media/quote t.co links."""
    url_entities: list[dict[str, Any]] = []
    for raw_list in (
        deep_get(actual_data, "note_tweet", "note_tweet_results", "result", "entity_set", "urls"),
        deep_get(actual_legacy, "entities", "urls"),
    ):
        if isinstance(raw_list, list):
            for entry in raw_list:
                if isinstance(entry, dict):
                    url_entities.append(entry)

    cleaned = text
    expanded_urls: list[str] = []
    seen_urls: set[str] = set()
    for entity in url_entities:
        short = _opt_str(entity.get("url"))
        expanded = _opt_str(entity.get("expanded_url"))
        if not expanded:
            continue
        is_quote_link = bool(quoted_id and _STATUS_URL_RE.search(expanded) and _STATUS_URL_RE.search(expanded).group(1) == quoted_id)  # type: ignore[union-attr]
        if short and short in cleaned:
            if is_quote_link:
                cleaned = cleaned.replace(short, "")
            else:
                cleaned = cleaned.replace(short, expanded)
        if not is_quote_link and expanded not in seen_urls:
            seen_urls.add(expanded)
            expanded_urls.append(expanded)

    for media_list in (
        deep_get(actual_legacy, "extended_entities", "media"),
        deep_get(actual_legacy, "entities", "media"),
    ):
        if not isinstance(media_list, list):
            continue
        for item in media_list:
            if not isinstance(item, dict):
                continue
            media_short = _opt_str(item.get("url"))
            if media_short and media_short in cleaned:
                cleaned = cleaned.replace(media_short, "")

    cleaned = re.sub(r"[ \t]+\n", "\n", cleaned).strip()
    return cleaned, expanded_urls


def _trim_url_end(url: str) -> int:
    end = len(url)
    while end:
        prev = end
        while end and url[end - 1] in _TRAILING_URL_PUNCTUATION:
            end -= 1
        for opening, closing in (("(", ")"), ("[", "]"), ("{", "}")):
            while end and url[end - 1] == closing and url[:end].count(closing) > url[:end].count(opening):
                end -= 1
        if end == prev:
            break
    return end


def _url_spans(text: str) -> Iterator[tuple[int, int]]:
    for match in _URL_RE.finditer(text):
        end = match.start() + _trim_url_end(match.group(0))
        if end > match.start():
            yield match.start(), end


def _is_emoji_base(codepoint: int) -> bool:
    return codepoint in _EMOJI_BASES or any(s <= codepoint <= e for s, e in _EMOJI_BASE_RANGES)


def _consume_emoji_suffix(text: str, index: int, limit: int) -> int:
    while index < limit and (
        ord(text[index]) in (0xFE0E, 0xFE0F)
        or 0x1F3FB <= ord(text[index]) <= 0x1F3FF
        or 0xE0020 <= ord(text[index]) <= 0xE007F
    ):
        index += 1
    return index


def _emoji_sequence_end(text: str, index: int, limit: int) -> int | None:
    cp = ord(text[index])
    if text[index] in "#*0123456789":
        cur = index + 1
        if cur < limit and ord(text[cur]) == 0xFE0F:
            cur += 1
        if cur < limit and ord(text[cur]) == 0x20E3:
            return cur + 1
        return None
    if 0x1F1E6 <= cp <= 0x1F1FF:
        if index + 1 < limit and 0x1F1E6 <= ord(text[index + 1]) <= 0x1F1FF:
            return index + 2
        return index + 1
    if cp in _TEXT_DEFAULT_EMOJI_BASES:
        if index + 1 < limit and ord(text[index + 1]) == 0xFE0F:
            return _consume_emoji_suffix(text, index + 2, limit)
        return None
    if not _is_emoji_base(cp):
        return None
    cur = _consume_emoji_suffix(text, index + 1, limit)
    while cur + 1 < limit and ord(text[cur]) == 0x200D:
        if not _is_emoji_base(ord(text[cur + 1])):
            break
        cur = _consume_emoji_suffix(text, cur + 2, limit)
    return cur


def _weighted_segment(text: str, start: int, end: int) -> int:
    weight = 0
    idx = start
    while idx < end:
        emoji_end = _emoji_sequence_end(text, idx, end)
        if emoji_end is not None:
            weight += 2
            idx = emoji_end
            continue
        cp = ord(text[idx])
        weight += 1 if any(s <= cp <= e for s, e in _WEIGHT_ONE_RANGES) else 2
        idx += 1
    return weight


def tweet_weighted_length(text: str) -> int:
    normalized = unicodedata.normalize("NFC", text)
    weight = 0
    cursor = 0
    for start, end in _url_spans(normalized):
        weight += _weighted_segment(normalized, cursor, start)
        weight += _TRANSFORMED_URL_LENGTH
        cursor = end
    return weight + _weighted_segment(normalized, cursor, len(normalized))


def tweet_create_route(text: str) -> tuple[str, int]:
    length = tweet_weighted_length(text)
    op = CREATE_NOTE_TWEET_OPERATION if length > STANDARD_TWEET_WEIGHT_LIMIT else CREATE_TWEET_OPERATION
    return op, length


def _best_mp4_url(variants: Any) -> str | None:
    if not isinstance(variants, list):
        return None
    best_url: str | None = None
    best_rate = -1
    for variant in variants:
        if not isinstance(variant, dict) or variant.get("content_type") != "video/mp4":
            continue
        url = variant.get("url")
        if not isinstance(url, str) or not url.startswith(("https://", "http://")):
            continue
        rate = parse_int(variant.get("bitrate"), 0)
        if rate > best_rate:
            best_rate = rate
            best_url = url
    return best_url


def _extract_media(legacy: dict[str, Any]) -> list[dict[str, Any]]:
    media: list[dict[str, Any]] = []
    for item in deep_get(legacy, "extended_entities", "media") or []:
        if not isinstance(item, dict):
            continue
        mtype = str(item.get("type") or "")
        if mtype == "photo":
            entry: dict[str, Any] = {
                "type": "photo",
                "url": str(item.get("media_url_https") or ""),
            }
        elif mtype in ("video", "animated_gif"):
            variants = deep_get(item, "video_info", "variants")
            url = _best_mp4_url(variants) or str(item.get("media_url_https") or "")
            entry = {
                "type": mtype,
                "url": url,
            }
            poster = _opt_str(item.get("media_url_https"))
            if poster and poster != url:
                entry["poster_url"] = poster
            dur = parse_int(deep_get(item, "video_info", "duration_millis"), 0)
            if dur > 0:
                entry["duration_ms"] = dur
        else:
            continue
        alt = _opt_str(item.get("ext_alt_text"))
        if alt:
            entry["alt_text"] = alt
        media.append(entry)
    return media


def _extract_article(tweet_data: dict[str, Any]) -> tuple[str | None, str | None]:
    article = deep_get(tweet_data, "article", "article_results", "result")
    if not isinstance(article, dict):
        return None, None
    title = _opt_str(article.get("title"))
    plain = _opt_str(article.get("plain_text"))
    content_state = article.get("content_state")
    if not isinstance(content_state, dict):
        return title, plain

    blocks = content_state.get("blocks")
    if not isinstance(blocks, list):
        return title, plain

    parts: list[str] = []
    ordered_idx = 0
    for block in blocks:
        if not isinstance(block, dict):
            continue
        btype = str(block.get("type") or "unstyled")
        text = str(block.get("text") or "").strip()
        if not text:
            continue
        if btype != "ordered-list-item":
            ordered_idx = 0
        if btype == "header-one":
            parts.append(f"# {text}")
        elif btype == "header-two":
            parts.append(f"## {text}")
        elif btype == "header-three":
            parts.append(f"### {text}")
        elif btype == "blockquote":
            parts.append(f"> {text}")
        elif btype == "unordered-list-item":
            parts.append(f"- {text}")
        elif btype == "ordered-list-item":
            ordered_idx += 1
            parts.append(f"{ordered_idx}. {text}")
        elif btype == "code-block":
            parts.append(f"```\n{text}\n```")
        else:
            parts.append(text)
    return title, ("\n\n".join(parts) if parts else plain)


def _unwrap_visibility(result: dict[str, Any]) -> dict[str, Any]:
    if result.get("__typename") == "TweetWithVisibilityResults" and isinstance(result.get("tweet"), dict):
        return result["tweet"]
    return result


def parse_user_result(user_data: dict[str, Any], *, full: bool = False) -> dict[str, Any] | None:
    if not isinstance(user_data, dict) or user_data.get("__typename") == "UserUnavailable":
        return None
    rest_id = _opt_str(user_data.get("rest_id"))
    if not rest_id:
        return None

    legacy = user_data.get("legacy") if isinstance(user_data.get("legacy"), dict) else {}
    core = user_data.get("core") if isinstance(user_data.get("core"), dict) else {}
    avatar = user_data.get("avatar") if isinstance(user_data.get("avatar"), dict) else {}
    location_obj = user_data.get("location") if isinstance(user_data.get("location"), dict) else {}
    profile_bio = user_data.get("profile_bio") if isinstance(user_data.get("profile_bio"), dict) else {}
    website = user_data.get("website") if isinstance(user_data.get("website"), dict) else {}
    rel_counts = user_data.get("relationship_counts") if isinstance(user_data.get("relationship_counts"), dict) else {}
    tweet_counts = user_data.get("tweet_counts") if isinstance(user_data.get("tweet_counts"), dict) else {}
    action_counts = user_data.get("action_counts") if isinstance(user_data.get("action_counts"), dict) else {}
    perspectives = user_data.get("relationship_perspectives") if isinstance(user_data.get("relationship_perspectives"), dict) else {}
    verification = user_data.get("verification") if isinstance(user_data.get("verification"), dict) else {}

    screen_name = str(core.get("screen_name") or legacy.get("screen_name") or "")
    name = str(core.get("name") or legacy.get("name") or "")
    bio = str(legacy.get("description") or profile_bio.get("description") or "")
    following = _opt_bool(legacy.get("following"))
    if following is None:
        following = _opt_bool(perspectives.get("following"))
    followed_by = _opt_bool(legacy.get("followed_by"))
    if followed_by is None:
        followed_by = _opt_bool(perspectives.get("followed_by"))

    out: dict[str, Any] = {
        "id": rest_id,
        "handle": screen_name,
        "name": name,
        "url": f"https://x.com/{screen_name}" if screen_name else "",
        "bio": bio,
        "verified": bool(
            user_data.get("is_blue_verified")
            or legacy.get("verified")
            or verification.get("verified")
        ),
        "followers": max(
            parse_int(legacy.get("followers_count")),
            parse_int(rel_counts.get("followers")),
        ),
        "following": max(
            parse_int(legacy.get("friends_count")),
            parse_int(rel_counts.get("following")),
        ),
        "tweets": max(
            parse_int(legacy.get("statuses_count")),
            parse_int(tweet_counts.get("tweets")),
        ),
    }
    if following is not None:
        out["viewer_following"] = following
    if followed_by is not None:
        out["viewer_followed_by"] = followed_by
    if full:
        out["location"] = str(location_obj.get("location") or legacy.get("location") or "")
        out["website"] = str(
            deep_get(profile_bio, "entities", "url", "urls", 0, "expanded_url")
            or deep_get(legacy, "entities", "url", "urls", 0, "expanded_url")
            or website.get("url")
            or ""
        )
        out["likes"] = max(
            parse_int(legacy.get("favourites_count")),
            parse_int(action_counts.get("favorites_count")),
        )
        out["created_at"] = _format_iso_timestamp(core.get("created_at") or legacy.get("created_at"))
        out["avatar_url"] = str(avatar.get("image_url") or legacy.get("profile_image_url_https") or "")
    return out


def parse_tweet_result(
    result: dict[str, Any],
    *,
    full: bool = False,
    depth: int = 0,
) -> dict[str, Any] | None:
    if depth > 2 or not isinstance(result, dict):
        return None
    tweet_data = _unwrap_visibility(result)
    if tweet_data.get("__typename") == "TweetTombstone":
        return None

    legacy = tweet_data.get("legacy")
    core = tweet_data.get("core")
    if not isinstance(legacy, dict) or not isinstance(core, dict):
        return None

    user = deep_get(core, "user_results", "result")
    user = user if isinstance(user, dict) else {}
    user_legacy = user.get("legacy") if isinstance(user.get("legacy"), dict) else {}
    user_core = user.get("core") if isinstance(user.get("core"), dict) else {}

    rt_raw = deep_get(legacy, "retweeted_status_result", "result")
    is_retweet = isinstance(rt_raw, dict)
    actual_data = tweet_data
    actual_legacy = legacy
    actual_user = user
    actual_user_legacy = user_legacy
    retweeted_by: str | None = None

    if is_retweet and isinstance(rt_raw, dict):
        retweeted_by = str(user_core.get("screen_name") or user_legacy.get("screen_name") or "") or None
        unwrapped_rt = _unwrap_visibility(rt_raw)
        rt_legacy = unwrapped_rt.get("legacy")
        rt_core = unwrapped_rt.get("core")
        if isinstance(rt_legacy, dict) and isinstance(rt_core, dict):
            actual_data = unwrapped_rt
            actual_legacy = rt_legacy
            rt_u = deep_get(rt_core, "user_results", "result")
            actual_user = rt_u if isinstance(rt_u, dict) else {}
            actual_user_legacy = (
                actual_user.get("legacy") if isinstance(actual_user.get("legacy"), dict) else {}
            )

    actual_user_core = actual_user.get("core") if isinstance(actual_user.get("core"), dict) else {}
    tweet_id = str(actual_data.get("rest_id") or "")
    if not tweet_id:
        return None

    handle = str(
        actual_user_core.get("screen_name")
        or actual_user_legacy.get("screen_name")
        or actual_user.get("screen_name")
        or "unknown"
    )
    author_name = str(
        actual_user_core.get("name")
        or actual_user_legacy.get("name")
        or actual_user.get("name")
        or ""
    )
    author: dict[str, Any] = {
        "id": str(actual_user.get("rest_id") or ""),
        "handle": handle,
        "name": author_name,
    }
    if full:
        author["verified"] = bool(
            actual_user.get("is_blue_verified") or actual_user_legacy.get("verified")
        )
        author["followers"] = parse_int(actual_user_legacy.get("followers_count"))

    note_text = deep_get(actual_data, "note_tweet", "note_tweet_results", "result", "text")
    raw_text = str(note_text or actual_legacy.get("full_text") or "")

    quoted = deep_get(actual_data, "quoted_status_result", "result")
    quoted_parsed = (
        parse_tweet_result(quoted, full=full, depth=depth + 1)
        if isinstance(quoted, dict)
        else None
    )
    quoted_id = str(quoted_parsed["id"]) if quoted_parsed else None
    text, urls = _clean_tweet_text(raw_text, actual_data, actual_legacy, quoted_id=quoted_id)

    out: dict[str, Any] = {
        "id": tweet_id,
        "url": f"https://x.com/{handle}/status/{tweet_id}",
        "created_at": _format_iso_timestamp(actual_legacy.get("created_at")),
        "author": author,
        "text": text,
        "metrics": {
            "likes": parse_int(actual_legacy.get("favorite_count")),
            "retweets": parse_int(actual_legacy.get("retweet_count")),
            "replies": parse_int(actual_legacy.get("reply_count")),
            "quotes": parse_int(actual_legacy.get("quote_count")),
            "views": parse_int(deep_get(actual_data, "views", "count")),
            "bookmarks": parse_int(actual_legacy.get("bookmark_count")),
        },
    }

    if retweeted_by:
        out["retweeted_by"] = retweeted_by

    reply_to = _opt_str(actual_legacy.get("in_reply_to_status_id_str"))
    if reply_to:
        out["reply_to_id"] = reply_to
        reply_user = _opt_str(actual_legacy.get("in_reply_to_screen_name"))
        if reply_user:
            out["reply_to_handle"] = reply_user

    media = _extract_media(actual_legacy)
    if media:
        out["media"] = media

    if urls:
        out["urls"] = urls

    if quoted_parsed:
        out["quoted"] = quoted_parsed

    article_title, article_text = _extract_article(actual_data)
    if article_title or article_text:
        out["article"] = {
            "title": article_title or "",
            "text": article_text or "",
        }

    if full:
        out["lang"] = str(actual_legacy.get("lang") or "")
        conv_id = _opt_str(actual_legacy.get("conversation_id_str"))
        if conv_id:
            out["conversation_id"] = conv_id
        out["possibly_sensitive"] = bool(
            actual_legacy.get("possibly_sensitive") or actual_legacy.get("possiblySensitive")
        )

    return out


def parse_timeline_response(
    data: Any,
    get_instructions: Callable[[Any], Any],
    *,
    full: bool = False,
    include_promoted: bool = False,
) -> tuple[list[dict[str, Any]], str | None]:
    tweets: list[dict[str, Any]] = []
    next_cursor: str | None = None

    instructions = get_instructions(data)
    if not isinstance(instructions, list):
        return tweets, next_cursor

    for instruction in instructions:
        if not isinstance(instruction, dict):
            continue
        entries = instruction.get("entries") or instruction.get("moduleItems") or []
        if not isinstance(entries, list):
            continue
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            content = entry.get("content")
            if not isinstance(content, dict):
                continue
            if content.get("cursorType") == "Bottom" and isinstance(content.get("value"), str):
                next_cursor = content["value"]

            entry_id = str(entry.get("entryId") or "")
            item_content = content.get("itemContent")
            if isinstance(item_content, dict):
                promoted = entry_id.startswith("promoted-") or bool(item_content.get("promotedMetadata"))
                result = deep_get(item_content, "tweet_results", "result")
                if isinstance(result, dict) and (include_promoted or not promoted):
                    parsed = parse_tweet_result(result, full=full)
                    if parsed:
                        tweets.append(parsed)

            nested_items = content.get("items")
            if isinstance(nested_items, list):
                for nested in nested_items:
                    if not isinstance(nested, dict):
                        continue
                    nested_id = str(nested.get("entryId") or "")
                    nic = deep_get(nested, "item", "itemContent")
                    if not isinstance(nic, dict):
                        continue
                    promoted = nested_id.startswith("promoted-") or bool(nic.get("promotedMetadata"))
                    nested_result = deep_get(nic, "tweet_results", "result")
                    if isinstance(nested_result, dict) and (include_promoted or not promoted):
                        parsed = parse_tweet_result(nested_result, full=full)
                        if parsed:
                            tweets.append(parsed)

    return tweets, next_cursor


def parse_user_list_response(
    data: Any,
    get_instructions: Callable[[Any], Any],
    *,
    full: bool = False,
) -> tuple[list[dict[str, Any]], str | None]:
    users: list[dict[str, Any]] = []
    next_cursor: str | None = None

    instructions = get_instructions(data)
    if not isinstance(instructions, list):
        return users, next_cursor

    for instruction in instructions:
        if not isinstance(instruction, dict):
            continue
        entries = instruction.get("entries") or []
        if not isinstance(entries, list):
            continue
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            content = entry.get("content")
            if not isinstance(content, dict):
                continue
            if content.get("cursorType") == "Bottom" and isinstance(content.get("value"), str):
                next_cursor = content["value"]
            user_result = deep_get(content, "itemContent", "user_results", "result")
            if isinstance(user_result, dict):
                parsed = parse_user_result(user_result, full=full)
                if parsed:
                    users.append(parsed)
            nested_items = content.get("items")
            if isinstance(nested_items, list):
                for nested in nested_items:
                    nested_user = deep_get(nested, "item", "itemContent", "user_results", "result")
                    if isinstance(nested_user, dict):
                        parsed = parse_user_result(nested_user, full=full)
                        if parsed:
                            users.append(parsed)

    return users, next_cursor


def parse_explore_news(instructions: Any, *, limit: int = 20) -> list[dict[str, Any]]:
    stories: list[dict[str, Any]] = []
    if not isinstance(instructions, list):
        return stories
    seen: set[str] = set()
    for instruction in instructions:
        if not isinstance(instruction, dict):
            continue
        entries = instruction.get("entries") or []
        if not isinstance(entries, list):
            continue
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            content = entry.get("content")
            if not isinstance(content, dict):
                continue
            candidates: list[dict[str, Any]] = []
            ic = content.get("itemContent")
            if isinstance(ic, dict):
                candidates.append(ic)
            for item in content.get("items") or []:
                nic = deep_get(item, "item", "itemContent")
                if isinstance(nic, dict):
                    candidates.append(nic)
            for cand in candidates:
                name = _opt_str(cand.get("name")) or _opt_str(deep_get(cand, "trend_metadata", "meta_description"))
                if not name or name in seen:
                    continue
                seen.add(name)
                url = _opt_str(deep_get(cand, "trend_url", "url")) or ""
                if url and not url.startswith(("http://", "https://")):
                    url = f"https://x.com/search?q={quote(name, safe='')}"
                story: dict[str, Any] = {"title": name}
                desc = _opt_str(deep_get(cand, "trend_metadata", "meta_description"))
                if desc and desc != name:
                    story["meta"] = desc
                domain = _opt_str(deep_get(cand, "trend_metadata", "domain_context"))
                if domain:
                    story["category"] = domain
                if url:
                    story["url"] = url
                stories.append(story)
                if len(stories) >= limit:
                    return stories
    return stories
