from __future__ import annotations

import argparse
import asyncio as _asyncio
from collections.abc import Callable
import json
import sys
from pathlib import Path
from typing import Any
from typing import cast

import httpx

from assistant_tools import __version__
from assistant_tools.config import config_snapshot
from assistant_tools.config import load_config
from assistant_tools.models import AppConfig
from assistant_tools.models import CommandResult
from assistant_tools.providers import exa as exa_provider
from assistant_tools import stt as stt_provider
from assistant_tools.providers import keenable as keenable_provider
from assistant_tools.providers import parallel as parallel_provider
from assistant_tools.providers import supadata as supadata_provider
from assistant_tools import shardx as shardx_provider
from assistant_tools import tts as tts_provider
from assistant_tools import video as video_provider
from assistant_tools.tg.config import resolve_tg_config
from assistant_tools.utils import AssistantToolsError
from assistant_tools.utils import emit_result
from assistant_tools.utils import ensure_path_exists
from assistant_tools.utils import error_result
from assistant_tools.utils import is_url
from assistant_tools.utils import require_env
from assistant_tools.utils import require_stt_api_key
from assistant_tools.utils import stt_provider_name


DAEMON_LOCKED_ERROR = "database is locked"


def build_parser() -> argparse.ArgumentParser:
    parser: argparse.ArgumentParser = argparse.ArgumentParser(prog="kit")
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    parser.add_argument("--config", type=Path, default=None, help="Path to config TOML file")
    parser.add_argument("--verbose", action="store_true", help="Include config snapshot in meta")

    subparsers = parser.add_subparsers(dest="command", required=True)

    music_parser = subparsers.add_parser("music", help="Music recognition via Shazam")
    music_commands = music_parser.add_subparsers(dest="music_command", required=True)
    recognize_parser = music_commands.add_parser("recognize", help="Recognize a local audio/video sample")
    recognize_parser.add_argument("input", help="Local media file")
    recognize_parser.add_argument("--start", type=float, default=0, help="Start offset in seconds")
    recognize_parser.add_argument("--duration", type=float, default=15, help="Sample seconds (maximum 30)")
    recognize_parser.add_argument("--timeout", type=float, default=60, help="Timeout seconds per conversion/recognition stage")

    stt_parser = subparsers.add_parser("stt", help="Speech to text via OpenRouter")
    stt_parser.add_argument("input", help="Audio file path or URL")
    stt_parser.add_argument("--language", default=None, help="Language code override")
    stt_parser.add_argument(
        "--timestamps",
        choices=["none", "segment", "word"],
        default=None,
        help="Timestamp granularity",
    )
    stt_parser.add_argument("--model", default=None, help="STT model override")
    stt_parser.add_argument("--prompt", default=None, help="Optional spelling/context prompt")
    stt_parser.add_argument("--start-seconds", type=float, default=0.0, help="Window start for long files")
    stt_parser.add_argument("--limit", type=int, default=8, help="Max 45s chunks to return")

    search_parser = subparsers.add_parser("search", help="Web search via the configured provider")
    search_parser.add_argument("query", help="Search query/objective")
    search_parser.add_argument("--provider", choices=["keenable", "exa", "parallel"], default=None)
    search_parser.add_argument("--mode", choices=["fast", "one-shot", "agentic"], default=None)
    search_parser.add_argument("--max-results", type=int, default=None)
    search_parser.add_argument("--after-date", default=None, help="Filter after YYYY-MM-DD")
    search_parser.add_argument(
        "--domain",
        action="append",
        default=None,
        help="Include domain filter, repeatable",
    )

    extract_parser = subparsers.add_parser("extract", help="URL extract via the configured provider")
    extract_parser.add_argument("url", nargs="+", help="One or more URLs to extract")
    extract_parser.add_argument("--provider", choices=["keenable", "exa", "parallel"], default=None)
    extract_parser.add_argument("--objective", default=None, help="Optional extraction objective")
    extract_parser.add_argument("--full-content", action="store_true", help="Return full content")

    vtt_parser = subparsers.add_parser("vtt", help="Video to text via Supadata")
    vtt_parser.add_argument("input", help="Video URL")
    vtt_parser.add_argument("--lang", default=None, help="Preferred language code")
    vtt_parser.add_argument(
        "--mode",
        choices=["native", "auto", "generate"],
        default=None,
        help="Supadata transcript mode",
    )
    vtt_parser.add_argument(
        "--wait",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Wait for async transcript job completion",
    )
    vtt_parser.add_argument(
        "--chunks",
        action="store_true",
        help="Return timestamped chunks instead of plain text",
    )

    video_parser = subparsers.add_parser(
        "video",
        help="Extract frames, source metadata, and optional transcript from a local video or URL",
    )
    video_parser.add_argument(
        "input",
        help="Local video/GIF path or http(s) URL (YouTube and other yt-dlp sites)",
    )
    video_parser.add_argument(
        "--output-dir", type=Path, default=None, help="Run output directory root"
    )
    video_parser.add_argument(
        "--max-frames", type=int, default=None, help="Maximum frames to extract"
    )
    video_parser.add_argument(
        "--seconds-per-frame",
        type=float,
        default=None,
        help="Target spacing budget before max frame cap applies",
    )
    video_parser.add_argument(
        "--frame-format",
        choices=["jpg", "png", "webp"],
        default=None,
        help="Image format for extracted frames",
    )
    video_parser.add_argument(
        "--align-to-segments",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Nudge frame timestamps toward speech segment midpoints when available",
    )
    video_parser.add_argument(
        "--transcribe",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Extract audio and run Groq STT when audio exists",
    )
    video_parser.add_argument(
        "--timestamps",
        choices=["none", "segment", "word"],
        default=None,
        help="Timestamp granularity for the transcript payload",
    )
    video_parser.add_argument(
        "--at",
        dest="at_seconds",
        action="append",
        type=float,
        default=None,
        help="Extract frame(s) at explicit second offsets. Repeatable. When provided, overrides auto spreading.",
    )
    video_parser.add_argument(
        "--contact-sheet",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Also compose extracted frames into one grid image per run",
    )
    video_parser.add_argument(
        "--cookies-from-browser",
        default=None,
        help="Load site cookies from a browser profile when a URL requires sign-in (e.g. firefox)",
    )
    video_parser.add_argument(
        "--cookies", default=None, help="Netscape cookies file for URL downloads"
    )
    video_parser.add_argument("--language", default=None, help="Language code override")
    video_parser.add_argument("--model", default=None, help="STT model override")
    video_parser.add_argument("--prompt", default=None, help="Optional spelling/context prompt")

    tts_parser = subparsers.add_parser(
        "tts", help="Text to speech via OpenRouter"
    )
    tts_parser.add_argument("text", help="Text to synthesize")
    tts_parser.add_argument("--voice", default=None, help="Voice name override")
    tts_parser.add_argument("--model", default=None, help="TTS model override")
    tts_parser.add_argument(
        "--language", default=None, help="Language code override, e.g. en or ru"
    )
    tts_parser.add_argument("--speed", type=float, default=None, help="Speech speed multiplier, sent to the API; the default Gemini TTS ignores it")
    tts_parser.add_argument(
        "--save",
        action="store_true",
        help="Persist generated WAV to disk. Without this, default mode plays audio without keeping a file.",
    )
    tts_parser.add_argument("--output", type=Path, default=None, help="Output WAV path override")
    tts_parser.add_argument(
        "--play",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Play generated WAV via paplay",
    )
    tts_parser.add_argument(
        "--volume",
        type=int,
        default=None,
        help="paplay volume for --play (PulseAudio scale, e.g. 45000)",
    )

    shardx_parser = subparsers.add_parser("shardx", help="ShardX browser control client")
    shardx_subparsers = shardx_parser.add_subparsers(dest="shardx_command", required=True)
    shardx_subparsers.add_parser("health", help="Check ShardX API health")
    shardx_subparsers.add_parser("sessions", help="List active ShardX sessions")
    shardx_subparsers.add_parser("identities", help="List stored ShardX identities")

    shardx_identity = shardx_subparsers.add_parser("identity", help="Manage ShardX identities")
    shardx_identity_subparsers = shardx_identity.add_subparsers(dest="identity_command", required=True)
    shardx_identity_create = shardx_identity_subparsers.add_parser("create", help="Create an identity")
    shardx_identity_create.add_argument("name")
    shardx_identity_create.add_argument("--proxy")
    shardx_identity_create.add_argument("--fingerprint")
    shardx_identity_open = shardx_identity_subparsers.add_parser("open", help="Open a URL with an identity")
    shardx_identity_open.add_argument("name")
    shardx_identity_open.add_argument("url")
    shardx_identity_open.add_argument("--live", action="store_true")
    shardx_identity_open_last = shardx_identity_subparsers.add_parser(
        "open-last", help="Reopen an identity's last URL"
    )
    shardx_identity_open_last.add_argument("name")
    shardx_identity_status = shardx_identity_subparsers.add_parser("status", help="Show identity status")
    shardx_identity_status.add_argument("name")
    shardx_identity_capture = shardx_identity_subparsers.add_parser(
        "capture-cookies", help="Capture identity cookies"
    )
    shardx_identity_capture.add_argument("name")

    shardx_open = shardx_subparsers.add_parser("open", help="Open a URL")
    shardx_open.add_argument("url")
    shardx_open_mode = shardx_open.add_mutually_exclusive_group()
    shardx_open_mode.add_argument("--identity")
    shardx_open_mode.add_argument("--session")
    shardx_open.add_argument("--proxy")
    shardx_open.add_argument("--fingerprint")
    shardx_open.add_argument("--live", action="store_true")
    shardx_open.add_argument("--view", choices=["status", "controls", "content"], required=True)

    def add_shardx_session(subparser: argparse.ArgumentParser) -> None:
        subparser.add_argument("--session", required=True)

    shardx_observe = shardx_subparsers.add_parser("observe", help="Observe a session")
    add_shardx_session(shardx_observe)
    shardx_observe.add_argument("--query")
    shardx_observe.add_argument("--role", dest="roles", action="append", default=[])
    shardx_observe.add_argument("--snapshot")
    shardx_observe.add_argument("--cursor", type=int)
    shardx_read = shardx_subparsers.add_parser("read", help="Read sanitized page content")
    add_shardx_session(shardx_read)
    shardx_read.add_argument("--full-page", action="store_true")
    shardx_read.add_argument("--region", choices=["auto", "main", "page"], default="auto")
    shardx_read.add_argument("--max-chars", type=int, default=6000)
    shardx_read.add_argument("--max-blocks", type=int, default=40)
    shardx_read.add_argument("--cursor", type=int)
    shardx_read_ref = shardx_subparsers.add_parser(
        "read-ref", help="Read sanitized content scoped to a current control ref"
    )
    add_shardx_session(shardx_read_ref)
    shardx_read_ref.add_argument("snapshot")
    shardx_read_ref.add_argument("ref")
    shardx_read_ref.add_argument("--max-chars", type=int, default=2000)
    shardx_read_ref.add_argument("--max-blocks", type=int, default=20)

    shardx_act = shardx_subparsers.add_parser("act", help="Act on an opaque control ref")
    add_shardx_session(shardx_act)
    shardx_act.add_argument("snapshot")
    shardx_act.add_argument("ref")
    shardx_act.add_argument("action", choices=["click", "fill", "type"])
    shardx_act.add_argument("--text")
    shardx_act.add_argument("--append", action="store_true")
    shardx_secret_fill = shardx_subparsers.add_parser(
        "secret-fill", help="Fill a browser control from an environment secret"
    )
    add_shardx_session(shardx_secret_fill)
    shardx_secret_fill.add_argument("snapshot")
    shardx_secret_fill.add_argument("ref")
    shardx_secret_fill.add_argument(
        "--env-var", default="ANYXPAY_PASSWORD", help="Environment variable containing the secret"
    )

    shardx_page = shardx_subparsers.add_parser("page", help="Perform a page-level action")
    add_shardx_session(shardx_page)
    shardx_page.add_argument("action", choices=["scroll", "press", "back", "reload", "wait"])
    shardx_page.add_argument("--direction", choices=["up", "down"], default="down")
    shardx_page.add_argument("--pages", type=float, default=1.0)
    shardx_page.add_argument("--key")
    shardx_page.add_argument("--seconds", type=float, default=3.0)

    shardx_tabs = shardx_subparsers.add_parser("tabs", help="List or select tabs")
    add_shardx_session(shardx_tabs)
    shardx_tabs.add_argument("--select")
    shardx_close_tab = shardx_subparsers.add_parser("close-tab", help="Close a tab")
    add_shardx_session(shardx_close_tab)
    shardx_close_tab.add_argument("tab")
    shardx_stop = shardx_subparsers.add_parser("stop", help="Stop a session")
    add_shardx_session(shardx_stop)
    shardx_screenshot = shardx_subparsers.add_parser("screenshot", help="Save a PNG screenshot")
    add_shardx_session(shardx_screenshot)
    shardx_screenshot.add_argument("--output", type=Path, required=True)
    shardx_screenshot.add_argument(
        "--annotate", metavar="SNAPSHOT", default=None,
        help="Overlay opaque control refs from this observation snapshot",
    )
    shardx_file = shardx_subparsers.add_parser(
        "file", help="Set a local file on the first file input of the current page"
    )
    add_shardx_session(shardx_file)
    shardx_file.add_argument("path", type=Path)
    shardx_walk = shardx_subparsers.add_parser("walk", help="Run one Jev pass on the open page")
    add_shardx_session(shardx_walk)
    shardx_walk.add_argument("--brief", required=True)
    shardx_walk.add_argument("--max-steps", type=int, default=8)
    shardx_walk.add_argument("--target-materials", type=int)
    shardx_walk.add_argument("--inputs", type=json.loads)

    config_parser = subparsers.add_parser("config", help="Show or edit kit configuration")
    config_subparsers = config_parser.add_subparsers(dest="config_command")
    config_subparsers.add_parser("show", help="Show current config")
    config_set = config_subparsers.add_parser("set", help="Set a config value")
    config_set.add_argument("key", help="Config key (e.g. stt.api_key)")
    config_set.add_argument("value", help="Value to set")
    config_subparsers.add_parser("path", help="Show config file path")

    tg_parser = subparsers.add_parser("tg", help="Telegram CLI via Telethon")
    tg_parser.add_argument(
        "--profile",
        default=None,
        help="Telegram profile name. Defaults to tg.default_profile",
    )
    tg_subparsers = tg_parser.add_subparsers(dest="tg_command", required=True)

    tg_auth_parser = tg_subparsers.add_parser("auth", help="Telegram auth commands")
    tg_auth_subparsers = tg_auth_parser.add_subparsers(dest="tg_auth_command", required=True)
    tg_auth_login = tg_auth_subparsers.add_parser("login", help="Interactive Telegram login")
    tg_auth_login.add_argument("--phone", default=None, help="Phone number override")
    tg_auth_subparsers.add_parser("status", help="Show Telegram auth status")
    tg_auth_subparsers.add_parser("logout", help="Delete local Telegram session file")
    tg_auth_subparsers.add_parser("export-session", help="Export current session string")
    tg_auth_import = tg_auth_subparsers.add_parser("import-session", help="Import session string")
    tg_auth_import.add_argument("session_string", help="Session string value")

    tg_resolve = tg_subparsers.add_parser("resolve", help="Resolve a Telegram peer")
    tg_resolve.add_argument("peer", help="Username, ID, me, t.me link, or local dialog name fragment")

    tg_miniapp = tg_subparsers.add_parser(
        "miniapp", help="Get a Telegram-issued Mini App launch URL"
    )
    tg_miniapp_subparsers = tg_miniapp.add_subparsers(dest="miniapp_command", required=True)
    tg_miniapp_main = tg_miniapp_subparsers.add_parser(
        "main", help="Get a launch URL for a bot's configured Main Mini App"
    )
    tg_miniapp_main.add_argument("bot", help="Bot username or id")
    tg_miniapp_main.add_argument(
        "--start-param", default=None, help="Optional Main Mini App start parameter"
    )
    tg_miniapp_main.add_argument(
        "--platform", choices=["tdesktop", "android", "ios"], default="tdesktop"
    )
    tg_miniapp_mode = tg_miniapp_main.add_mutually_exclusive_group()
    tg_miniapp_mode.add_argument("--compact", action="store_true", help="Request compact mode")
    tg_miniapp_mode.add_argument(
        "--fullscreen", action="store_true", help="Request fullscreen mode"
    )
    tg_miniapp_menu = tg_miniapp_subparsers.add_parser(
        "menu", help="Get a launch URL from a bot's Mini App menu button"
    )
    tg_miniapp_menu.add_argument("bot", help="Bot username or id")
    tg_miniapp_menu.add_argument(
        "--start-param", default=None, help="Optional Mini App start parameter"
    )
    tg_miniapp_menu.add_argument(
        "--platform", choices=["tdesktop", "android", "ios"], default="tdesktop"
    )
    tg_miniapp_menu_mode = tg_miniapp_menu.add_mutually_exclusive_group()
    tg_miniapp_menu_mode.add_argument("--compact", action="store_true", help="Request compact mode")
    tg_miniapp_menu_mode.add_argument(
        "--fullscreen", action="store_true", help="Request fullscreen mode"
    )
    tg_miniapp_open = tg_miniapp_subparsers.add_parser(
        "open",
        help="Fetch a fresh Mini App URL and open it in ShardX with a persistent identity",
    )
    tg_miniapp_open.add_argument("bot", help="Bot username or id")
    tg_miniapp_open.add_argument(
        "--identity", required=True, help="ShardX identity name to open the app with"
    )
    tg_miniapp_open.add_argument(
        "--source", choices=["menu", "main"], default="menu", help="Which Mini App entry to use"
    )
    tg_miniapp_open.add_argument(
        "--start-param", default=None, help="Optional Mini App start parameter"
    )
    tg_miniapp_open.add_argument(
        "--platform", choices=["tdesktop", "android", "ios"], default="tdesktop"
    )
    tg_miniapp_open_mode = tg_miniapp_open.add_mutually_exclusive_group()
    tg_miniapp_open_mode.add_argument("--compact", action="store_true", help="Request compact mode")
    tg_miniapp_open_mode.add_argument(
        "--fullscreen", action="store_true", help="Request fullscreen mode"
    )
    tg_miniapp_open.add_argument(
        "--wait-ms", type=int, default=2500, help="Milliseconds to wait before observing the app"
    )
    tg_miniapp_open.add_argument("--live", action="store_true", help="Open noVNC live view")


    tg_dialogs = tg_subparsers.add_parser("dialogs", help="List Telegram dialogs")
    tg_dialogs.add_argument("--limit", type=int, default=20)
    tg_dialogs.add_argument("--full", action="store_true", help="Return fuller dialog objects")

    tg_participants = tg_subparsers.add_parser("participants", help="List chat participants")
    tg_participants.add_argument("peer", help="Target peer")
    tg_participants.add_argument("--limit", type=int, default=200)

    tg_history = tg_subparsers.add_parser("history", help="Read chat history")
    tg_history.add_argument("peer", help="Peer ID, username, me, or exact local dialog name")
    tg_history.add_argument("--limit", type=int, default=20)
    tg_history.add_argument("--offset-id", type=int, default=0)
    tg_history.add_argument("--full", action="store_true", help="Return fuller message objects in JSON")
    tg_history.add_argument(
        "--media-only", action="store_true", help="Show attachments within the requested history window"
    )
    tg_history.add_argument("--format", choices=("json", "text"), default="json")

    tg_get = tg_subparsers.add_parser("get", help="Get message(s) from a chat")
    tg_get.add_argument("peer", help="Peer id or username")
    tg_get.add_argument("message_ids", nargs="+", type=int, help="One or more message ids")
    tg_get.add_argument("--full", action="store_true", help="Return fuller message objects")

    tg_send = tg_subparsers.add_parser("send", help="Send text message")
    tg_send.add_argument("peer", help="Target peer")
    tg_send.add_argument("text", help="Message text")
    tg_send.add_argument("--reply-to", type=int, default=None, help="Reply target message id")
    tg_send.add_argument(
        "--parse-mode", default=None, choices=["md", "html"], help="Parse mode: md or html"
    )
    tg_send.add_argument("--full", action="store_true", help="Return fuller sent message object")

    tg_send_file = tg_subparsers.add_parser("send-file", help="Send local file as document")
    tg_send_file.add_argument("peer", help="Target peer")
    tg_send_file.add_argument("path", help="Local file path")
    tg_send_file.add_argument("--caption", default=None, help="Optional caption")
    tg_send_file.add_argument("--reply-to", type=int, default=None, help="Reply target message id")
    tg_send_file.add_argument(
        "--full", action="store_true", help="Return fuller sent message object"
    )

    tg_send_media = tg_subparsers.add_parser(
        "send-media",
        aliases=["send-photo"],
        help="Send local media as Telegram photo/video (multiple = album)",
    )
    tg_send_media.add_argument("peer", help="Target peer")
    tg_send_media.add_argument("path", nargs="+", help="Local image/video path(s)")
    tg_send_media.add_argument("--caption", default=None, help="Optional caption")
    tg_send_media.add_argument("--reply-to", type=int, default=None, help="Reply target message id")
    tg_send_media.add_argument(
        "--full", action="store_true", help="Return fuller sent message object"
    )
    tg_send_media.add_argument(
        "--as-gif", action="store_true", help="Send video as GIF/animation (no sound, autoplay)"
    )

    tg_send_voice = tg_subparsers.add_parser(
        "send-voice", help="Send local audio file as Telegram voice note"
    )
    tg_send_voice.add_argument("peer", help="Target peer")
    tg_send_voice.add_argument("path", help="Local audio file path")
    tg_send_voice.add_argument("--caption", default=None, help="Optional caption")
    tg_send_voice.add_argument("--reply-to", type=int, default=None, help="Reply target message id")
    tg_send_voice.add_argument(
        "--full", action="store_true", help="Return fuller sent message object"
    )

    tg_speak = tg_subparsers.add_parser(
        "speak", help="Synthesize speech via OpenRouter and send it as a Telegram voice note"
    )
    tg_speak.add_argument("peer", help="Target peer")
    tg_speak.add_argument("text", help="Text to synthesize and send")
    tg_speak.add_argument("--caption", default=None, help="Optional caption")
    tg_speak.add_argument("--reply-to", type=int, default=None, help="Reply target message id")
    tg_speak.add_argument("--voice", default=None, help="Voice name override")
    tg_speak.add_argument("--model", default=None, help="TTS model override")
    tg_speak.add_argument("--language", default=None, help="Language code override, e.g. en or ru")
    tg_speak.add_argument("--speed", type=float, default=None, help="Speech speed multiplier, sent to the API; the default Gemini TTS ignores it")
    tg_speak.add_argument("--full", action="store_true", help="Return fuller sent message object")

    tg_react = tg_subparsers.add_parser("react", help="React to a message")
    tg_react.add_argument("peer", help="Target peer")
    tg_react.add_argument("message_id", type=int, help="Target message id")
    tg_react.add_argument("emoji", help="Reaction emoji")

    tg_search = tg_subparsers.add_parser("search", help="Search messages in a chat")
    tg_search.add_argument("peer", help="Target peer")
    tg_search.add_argument("query", help="Search query")
    tg_search.add_argument("--limit", type=int, default=20)
    tg_search.add_argument("--full", action="store_true", help="Return fuller message objects")

    tg_wait_next = tg_subparsers.add_parser("wait-next", help="Wait for the next incoming message")
    tg_wait_next.add_argument("peer", nargs="+", help="Target peer(s) — one or more")
    tg_wait_next.add_argument(
        "--timeout",
        "--timeout-seconds",
        type=float,
        default=0,
        help="Seconds to wait (0 = infinite)",
    )
    tg_wait_next.add_argument("--full", action="store_true", help="Return fuller message object")

    tg_media_info = tg_subparsers.add_parser("media-info", help="Show media metadata")
    tg_media_info.add_argument("peer", help="Target peer")
    tg_media_info.add_argument("message_id", type=int, help="Message id")
    tg_media_info.add_argument("--full", action="store_true", help="Include full message object")

    tg_media_download = tg_subparsers.add_parser("media-download", help="Download message media")
    tg_media_download.add_argument("peer", help="Target peer")
    tg_media_download.add_argument("message_ids", nargs="+", type=int, help="Message ids")
    tg_media_download.add_argument("--output-dir", default=None, help="Output directory override")
    tg_media_download.add_argument(
        "--full", action="store_true", help="Include full message object"
    )

    tg_copy = tg_subparsers.add_parser("copy", help="Copy message to another chat")
    tg_copy.add_argument("source_peer", help="Source peer")
    tg_copy.add_argument("message_id", type=int, help="Source message id")
    tg_copy.add_argument("target_peer", help="Target peer")
    tg_copy.add_argument("--full", action="store_true", help="Return fuller copied message object")

    tg_forward = tg_subparsers.add_parser("forward", help="Forward message(s) to another chat")
    tg_forward.add_argument("from_peer", help="Source peer")
    tg_forward.add_argument("to_peer", help="Destination peer")
    tg_forward.add_argument("message_ids", nargs="+", type=int, help="Message IDs to forward")

    tg_edit = tg_subparsers.add_parser("edit", help="Edit a message")
    tg_edit.add_argument("peer", help="Target peer")
    tg_edit.add_argument("message_id", type=int, help="Message ID to edit")
    tg_edit.add_argument("text", help="New text")
    tg_edit.add_argument("--parse-mode", default=None, choices=["md", "html"], help="Parse mode")

    tg_delete = tg_subparsers.add_parser("delete", help="Delete message(s)")
    tg_delete.add_argument("peer", help="Target peer")
    tg_delete.add_argument("message_ids", nargs="+", type=int, help="Message IDs to delete")

    tg_stt = tg_subparsers.add_parser("stt", help="Download voice/audio message and transcribe")
    tg_stt.add_argument("peer", help="Target peer")
    tg_stt.add_argument("message_id", type=int, help="Message id with voice/audio")
    tg_stt.add_argument("--language", default="", help="Language hint (e.g. ru, en)")

    tg_find_dialog = tg_subparsers.add_parser(
        "find-dialog", help="Search Telegram globally for unverified peer candidates"
    )
    tg_find_dialog.add_argument("query", help="Search query (name, username, title)")
    tg_find_dialog.add_argument("--limit", type=int, default=20, help="Max results to return")

    # Hidden internal command for daemon process
    tg_subparsers.add_parser("_daemon", help=argparse.SUPPRESS)

    # X (Twitter) user API commands (lazy-loaded)
    x_parser = subparsers.add_parser("x", help="X (Twitter) CLI via user session cookies")
    x_subparsers = x_parser.add_subparsers(dest="x_command", required=True)

    x_auth = x_subparsers.add_parser("auth", help="Manage and inspect X session cookies")
    x_auth_sub = x_auth.add_subparsers(dest="x_auth_command", required=True)
    x_auth_status = x_auth_sub.add_parser("status", help="Show cookie source, CDP state, and verify session")
    x_auth_status.add_argument("--cdp-url", default=None, help="Override Chromium CDP URL")
    x_auth_status.add_argument("--no-verify", action="store_true", help="Skip live X API verification")
    x_auth_sync = x_auth_sub.add_parser("sync", help="Sync fresh x.com cookies from Chromium CDP")
    x_auth_sync.add_argument("--cdp-url", default=None, help="Override Chromium CDP URL")

    x_me = x_subparsers.add_parser("me", help="Show the currently authenticated X account")
    x_me.add_argument("--full", action="store_true", help="Include extended profile fields")

    x_feed = x_subparsers.add_parser("feed", help="Fetch home timeline (for-you or following)")
    x_feed.add_argument("--type", dest="feed_type", choices=["for-you", "following"], default="for-you")
    x_feed.add_argument("--limit", type=int, default=20)
    x_feed.add_argument("--cursor", default=None)
    x_feed.add_argument("--full", action="store_true")

    x_search = x_subparsers.add_parser("search", help="Search posts on X")
    x_search.add_argument("query", help="Search query (supports X search operators)")
    x_search.add_argument("--tab", choices=["top", "latest", "photos", "videos", "people"], default="top")
    x_search.add_argument("--limit", type=int, default=20)
    x_search.add_argument("--cursor", default=None)
    x_search.add_argument("--full", action="store_true")

    x_tweet = x_subparsers.add_parser("tweet", help="Read a post, its thread context, replies, and any X Article")
    x_tweet.add_argument("target", help="Tweet ID or x.com status URL")
    x_tweet.add_argument("--replies", type=int, default=20, help="Max replies to return (0 for focal post only)")
    x_tweet.add_argument("--cursor", default=None)
    x_tweet.add_argument("--full", action="store_true")

    x_user = x_subparsers.add_parser("user", help="Fetch an X user profile")
    x_user.add_argument("target", help="@handle, handle, numeric ID, or x.com profile URL")
    x_user.add_argument("--full", action="store_true")

    x_user_tweets = x_subparsers.add_parser("user-tweets", help="Fetch posts authored by a user")
    x_user_tweets.add_argument("target", help="@handle, handle, numeric ID, or profile URL")
    x_user_tweets.add_argument("--limit", type=int, default=20)
    x_user_tweets.add_argument("--cursor", default=None)
    x_user_tweets.add_argument("--include-replies", action="store_true", help="Include replies authored by the user")
    x_user_tweets.add_argument("--no-retweets", action="store_true", help="Exclude reposts from the results")
    x_user_tweets.add_argument("--full", action="store_true")

    x_user_likes = x_subparsers.add_parser(
        "user-likes",
        aliases=["likes"],
        help="Fetch liked posts (defaults to the authenticated account; others are private on X)",
    )
    x_user_likes.add_argument("target", nargs="?", default=None, help="Optional @handle, ID, or profile URL (defaults to self)")
    x_user_likes.add_argument("--limit", type=int, default=20)
    x_user_likes.add_argument("--cursor", default=None)
    x_user_likes.add_argument("--full", action="store_true")

    x_followers = x_subparsers.add_parser("followers", help="Fetch a user's followers")
    x_followers.add_argument("target", help="@handle, handle, numeric ID, or profile URL")
    x_followers.add_argument("--limit", type=int, default=20)
    x_followers.add_argument("--cursor", default=None)
    x_followers.add_argument("--full", action="store_true")

    x_following = x_subparsers.add_parser("following", help="Fetch accounts a user follows")
    x_following.add_argument("target", help="@handle, handle, numeric ID, or profile URL")
    x_following.add_argument("--limit", type=int, default=20)
    x_following.add_argument("--cursor", default=None)
    x_following.add_argument("--full", action="store_true")

    x_bookmarks = x_subparsers.add_parser("bookmarks", help="Fetch your bookmarked posts")
    x_bookmarks.add_argument("--limit", type=int, default=20)
    x_bookmarks.add_argument("--cursor", default=None)
    x_bookmarks.add_argument("--full", action="store_true")

    x_subparsers.add_parser("lists", help="List owned and subscribed X Lists")

    x_list_tweets = x_subparsers.add_parser("list-tweets", help="Fetch posts from an X List")
    x_list_tweets.add_argument("list_id", help="Numeric X List ID or https://x.com/i/lists/<id> URL")
    x_list_tweets.add_argument("--limit", type=int, default=20)
    x_list_tweets.add_argument("--cursor", default=None)
    x_list_tweets.add_argument("--full", action="store_true")

    x_news = x_subparsers.add_parser("news", help="Fetch Explore News stories")
    x_news.add_argument("--limit", type=int, default=20)

    x_post = x_subparsers.add_parser("post", help="Publish a post, reply, or quote (with optional media)")
    x_post.add_argument("text", nargs="?", default="", help="Post text (>280 weighted chars routes to NoteTweet)")
    x_post.add_argument("--text-file", default=None, help="Read post text from file path (or '-' for stdin)")
    x_post.add_argument("--reply-to", default=None, help="Tweet ID or URL to reply to")
    x_post.add_argument("--quote", default=None, help="Tweet ID or URL to quote")
    x_post.add_argument("--media", action="append", type=Path, default=None, help="Image/video path (repeatable, up to 4)")

    x_delete = x_subparsers.add_parser("delete", help="Delete one of your own posts")
    x_delete.add_argument("target", help="Tweet ID or status URL")

    for act, desc in (
        ("like", "Like a post"),
        ("unlike", "Remove a like from a post"),
        ("retweet", "Repost a post"),
        ("unretweet", "Undo a repost"),
        ("bookmark", "Bookmark a post"),
        ("unbookmark", "Remove a post from bookmarks"),
    ):
        sp = x_subparsers.add_parser(act, help=desc)
        sp.add_argument("target", help="Tweet ID or status URL")

    for act, desc in (
        ("follow", "Follow an X account"),
        ("unfollow", "Unfollow an X account"),
    ):
        sp = x_subparsers.add_parser(act, help=desc)
        sp.add_argument("target", help="@handle, handle, numeric ID, or profile URL")

    return parser


