"""X (Twitter) internal GraphQL/REST client using curl_cffi + xclienttransaction."""

from __future__ import annotations

import base64
from collections.abc import Callable
import json
import mimetypes
import os
from pathlib import Path
import random
import re
import sys
import time
from typing import Any
import urllib.parse

from assistant_tools.models import XConfig
from assistant_tools.x.cookies import (
    XCookieBundle,
    default_x_cache_dir,
    load_cookies,
    resolve_cdp_url,
    write_owner_only_json,
)
from assistant_tools.x.errors import (
    XError,
    classify_http_error,
    classify_network_error,
    classify_x_error_code,
)
from assistant_tools.x.graphql import (
    FEATURES,
    USER_FEATURES,
    build_graphql_url,
    invalidate_query_id,
    operation_features,
    resolve_query_id,
    update_features_from_html,
)
from assistant_tools.x.parser import (
    deep_get,
    parse_explore_news,
    parse_int,
    parse_timeline_response,
    parse_user_list_response,
    parse_user_result,
    tweet_create_route,
)

BEARER_TOKEN = (
    "AAAAAAAAAAAAAAAAAAAAANRILgAAAAAAnNwIzUejRCOuH5E6I8xnZz4puTs"
    "%3D1Zv7ttfk8LF81IUq16cHjhLTvJu4FA33AGWWjCpTnA"
)

_SUPPORTED_IMAGE_TYPES = {"image/jpeg", "image/png", "image/gif", "image/webp"}
_SUPPORTED_VIDEO_TYPES = {"video/mp4", "video/quicktime", "video/webm"}
_MAX_IMAGE_SIZE = 5 * 1024 * 1024
_MAX_VIDEO_SIZE = 512 * 1024 * 1024
_VIDEO_CHUNK_SIZE = 2 * 1024 * 1024
_VIDEO_PROCESS_TIMEOUT = 300
_CT_CACHE_TTL = 3600


def _detect_media_mime(file_path: Path) -> str:
    guessed = mimetypes.guess_type(str(file_path))[0] or ""
    if guessed in _SUPPORTED_IMAGE_TYPES or guessed in _SUPPORTED_VIDEO_TYPES:
        return guessed
    try:
        head = file_path.read_bytes()[:16]
    except OSError:
        return guessed
    if head.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if head.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if len(head) >= 12 and head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "image/webp"
    if len(head) >= 12 and head[4:8] == b"ftyp":
        brand = head[8:12]
        return "video/quicktime" if brand == b"qt  " else "video/mp4"
    if head.startswith(b"\x1a\x45\xdf\xa3"):
        return "video/webm"
    return guessed


def _import_x_deps() -> tuple[Any, Any, Any, Any, Any]:
    try:
        import bs4  # type: ignore[import-not-found]
        from curl_cffi import requests as cffi_requests  # type: ignore[import-not-found]
        from x_client_transaction import ClientTransaction  # type: ignore[import-not-found]
        from x_client_transaction.utils import (  # type: ignore[import-not-found]
            generate_headers as gen_ct_headers,
            get_ondemand_file_url,
        )
    except ImportError as exc:
        raise XError(
            "x_missing_dependency",
            f"Optional X client dependency missing: {exc}",
            exit_code=2,
            hint="Install optional X dependencies: pip install 'assistant-tools[x]' (curl-cffi, beautifulsoup4, xclienttransaction>=1.0.3).",
        ) from exc
    return cffi_requests, bs4, ClientTransaction, gen_ct_headers, get_ondemand_file_url


def _pick_chrome_target(cffi_requests: Any) -> tuple[str, str]:
    """Pick the newest supported Chrome impersonation target in installed curl_cffi."""
    browser_type = getattr(cffi_requests, "BrowserType", None)
    if browser_type is not None:
        chrome_versions: list[tuple[int, str]] = []
        for item in browser_type:
            val = str(getattr(item, "value", ""))
            match = re.fullmatch(r"chrome(\d+)", val)
            if match:
                chrome_versions.append((int(match.group(1)), val))
        if chrome_versions:
            chrome_versions.sort(reverse=True)
            ver, target = chrome_versions[0]
            return target, str(ver)
    return "chrome", "136"


def _chrome_headers(chrome_version: str) -> dict[str, str]:
    if sys.platform == "darwin":
        ua_os = "Macintosh; Intel Mac OS X 10_15_7"
        platform = '"macOS"'
        platform_ver = '"15.0.0"'
    elif sys.platform.startswith("win"):
        ua_os = "Windows NT 10.0; Win64; x64"
        platform = '"Windows"'
        platform_ver = '"10.0.0"'
    else:
        ua_os = "X11; Linux x86_64"
        platform = '"Linux"'
        platform_ver = '""'

    machine = (os.uname().machine if hasattr(os, "uname") else "").lower()
    arch = '"arm"' if ("arm" in machine or "aarch" in machine) else '"x86"'
    raw_locale = (
        os.environ.get("LC_ALL")
        or os.environ.get("LC_MESSAGES")
        or os.environ.get("LANG")
        or "en_US.UTF-8"
    )
    tag = raw_locale.split(".", 1)[0].replace("_", "-") or "en-US"
    lang = tag.split("-", 1)[0] or "en"

    return {
        "User-Agent": (
            f"Mozilla/5.0 ({ua_os}) AppleWebKit/537.36 "
            f"(KHTML, like Gecko) Chrome/{chrome_version}.0.0.0 Safari/537.36"
        ),
        "Accept-Language": f"{tag},{lang};q=0.9,en;q=0.8",
        "X-Twitter-Client-Language": lang,
        "sec-ch-ua": f'"Chromium";v="{chrome_version}", "Not(A:Brand";v="99", "Google Chrome";v="{chrome_version}"',
        "sec-ch-ua-mobile": "?0",
        "sec-ch-ua-platform": platform,
        "sec-ch-ua-arch": arch,
        "sec-ch-ua-bitness": '"64"',
        "sec-ch-ua-full-version": f'"{chrome_version}.0.0.0"',
        "sec-ch-ua-full-version-list": (
            f'"Google Chrome";v="{chrome_version}.0.0.0", '
            f'"Chromium";v="{chrome_version}.0.0.0", "Not.A/Brand";v="99.0.0.0"'
        ),
        "sec-ch-ua-model": '""',
        "sec-ch-ua-platform-version": platform_ver,
    }


