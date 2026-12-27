"""GraphQL queryId resolution, XDG caching, and feature flag management for `kit x`."""

from __future__ import annotations

from collections.abc import Callable
import json
import os
from pathlib import Path
import re
import time
from typing import Any
import urllib.parse

from assistant_tools.x.cookies import default_x_cache_dir, write_owner_only_json
from assistant_tools.x.errors import XError

CREATE_TWEET_OPERATION = "CreateTweet"
CREATE_NOTE_TWEET_OPERATION = "CreateNoteTweet"

TWITTER_OPENAPI_URL = (
    "https://raw.githubusercontent.com/fa0311/"
    "twitter-openapi/refs/heads/main/src/config/placeholder.json"
)

FALLBACK_QUERY_IDS: dict[str, str] = {
    "HomeTimeline": "KmJCeZ__ef1fNos7tKN_fg",
    "HomeLatestTimeline": "IVA5BUbeYPTrpYekQH7jiA",
    "UserByScreenName": "AMIBMjtxEEATh4z8V9GtRg",
    "UserByRestId": "mxaYWwt52eAb6OAzYHMVzg",
    "UserTweets": "7_KBXBpG0zBPRN6UCIV0-w",
    "UserTweetsAndReplies": "JttRpZ1SFc67ffAiIdivOw",
    "TweetDetail": "dQDdKtt882nl-Km98FJGSQ",
    "Likes": "ZjyvI1V9gajq5eclHCObzA",
    "SearchTimeline": "vLHjqbDv7TPFMBkIIO1nOA",
    "ExplorePage": "CVExg1KY6Ec9BioRBbI8Jg",
    "GenericTimelineById": "UToImY30uYcerTaw8gu21w",
    "Bookmarks": "fjf5b5Lu82lYMSBRhppK2g",
    "ListLatestTweetsTimeline": "UMc_lPEeKz_WiKSY8ZT7yw",
    "ListsManagementPageTimeline": "HeY9oqJxWKHSTCoBXaWnHg",
    "Followers": "Xe3y9_ndZ9-RtWz8zd_wpg",
    "Following": "eDqlbOS46zda8jDT8dEQ_Q",
    CREATE_TWEET_OPERATION: "wR5Z_lEibLvkew3tF9w-Sg",
    CREATE_NOTE_TWEET_OPERATION: "_eeuQKX1-VyRP_ROM-GN7g",
    "DeleteTweet": "nxpZCY2K-I6QoFHAHeojFQ",
    "FavoriteTweet": "lI07N6Otwv1PhnEgXILM7A",
    "UnfavoriteTweet": "ZYKSe-w7KEslx3JhSIk5LA",
    "CreateRetweet": "mbRO74GrOvSfRcJnlMapnQ",
    "DeleteRetweet": "ZyZigVsNiFO6v1dEks1eWg",
    "CreateBookmark": "aoDbu3RHznuiSkQ9aNM67Q",
    "DeleteBookmark": "Wlmlj2-xzyS1GN3a6cj-mQ",
    "TweetResultByRestId": "U8lc5aomF5krJzZ9vJ9wxg",
}

DEFAULT_FEATURES: dict[str, bool] = {
    "responsive_web_graphql_exclude_directive_enabled": True,
    "verified_phone_label_enabled": False,
    "creator_subscriptions_tweet_preview_api_enabled": True,
    "responsive_web_graphql_timeline_navigation_enabled": True,
    "responsive_web_graphql_skip_user_profile_image_extensions_enabled": False,
    "c9s_tweet_anatomy_moderator_badge_enabled": True,
    "tweetypie_unmention_optimization_enabled": True,
    "responsive_web_edit_tweet_api_enabled": True,
    "graphql_is_translatable_rweb_tweet_is_translatable_enabled": True,
    "view_counts_everywhere_api_enabled": True,
    "longform_notetweets_consumption_enabled": True,
    "responsive_web_twitter_article_tweet_consumption_enabled": True,
    "tweet_awards_web_tipping_enabled": False,
    "longform_notetweets_rich_text_read_enabled": True,
    "longform_notetweets_inline_media_enabled": True,
    "rweb_video_timestamps_enabled": True,
    "responsive_web_media_download_video_enabled": True,
    "freedom_of_speech_not_reach_fetch_enabled": True,
    "standardized_nudges_misinfo": True,
    "responsive_web_enhance_cards_enabled": False,
}