def _meta(
    command: str, config: AppConfig, config_path: Path | None, verbose: bool
) -> dict[str, Any]:
    base: dict[str, Any] = {"command": command}
    if verbose:
        base["config"] = config_snapshot(config, config_path)
    return base


def run_stt(
    args: argparse.Namespace, config: AppConfig, verbose: bool, config_path: Path | None
) -> CommandResult:
    source: str = str(args.input)
    if not is_url(source):
        ensure_path_exists(source)
    api_key: str = require_stt_api_key(config.stt.api_key)
    model: str = args.model or config.stt.model
    language: str = args.language if args.language is not None else config.stt.language
    timestamps: str = args.timestamps if args.timestamps is not None else config.stt.timestamps
    prompt: str = args.prompt if args.prompt is not None else config.stt.prompt
    start_seconds: float = float(getattr(args, "start_seconds", 0.0) or 0.0)
    limit: int = int(getattr(args, "limit", 8) or 8)

    payload: dict[str, Any] = stt_provider.transcribe_window(
        api_key=api_key,
        source=source,
        timeout_seconds=max(float(config.network.timeout_seconds), 180.0),
        model=model,
        language=language,
        timestamps=timestamps,
        temperature=config.stt.temperature,
        prompt=prompt,
        proxy=config.network.proxy or None,
        url=config.stt.url or None,
        start_seconds=start_seconds,
        limit=limit,
    )
    return CommandResult(
        ok=True,
        command="stt",
        provider=stt_provider_name(config.stt.url),
        data=payload,
        error=None,
        meta={
            **_meta("stt", config, config_path, verbose),
            "input": source,
            "model": model,
            "language": language,
            "timestamps": timestamps,
        },
    )


