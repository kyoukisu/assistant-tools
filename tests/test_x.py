"""Unit tests for `kit x` (cookies, CDP, errors, GraphQL, parser, client, CLI)."""

from __future__ import annotations

import json
from pathlib import Path
import socket
import struct
import threading
import time
from typing import Any

import pytest

from assistant_tools.cli import build_parser, dispatch
from assistant_tools.config import load_config
from assistant_tools.models import AppConfig, XConfig
from assistant_tools.x import client as x_client
from assistant_tools.x import cookies as x_cookies
from assistant_tools.x import errors as x_errors
from assistant_tools.x import graphql as x_graphql
from assistant_tools.x import parser as x_parser


def test_normalize_tweet_id_accepts_id_and_urls() -> None:
    assert x_parser.normalize_tweet_id("1234567890") == "1234567890"
    assert (
        x_parser.normalize_tweet_id("https://x.com/alice/status/2135068672431649141?s=20")
        == "2135068672431649141"
    )
    assert (
        x_parser.normalize_tweet_id("https://twitter.com/i/web/status/999888777")
        == "999888777"
    )
    with pytest.raises(x_errors.XError) as exc_info:
        x_parser.normalize_tweet_id("not-a-tweet")
    assert exc_info.value.error_type == "x_invalid_input"


def test_normalize_user_identifier_accepts_handle_id_url() -> None:
    assert x_parser.normalize_user_identifier("@jack") == "jack"
    assert x_parser.normalize_user_identifier("783214") == "783214"
    assert x_parser.normalize_user_identifier("https://x.com/OpenAI?ref=1") == "OpenAI"
    with pytest.raises(x_errors.XError) as exc_info:
        x_parser.normalize_user_identifier("https://x.com/home")
    assert exc_info.value.error_type == "x_invalid_input"


def test_weighted_length_and_note_tweet_routing() -> None:
    op_short, len_short = x_parser.tweet_create_route("Hello world https://example.com/very/long/path/here")
    assert op_short == x_graphql.CREATE_TWEET_OPERATION
    assert len_short == len("Hello world ") + 23

    op_long, len_long = x_parser.tweet_create_route("a" * 281)
    assert op_long == x_graphql.CREATE_NOTE_TWEET_OPERATION
    assert len_long == 281


def test_error_classification_covers_all_failure_modes() -> None:
    # Auth expired
    e401 = x_errors.classify_http_error(401, '{"errors":[{"code":32,"message":"Could not authenticate you"}]}')
    assert e401.error_type == "x_auth_expired"
    assert e401.retriable_auth is True

    # CSRF invalid
    e353 = x_errors.classify_http_error(403, '{"errors":[{"code":353,"message":"CSRF token"}]}')
    assert e353.error_type == "x_csrf_invalid"
    assert e353.retriable_auth is True

    # Account locked / banned
    e326 = x_errors.classify_http_error(403, '{"errors":[{"code":326,"message":"Temporarily locked"}]}')
    assert e326.error_type == "x_account_locked"
    assert e326.retriable_auth is False

    # Anti-automation 226
    e226 = x_errors.classify_http_error(403, '{"errors":[{"code":226,"message":"Looks automated"}]}')
    assert e226.error_type == "x_automation_blocked"
    assert e226.hint and "cool down" in e226.hint

    # Rate limit with reset header
    future = str(int(time.time()) + 120)
    e429 = x_errors.classify_http_error(429, "Rate limit exceeded", {"x-rate-limit-reset": future})
    assert e429.error_type == "x_rate_limited"
    assert e429.retry_after_seconds is not None and e429.retry_after_seconds >= 100

    # Cloudflare / WAF HTML challenge
    ewaf = x_errors.classify_http_error(403, "<!DOCTYPE html><html><title>Just a moment...</title></html>", {"cf-mitigated": "challenge"})
    assert ewaf.error_type == "x_ip_or_waf_blocked"

    # Network error
    enet = x_errors.classify_network_error(RuntimeError("Connection timed out"))
    assert enet.error_type == "x_network_error"
    assert enet.hint and "timed out" in enet.hint