NOTE_TWEET_FEATURES: dict[str, bool] = {
    "longform_notetweets_creation_enabled": True,
    "longform_notetweets_richtext_consumption_enabled": True,
    "articles_preview_enabled": True,
    "tweet_with_visibility_results_prefer_gql_limited_actions_policy_enabled": True,
}

USER_FEATURES: dict[str, bool] = {
    "hidden_profile_subscriptions_enabled": True,
    "rweb_tipjar_consumption_enabled": True,
    "responsive_web_graphql_exclude_directive_enabled": True,
    "verified_phone_label_enabled": False,
    "subscriptions_verification_info_is_identity_verified_enabled": True,
    "subscriptions_verification_info_verified_since_enabled": True,
    "highlights_tweets_tab_ui_enabled": True,
    "responsive_web_twitter_article_notes_tab_enabled": True,
    "subscriptions_feature_can_gift_premium": True,
    "creator_subscriptions_tweet_preview_api_enabled": True,
    "responsive_web_graphql_skip_user_profile_image_extensions_enabled": False,
    "responsive_web_graphql_timeline_navigation_enabled": True,
}

FEATURES: dict[str, bool] = dict(DEFAULT_FEATURES)

_QID_CACHE_TTL = 86400
_MAX_SCAN_CHUNKS = 100
_cached_query_ids: dict[str, str] = {}
_disk_loaded = False
_bundles_scanned = False


def operation_features(operation_name: str) -> dict[str, bool]:
    if operation_name == CREATE_NOTE_TWEET_OPERATION:
        return {**FEATURES, **NOTE_TWEET_FEATURES}
    return dict(FEATURES)


def _qid_cache_path() -> Path:
    return default_x_cache_dir() / "query_ids.json"


def _load_disk_query_ids() -> dict[str, str]:
    global _disk_loaded
    if _disk_loaded:
        return {}
    _disk_loaded = True
    path = _qid_cache_path()
    if not path.is_file():
        return {}
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(payload, dict):
            return {}
        created_at = payload.get("created_at", 0)
        if not isinstance(created_at, (int, float)) or (time.time() - float(created_at)) > _QID_CACHE_TTL:
            return {}
        qids = payload.get("query_ids")
        if isinstance(qids, dict):
            return {str(k): str(v) for k, v in qids.items() if k and v}
    except Exception:
        return {}
    return {}


def _save_disk_query_ids(query_ids: dict[str, str], *, replace: bool = False) -> None:
    if not query_ids:
        return
    try:
        path = _qid_cache_path()
        existing: dict[str, str] = {}
        created_at = time.time()
        if not replace and path.is_file():
            try:
                old = json.loads(path.read_text(encoding="utf-8"))
                old_ts = float(old.get("created_at", 0)) if isinstance(old, dict) else 0.0
                if (
                    isinstance(old, dict)
                    and (time.time() - old_ts) <= _QID_CACHE_TTL
                    and isinstance(old.get("query_ids"), dict)
                ):
                    existing = {str(k): str(v) for k, v in old["query_ids"].items() if k and v}
                    created_at = old_ts
            except Exception:
                pass
        existing.update(query_ids)
        write_owner_only_json(path, {"created_at": created_at, "query_ids": existing})
    except Exception:
        pass


def invalidate_query_id(operation_name: str) -> None:
    _cached_query_ids.pop(operation_name, None)
    path = _qid_cache_path()
    if not path.is_file():
        return
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(payload, dict) and isinstance(payload.get("query_ids"), dict):
            if operation_name in payload["query_ids"]:
                payload["query_ids"].pop(operation_name, None)
                write_owner_only_json(path, payload)
    except Exception:
        pass


def build_graphql_url(
    query_id: str,
    operation_name: str,
    variables: dict[str, Any],
    features: dict[str, bool],
    field_toggles: dict[str, Any] | None = None,
) -> str:
    compact_features = {k: v for k, v in features.items() if v is not False}
    url = (
        f"https://x.com/i/api/graphql/{query_id}/{operation_name}"
        f"?variables={urllib.parse.quote(json.dumps(variables, separators=(',', ':')))}"
        f"&features={urllib.parse.quote(json.dumps(compact_features, separators=(',', ':')))}"
    )
    if field_toggles:
        url += f"&fieldToggles={urllib.parse.quote(json.dumps(field_toggles, separators=(',', ':')))}"
    return url


def update_features_from_html(html: str) -> None:
    pattern = re.compile(r'"([a-z][a-z0-9_]+)":\s*\{\s*"value"\s*:\s*(true|false)', re.IGNORECASE)
    for match in pattern.finditer(html):
        key = match.group(1)
        if key in FEATURES:
            FEATURES[key] = match.group(2).lower() == "true"