SUPPORTED_WEB_PROVIDERS: frozenset[str] = frozenset({"keenable", "exa", "parallel"})
RETRYABLE_STATUS_CODES: frozenset[int] = frozenset({402, 408, 429})


def _web_provider(configured_provider: str, override: str | None) -> str:
    provider: str = override or configured_provider
    if provider not in SUPPORTED_WEB_PROVIDERS:
        raise AssistantToolsError(
            f"Unsupported web provider: {provider}",
            error_type="invalid_provider",
            exit_code=2,
        )
    return provider


def _provider_chain(
    configured_provider: str, fallback_providers: list[str], override: str | None
) -> list[str]:
    primary: str = _web_provider(configured_provider, override)
    if override:
        return [primary]
    providers: list[str] = [primary]
    for fallback_provider in fallback_providers:
        provider: str = _web_provider(fallback_provider, None)
        if provider not in providers:
            providers.append(provider)
    return providers


def _retryable(error: AssistantToolsError) -> bool:
    if error.error_type == "missing_env":
        return True
    if error.status_code in RETRYABLE_STATUS_CODES:
        return True
    return error.status_code is not None and error.status_code >= 500


def _run_with_fallback(
    providers: list[str], invoke: Callable[[str], dict[str, Any]]
) -> tuple[str, dict[str, Any], list[str]]:
    attempted: list[str] = []
    failures: list[str] = []
    for provider in providers:
        attempted.append(provider)
        try:
            return provider, invoke(provider), attempted
        except httpx.HTTPError as error:
            failures.append(f"{provider}: {error}")
        except AssistantToolsError as error:
            failures.append(f"{provider}: {error}")
            if not _retryable(error):
                raise
    raise AssistantToolsError(
        "All configured web providers failed: " + "; ".join(failures),
        error_type="web_provider_unavailable",
    )