def _is_stale_query_error(exc: XError) -> bool:
    if exc.http_status == 404:
        return True
    lower = str(exc).lower()
    return any(
        needle in lower
        for needle in (
            "queryid",
            "persisted query",
            "query: unspecified",
            "cannot query field",
            "unknown operation",
        )
    )


class XClient:
    """High-level X user-API client with CDP cookie auto-refresh and strict error classification."""

    def __init__(
        self,
        config: XConfig,
        *,
        cookies: XCookieBundle | None = None,
        cdp_url_override: str | None = None,
        proxy: str | None = None,
    ) -> None:
        self._config = config
        self._cdp_url_override = cdp_url_override
        self._proxy = (proxy or os.environ.get("TWITTER_PROXY") or "").strip() or None
        self._cookies: XCookieBundle = cookies or load_cookies(
            config,
            cdp_url_override=cdp_url_override,
        )
        cffi_requests, bs4, ct_cls, gen_ct_headers, get_ondemand_url = _import_x_deps()
        self._cffi_requests = cffi_requests
        self._bs4 = bs4
        self._ct_cls = ct_cls
        self._gen_ct_headers = gen_ct_headers
        self._get_ondemand_url = get_ondemand_url

        self._impersonate, self._chrome_ver = _pick_chrome_target(cffi_requests)
        self._base_chrome_headers = _chrome_headers(self._chrome_ver)
        self._session: Any = self._build_session()
        self._client_transaction: Any = None
        self._ct_init_attempted = False
        self._auth_refreshed_once = self._cookies.source == "cdp"

    @property
    def cookie_bundle(self) -> XCookieBundle:
        return self._cookies

    def _build_session(self) -> Any:
        kwargs: dict[str, Any] = {"impersonate": self._impersonate}
        if self._proxy:
            kwargs["proxies"] = {"http": self._proxy, "https": self._proxy}
        return self._cffi_requests.Session(**kwargs)

    def _url_fetch(self, url: str, headers: dict[str, str] | None = None) -> str:
        try:
            resp = self._session.get(
                url,
                headers=headers or {},
                timeout=min(self._config.timeout_seconds, 15.0),
            )
        except Exception as exc:
            raise classify_network_error(exc) from exc
        if resp.status_code >= 400:
            raise classify_http_error(resp.status_code, resp.text, dict(resp.headers))
        return str(resp.text)

    def _ct_cache_path(self) -> Path:
        return default_x_cache_dir() / "transaction.json"

    def _load_ct_cache(self) -> bool:
        path = self._ct_cache_path()
        if not path.is_file():
            return False
        try:
            cache = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(cache, dict):
                return False
            created_at = cache.get("created_at", 0)
            if not isinstance(created_at, (int, float)) or (time.time() - float(created_at)) > _CT_CACHE_TTL:
                return False
            home_html = cache.get("home_html")
            ondemand_text = cache.get("ondemand_text")
            if not isinstance(home_html, str) or not isinstance(ondemand_text, str) or not home_html or not ondemand_text:
                return False
            soup = self._bs4.BeautifulSoup(home_html, "html.parser")
            self._client_transaction = self._ct_cls(
                home_page_response=soup,
                ondemand_file_response=ondemand_text,
            )
            update_features_from_html(home_html)
            return True
        except Exception:
            return False

    def _save_ct_cache(self, home_html: str, ondemand_text: str) -> None:
        try:
            write_owner_only_json(
                self._ct_cache_path(),
                {
                    "created_at": time.time(),
                    "home_html": home_html,
                    "ondemand_text": ondemand_text,
                },
            )
        except Exception:
            pass

    def _ensure_client_transaction(self) -> None:
        if self._ct_init_attempted:
            return
        self._ct_init_attempted = True
        if self._load_ct_cache():
            return

        base_headers = dict(self._gen_ct_headers())
        candidates: list[tuple[str, dict[str, str], bool]] = [
            ("https://x.com/i/jf/", dict(base_headers), False),
        ]
        if self._cookies.cookie_string:
            auth_headers = dict(base_headers)
            auth_headers["Cookie"] = self._cookies.cookie_string
            candidates.append(("https://x.com/home", auth_headers, True))

        for bootstrap_url, req_headers, is_authenticated in candidates:
            try:
                resp = self._session.get(bootstrap_url, headers=req_headers, timeout=12)
                if resp.status_code >= 400:
                    continue
                soup = self._bs4.BeautifulSoup(resp.content, "html.parser")
                ondemand_url = self._get_ondemand_url(response=soup)
                if not ondemand_url:
                    continue
                ondemand_resp = self._session.get(ondemand_url, headers=base_headers, timeout=12)
                if ondemand_resp.status_code >= 400:
                    continue
                ct = self._ct_cls(
                    home_page_response=soup,
                    ondemand_file_response=ondemand_resp.text,
                )
                self._client_transaction = ct
                update_features_from_html(resp.text)
                if not is_authenticated:
                    self._save_ct_cache(resp.text, ondemand_resp.text)
                return
            except Exception:
                continue

    def _reset_ct_cache(self) -> None:
        self._client_transaction = None
        self._ct_init_attempted = False
        try:
            self._ct_cache_path().unlink(missing_ok=True)
        except OSError:
            pass

    def _build_headers(self, url: str, method: str) -> dict[str, str]:
        self._ensure_client_transaction()
        host = (urllib.parse.urlparse(url).hostname or "").lower()
        sec_fetch_site = "same-origin" if host in ("", "x.com") else "same-site"
        headers: dict[str, str] = {
            **self._base_chrome_headers,
            "Authorization": f"Bearer {BEARER_TOKEN}",
            "Cookie": self._cookies.cookie_string,
            "X-Csrf-Token": self._cookies.ct0,
            "X-Twitter-Active-User": "yes",
            "X-Twitter-Auth-Type": "OAuth2Session",
            "Origin": "https://x.com",
            "Referer": "https://x.com/compose/post" if method == "POST" else "https://x.com/",
            "Accept": "*/*",
            "Sec-Fetch-Dest": "empty",
            "Sec-Fetch-Mode": "cors",
            "Sec-Fetch-Site": sec_fetch_site,
        }
        if method == "POST":
            headers["Content-Type"] = "application/json"
            headers["Priority"] = "u=1, i"

        tid: str | None = None
        if self._client_transaction is not None and url:
            try:
                path = urllib.parse.urlparse(url).path
                tid = str(self._client_transaction.generate_transaction_id(method=method, path=path))
            except Exception:
                tid = None

        if tid:
            headers["X-Client-Transaction-Id"] = tid
        elif method == "POST" and os.environ.get("TWITTER_ALLOW_UNSIGNED") != "1":
            # If a cached transaction.json failed to produce a valid ID, drop it once and retry bootstrap.
            if self._ct_cache_path().is_file():
                self._reset_ct_cache()
                self._ensure_client_transaction()
                if self._client_transaction is not None and url:
                    try:
                        path = urllib.parse.urlparse(url).path
                        tid = str(self._client_transaction.generate_transaction_id(method=method, path=path))
                    except Exception:
                        tid = None
            if tid:
                headers["X-Client-Transaction-Id"] = tid
            else:
                raise XError(
                    "x_unsigned_write_refused",
                    "Refusing unsigned write: x-client-transaction-id could not be initialized",
                    exit_code=4,
                    hint="X rejects unsigned POST requests with automation flags. Check connectivity to x.com/i/jf/ or set TWITTER_ALLOW_UNSIGNED=1 to override.",
                )
        return headers

    def _try_refresh_auth(self) -> bool:
        if self._auth_refreshed_once:
            return False
        self._auth_refreshed_once = True
        cdp_url = resolve_cdp_url(self._config, self._cdp_url_override)
        if not cdp_url:
            return False
        try:
            refreshed = load_cookies(
                self._config,
                force_refresh=True,
                cdp_url_override=cdp_url,
            )
        except XError:
            return False
        if refreshed.cookie_string == self._cookies.cookie_string:
            return False
        self._cookies = refreshed
        return True

    def _parse_api_response(self, resp: Any) -> Any:
        headers = dict(resp.headers)
        if resp.status_code >= 400:
            raise classify_http_error(resp.status_code, resp.text, headers)
        if not resp.text or not resp.text.strip():
            return {}
        try:
            parsed = json.loads(resp.text)
        except ValueError as exc:
            if "<html" in resp.text[:500].lower():
                raise classify_http_error(resp.status_code, resp.text, headers) from exc
            raise XError(
                "x_api_error",
                f"X returned invalid JSON (HTTP {resp.status_code}): {resp.text[:160]}",
                exit_code=4,
                http_status=resp.status_code,
            ) from exc

        if isinstance(parsed, dict) and parsed.get("errors"):
            errors = parsed["errors"]
            if isinstance(errors, list) and errors and isinstance(errors[0], dict):
                # GraphQL responses can contain partial data alongside non-fatal errors.
                data_section = parsed.get("data")
                if not data_section:
                    first = errors[0]
                    raw_code = first.get("code")
                    msg = str(first.get("message") or "Unknown X API error")
                    if isinstance(raw_code, int) and raw_code > 0:
                        raise classify_x_error_code(
                            raw_code,
                            msg,
                            http_status=resp.status_code,
                            headers=headers,
                        )
                    raise XError("x_api_error", f"X API error: {msg}", exit_code=4, http_status=resp.status_code)

        if isinstance(parsed, dict) and isinstance(parsed.get("data"), dict):
            for val in parsed["data"].values():
                if isinstance(val, dict) and isinstance(val.get("errors"), list) and val["errors"]:
                    first = val["errors"][0]
                    if isinstance(first, dict):
                        raw_code = first.get("code")
                        msg = str(first.get("message") or "Unknown mutation error")
                        if isinstance(raw_code, int) and raw_code > 0:
                            raise classify_x_error_code(
                                raw_code,
                                msg,
                                http_status=resp.status_code,
                                headers=headers,
                            )
                        raise XError("x_api_error", f"X API error: {msg}", exit_code=4, http_status=resp.status_code)
        return parsed

    def _request(
        self,
        method: str,
        url: str,
        *,
        json_body: dict[str, Any] | None = None,
        form_data: dict[str, str] | None = None,
        params: dict[str, str] | None = None,
        timeout: float | None = None,
    ) -> Any:
        req_timeout = timeout or self._config.timeout_seconds
        for attempt in range(2):
            headers = self._build_headers(url=url, method=method)
            if form_data is not None:
                headers["Content-Type"] = "application/x-www-form-urlencoded"
            try:
                if method == "POST":
                    if form_data is not None:
                        resp = self._session.post(
                            url,
                            headers=headers,
                            data=form_data,
                            timeout=req_timeout,
                            allow_redirects=False,
                        )
                    else:
                        resp = self._session.post(
                            url,
                            headers=headers,
                            json=json_body,
                            timeout=req_timeout,
                            allow_redirects=False,
                        )
                else:
                    resp = self._session.get(
                        url,
                        headers=headers,
                        params=params,
                        timeout=req_timeout,
                        allow_redirects=False,
                    )
            except Exception as exc:
                raise classify_network_error(exc) from exc

            try:
                return self._parse_api_response(resp)
            except XError as exc:
                if attempt == 0 and exc.retriable_auth and self._try_refresh_auth():
                    continue
                raise
        raise XError("x_api_error", "Unexpected request termination", exit_code=4)

    def _graphql_get(
        self,
        operation_name: str,
        variables: dict[str, Any],
        features: dict[str, bool],
        field_toggles: dict[str, Any] | None = None,
    ) -> Any:
        ua = self._base_chrome_headers["User-Agent"]
        qid = resolve_query_id(operation_name, self._url_fetch, ua)
        url = build_graphql_url(qid, operation_name, variables, features, field_toggles)
        try:
            return self._request("GET", url)
        except XError as exc:
            if not _is_stale_query_error(exc):
                raise
            invalidate_query_id(operation_name)
            fresh_qid = resolve_query_id(operation_name, self._url_fetch, ua, force_refresh=True)
            if fresh_qid == qid:
                raise
            fresh_url = build_graphql_url(fresh_qid, operation_name, variables, features, field_toggles)
            return self._request("GET", fresh_url)

    def _graphql_post(
        self,
        operation_name: str,
        variables: dict[str, Any],
        features: dict[str, bool] | None = None,
    ) -> Any:
        ua = self._base_chrome_headers["User-Agent"]
        resolved_features = features if features is not None else operation_features(operation_name)
        qid = resolve_query_id(operation_name, self._url_fetch, ua)
        url = f"https://x.com/i/api/graphql/{qid}/{operation_name}"
        body = {"variables": variables, "features": resolved_features, "queryId": qid}
        try:
            return self._request("POST", url, json_body=body)
        except XError as exc:
            if not _is_stale_query_error(exc):
                raise
            invalidate_query_id(operation_name)
            fresh_qid = resolve_query_id(operation_name, self._url_fetch, ua, force_refresh=True)
            if fresh_qid == qid:
                raise
            fresh_url = f"https://x.com/i/api/graphql/{fresh_qid}/{operation_name}"
            fresh_body = {"variables": variables, "features": resolved_features, "queryId": fresh_qid}
            return self._request("POST", fresh_url, json_body=fresh_body)

    def _write_delay(self) -> None:
        lo = max(0.0, self._config.write_delay_min_seconds)
        hi = max(lo, self._config.write_delay_max_seconds)
        if hi > 0:
            time.sleep(random.uniform(lo, hi))

    def _fetch_timeline(
        self,
        operation_name: str,
        limit: int,
        get_instructions: Callable[[Any], Any],
        *,
        extra_variables: dict[str, Any] | None = None,
        override_base_variables: bool = False,
        field_toggles: dict[str, Any] | None = None,
        use_post: bool = False,
        start_cursor: str | None = None,
        full: bool = False,
        truncate: bool = True,
        item_filter: Callable[[dict[str, Any]], bool] | None = None,
    ) -> tuple[list[dict[str, Any]], str | None]:
        if limit <= 0:
            return [], None
        tweets: list[dict[str, Any]] = []
        seen_ids: set[str] = set()
        cursor = start_cursor
        max_pages = max(1, min(10, (limit + 19) // 20 + 1))

        for _ in range(max_pages):
            if override_base_variables:
                variables: dict[str, Any] = dict(extra_variables or {})
                variables.setdefault("count", min(limit + 5, 40))
            else:
                variables = {
                    "count": min(limit + 5, 40),
                    "includePromotedContent": False,
                    "latestControlAvailable": True,
                    "requestContext": "launch",
                    **(extra_variables or {}),
                }
            if cursor:
                variables["cursor"] = cursor

            if use_post:
                data = self._graphql_post(operation_name, variables, FEATURES)
            else:
                data = self._graphql_get(operation_name, variables, FEATURES, field_toggles)

            page_tweets, next_cursor = parse_timeline_response(data, get_instructions, full=full)
            raw_new = 0
            for t in page_tweets:
                tid = str(t.get("id") or "")
                if tid and tid not in seen_ids:
                    seen_ids.add(tid)
                    raw_new += 1
                    if item_filter is None or item_filter(t):
                        tweets.append(t)

            if raw_new == 0:
                cursor = None
                break
            cursor = next_cursor
            if len(tweets) >= limit or not cursor:
                break

        if truncate:
            tweets = tweets[:limit]
        return tweets, cursor

    def _fetch_user_list(
        self,
        operation_name: str,
        user_id: str,
        limit: int,
        *,
        start_cursor: str | None = None,
        full: bool = False,
    ) -> tuple[list[dict[str, Any]], str | None]:
        if limit <= 0:
            return [], None
        users: list[dict[str, Any]] = []
        seen: set[str] = set()
        cursor = start_cursor
        max_pages = max(1, min(10, (limit + 19) // 20 + 1))

        for _ in range(max_pages):
            variables: dict[str, Any] = {
                "userId": user_id,
                "count": min(limit + 5, 40),
                "includePromotedContent": False,
            }
            if cursor:
                variables["cursor"] = cursor
            data = self._graphql_post(operation_name, variables, FEATURES)
            page_users, next_cursor = parse_user_list_response(
                data,
                lambda d: deep_get(d, "data", "user", "result", "timeline", "timeline", "instructions"),
                full=full,
            )
            added = 0
            for u in page_users:
                uid = str(u.get("id") or "")
                if uid and uid not in seen:
                    seen.add(uid)
                    users.append(u)
                    added += 1
            if added == 0:
                cursor = None
                break
            cursor = next_cursor
            if len(users) >= limit or not cursor:
                break

        return users[:limit], cursor

    # ── Read operations ──────────────────────────────────────────────

    def fetch_me(self, *, full: bool = False) -> dict[str, Any]:
        data = self._request("GET", "https://x.com/i/api/1.1/account/multi/list.json")
        screen_name: str | None = None
        if isinstance(data, dict) and isinstance(data.get("users"), list) and data["users"]:
            first = data["users"][0]
            if isinstance(first, dict) and isinstance(first.get("screen_name"), str):
                screen_name = first["screen_name"]
        elif isinstance(data, list) and data and isinstance(data[0], dict):
            user_obj = data[0].get("user")
            if isinstance(user_obj, dict) and isinstance(user_obj.get("screen_name"), str):
                screen_name = user_obj["screen_name"]
        if not screen_name:
            raise XError(
                "x_auth_expired",
                "Could not identify logged-in account from X session",
                exit_code=2,
                hint="Session cookies may be invalid or logged out. Run 'kit x auth sync'.",
            )
        return self.fetch_user(screen_name, full=full)

    def fetch_user(self, identifier: str, *, full: bool = False) -> dict[str, Any]:
        if identifier.isdigit():
            data = self._graphql_get(
                "UserByRestId",
                {"userId": identifier, "withSafetyModeUserFields": True},
                USER_FEATURES,
            )
        else:
            data = self._graphql_get(
                "UserByScreenName",
                {"screen_name": identifier, "withSafetyModeUserFields": True},
                USER_FEATURES,
            )
        result = deep_get(data, "data", "user", "result")
        profile = parse_user_result(result, full=full) if isinstance(result, dict) else None
        if profile is None:
            raise XError("x_not_found", f"User '{identifier}' not found or unavailable", exit_code=3, http_status=404)
        return profile

    def resolve_user_id(self, identifier: str) -> str:
        if identifier.isdigit():
            return identifier
        return str(self.fetch_user(identifier)["id"])

    def fetch_feed(
        self,
        *,
        feed_type: str = "for-you",
        limit: int = 20,
        cursor: str | None = None,
        full: bool = False,
    ) -> tuple[list[dict[str, Any]], str | None]:
        op = "HomeLatestTimeline" if feed_type == "following" else "HomeTimeline"
        return self._fetch_timeline(
            op,
            limit,
            lambda d: deep_get(d, "data", "home", "home_timeline_urt", "instructions"),
            start_cursor=cursor,
            full=full,
        )

    def fetch_search(
        self,
        query: str,
        *,
        tab: str = "top",
        limit: int = 20,
        cursor: str | None = None,
        full: bool = False,
    ) -> tuple[list[dict[str, Any]], str | None]:
        product_map = {
            "top": "Top",
            "latest": "Latest",
            "photos": "Photos",
            "videos": "Videos",
            "people": "People",
        }
        product = product_map.get(tab.lower(), "Top")
        return self._fetch_timeline(
            "SearchTimeline",
            limit,
            lambda d: deep_get(d, "data", "search_by_raw_query", "search_timeline", "timeline", "instructions"),
            extra_variables={
                "rawQuery": query,
                "querySource": "typed_query",
                "product": product,
            },
            override_base_variables=True,
            use_post=True,
            start_cursor=cursor,
            full=full,
        )

    def fetch_search_people(
        self,
        query: str,
        *,
        limit: int = 20,
        cursor: str | None = None,
        full: bool = False,
    ) -> tuple[list[dict[str, Any]], str | None]:
        if limit <= 0:
            return [], None
        users: list[dict[str, Any]] = []
        seen: set[str] = set()
        next_cur = cursor
        max_pages = max(1, min(10, (limit + 19) // 20 + 1))

        for _ in range(max_pages):
            variables: dict[str, Any] = {
                "rawQuery": query,
                "querySource": "typed_query",
                "product": "People",
                "count": min(limit + 5, 40),
            }
            if next_cur:
                variables["cursor"] = next_cur
            data = self._graphql_post("SearchTimeline", variables, FEATURES)
            page_users, page_cursor = parse_user_list_response(
                data,
                lambda d: deep_get(d, "data", "search_by_raw_query", "search_timeline", "timeline", "instructions"),
                full=full,
            )
            added = 0
            for u in page_users:
                uid = str(u.get("id") or "")
                if uid and uid not in seen:
                    seen.add(uid)
                    users.append(u)
                    added += 1
            if added == 0:
                next_cur = None
                break
            next_cur = page_cursor
            if len(users) >= limit or not next_cur:
                break

        return users[:limit], next_cur

    def fetch_tweet_detail(
        self,
        tweet_id: str,
        *,
        replies_limit: int = 20,
        cursor: str | None = None,
        full: bool = False,
    ) -> tuple[dict[str, Any] | None, list[dict[str, Any]], list[dict[str, Any]], str | None]:
        if cursor is not None:
            if replies_limit <= 0:
                return None, [], [], None
            tweets, next_cursor = self._fetch_timeline(
                "TweetDetail",
                replies_limit,
                lambda d: deep_get(d, "data", "tweetResult", "result", "timeline", "instructions")
                or deep_get(d, "data", "threaded_conversation_with_injections_v2", "instructions"),
                extra_variables={
                    "focalTweetId": tweet_id,
                    "referrer": "tweet",
                    "with_rux_injections": False,
                    "includePromotedContent": False,
                    "rankingMode": "Relevance",
                    "withCommunity": True,
                    "withQuickPromoteEligibilityTweetFields": True,
                    "withBirdwatchNotes": True,
                    "withVoice": True,
                },
                override_base_variables=True,
                field_toggles={
                    "withArticleRichContentState": True,
                    "withArticlePlainText": True,
                    "withGrokAnalyze": False,
                    "withDisallowedReplyControls": False,
                },
                start_cursor=cursor,
                full=full,
                truncate=True,
            )
            return None, [], tweets, next_cursor

        # Always fetch at least one page so --replies 0 still retrieves the focal tweet (and parent thread).
        fetch_limit = max(1, replies_limit + 1)
        tweets, next_cursor = self._fetch_timeline(
            "TweetDetail",
            fetch_limit,
            lambda d: deep_get(d, "data", "tweetResult", "result", "timeline", "instructions")
            or deep_get(d, "data", "threaded_conversation_with_injections_v2", "instructions"),
            extra_variables={
                "focalTweetId": tweet_id,
                "referrer": "tweet",
                "with_rux_injections": False,
                "includePromotedContent": False,
                "rankingMode": "Relevance",
                "withCommunity": True,
                "withQuickPromoteEligibilityTweetFields": True,
                "withBirdwatchNotes": True,
                "withVoice": True,
            },
            override_base_variables=True,
            field_toggles={
                "withArticleRichContentState": True,
                "withArticlePlainText": True,
                "withGrokAnalyze": False,
                "withDisallowedReplyControls": False,
            },
            start_cursor=None,
            full=full,
            truncate=False,
        )

        focal_idx = next((idx for idx, t in enumerate(tweets) if t.get("id") == tweet_id), None)
        if focal_idx is None:
            raise XError("x_not_found", f"Tweet {tweet_id} not found or deleted", exit_code=3, http_status=404)
        focal = tweets[focal_idx]
        ancestors = tweets[:focal_idx]
        if replies_limit <= 0:
            return focal, ancestors, [], None
        replies = tweets[focal_idx + 1 :][:replies_limit]
        return focal, ancestors, replies, next_cursor

    def fetch_user_tweets(
        self,
        user_id: str,
        *,
        limit: int = 20,
        cursor: str | None = None,
        full: bool = False,
        include_replies: bool = False,
        no_retweets: bool = False,
    ) -> tuple[list[dict[str, Any]], str | None]:
        op = "UserTweetsAndReplies" if include_replies else "UserTweets"
        item_filter = (lambda t: "retweeted_by" not in t) if no_retweets else None
        return self._fetch_timeline(
            op,
            limit,
            lambda d: deep_get(d, "data", "user", "result", "timeline", "timeline", "instructions")
            or deep_get(d, "data", "user", "result", "timeline_v2", "timeline", "instructions"),
            extra_variables={
                "userId": user_id,
                "includePromotedContent": False,
                "withQuickPromoteEligibilityTweetFields": True,
                "withVoice": True,
                "withV2Timeline": True,
            },
            start_cursor=cursor,
            full=full,
            item_filter=item_filter,
        )

    def fetch_user_likes(
        self,
        user_id: str,
        *,
        limit: int = 20,
        cursor: str | None = None,
        full: bool = False,
    ) -> tuple[list[dict[str, Any]], str | None]:
        return self._fetch_timeline(
            "Likes",
            limit,
            lambda d: deep_get(d, "data", "user", "result", "timeline", "timeline", "instructions")
            or deep_get(d, "data", "user", "result", "timeline_v2", "timeline", "instructions"),
            extra_variables={
                "userId": user_id,
                "includePromotedContent": False,
                "withClientEventToken": False,
                "withBirdwatchNotes": False,
                "withVoice": True,
            },
            override_base_variables=True,
            start_cursor=cursor,
            full=full,
        )

    def fetch_followers(
        self,
        user_id: str,
        *,
        limit: int = 20,
        cursor: str | None = None,
        full: bool = False,
    ) -> tuple[list[dict[str, Any]], str | None]:
        return self._fetch_user_list("Followers", user_id, limit, start_cursor=cursor, full=full)

    def fetch_following(
        self,
        user_id: str,
        *,
        limit: int = 20,
        cursor: str | None = None,
        full: bool = False,
    ) -> tuple[list[dict[str, Any]], str | None]:
        return self._fetch_user_list("Following", user_id, limit, start_cursor=cursor, full=full)

    def fetch_bookmarks(
        self,
        *,
        limit: int = 20,
        cursor: str | None = None,
        full: bool = False,
    ) -> tuple[list[dict[str, Any]], str | None]:
        return self._fetch_timeline(
            "Bookmarks",
            limit,
            lambda d: deep_get(d, "data", "bookmark_timeline", "timeline", "instructions")
            or deep_get(d, "data", "bookmark_timeline_v2", "timeline", "instructions"),
            start_cursor=cursor,
            full=full,
        )

    def fetch_lists(self) -> list[dict[str, Any]]:
        lists: dict[str, dict[str, Any]] = {}
        cursor: str | None = None
        seen_cursors: set[str] = set()
        for _ in range(5):
            variables: dict[str, Any] = {"count": 100}
            if cursor:
                variables["cursor"] = cursor
            data = self._graphql_get("ListsManagementPageTimeline", variables, FEATURES)
            instructions = deep_get(data, "data", "viewer", "list_management_timeline", "timeline", "instructions")
            if not isinstance(instructions, list):
                break
            cursor = None
            added = 0
            for instruction in instructions:
                if not isinstance(instruction, dict):
                    continue
                entries = (
                    [{"entryId": instruction["moduleEntryId"], "content": {"items": instruction.get("moduleItems")}}]
                    if "moduleEntryId" in instruction
                    else (instruction.get("entries") or [])
                )
                for entry in entries:
                    if not isinstance(entry, dict) or not isinstance(entry.get("content"), dict):
                        continue
                    content = entry["content"]
                    if content.get("cursorType") == "Bottom" and isinstance(content.get("value"), str):
                        cursor = content["value"]
                        continue
                    entry_id = str(entry.get("entryId") or "")
                    if not entry_id.startswith("owned-subscribed-list-module"):
                        continue
                    for item in content.get("items") or []:
                        raw = deep_get(item, "item", "itemContent", "list")
                        if not isinstance(raw, dict):
                            continue
                        lid = str(raw.get("id_str") or "")
                        if lid and lid not in lists:
                            added += 1
                            lists[lid] = {
                                "id": lid,
                                "name": str(raw.get("name") or ""),
                                "description": str(raw.get("description") or ""),
                                "members": parse_int(raw.get("member_count")),
                                "subscribers": parse_int(raw.get("subscriber_count")),
                                "private": str(raw.get("mode") or "").lower() == "private",
                            }
            if added == 0 or not cursor or cursor in seen_cursors:
                break
            seen_cursors.add(cursor)
        return list(lists.values())

    def fetch_list_tweets(
        self,
        list_id: str,
        *,
        limit: int = 20,
        cursor: str | None = None,
        full: bool = False,
    ) -> tuple[list[dict[str, Any]], str | None]:
        return self._fetch_timeline(
            "ListLatestTweetsTimeline",
            limit,
            lambda d: deep_get(d, "data", "list", "tweets_timeline", "timeline", "instructions"),
            extra_variables={"listId": list_id},
            override_base_variables=True,
            start_cursor=cursor,
            full=full,
        )

    def fetch_news(self, *, limit: int = 20) -> list[dict[str, Any]]:
        page = self._graphql_get("ExplorePage", {"cursor": "", "context": "news"}, FEATURES)
        timelines = deep_get(page, "data", "explore_page", "body", "timelines") or []
        news_id: str | None = None
        if isinstance(timelines, list):
            for tl in timelines:
                if isinstance(tl, dict) and tl.get("id") == "news":
                    raw_id = deep_get(tl, "timeline", "id")
                    if isinstance(raw_id, str):
                        news_id = raw_id
                        break
        if not news_id:
            raise XError("x_not_found", "Explore News timeline not available for this session", exit_code=3)
        data = self._graphql_get(
            "GenericTimelineById",
            {
                "timelineId": news_id,
                "count": min(limit + 5, 40),
                "withQuickPromoteEligibilityTweetFields": True,
            },
            FEATURES,
        )
        instructions = deep_get(data, "data", "timeline", "timeline", "instructions")
        return parse_explore_news(instructions, limit=limit)

    # ── Write operations ─────────────────────────────────────────────

    def upload_media(self, file_path: Path) -> str:
        if not file_path.is_file():
            raise XError("x_media_error", f"Media file not found: {file_path}", exit_code=2)
        file_size = file_path.stat().st_size
        if file_size <= 0:
            raise XError("x_media_error", f"Media file is empty: {file_path}", exit_code=2)

        media_type = _detect_media_mime(file_path)
        is_video = media_type in _SUPPORTED_VIDEO_TYPES
        if media_type.startswith("video/"):
            if not is_video:
                raise XError("x_media_error", f"Unsupported video format: {media_type} (use mp4, mov, webm)", exit_code=2)
            if file_size > _MAX_VIDEO_SIZE:
                raise XError("x_media_error", f"Video exceeds 512 MB limit ({file_size / 1048576:.1f} MB)", exit_code=2)
            category = "tweet_video"
        else:
            if media_type not in _SUPPORTED_IMAGE_TYPES:
                raise XError("x_media_error", f"Unsupported image format: {media_type} (use jpeg, png, gif, webp)", exit_code=2)
            if file_size > _MAX_IMAGE_SIZE:
                raise XError("x_media_error", f"Image exceeds 5 MB limit ({file_size / 1048576:.1f} MB)", exit_code=2)
            category = "tweet_gif" if media_type == "image/gif" else "tweet_image"

        upload_url = "https://upload.x.com/i/media/upload.json"
        init_res = self._request(
            "POST",
            upload_url,
            form_data={
                "command": "INIT",
                "total_bytes": str(file_size),
                "media_type": media_type,
                "media_category": category,
            },
            timeout=30.0,
        )
        media_id = str(init_res.get("media_id_string") or "") if isinstance(init_res, dict) else ""
        if not media_id:
            raise XError("x_media_error", "Media upload INIT did not return media_id", exit_code=4)

        segment_index = 0
        with file_path.open("rb") as fh:
            while True:
                chunk = fh.read(_VIDEO_CHUNK_SIZE if is_video else file_size)
                if not chunk:
                    break
                self._request(
                    "POST",
                    upload_url,
                    form_data={
                        "command": "APPEND",
                        "media_id": media_id,
                        "segment_index": str(segment_index),
                        "media_data": base64.b64encode(chunk).decode("ascii"),
                    },
                    timeout=300.0 if is_video else 60.0,
                )
                segment_index += 1
                if not is_video:
                    break

        fin = self._request(
            "POST",
            upload_url,
            form_data={"command": "FINALIZE", "media_id": media_id},
            timeout=30.0,
        )
        info = fin.get("processing_info") if isinstance(fin, dict) else None
        if isinstance(info, dict):
            deadline = time.monotonic() + _VIDEO_PROCESS_TIMEOUT
            while isinstance(info, dict) and info.get("state") not in (None, "succeeded"):
                state = info.get("state")
                if state == "failed":
                    raise XError("x_media_error", f"X media processing failed: {info.get('error', info)}", exit_code=4)
                wait_raw = info.get("check_after_secs", 3)
                wait = max(1.0, float(wait_raw)) if isinstance(wait_raw, (int, float)) else 3.0
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise XError("x_media_error", f"Media processing timed out after {_VIDEO_PROCESS_TIMEOUT}s", exit_code=4)
                time.sleep(min(wait, remaining))
                st = self._request(
                    "GET",
                    upload_url,
                    params={"command": "STATUS", "media_id": media_id},
                    timeout=30.0,
                )
                info = st.get("processing_info") if isinstance(st, dict) else None
        return media_id

    def create_tweet(
        self,
        text: str,
        *,
        reply_to_id: str | None = None,
        quote_tweet_id: str | None = None,
        media_paths: list[Path] | None = None,
    ) -> dict[str, Any]:
        media_ids = [self.upload_media(p) for p in (media_paths or [])]
        media_entities = [{"media_id": mid, "tagged_users": []} for mid in media_ids]
        variables: dict[str, Any] = {
            "tweet_text": text,
            "media": {"media_entities": media_entities, "possibly_sensitive": False},
            "semantic_annotation_ids": [],
            "dark_request": False,
            "includePromotedContent": False,
        }
        if reply_to_id:
            variables["reply"] = {
                "in_reply_to_tweet_id": reply_to_id,
                "exclude_reply_user_ids": [],
            }
        if quote_tweet_id:
            variables["attachment_url"] = f"https://x.com/i/status/{quote_tweet_id}"

        op_name, weighted_len = tweet_create_route(text)
        data = self._graphql_post(op_name, variables, operation_features(op_name))
        self._write_delay()
        result = (
            deep_get(data, "data", "create_tweet", "tweet_results", "result")
            or deep_get(data, "data", "notetweet_create", "tweet_results", "result")
        )
        if not isinstance(result, dict) or not result.get("rest_id"):
            raise XError("x_api_error", f"Failed to create post (operation={op_name})", exit_code=4)
        tweet_id = str(result["rest_id"])
        return {
            "id": tweet_id,
            "url": f"https://x.com/i/status/{tweet_id}",
            "operation": op_name,
            "weighted_length": weighted_len,
            "media_count": len(media_ids),
        }

    def delete_tweet(self, tweet_id: str) -> None:
        self._graphql_post("DeleteTweet", {"tweet_id": tweet_id, "dark_request": False})
        self._write_delay()

    def like_tweet(self, tweet_id: str) -> bool:
        try:
            self._graphql_post("FavoriteTweet", {"tweet_id": tweet_id})
        except XError as exc:
            if exc.code == "x_already_done":
                return True
            raise
        self._write_delay()
        return False

    def unlike_tweet(self, tweet_id: str) -> None:
        self._graphql_post("UnfavoriteTweet", {"tweet_id": tweet_id, "dark_request": False})
        self._write_delay()

    def retweet(self, tweet_id: str) -> bool:
        try:
            self._graphql_post("CreateRetweet", {"tweet_id": tweet_id, "dark_request": False})
        except XError as exc:
            if exc.code == "x_already_done":
                return True
            raise
        self._write_delay()
        return False

    def unretweet(self, tweet_id: str) -> None:
        self._graphql_post("DeleteRetweet", {"source_tweet_id": tweet_id, "dark_request": False})
        self._write_delay()

    def bookmark_tweet(self, tweet_id: str) -> bool:
        try:
            self._graphql_post("CreateBookmark", {"tweet_id": tweet_id})
        except XError as exc:
            if exc.code == "x_already_done":
                return True
            raise
        self._write_delay()
        return False

    def unbookmark_tweet(self, tweet_id: str) -> None:
        self._graphql_post("DeleteBookmark", {"tweet_id": tweet_id})
        self._write_delay()

    def follow_user(self, user_id: str) -> None:
        self._request(
            "POST",
            "https://x.com/i/api/1.1/friendships/create.json",
            form_data={"user_id": user_id, "include_profile_interstitial_type": "1"},
            timeout=30.0,
        )
        self._write_delay()

    def unfollow_user(self, user_id: str) -> None:
        self._request(
            "POST",
            "https://x.com/i/api/1.1/friendships/destroy.json",
            form_data={"user_id": user_id, "include_profile_interstitial_type": "1"},
            timeout=30.0,
        )
        self._write_delay()