def test_cookie_cache_permissions_and_env_precedence(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    cache_file = tmp_path / "x-cookies.json"
    cfg = XConfig(cookies_path=str(cache_file), cookie_cache_ttl_seconds=900)
    monkeypatch.delenv("TWITTER_COOKIE_STRING", raising=False)
    monkeypatch.delenv("TWITTER_AUTH_TOKEN", raising=False)
    monkeypatch.delenv("TWITTER_CT0", raising=False)
    monkeypatch.delenv("TWITTER_COOKIES_FILE", raising=False)
    monkeypatch.delenv("KIT_X_CDP_URL", raising=False)

    x_cookies.save_cookie_cache(cache_file, {"auth_token": "tok1", "ct0": "csrf1", "kdt": "k1"}, source="cdp")
    assert (cache_file.stat().st_mode & 0o777) == 0o600

    bundle = x_cookies.load_cookies(cfg)
    assert bundle.source == "cache"
    assert bundle.auth_token == "tok1"
    assert bundle.ct0 == "csrf1"
    assert bundle.cookie_count == 3

    monkeypatch.setenv("TWITTER_AUTH_TOKEN", "envtok")
    monkeypatch.setenv("TWITTER_CT0", "envct0")
    env_bundle = x_cookies.load_cookies(cfg)
    assert env_bundle.source == "env"
    assert env_bundle.auth_token == "envtok"


def test_cdp_websocket_cookie_extraction_end_to_end(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Spin up a minimal local HTTP+WS mock Chromium CDP server and verify Storage.getCookies."""
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.bind(("127.0.0.1", 0))
    srv.listen(4)
    port = srv.getsockname()[1]

    def serve() -> None:
        for _ in range(2):
            conn, _ = srv.accept()
            with conn:
                data = conn.recv(4096)
                first_line = data.splitlines()[0].decode("latin-1")
                if "GET /json/version " in first_line:
                    body = json.dumps({"webSocketDebuggerUrl": f"ws://127.0.0.1:{port}/devtools/browser/test"}).encode()
                    conn.sendall(
                        b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: "
                        + str(len(body)).encode()
                        + b"\r\n\r\n"
                        + body
                    )
                elif "GET /devtools/browser/test " in first_line:
                    conn.sendall(
                        b"HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Accept: dummy\r\n\r\n"
                    )
                    # Read masked client frame
                    hdr = conn.recv(2)
                    plen = hdr[1] & 0x7F
                    if plen == 126:
                        plen = struct.unpack("!H", conn.recv(2))[0]
                    mask = conn.recv(4)
                    raw = conn.recv(plen)
                    req = json.loads(bytes(b ^ mask[i % 4] for i, b in enumerate(raw)).decode())
                    assert req["method"] == "Storage.getCookies"
                    reply = json.dumps(
                        {
                            "id": req["id"],
                            "result": {
                                "cookies": [
                                    {"domain": ".x.com", "name": "auth_token", "value": "fresh_tok"},
                                    {"domain": ".x.com", "name": "ct0", "value": "fresh_ct0"},
                                    {"domain": ".twitter.com", "name": "ct0", "value": "old_twitter_ct0"},
                                    {"domain": ".example.com", "name": "unrelated", "value": "skip"},
                                ]
                            },
                        }
                    ).encode("utf-8")
                    out = bytearray([0x81])
                    if len(reply) < 126:
                        out.append(len(reply))
                    else:
                        out.append(126)
                        out.extend(struct.pack("!H", len(reply)))
                    out.extend(reply)
                    conn.sendall(bytes(out))
        srv.close()

    t = threading.Thread(target=serve, daemon=True)
    t.start()

    monkeypatch.delenv("TWITTER_COOKIE_STRING", raising=False)
    monkeypatch.delenv("TWITTER_AUTH_TOKEN", raising=False)
    monkeypatch.delenv("TWITTER_CT0", raising=False)

    cache_file = tmp_path / "x-cookies.json"
    cfg = XConfig(cdp_url=f"http://127.0.0.1:{port}", cookies_path=str(cache_file))
    bundle = x_cookies.sync_cookies_from_cdp(cfg)
    t.join(timeout=3)

    assert bundle.source == "cdp"
    assert bundle.auth_token == "fresh_tok"
    assert bundle.ct0 == "fresh_ct0"
    assert "unrelated" not in bundle.cookie_string
    assert cache_file.is_file()
    assert (cache_file.stat().st_mode & 0o777) == 0o600


def test_parse_tweet_and_article() -> None:
    raw = {
        "rest_id": "12345",
        "core": {
            "user_results": {
                "result": {
                    "rest_id": "77",
                    "is_blue_verified": True,
                    "core": {"screen_name": "alice", "name": "Alice"},
                    "legacy": {"followers_count": 42},
                }
            }
        },
        "legacy": {
            "full_text": "short preview",
            "created_at": "Sun Dec 27 00:00:00 +0000 2026",
            "favorite_count": 10,
            "retweet_count": 2,
            "reply_count": 1,
            "quote_count": 0,
            "bookmark_count": 3,
            "lang": "en",
        },
        "views": {"count": "500"},
        "note_tweet": {"note_tweet_results": {"result": {"text": "full note tweet body"}}},
        "article": {
            "article_results": {
                "result": {
                    "title": "Deep Dive",
                    "content_state": {
                        "blocks": [
                            {"type": "header-two", "text": "Intro"},
                            {"type": "unstyled", "text": "Paragraph one."},
                        ]
                    },
                }
            }
        },
    }
    parsed = x_parser.parse_tweet_result(raw, full=True)
    assert parsed is not None
    assert parsed["id"] == "12345"
    assert parsed["text"] == "full note tweet body"
    assert parsed["author"]["handle"] == "alice"
    assert parsed["metrics"]["views"] == 500
    assert parsed["article"]["title"] == "Deep Dive"
    assert "## Intro" in parsed["article"]["text"]


def test_client_auto_refreshes_cookies_from_cdp_on_401(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    calls: list[str] = []

    class FakeResp:
        def __init__(self, status_code: int, text: str) -> None:
            self.status_code = status_code
            self.text = text
            self.headers: dict[str, str] = {}

    class FakeSession:
        def get(self, url: str, headers: dict[str, str] | None = None, **kwargs: Any) -> FakeResp:
            token = (headers or {}).get("X-Csrf-Token", "")
            calls.append(token)
            if token == "stale_ct0":
                return FakeResp(401, '{"errors":[{"code":32,"message":"Could not authenticate you"}]}')
            return FakeResp(200, '{"users":[{"screen_name":"alice"}]}')

    class FakeCffi:
        def Session(self, **kwargs: Any) -> FakeSession:
            return FakeSession()

    monkeypatch.setattr(
        x_client,
        "_import_x_deps",
        lambda: (FakeCffi(), object(), object(), lambda: {}, lambda response: None),
    )

    cfg = XConfig(
        cdp_url="http://127.0.0.1:9222",
        cookies_path=str(tmp_path / "x-cookies.json"),
        write_delay_min_seconds=0.0,
        write_delay_max_seconds=0.0,
    )
    stale_bundle = x_cookies.XCookieBundle(
        auth_token="stale_tok",
        ct0="stale_ct0",
        cookie_string="auth_token=stale_tok; ct0=stale_ct0",
        source="cache",
    )
    fresh_bundle = x_cookies.XCookieBundle(
        auth_token="fresh_tok",
        ct0="fresh_ct0",
        cookie_string="auth_token=fresh_tok; ct0=fresh_ct0",
        source="cdp",
    )
    monkeypatch.setattr(x_client, "load_cookies", lambda *a, **kw: fresh_bundle)

    client = x_client.XClient(cfg, cookies=stale_bundle)
    client._ct_init_attempted = True  # skip network CT bootstrap in unit test

    data = client._request("GET", "https://x.com/i/api/1.1/account/multi/list.json")
    assert data == {"users": [{"screen_name": "alice"}]}
    assert calls == ["stale_ct0", "fresh_ct0"]
    assert client.cookie_bundle.source == "cdp"


def test_cli_parses_x_subcommands_and_loads_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg_file = tmp_path / "config.toml"
    cfg_file.write_text('[x]\ncdp_url = "http://127.0.0.1:9222"\n', encoding="utf-8")
    cfg: AppConfig = load_config(cfg_file)
    assert cfg.x.cdp_url == "http://127.0.0.1:9222"

    parser = build_parser()
    args = parser.parse_args(["x", "search", "deadlock", "--tab", "latest", "--limit", "5"])
    assert args.command == "x"
    assert args.x_command == "search"
    assert args.query == "deadlock"
    assert args.tab == "latest"
    assert args.limit == 5

    # Verify dispatch routes to x_commands lazily
    from assistant_tools.x import commands as x_cmds

    monkeypatch.setattr(
        x_cmds,
        "search",
        lambda c, **kw: x_cmds._ok("x.search", {"tweets": [], "count": 0, "next_cursor": None}),
    )
    res = dispatch(args, cfg, cfg_file)
    assert res.ok is True
    assert res.provider == "x"
    assert res.command == "x.search"


def test_post_input_validation_and_unsigned_write_fail_closed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from assistant_tools.models import (
        ExtractConfig,
        NetworkConfig,
        SearchConfig,
        SttConfig,
        TgConfig,
        TtsConfig,
        VideoConfig,
        VttConfig,
    )
    from assistant_tools.x import commands as x_cmds

    cfg = AppConfig(
        network=NetworkConfig(),
        stt=SttConfig(),
        search=SearchConfig(),
        extract=ExtractConfig(),
        vtt=VttConfig(),
        tts=TtsConfig(),
        video=VideoConfig(),
        tg=TgConfig(),
        x=XConfig(cookies_path=str(tmp_path / "x-cookies.json")),
    )

    with pytest.raises(x_errors.XError) as e_empty:
        x_cmds.post(cfg, text="   ")
    assert e_empty.value.error_type == "x_invalid_input"

    with pytest.raises(x_errors.XError) as e_both:
        x_cmds.post(cfg, text="hi", reply_to="123", quote="456")
    assert e_both.value.error_type == "x_invalid_input"

    with pytest.raises(x_errors.XError) as e_media:
        x_cmds.post(cfg, text="hi", media=[Path("a.png")] * 5)
    assert e_media.value.error_type == "x_invalid_input"

    # Fail-closed unsigned POST protection
    class FakeCffi:
        def Session(self, **kwargs: Any) -> object:
            return object()

    monkeypatch.setattr(
        x_client,
        "_import_x_deps",
        lambda: (FakeCffi(), object(), object(), lambda: {}, lambda response: None),
    )
    monkeypatch.delenv("TWITTER_ALLOW_UNSIGNED", raising=False)
    bundle = x_cookies.XCookieBundle(
        auth_token="t", ct0="c", cookie_string="auth_token=t; ct0=c", source="env"
    )
    client = x_client.XClient(cfg.x, cookies=bundle)
    client._ct_init_attempted = True
    client._client_transaction = None
    with pytest.raises(x_errors.XError) as e_unsigned:
        client._build_headers("https://x.com/i/api/graphql/abc/CreateTweet", "POST")
    assert e_unsigned.value.error_type == "x_unsigned_write_refused"


def test_normalize_list_id_and_explore_news_url_encoding() -> None:
    assert x_parser.normalize_list_id("1210679687694995459") == "1210679687694995459"
    assert (
        x_parser.normalize_list_id("https://x.com/i/lists/1210679687694995459?s=20")
        == "1210679687694995459"
    )
    with pytest.raises(x_errors.XError):
        x_parser.normalize_list_id("https://x.com/home")

    stories = x_parser.parse_explore_news(
        [
            {
                "entries": [
                    {
                        "content": {
                            "itemContent": {
                                "name": "NixOS 26.05 & Flakes",
                                "trend_url": {"url": "twitter://search?q=x"},
                            }
                        }
                    }
                ]
            }
        ]
    )
    assert len(stories) == 1
    assert stories[0]["url"] == "https://x.com/search?q=NixOS%2026.05%20%26%20Flakes"


def test_tweet_text_expands_urls_strips_media_tco_and_formats_iso_date() -> None:
    raw = {
        "rest_id": "555",
        "core": {
            "user_results": {
                "result": {
                    "rest_id": "77",
                    "core": {"screen_name": "alice", "name": "Alice"},
                    "legacy": {},
                }
            }
        },
        "legacy": {
            "full_text": "Check https://t.co/link1 out https://t.co/pic1",
            "created_at": "Sun Dec 27 00:30:00 +0000 2026",
            "entities": {
                "urls": [{"url": "https://t.co/link1", "expanded_url": "https://nixos.org"}]
            },
            "extended_entities": {
                "media": [
                    {
                        "type": "photo",
                        "url": "https://t.co/pic1",
                        "media_url_https": "https://pbs.twimg.com/media/demo.jpg",
                    }
                ]
            },
        },
    }
    parsed = x_parser.parse_tweet_result(raw)
    assert parsed is not None
    assert parsed["created_at"] == "2026-12-27T00:30:00Z"
    assert parsed["text"] == "Check https://nixos.org out"
    assert parsed["urls"] == ["https://nixos.org"]
    assert parsed["media"][0]["url"] == "https://pbs.twimg.com/media/demo.jpg"

    # Profile website prefers profile_bio.entities.url expanded_url over raw t.co
    user_parsed = x_parser.parse_user_result(
        {
            "rest_id": "783214",
            "core": {"screen_name": "X", "name": "X", "created_at": "Tue Feb 20 14:35:54 +0000 2007"},
            "website": {"url": "https://t.co/short"},
            "profile_bio": {
                "description": "bio",
                "entities": {"url": {"urls": [{"expanded_url": "https://x.com"}]}},
            },
            "legacy": {},
        },
        full=True,
    )
    assert user_parsed is not None
    assert user_parsed["website"] == "https://x.com"
    assert user_parsed["created_at"] == "2007-02-20T14:35:54Z"


def test_cdp_websocket_handles_fragmented_frames(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify RFC 6455 fragmented continuation frames + interleaved ping."""
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.bind(("127.0.0.1", 0))
    srv.listen(4)
    port = srv.getsockname()[1]

    def _frame(opcode: int, payload: bytes, *, fin: bool = True) -> bytes:
        out = bytearray([(0x80 if fin else 0x00) | opcode])
        if len(payload) < 126:
            out.append(len(payload))
        else:
            out.append(126)
            out.extend(struct.pack("!H", len(payload)))
        out.extend(payload)
        return bytes(out)

    def serve() -> None:
        for _ in range(2):
            conn, _ = srv.accept()
            with conn:
                data = conn.recv(4096)
                first_line = data.splitlines()[0].decode("latin-1")
                if "GET /json/version " in first_line:
                    body = json.dumps({"webSocketDebuggerUrl": f"ws://127.0.0.1:{port}/devtools/browser/frag"}).encode()
                    conn.sendall(
                        b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: "
                        + str(len(body)).encode()
                        + b"\r\n\r\n"
                        + body
                    )
                elif "GET /devtools/browser/frag " in first_line:
                    conn.sendall(
                        b"HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Accept: dummy\r\n\r\n"
                    )
                    hdr = conn.recv(2)
                    plen = hdr[1] & 0x7F
                    if plen == 126:
                        plen = struct.unpack("!H", conn.recv(2))[0]
                    mask = conn.recv(4)
                    raw = conn.recv(plen)
                    req = json.loads(bytes(b ^ mask[i % 4] for i, b in enumerate(raw)).decode())
                    reply = json.dumps(
                        {
                            "id": req["id"],
                            "result": {
                                "cookies": [
                                    {"domain": ".x.com", "name": "auth_token", "value": "frag_tok"},
                                    {"domain": ".x.com", "name": "ct0", "value": "frag_ct0"},
                                ]
                            },
                        }
                    ).encode("utf-8")
                    mid = len(reply) // 2
                    conn.sendall(_frame(0x1, reply[:mid], fin=False))
                    conn.sendall(_frame(0x9, b"hi", fin=True))
                    # Drain client pong
                    ph = conn.recv(2)
                    conn.recv(4 + (ph[1] & 0x7F))
                    conn.sendall(_frame(0x0, reply[mid:], fin=True))
        srv.close()

    t = threading.Thread(target=serve, daemon=True)
    t.start()
    cookies = x_cookies.fetch_cookies_from_cdp(f"http://127.0.0.1:{port}")
    t.join(timeout=3)
    assert cookies["auth_token"] == "frag_tok"
    assert cookies["ct0"] == "frag_ct0"


def test_tweet_detail_replies_zero_and_ancestors_split(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    class FakeCffi:
        def Session(self, **kwargs: Any) -> object:
            return object()

    monkeypatch.setattr(
        x_client,
        "_import_x_deps",
        lambda: (FakeCffi(), object(), object(), lambda: {}, lambda response: None),
    )
    bundle = x_cookies.XCookieBundle(auth_token="t", ct0="c", cookie_string="auth_token=t; ct0=c", source="env")
    client = x_client.XClient(XConfig(cookies_path=str(tmp_path / "c.json")), cookies=bundle)

    sample = [
        {"id": "100", "text": "parent"},
        {"id": "200", "text": "focal"},
        {"id": "300", "text": "reply1"},
        {"id": "400", "text": "reply2"},
    ]
    monkeypatch.setattr(client, "_fetch_timeline", lambda *a, **kw: (sample, "CUR"))

    focal0, anc0, rep0, cur0 = client.fetch_tweet_detail("200", replies_limit=0)
    assert focal0 and focal0["id"] == "200"
    assert [a["id"] for a in anc0] == ["100"]
    assert rep0 == []
    assert cur0 is None

    focal1, anc1, rep1, cur1 = client.fetch_tweet_detail("200", replies_limit=1)
    assert focal1 and focal1["id"] == "200"
    assert [a["id"] for a in anc1] == ["100"]
    assert [r["id"] for r in rep1] == ["300"]
    assert cur1 == "CUR"


def test_lists_stops_when_no_new_items_and_already_done_is_idempotent(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    class FakeCffi:
        def Session(self, **kwargs: Any) -> object:
            return object()

    monkeypatch.setattr(
        x_client,
        "_import_x_deps",
        lambda: (FakeCffi(), object(), object(), lambda: {}, lambda response: None),
    )
    bundle = x_cookies.XCookieBundle(auth_token="t", ct0="c", cookie_string="auth_token=t; ct0=c", source="env")
    cfg = XConfig(cookies_path=str(tmp_path / "c.json"), write_delay_min_seconds=0.0, write_delay_max_seconds=0.0)
    client = x_client.XClient(cfg, cookies=bundle)

    calls = 0

    def fake_get(op: str, variables: dict[str, Any], features: dict[str, bool], *a: Any) -> dict[str, Any]:
        nonlocal calls
        calls += 1
        items = (
            [{"item": {"itemContent": {"list": {"id_str": "1", "name": "Dev"}}}}]
            if calls == 1
            else []
        )
        return {
            "data": {
                "viewer": {
                    "list_management_timeline": {
                        "timeline": {
                            "instructions": [
                                {
                                    "entries": [
                                        {"entryId": "owned-subscribed-list-module-0", "content": {"items": items}},
                                        {"content": {"cursorType": "Bottom", "value": f"CUR_{calls}"}},
                                    ]
                                }
                            ]
                        }
                    }
                }
            }
        }

    monkeypatch.setattr(client, "_graphql_get", fake_get)
    lists = client.fetch_lists()
    assert len(lists) == 1
    assert calls == 2  # stops immediately after first empty page instead of 5

    # Idempotent like on x_already_done (code 139) + honest exit_code=3 on raw XError
    err139 = x_errors.classify_x_error_code(139, "Already favorited")
    assert err139.error_type == "x_already_done"
    assert err139.exit_code == 3

    monkeypatch.setattr(client, "_graphql_post", lambda *a, **kw: (_ for _ in ()).throw(err139))
    assert client.like_tweet("123") is True


def test_detect_media_mime_magic_bytes_and_post_text_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    png_no_ext = tmp_path / "blob"
    png_no_ext.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 16)
    assert x_client._detect_media_mime(png_no_ext) == "image/png"

    parser = build_parser()
    args_media_only = parser.parse_args(["x", "post", "--media", str(png_no_ext)])
    assert args_media_only.text == ""
    assert args_media_only.media == [png_no_ext]

    args_likes_alias = parser.parse_args(["x", "likes", "--limit", "5"])
    assert args_likes_alias.x_command == "likes"
    assert args_likes_alias.target is None

    args_people = parser.parse_args(["x", "search", "nixos", "--tab", "people"])
    assert args_people.tab == "people"

    args_ut = parser.parse_args(["x", "user-tweets", "@X", "--include-replies", "--no-retweets"])
    assert args_ut.include_replies is True
    assert args_ut.no_retweets is True