def _exa_search_type(mode: str | None, configured_type: str) -> str:
    # Keep the legacy Parallel modes compatible without silently opting into Exa deep search.
    if mode == "fast":
        return "fast"
    return configured_type


def run_search(
    args: argparse.Namespace,
    config: AppConfig,
    verbose: bool,
    config_path: Path | None,
) -> CommandResult:
    providers: list[str] = _provider_chain(
        config.search.provider, config.search.fallback_providers, args.provider
    )
    mode: str = args.mode or config.search.mode
    max_results: int = args.max_results or config.search.max_results
    include_domains: list[str] = args.domain or []

    def invoke(provider: str) -> dict[str, Any]:
        if provider == "keenable":
            return keenable_provider.search(
                api_key=require_env("KEENABLE_API_KEY"),
                query=args.query,
                timeout_seconds=config.network.timeout_seconds,
                max_results=max_results,
                after_date=args.after_date,
                include_domains=include_domains,
                max_chars_per_result=config.search.max_chars_per_result,
                proxy=config.network.proxy or None,
            )
        if provider == "exa":
            return exa_provider.search(
                api_key=require_env("EXA_API_KEY"),
                query=args.query,
                timeout_seconds=config.network.timeout_seconds,
                search_type=_exa_search_type(args.mode, config.search.exa_type),
                max_results=max_results,
                after_date=args.after_date,
                include_domains=include_domains,
                highlights=config.search.exa_highlights,
                proxy=config.network.proxy or None,
            )
        return parallel_provider.search(
            api_key=require_env("PARALLEL_API_KEY"),
            objective=args.query,
            timeout_seconds=config.network.timeout_seconds,
            mode=mode,
            max_results=max_results,
            after_date=args.after_date,
            include_domains=include_domains,
            max_chars_per_result=config.search.max_chars_per_result,
            max_chars_total=config.search.max_chars_total,
            proxy=config.network.proxy or None,
        )

    provider, payload, attempted = _run_with_fallback(providers, invoke)
    exa_type: str | None = _exa_search_type(args.mode, config.search.exa_type) if provider == "exa" else None

    return CommandResult(
        ok=True,
        command="search",
        provider=provider,
        data=payload,
        error=None,
        meta={
            **_meta("search", config, config_path, verbose),
            "query": args.query,
            "mode": mode,
            "exa_type": exa_type,
            "max_results": max_results,
            "domains": include_domains,
            "after_date": args.after_date,
            "configured_providers": providers,
            "attempted_providers": attempted,
        },
    )