def _scan_bundles(
    url_fetch_fn: Callable[[str, dict[str, str] | None], str],
    user_agent: str,
) -> None:
    global _bundles_scanned
    if _bundles_scanned:
        return
    _bundles_scanned = True

    script_pattern = re.compile(
        r'(?:src|href)=["\']'
        r'(https://abs\.twimg\.com/(?:responsive-web/client-web|x-web/x-web)[^"\']+\.js)'
        r'["\']'
    )
    script_urls: list[str] = []
    for page_url in ("https://x.com/i/jf/", "https://x.com"):
        try:
            html = url_fetch_fn(page_url, {"user-agent": user_agent})
            found = script_pattern.findall(html)
            if found:
                script_urls = found
                break
        except Exception:
            continue
    if not script_urls:
        return

    discovered: dict[str, str] = {}
    op_pattern = re.compile(
        r'queryId:\s*"([A-Za-z0-9_-]+)"[^}]{0,200}operationName:\s*"([^"]+)"'
    )
    chunk_ref_pattern = re.compile(r'["\'](?:\./)?assets/([A-Za-z0-9._\-]+\.js)["\']')

    seen: set[str] = set()
    queue = list(script_urls)
    scanned = 0
    while queue and scanned < _MAX_SCAN_CHUNKS:
        script_url = queue.pop(0)
        if script_url in seen:
            continue
        seen.add(script_url)
        scanned += 1
        try:
            bundle = url_fetch_fn(script_url, None)
            for match in op_pattern.finditer(bundle):
                qid, op_name = match.group(1), match.group(2)
                _cached_query_ids.setdefault(op_name, qid)
                discovered.setdefault(op_name, qid)
            if "/x-web/x-web/" in script_url:
                base = script_url.split("/x-web/x-web/", 1)[0] + "/x-web/x-web/"
                for rel in chunk_ref_pattern.findall(bundle):
                    if ".." in rel:
                        continue
                    chunk_url = base + "assets/" + rel
                    if chunk_url not in seen:
                        queue.append(chunk_url)
        except Exception:
            continue

    if discovered:
        _save_disk_query_ids(discovered)


def _fetch_openapi_query_ids(
    url_fetch_fn: Callable[[str, dict[str, str] | None], str],
) -> dict[str, str]:
    try:
        raw = url_fetch_fn(TWITTER_OPENAPI_URL, None)
        data = json.loads(raw)
        if not isinstance(data, dict):
            return {}
        out: dict[str, str] = {}
        for op_name, entry in data.items():
            if isinstance(entry, dict) and isinstance(entry.get("queryId"), str):
                out[str(op_name)] = entry["queryId"]
        return out
    except Exception:
        return {}


def resolve_query_id(
    operation_name: str,
    url_fetch_fn: Callable[[str, dict[str, str] | None], str],
    user_agent: str,
    *,
    force_refresh: bool = False,
) -> str:
    env_override = os.environ.get(f"TWITTER_QID_{operation_name}", "").strip()
    if env_override:
        return env_override

    if not force_refresh:
        if not _cached_query_ids:
            _cached_query_ids.update(_load_disk_query_ids())
        if operation_name in _cached_query_ids:
            return _cached_query_ids[operation_name]
        fallback = FALLBACK_QUERY_IDS.get(operation_name)
        if fallback:
            return fallback

    # Self-healing refresh: try scanning live X bundles first, then community OpenAPI fallback.
    global _bundles_scanned
    if force_refresh:
        _bundles_scanned = False
        _cached_query_ids.pop(operation_name, None)

    _scan_bundles(url_fetch_fn, user_agent)
    if operation_name in _cached_query_ids:
        return _cached_query_ids[operation_name]

    openapi_ids = _fetch_openapi_query_ids(url_fetch_fn)
    if openapi_ids:
        _cached_query_ids.update(openapi_ids)
        _save_disk_query_ids(openapi_ids, replace=force_refresh)
        if operation_name in _cached_query_ids:
            return _cached_query_ids[operation_name]

    fallback = FALLBACK_QUERY_IDS.get(operation_name)
    if fallback:
        return fallback

    raise XError(
        "x_query_id_error",
        f"Could not resolve GraphQL queryId for operation '{operation_name}'",
        exit_code=4,
        hint=f"Override via TWITTER_QID_{operation_name} or retry later.",
    )