def run_extract(
    args: argparse.Namespace,
    config: AppConfig,
    verbose: bool,
    config_path: Path | None,
) -> CommandResult:
    providers: list[str] = _provider_chain(
        config.extract.provider, config.extract.fallback_providers, args.provider
    )
    urls: list[str] = [str(item) for item in args.url]
    full_content: bool = bool(args.full_content or config.extract.full_content)

    def invoke(provider: str) -> dict[str, Any]:
        if provider == "keenable":
            return keenable_provider.extract(
                api_key=require_env("KEENABLE_API_KEY"),
                urls=urls,
                objective=args.objective,
                timeout_seconds=config.network.timeout_seconds,
                full_content=full_content,
                max_chars_per_result=config.extract.max_chars_per_result,
                proxy=config.network.proxy or None,
            )
        if provider == "exa":
            return exa_provider.extract(
                api_key=require_env("EXA_API_KEY"),
                urls=urls,
                timeout_seconds=config.network.timeout_seconds,
                full_content=full_content,
                max_chars_per_result=config.extract.max_chars_per_result,
                proxy=config.network.proxy or None,
            )
        return parallel_provider.extract(
            api_key=require_env("PARALLEL_API_KEY"),
            urls=urls,
            objective=args.objective,
            timeout_seconds=config.network.timeout_seconds,
            full_content=full_content,
            max_chars_per_result=config.extract.max_chars_per_result,
            proxy=config.network.proxy or None,
        )

    provider, payload, attempted = _run_with_fallback(providers, invoke)

    return CommandResult(
        ok=True,
        command="extract",
        provider=provider,
        data=payload,
        error=None,
        meta={
            **_meta("extract", config, config_path, verbose),
            "urls": urls,
            "objective": args.objective,
            "objective_applied": provider == "parallel",
            "full_content": full_content,
            "configured_providers": providers,
            "attempted_providers": attempted,
        },
    )


def run_vtt(
    args: argparse.Namespace, config: AppConfig, verbose: bool, config_path: Path | None
) -> CommandResult:
    api_key: str = require_env("SUPADATA_API_KEY")
    mode: str = args.mode or config.vtt.mode
    lang: str = args.lang if args.lang is not None else config.vtt.lang
    text: bool = not bool(args.chunks) if args.chunks else config.vtt.text
    wait: bool = args.wait if args.wait is not None else config.vtt.wait

    status_code: int
    payload: dict[str, Any]
    status_code, payload = supadata_provider.request_transcript(
        api_key=api_key,
        url=args.input,
        timeout_seconds=config.network.timeout_seconds,
        mode=mode,
        lang=lang,
        text=text,
        proxy=config.network.proxy or None,
    )

    if status_code == 202 and wait:
        job_id: str = str(payload["jobId"])
        payload = supadata_provider.poll_transcript_job(
            api_key=api_key,
            job_id=job_id,
            timeout_seconds=config.network.timeout_seconds,
            poll_interval_seconds=config.vtt.poll_interval_seconds,
            wait_timeout_seconds=config.vtt.wait_timeout_seconds,
            proxy=config.network.proxy or None,
        )

    return CommandResult(
        ok=True,
        command="vtt",
        provider="supadata",
        data=payload,
        error=None,
        meta={
            **_meta("vtt", config, config_path, verbose),
            "input": args.input,
            "mode": mode,
            "lang": lang,
            "text": text,
            "wait": wait,
            "initial_status_code": status_code,
        },
    )


def run_video(
    args: argparse.Namespace, config: AppConfig, verbose: bool, config_path: Path | None
) -> CommandResult:
    source: str = str(args.input)
    output_dir: str = (
        str(args.output_dir) if args.output_dir is not None else config.video.output_dir
    )
    max_frames: int = args.max_frames if args.max_frames is not None else config.video.max_frames
    seconds_per_frame: float = (
        args.seconds_per_frame
        if args.seconds_per_frame is not None
        else config.video.seconds_per_frame
    )
    frame_format: str = args.frame_format or config.video.frame_format
    requested_timestamps: list[float] | None = (
        list(args.at_seconds) if args.at_seconds is not None else None
    )
    align_to_segments: bool = (
        args.align_to_segments
        if args.align_to_segments is not None
        else config.video.align_to_segments
    )
    transcribe: bool = args.transcribe if args.transcribe is not None else config.video.transcribe
    contact_sheet: bool = (
        args.contact_sheet
        if args.contact_sheet is not None
        else config.video.contact_sheet
    )
    cookies_from_browser: str = args.cookies_from_browser or config.video.cookies_from_browser
    cookies_file: str = args.cookies or config.video.cookies
    timestamps: str = args.timestamps if args.timestamps is not None else config.video.timestamps
    model: str = args.model or config.stt.model
    language: str = args.language if args.language is not None else config.stt.language
    prompt: str = args.prompt if args.prompt is not None else config.stt.prompt

    payload: dict[str, Any] = video_provider.analyze_video(
        source=source,
        output_dir=output_dir,
        max_frames=max_frames,
        seconds_per_frame=seconds_per_frame,
        frame_format=frame_format,
        align_to_segments=align_to_segments,
        requested_timestamps=requested_timestamps,
        transcribe=transcribe,
        timeout_seconds=config.network.timeout_seconds,
        model=model,
        language=language,
        timestamps=timestamps,
        temperature=config.stt.temperature,
        prompt=prompt,
        proxy=config.network.proxy or None,
        contact_sheet=contact_sheet,
        cookies_from_browser=cookies_from_browser or None,
        cookies_file=cookies_file or None,
        api_key=config.stt.api_key or "",
        url=config.stt.url or None,
    )
    return CommandResult(
        ok=True,
        command="video",
        provider="local+groq",
        data=payload,
        error=None,
        meta={
            **_meta("video", config, config_path, verbose),
            "input": source,
            "max_frames": max_frames,
            "seconds_per_frame": seconds_per_frame,
            "frame_format": frame_format,
            "requested_timestamps": requested_timestamps or [],
            "align_to_segments": align_to_segments,
            "transcribe": transcribe,
            "timestamps": timestamps,
            "contact_sheet": contact_sheet,
        },
    )


def run_tts(
    args: argparse.Namespace, config: AppConfig, verbose: bool, config_path: Path | None
) -> CommandResult:
    model: str = args.model or config.tts.model
    voice: str = args.voice or config.tts.voice
    language: str = args.language if args.language is not None else config.tts.language
    speed: float = args.speed if args.speed is not None else config.tts.speed
    play: bool = args.play if args.play is not None else config.tts.autoplay
    volume: int = args.volume if args.volume is not None else config.tts.volume
    output: str | None = str(args.output) if args.output is not None else None
    save: bool = bool(args.save or output is not None)

    payload: dict[str, Any] = tts_provider.synthesize(
        text=str(args.text),
        model=model,
        voice=voice,
        speed=speed,
        output=output,
        output_dir=config.tts.output_dir,
        save=save,
        play=play,
        volume=volume,
        language=language,
    )
    return CommandResult(
        ok=True,
        command="tts",
        provider="openrouter",
        data=payload,
        error=None,
        meta={
            **_meta("tts", config, config_path, verbose),
            "text_chars": len(str(args.text)),
            "save": save,
            "play": play,
        },
    )


def run_tg_speak(
    args: argparse.Namespace,
    config: AppConfig,
    tg_config: Any,
    verbose: bool,
    config_path: Path | None,
) -> CommandResult:
    model: str = args.model or config.tts.model
    voice: str = args.voice or config.tts.voice
    language: str = args.language if args.language is not None else config.tts.language
    speed: float = args.speed if args.speed is not None else config.tts.speed

    payload: dict[str, Any] = tts_provider.synthesize(
        text=str(args.text),
        model=model,
        voice=voice,
        speed=speed,
        output=None,
        output_dir=config.tts.output_dir,
        save=True,
        play=False,
        volume=config.tts.volume,
        language=language,
    )
    generated_path: str | None = payload.get("path")
    if not generated_path:
        raise AssistantToolsError(
            "TTS did not return an output file path",
            error_type="tts_write_error",
            exit_code=5,
        )

    try:
        voice_result = _send_voice_via_daemon(
            tg_config,
            args.peer,
            generated_path,
            args.caption,
            args.reply_to,
            args.full,
        )
    finally:
        if payload.get("saved"):
            Path(generated_path).unlink(missing_ok=True)

    data: dict[str, Any] = dict(voice_result.data or {})
    data["tts"] = {
        "voice": voice,
        "model": model,
        "language": payload.get("language") or language,
        "speed": speed,
        "text_chars": len(str(args.text)),
    }
    meta: dict[str, Any] = dict(voice_result.meta)
    meta.update(
        {
            **_meta("tg.speak", config, config_path, verbose),
            "text_chars": len(str(args.text)),
            "voice": voice,
            "model": model,
            "language": payload.get("language") or language,
            "speed": speed,
        }
    )
    return CommandResult(
        ok=voice_result.ok,
        command="tg.speak",
        provider="openrouter+telethon",
        data=data,
        error=voice_result.error,
        meta=meta,
    )


def _toml_value(val: str) -> str:
    """Format a string value for TOML config."""
    if val.lower() in ("true", "false"):
        return val.lower()
    try:
        int(val)
        return val
    except ValueError:
        pass
    try:
        float(val)
        return val
    except ValueError:
        pass
    return f"'{val}'"


_VIDEO_EXTENSIONS: set[str] = {".mp4", ".avi", ".mkv", ".mov", ".webm", ".flv", ".wmv", ".m4v"}


def _validate_video_if_needed(path: str) -> None:
    """Run ffprobe on video files to catch corrupted files before sending."""
    import subprocess as _subprocess

    p = Path(path)
    if p.suffix.lower() not in _VIDEO_EXTENSIONS:
        return
    if not p.exists():
        raise AssistantToolsError(f"File not found: {path}", error_type="file_not_found")
    result = _subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=format_name", "-of", "csv=p=0", path],
        capture_output=True,
        text=True,
        timeout=30,
    )
    if result.returncode != 0:
        raise AssistantToolsError(
            f"Video file appears corrupted or invalid: {path}\n{result.stderr.strip()}",
            error_type="invalid_video",
        )


def _run_tg_stt(args: Any, config: AppConfig, tg_config: Any) -> CommandResult:
    """Download voice/audio message and transcribe."""
    import shutil

    from assistant_tools.tg import commands as tg_commands

    download_result: CommandResult = tg_commands.run(
        tg_commands.media_download(tg_config, args.peer, [args.message_id], None, False)
    )
    if not download_result.ok:
        return download_result
    dl_data: dict[str, Any] = download_result.data or {}
    items: list[dict[str, Any]] = dl_data.get("items", [])
    dl_path: str = items[0].get("path", "") if items else ""
    if not dl_path:
        item_error: str = str(items[0].get("error", "")) if items else ""
        return CommandResult(
            ok=False,
            command="tg.stt",
            provider=stt_provider_name(config.stt.url),
            data=None,
            error={
                "type": item_error or "no_media",
                "message": item_error or "Message has no downloadable media",
            },
            meta={},
        )
    # Rename to .ogg for whisper compatibility
    ogg_path: str = dl_path if dl_path.endswith(".ogg") else f"{dl_path.rsplit('.', 1)[0]}.ogg"
    if ogg_path != dl_path:
        shutil.copy2(dl_path, ogg_path)
    api_key: str = require_stt_api_key(config.stt.api_key)
    result_data: dict[str, Any] = stt_provider.transcribe_file(
        source=ogg_path,
        api_key=api_key,
        model=config.stt.model,
        language=args.language or config.stt.language,
        url=config.stt.url,
        timeout_seconds=max(float(config.network.timeout_seconds), 180.0),
        timestamps=config.stt.timestamps or "none",
        temperature=config.stt.temperature,
        prompt=config.stt.prompt,
        proxy=config.network.proxy or None,
    )
    text: str = result_data.get("text", "")
    return CommandResult(
        ok=True,
        command="tg.stt",
        provider=stt_provider_name(config.stt.url),
        data={"text": text, "source_path": dl_path, "message_id": args.message_id, "vad": result_data.get("vad"), "usage": result_data.get("usage")},
        error=None,
        meta={"peer": args.peer, "model": config.stt.model},
    )


def _ensure_daemon(tg_config: Any) -> None:
    """Start the daemon if not already running."""
    import subprocess as _sp
    import time as _t
    from assistant_tools.tg.ipc import socket_path as _socket_path

    _SOCK = _socket_path(tg_config.profile)

    if _SOCK.exists():
        return

    log_path = tg_config.session_file.parent / "daemon.log"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    log_file = log_path.open("ab")
    try:
        _sp.Popen(
            ["kit", "tg", "--profile", tg_config.profile, "_daemon"],
            start_new_session=True,
            stdout=log_file,
            stderr=log_file,
        )
    finally:
        log_file.close()

    deadline: float = _t.time() + 5.0
    while not _SOCK.exists() and _t.time() < deadline:
        _t.sleep(0.1)


async def _daemon_request(request: dict[str, Any], _SOCK: Path) -> dict[str, Any]:
    """Send a request to the running daemon and return the response."""
    import asyncio as _aio
    from assistant_tools.tg.ipc import IPC_STREAM_LIMIT as _IPC_STREAM_LIMIT

    if not _SOCK.exists():
        return {"ok": False, "error": "daemon not running (no socket)"}
    try:
        reader, writer = await _aio.open_unix_connection(str(_SOCK), limit=_IPC_STREAM_LIMIT)
        writer.write(json.dumps(request, ensure_ascii=False).encode() + b"\n")
        await writer.drain()
        line: bytes = await reader.readline()
        writer.close()
        await writer.wait_closed()
        return json.loads(line.decode())
    except Exception as exc:
        return {"ok": False, "error": str(exc)}


def _daemon_response_is_locked(response: dict[str, Any]) -> bool:
    error: str = str(response.get("error", "")).lower()
    return DAEMON_LOCKED_ERROR in error


def _request_daemon_with_recovery(request: dict[str, Any], tg_config: Any) -> dict[str, Any]:
    import time as _t
    from assistant_tools.tg.ipc import socket_path as _socket_path

    _SOCK = _socket_path(tg_config.profile)

    from assistant_tools.tg.ipc import SAFE_PEER_PREFIX as _SAFE_PEER_PREFIX

    _READ_ONLY_CMDS = frozenset({
        "ping", "history", "get", "resolve", "find_dialog",
        "search", "media_download", "media_info", "dialogs",
    })
    raw_cmd = str(request.get("cmd", ""))
    base_cmd = raw_cmd[len(_SAFE_PEER_PREFIX):] if raw_cmd.startswith(_SAFE_PEER_PREFIX) else raw_cmd

    resp = _asyncio.run(_daemon_request(request, _SOCK))
    error = str(resp.get("error", ""))
    transient_eof = base_cmd in _READ_ONLY_CMDS and any(
        needle in error for needle in ("Expecting value", "Connection reset", "Broken pipe", "EOF")
    )
    if not resp.get("ok") and transient_eof:
        _t.sleep(0.15)
        if not _SOCK.exists():
            _ensure_daemon(tg_config)
        if _SOCK.exists():
            resp = _asyncio.run(_daemon_request(request, _SOCK))
            error = str(resp.get("error", ""))
    if not resp.get("ok") and (
        resp.get("error") == "daemon not running (no socket)"
        or "Connection refused" in error
    ):
        _SOCK.unlink(missing_ok=True)
        _ensure_daemon(tg_config)
        if not _SOCK.exists():
            return resp
        resp = _asyncio.run(_daemon_request(request, _SOCK))

    if not _daemon_response_is_locked(resp):
        return resp

    for delay in (0.2, 0.5, 1.0):
        _t.sleep(delay)
        resp = _asyncio.run(_daemon_request(request, _SOCK))
        if not _daemon_response_is_locked(resp):
            return resp

    _asyncio.run(_daemon_request({"cmd": "shutdown"}, _SOCK))
    deadline = _t.time() + 3.0
    while _SOCK.exists() and _t.time() < deadline:
        _t.sleep(0.1)
    if _SOCK.exists():
        return resp

    _ensure_daemon(tg_config)
    if not _SOCK.exists():
        return resp
    return _asyncio.run(_daemon_request(request, _SOCK))


def _needs_safe_peer_lookup(peer: str) -> bool:
    if peer in {"me", "self"}:
        return False
    try:
        int(peer)
    except ValueError:
        return True
    return False


def _request_peer_daemon(
    request: dict[str, Any], tg_config: Any, command: str
) -> dict[str, Any]:
    from assistant_tools.tg.ipc import SAFE_PEER_PREFIX

    peers: list[str] = [request[k] for k in ("peer", "from_peer", "to_peer") if k in request]
    peers.extend(request.get("peers", []))
    if command == "resolve" or any(_needs_safe_peer_lookup(peer) for peer in peers):
        request = {**request, "cmd": SAFE_PEER_PREFIX + request["cmd"]}

    response = _request_daemon_with_recovery(request, tg_config)
    if not response.get("ok"):
        message: str = response.get("error") or "Telegram daemon request failed"
        error_type: str = response.get("error_type", "telegram_daemon_error")
        if (
            request["cmd"].startswith(SAFE_PEER_PREFIX)
            and message == f"unknown command: {request['cmd']}"
        ):
            error_type = "telegram_daemon_outdated"
            message = (
                "The running Kit Telegram daemon is out of date. Restart it (or wait for its "
                "idle shutdown) and retry."
            )
        raise AssistantToolsError(
            message, error_type=error_type, exit_code=response.get("exit_code", 1)
        )
    return response


def _send_voice_via_daemon(
    tg_config: Any,
    peer: str,
    path: str,
    caption: str | None,
    reply_to: int | None,
    full: bool,
) -> CommandResult:
    _ensure_daemon(tg_config)
    request = {
        "cmd": "send_voice",
        "peer": peer,
        "path": path,
        "caption": caption,
        "reply_to": reply_to,
        "full": full,
    }
    resp = _request_peer_daemon(request, tg_config, "send-voice")
    return CommandResult(
        ok=resp.get("ok", False),
        command="tg.send-voice",
        provider="telethon+daemon",
        data=resp.get("data"),
        error=resp.get("error"),
        meta={"daemon": True, "profile": tg_config.profile},
    )


def _daemon_middleware(args: Any, tg_config: Any) -> CommandResult | None:
    """Try to proxy command through daemon. Returns None to fall through to direct."""
    from assistant_tools.tg.ipc import socket_path as _socket_path

    _SOCK = _socket_path(tg_config.profile)

    # Auto-start daemon on first use
    if not _SOCK.exists():
        _ensure_daemon(tg_config)

    if not _SOCK.exists():
        return None

    cmd: str = args.tg_command
    request: dict[str, Any] | None = None

    if cmd == "send":
        request = {
            "cmd": "send",
            "peer": args.peer,
            "text": args.text,
            "reply_to": args.reply_to,
            "full": args.full,
            "parse_mode": getattr(args, "parse_mode", None),
        }
    elif cmd in ("send-media", "send-photo"):
        _paths: list[str] = [str(p) for p in args.path]  # pyright: ignore[reportUnknownMemberType, reportUnknownArgumentType, reportUnknownVariableType]
        if len(_paths) == 1:
            request = {
                "cmd": "send_media",
                "peer": args.peer,
                "path": _paths[0],
                "caption": args.caption,
                "reply_to": args.reply_to,
                "full": args.full,
                "force_video": not getattr(args, "as_gif", False),
            }
        else:
            request = {
                "cmd": "send_album",
                "peer": args.peer,
                "paths": _paths,
                "caption": args.caption,
                "reply_to": args.reply_to,
                "full": args.full,
                "force_video": not getattr(args, "as_gif", False),
            }
    elif cmd == "send-file":
        request = {
            "cmd": "send_file",
            "peer": args.peer,
            "path": str(args.path),
            "caption": args.caption,
            "reply_to": args.reply_to,
            "full": args.full,
        }
    elif cmd == "history":
        request = {
            "cmd": "history",
            "peer": args.peer,
            "limit": args.limit,
            "offset_id": args.offset_id,
            "full": args.full,
            "media_only": args.media_only,
        }
    elif cmd == "get":
        request = {
            "cmd": "get",
            "peer": args.peer,
            "message_ids": list(args.message_ids),
            "full": args.full,
        }
    elif cmd == "resolve":
        request = {"cmd": "resolve", "peer": args.peer}
    elif cmd == "find-dialog":
        request = {"cmd": "find_dialog", "query": args.query, "limit": args.limit}
    elif cmd == "forward":
        request = {
            "cmd": "forward",
            "from_peer": args.from_peer,
            "to_peer": args.to_peer,
            "message_ids": list(args.message_ids),
        }
    elif cmd == "edit":
        request = {
            "cmd": "edit",
            "peer": args.peer,
            "message_id": args.message_id,
            "text": args.text,
            "parse_mode": getattr(args, "parse_mode", None),
        }
    elif cmd == "delete":
        request = {"cmd": "delete", "peer": args.peer, "message_ids": list(args.message_ids)}
    elif cmd == "react":
        request = {
            "cmd": "react",
            "peer": args.peer,
            "message_id": args.message_id,
            "emoji": args.emoji,
        }
    elif cmd == "send-voice":
        request = {
            "cmd": "send_voice",
            "peer": args.peer,
            "path": str(args.path),
            "caption": args.caption,
            "reply_to": args.reply_to,
            "full": args.full,
        }
    elif cmd == "search":
        request = {
            "cmd": "search",
            "peer": args.peer,
            "query": args.query,
            "limit": args.limit,
            "full": args.full,
        }
    elif cmd == "media-download":
        request = {
            "cmd": "media_download",
            "peer": args.peer,
            "message_ids": list(args.message_ids),
            "output_dir": args.output_dir,
            "full": args.full,
        }
    elif cmd == "media-info":
        request = {
            "cmd": "media_info",
            "peer": args.peer,
            "message_id": args.message_id,
            "full": args.full,
        }
    elif cmd == "wait-next":
        request = {"cmd": "wait_next", "peers": list(args.peer), "timeout": args.timeout}
    elif cmd == "dialogs":
        request = {"cmd": "dialogs", "limit": args.limit, "full": args.full}

    if request is None:
        return None

    resp = _request_peer_daemon(request, tg_config, cmd)
    data: dict[str, Any] | None = resp.get("data")
    if cmd == "history" and args.media_only and data is not None:
        # An older daemon may ignore the flag but still respects the window.
        items: list[dict[str, Any]] = data["items"]
        data = {**data, "items": [item for item in items if item.get("media_type")]}

    return CommandResult(
        ok=resp.get("ok", False),
        command=f"tg.{cmd}",
        provider="telethon+daemon",
        data=data,
        error=resp.get("error"),
        meta={"daemon": True, "profile": tg_config.profile},
    )


def dispatch(
    args: argparse.Namespace, config: AppConfig, config_path: Path | None
) -> CommandResult:
    verbose: bool = bool(args.verbose)
    if args.command == "music":
        from assistant_tools.music import recognize_local

        return CommandResult(
            ok=True, command="music recognize", provider="shazam",
            data=recognize_local(args.input, start=args.start, duration=args.duration, timeout=args.timeout),
            error=None, meta=_meta("music recognize", config, config_path, verbose),
        )
    if args.command == "stt":
        return run_stt(args, config, verbose, config_path)
    if args.command == "search":
        return run_search(args, config, verbose, config_path)
    if args.command == "extract":
        return run_extract(args, config, verbose, config_path)
    if args.command == "vtt":
        return run_vtt(args, config, verbose, config_path)
    if args.command == "video":
        return run_video(args, config, verbose, config_path)
    if args.command == "tts":
        return run_tts(args, config, verbose, config_path)
    if args.command == "shardx":
        return shardx_provider.run(args)
    if args.command == "config":
        from assistant_tools.config import DEFAULT_CONFIG_PATH

        config_path_resolved: Path = (config_path or DEFAULT_CONFIG_PATH).expanduser()
        cmd: str = getattr(args, "config_command", "show") or "show"
        if cmd == "show":
            if config_path_resolved.exists():
                print(config_path_resolved.read_text())
            else:
                print(f"No config file at {config_path_resolved}")
            return CommandResult(
                ok=True,
                command="config.show",
                provider="local",
                data={},
                error=None,
                meta={"path": str(config_path_resolved)},
            )
        if cmd == "path":
            print(str(config_path_resolved))
            return CommandResult(
                ok=True,
                command="config.path",
                provider="local",
                data={"path": str(config_path_resolved)},
                error=None,
                meta={},
            )
        if cmd == "set":
            import re as _re

            content: str = config_path_resolved.read_text() if config_path_resolved.exists() else ""
            section: str
            sep: str
            key: str
            section, sep, key = args.key.rpartition(".")
            if not sep:
                section, key = "default", args.key
            lines: list[str] = content.splitlines(keepends=True)
            in_section: bool = False
            replaced: bool = False
            section_found: bool = False
            for i, line in enumerate(lines):
                stripped: str = line.strip()
                if stripped == f"[{section}]":
                    in_section = True
                    section_found = True
                    continue
                if stripped.startswith("[") and stripped.endswith("]"):
                    if in_section and not replaced:
                        lines.insert(i, f"{key} = {_toml_value(args.value)}\n")
                        replaced = True
                    in_section = False
                    continue
                if in_section and _re.match(rf"^{_re.escape(key)}\s*=", stripped):
                    lines[i] = f"{key} = {_toml_value(args.value)}\n"
                    replaced = True
            if not replaced:
                if not section_found:
                    lines.append(f"\n[{section}]\n")
                lines.append(f"{key} = {_toml_value(args.value)}\n")
            content = "".join(lines)
            config_path_resolved.parent.mkdir(parents=True, exist_ok=True)
            config_path_resolved.write_text(content)
            print(f"Set {args.key} = {args.value}")
            return CommandResult(
                ok=True,
                command="config.set",
                provider="local",
                data={"key": args.key, "value": args.value},
                error=None,
                meta={},
            )
    if args.command == "tg":
        tg_config = resolve_tg_config(config, args.profile)

        # Internal daemon process
        if args.tg_command == "_daemon":
            from assistant_tools.tg.daemon import run_daemon

            _asyncio.run(run_daemon(tg_config))
            return CommandResult(
                ok=True, command="tg._daemon", provider="telethon", data={}, error=None, meta={}
            )

        # Daemon middleware: transparently proxies supported commands
        if args.tg_command not in ("auth", "speak", "copy", "stt", "participants"):
            result: CommandResult | None = _daemon_middleware(args, tg_config)
            if result is not None:
                return result

        # Telethon costs ~0.25s to import. The daemon path above and every
        # non-Telegram command never need it, so load it only here.
        from assistant_tools.tg import commands as tg_commands

        # Validate video files before send-media (catches corrupted files early)
        if args.tg_command in ("send-media", "send-photo", "send-file"):
            _vpaths: list[str] = (
                [str(p) for p in args.path] if args.tg_command != "send-file" else [str(args.path)]
            )  # pyright: ignore[reportUnknownMemberType, reportUnknownArgumentType, reportUnknownVariableType]
            for p in _vpaths:
                _validate_video_if_needed(p)
        if args.tg_command == "auth":
            if args.tg_auth_command == "login":
                return tg_commands.run(tg_commands.auth_login(tg_config, args.phone))
            if args.tg_auth_command == "status":
                return tg_commands.run(tg_commands.auth_status(tg_config))
            if args.tg_auth_command == "logout":
                return tg_commands.run(tg_commands.auth_logout(tg_config))
            if args.tg_auth_command == "export-session":
                return tg_commands.run(tg_commands.auth_export_session(tg_config))
            if args.tg_auth_command == "import-session":
                return tg_commands.run(
                    tg_commands.auth_import_session(tg_config, args.session_string)
                )
        if args.tg_command == "resolve":
            return tg_commands.run(tg_commands.resolve_peer(tg_config, args.peer))
        if args.tg_command == "miniapp":
            if args.miniapp_command == "main":
                return tg_commands.run(
                    tg_commands.miniapp_main_url(
                        tg_config,
                        args.bot,
                        args.start_param,
                        args.platform,
                        args.compact,
                        args.fullscreen,
                    )
                )
            if args.miniapp_command == "menu":
                return tg_commands.run(
                    tg_commands.miniapp_menu_url(
                        tg_config,
                        args.bot,
                        args.start_param,
                        args.platform,
                        args.compact,
                        args.fullscreen,
                    )
                )
            if args.miniapp_command == "open":
                return tg_commands.run(
                    tg_commands.miniapp_open(
                        tg_config,
                        args.bot,
                        args.identity,
                        args.source,
                        args.start_param,
                        args.platform,
                        args.compact,
                        args.fullscreen,
                        args.wait_ms,
                        args.live,
                    )
                )
        if args.tg_command == "find-dialog":
            return tg_commands.run(
                tg_commands.find_dialog(
                    tg_config,
                    query=str(args.query),
                    limit=args.limit,
                )
            )
        if args.tg_command == "dialogs":
            return tg_commands.run(tg_commands.dialogs(tg_config, args.limit, args.full))
        if args.tg_command == "participants":
            return tg_commands.run(tg_commands.participants(tg_config, args.peer, args.limit))
        if args.tg_command == "history":
            return tg_commands.run(
                tg_commands.history(
                    tg_config, args.peer, args.limit, args.offset_id, args.full,
                    media_only=args.media_only,
                )
            )
        if args.tg_command == "get":
            return tg_commands.run(
                tg_commands.get_messages(tg_config, args.peer, list(args.message_ids), args.full)
            )
        if args.tg_command == "send":
            return tg_commands.run(
                tg_commands.send_message(
                    tg_config, args.peer, args.text, args.reply_to, args.full, args.parse_mode
                )
            )
        if args.tg_command == "send-file":
            return tg_commands.run(
                tg_commands.send_file(
                    tg_config, args.peer, str(args.path), args.caption, args.reply_to, args.full
                )
            )
        if args.tg_command in ("send-media", "send-photo"):
            _paths: list[str] = [str(p) for p in args.path]  # pyright: ignore[reportUnknownMemberType, reportUnknownArgumentType, reportUnknownVariableType]
            if len(_paths) == 1:
                as_gif: bool = getattr(args, "as_gif", False)
                return tg_commands.run(
                    tg_commands.send_media(
                        tg_config,
                        args.peer,
                        _paths[0],
                        args.caption,
                        args.reply_to,
                        args.full,
                        force_video=not as_gif,
                    )
                )
            else:
                as_gif = getattr(args, "as_gif", False)
                return tg_commands.run(
                    tg_commands.send_album(
                        tg_config,
                        args.peer,
                        _paths,
                        args.caption,
                        args.reply_to,
                        args.full,
                        force_video=not as_gif,
                    )
                )
        if args.tg_command == "send-voice":
            return tg_commands.run(
                tg_commands.send_voice(
                    tg_config, args.peer, str(args.path), args.caption, args.reply_to, args.full
                )
            )
        if args.tg_command == "speak":
            return run_tg_speak(args, config, tg_config, verbose, config_path)
        if args.tg_command == "react":
            return tg_commands.run(
                tg_commands.react(tg_config, args.peer, args.message_id, args.emoji)
            )
        if args.tg_command == "search":
            return tg_commands.run(
                tg_commands.search_messages(tg_config, args.peer, args.query, args.limit, args.full)
            )
        if args.tg_command == "wait-next":
            return tg_commands.run(
                tg_commands.wait_next_message(
                    tg_config,
                    list(args.peer),
                    args.timeout,
                    args.full,
                )
            )
        if args.tg_command == "media-info":
            return tg_commands.run(
                tg_commands.media_info(tg_config, args.peer, args.message_id, args.full)
            )
        if args.tg_command == "media-download":
            return tg_commands.run(
                tg_commands.media_download(
                    tg_config, args.peer, list(args.message_ids), args.output_dir, args.full
                )
            )
        if args.tg_command == "copy":
            return tg_commands.run(
                tg_commands.copy_message(
                    tg_config, args.source_peer, args.message_id, args.target_peer, args.full
                )
            )
        if args.tg_command == "forward":
            return tg_commands.run(
                tg_commands.forward_message(
                    tg_config, args.from_peer, args.to_peer, list(args.message_ids)
                )
            )
        if args.tg_command == "edit":
            return tg_commands.run(
                tg_commands.edit_message(
                    tg_config, args.peer, args.message_id, args.text, args.parse_mode
                )
            )
        if args.tg_command == "delete":
            return tg_commands.run(
                tg_commands.delete_message(tg_config, args.peer, list(args.message_ids))
            )
        if args.tg_command == "stt":
            return _run_tg_stt(args, config, tg_config)
    if args.command == "x":
        from assistant_tools.x import commands as x_commands

        if args.x_command == "auth":
            if args.x_auth_command == "sync":
                return x_commands.auth_sync(config, cdp_url=args.cdp_url)
            if args.x_auth_command == "status":
                return x_commands.auth_status(
                    config, cdp_url=args.cdp_url, verify=not args.no_verify
                )
        if args.x_command == "me":
            return x_commands.me(config, full=args.full)
        if args.x_command == "feed":
            return x_commands.feed(
                config,
                feed_type=args.feed_type,
                limit=args.limit,
                cursor=args.cursor,
                full=args.full,
            )
        if args.x_command == "search":
            return x_commands.search(
                config,
                query=args.query,
                tab=args.tab,
                limit=args.limit,
                cursor=args.cursor,
                full=args.full,
            )
        if args.x_command == "tweet":
            return x_commands.tweet(
                config,
                target=args.target,
                limit=args.replies,
                cursor=args.cursor,
                full=args.full,
            )
        if args.x_command == "user":
            return x_commands.user(config, target=args.target, full=args.full)
        if args.x_command == "user-tweets":
            return x_commands.user_tweets(
                config,
                target=args.target,
                limit=args.limit,
                cursor=args.cursor,
                full=args.full,
                include_replies=args.include_replies,
                no_retweets=args.no_retweets,
            )
        if args.x_command in ("user-likes", "likes"):
            return x_commands.user_likes(
                config,
                target=args.target,
                limit=args.limit,
                cursor=args.cursor,
                full=args.full,
            )
        if args.x_command == "followers":
            return x_commands.followers(
                config,
                target=args.target,
                limit=args.limit,
                cursor=args.cursor,
                full=args.full,
            )
        if args.x_command == "following":
            return x_commands.following(
                config,
                target=args.target,
                limit=args.limit,
                cursor=args.cursor,
                full=args.full,
            )
        if args.x_command == "bookmarks":
            return x_commands.bookmarks(
                config, limit=args.limit, cursor=args.cursor, full=args.full
            )
        if args.x_command == "lists":
            return x_commands.lists(config)
        if args.x_command == "list-tweets":
            return x_commands.list_tweets(
                config,
                list_id=args.list_id,
                limit=args.limit,
                cursor=args.cursor,
                full=args.full,
            )
        if args.x_command == "news":
            return x_commands.news(config, limit=args.limit)
        if args.x_command == "post":
            return x_commands.post(
                config,
                text=args.text,
                text_file=args.text_file,
                reply_to=args.reply_to,
                quote=args.quote,
                media=args.media,
            )
        if args.x_command == "delete":
            return x_commands.delete(config, target=args.target)
        if args.x_command == "like":
            return x_commands.like(config, target=args.target)
        if args.x_command == "unlike":
            return x_commands.unlike(config, target=args.target)
        if args.x_command == "retweet":
            return x_commands.retweet(config, target=args.target)
        if args.x_command == "unretweet":
            return x_commands.unretweet(config, target=args.target)
        if args.x_command == "bookmark":
            return x_commands.bookmark(config, target=args.target)
        if args.x_command == "unbookmark":
            return x_commands.unbookmark(config, target=args.target)
        if args.x_command == "follow":
            return x_commands.follow(config, target=args.target)
        if args.x_command == "unfollow":
            return x_commands.unfollow(config, target=args.target)
    raise AssistantToolsError(
        f"Unknown command: {args.command}",
        error_type="unknown_command",
        exit_code=2,
    )


def _render_history_text(data: dict[str, Any]) -> None:
    items: list[dict[str, Any]] = data["items"]
    for item in items:
        sender: dict[str, Any] = item.get("from") or {}
        author: str = sender.get("display_name") or sender.get("username") or "—"
        date: str = item.get("date") or "—"
        outgoing: Any = item.get("outgoing")
        direction: str = (
            "outgoing" if outgoing is True else "incoming" if outgoing is False else "unknown"
        )
        media: str = item.get("media_type") or "text"
        text: str = " ".join((item.get("text") or "").split())
        if len(text) > 160:
            text = text[:159] + "…"
        # Keep each row on one line and avoid raw control characters from chat text.
        row: str = (
            f"{item['message_id']}  {date}  [{direction}]  {' '.join(author.split())}  [{media}]"
        )
        if text:
            row += f"  {text}"
        print("".join(char if char.isprintable() else " " for char in row))


def main() -> None:
    parser: argparse.ArgumentParser = build_parser()
    args: argparse.Namespace = parser.parse_args()
    config_path: Path | None = args.config
    text_history: bool = (
        args.command == "tg" and args.tg_command == "history" and args.format == "text"
    )
    exit_code: int = 0
    try:
        config: AppConfig = load_config(config_path)
        result: CommandResult = dispatch(args, config, config_path)
    except AssistantToolsError as err:
        fallback_command: str = getattr(args, "command", "unknown")
        fallback_provider: str = "x" if fallback_command == "x" else "unknown"
        result = error_result(
            command=fallback_command,
            provider=fallback_provider,
            error_type=err.error_type,
            message=str(err),
            meta={"command": fallback_command},
        )
        diagnostics: dict[str, Any] | None = getattr(err, "shardx_diagnostics", None)
        if isinstance(diagnostics, dict) and result.error is not None:
            result.error.update(diagnostics)
        meta_details_fn = getattr(err, "meta_details", None)
        if callable(meta_details_fn) and result.error is not None:
            extra: Any = meta_details_fn()
            if isinstance(extra, dict):
                result.error.update(cast(dict[str, Any], extra))
        exit_code = err.exit_code

    if text_history:
        if result.ok and result.data is not None:
            _render_history_text(result.data)
        else:
            message: str = (result.error or {}).get("message", "Telegram history request failed")
            print(f"kit tg history: {message}", file=sys.stderr)
    else:
        emit_result(result)
    if not result.ok:
        raise SystemExit(exit_code or 1)
