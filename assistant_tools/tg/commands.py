# pyright: reportMissingImports=false, reportMissingTypeStubs=false, reportGeneralTypeIssues=false, reportUnknownMemberType=false, reportUnknownParameterType=false, reportAttributeAccessIssue=false, reportUnknownVariableType=false, reportUnknownArgumentType=false, reportArgumentType=false

from __future__ import annotations

import asyncio
import math
import os
import re
from datetime import UTC
from datetime import datetime
from getpass import getpass
from pathlib import Path
import subprocess
import tempfile
from typing import Any

from telethon import TelegramClient
from telethon import utils
from telethon.errors import FloodWaitError
from telethon.errors import InviteHashExpiredError
from telethon.errors import InviteHashInvalidError
from telethon.errors import PasswordHashInvalidError
from telethon.errors import PhoneCodeInvalidError
from telethon.errors import RPCError
from telethon.errors import SessionPasswordNeededError
from telethon.errors import UsernameInvalidError
from telethon.sessions import StringSession
from telethon.tl.functions.messages import CheckChatInviteRequest
from telethon.tl.types import ChatInviteAlready
from telethon.tl.types import InputPeerSelf
from telethon.tl.types import PeerChannel
from telethon.tl.types import PeerChat
from telethon.tl.types import PeerUser

from assistant_tools.models import CommandResult
from assistant_tools.tg.client import make_client
from assistant_tools.tg.client import telegram_client
from assistant_tools.tg.config import ResolvedTgConfig
from assistant_tools.tg.normalize import normalize_chat
from assistant_tools.tg.normalize import normalize_dialog
from assistant_tools.tg.normalize import normalize_media
from assistant_tools.tg.normalize import normalize_message
from assistant_tools.tg.normalize import normalize_user
from assistant_tools.utils import AssistantToolsError


def _ok(command: str, data: dict[str, Any], meta: dict[str, Any]) -> CommandResult:
    return CommandResult(
        ok=True,
        command=command,
        provider="telethon",
        data=data,
        error=None,
        meta=meta,
    )


def _error(code: str, message: str, *, exit_code: int = 1) -> AssistantToolsError:
    return AssistantToolsError(message, error_type=code, exit_code=exit_code)


def _ensure_local_file(path_value: str) -> Path:
    path: Path = Path(path_value).expanduser()
    if not path.exists():
        raise _error("missing_file", f"Input file does not exist: {path}", exit_code=2)
    if not path.is_file():
        raise _error("invalid_file", f"Input path is not a file: {path}", exit_code=2)
    return path.resolve()


def _parse_marked_peer(peer: str) -> PeerChannel | PeerChat | PeerUser | None:
    try:
        marked_id: int = int(peer)
    except ValueError:
        return None

    real_id: int
    peer_type: type[Any]
    real_id, peer_type = utils.resolve_id(marked_id)
    if peer_type is PeerChannel:
        return PeerChannel(real_id)
    if peer_type is PeerChat:
        return PeerChat(real_id)
    if peer_type is PeerUser:
        return PeerUser(real_id)
    return None


async def _resolve_marked_peer(
    client: TelegramClient, peer: str, marked_peer: PeerChannel | PeerChat | PeerUser
) -> Any:
    try:
        return await client.get_input_entity(marked_peer)
    except ValueError:
        pass

    async for dialog in client.iter_dialogs():
        entity: Any = getattr(dialog, "entity", None)
        if entity is None:
            continue
        if utils.get_peer_id(entity) == utils.get_peer_id(marked_peer):
            return await client.get_input_entity(entity)

    raise _error(
        "peer_not_found",
        (
            f"Cannot resolve Telegram peer from id {peer}. "
            "This usually means the peer is not in the local Telethon entity cache yet. "
            "Use a username/title first, or refresh dialogs so the entity and access hash are cached."
        ),
        exit_code=3,
    )


def _dialog_key(text: str) -> str:
    return " ".join(text.split()).casefold()


async def _matching_dialogs(
    client: TelegramClient, query: str, *, include_partial: bool
) -> tuple[dict[int, Any], dict[int, Any]]:
    key: str = _dialog_key(query)
    exact: dict[int, Any] = {}
    partial: dict[int, Any] = {}
    if not key:
        return exact, partial

    async for dialog in client.iter_dialogs():
        entity: Any = getattr(dialog, "entity", None)
        if entity is None:
            continue
        title: str = _dialog_key(utils.get_display_name(entity))
        if title == key:
            exact[utils.get_peer_id(entity)] = entity
        elif include_partial:
            username: str = (getattr(entity, "username", None) or "").casefold()
            if key in title or key in username:
                partial[utils.get_peer_id(entity)] = entity
    return exact, partial


def _peer_not_found(peer: str) -> AssistantToolsError:
    return _error(
        "peer_not_found",
        f"No exact Telegram peer found for {peer!r}. "
        "Use 'kit tg resolve' to list local candidates, then use a marked peer ID or @username.",
        exit_code=3,
    )


def _ambiguous_peer(peer: str) -> AssistantToolsError:
    return _error(
        "peer_ambiguous",
        f"More than one Telegram dialog has the exact name {peer!r}. "
        "Use 'kit tg resolve' to list candidates and choose a marked peer ID or @username.",
        exit_code=3,
    )


async def _resolve_peer(
    client: TelegramClient, peer: str, *, include_partial: bool = False
) -> tuple[Any, dict[int, Any], str | None]:
    peer = peer.strip()
    marked_peer: PeerChannel | PeerChat | PeerUser | None = _parse_marked_peer(peer)
    if marked_peer is not None:
        return await _resolve_marked_peer(client, peer, marked_peer), {}, None
    if peer.lower() in {"me", "self"}:
        return await client.get_input_entity(peer.lower()), {}, None

    username, invite = utils.parse_username(peer)
    phone: str | None = utils.parse_phone(peer)
    explicit: bool = bool(utils.USERNAME_RE.match(peer))
    if invite:
        try:
            invitation: Any = await client(CheckChatInviteRequest(username))
        except (InviteHashExpiredError, InviteHashInvalidError) as err:
            raise _error(
                "peer_not_found", "Telegram invite link is invalid or expired.", exit_code=3
            ) from err
        if isinstance(invitation, ChatInviteAlready):
            return invitation.chat, {}, None
        raise _error(
            "peer_not_found", "Join the invited Telegram chat before using it as a peer.", exit_code=3
        )
    if username or phone:
        try:
            entity: Any = await client.get_entity(peer)
        except (ValueError, UsernameInvalidError):
            pass
        else:
            # Telethon falls back to one cached entity by display name. Verify
            # that a username/phone lookup did not silently take that path.
            if phone and getattr(entity, "phone", None) == phone:
                return entity, {}, None
            usernames: list[str] = [getattr(entity, "username", None) or ""]
            usernames.extend(
                alias.username for alias in (getattr(entity, "usernames", None) or [])
                if alias.active
            )
            if username and any(value.casefold() == username for value in usernames):
                return entity, {}, None
    if explicit or phone:
        raise _peer_not_found(peer)

    exact, partial = await _matching_dialogs(client, peer, include_partial=include_partial)
    if len(exact) == 1:
        return next(iter(exact.values())), {}, None
    if len(exact) > 1:
        if include_partial:
            return None, exact, "ambiguous"
        raise _ambiguous_peer(peer)
    if partial:
        return None, partial, "partial"
    raise _peer_not_found(peer)


async def _resolve_peer_entity(client: TelegramClient, peer: str) -> Any:
    entity, _, _ = await _resolve_peer(client, peer)
    return entity


def _message_id(value: Any) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def _failure_detail(stderr: str | None) -> str:
    message: str = (stderr or "").strip()
    return f": {message}" if message else ""


def _voice_upload_path(path: Path) -> tuple[Path, bool]:
    suffix: str = path.suffix.lower()
    if suffix in {".ogg", ".opus"}:
        return path, False

    tmp = tempfile.NamedTemporaryFile(prefix="assistant-tools-voice-", suffix=".ogg", delete=False)
    tmp_path: Path = Path(tmp.name)
    tmp.close()
    command: list[str] = [
        "ffmpeg",
        "-y",
        "-i",
        str(path),
        "-vn",
        "-ac",
        "1",
        "-ar",
        "48000",
        "-c:a",
        "libopus",
        "-b:a",
        "48k",
        "-application",
        "voip",
        str(tmp_path),
    ]
    try:
        subprocess.run(command, check=True, capture_output=True, text=True)
    except FileNotFoundError as err:
        tmp_path.unlink(missing_ok=True)
        raise _error("missing_runtime", "ffmpeg is not available in PATH", exit_code=5) from err
    except subprocess.CalledProcessError as err:
        tmp_path.unlink(missing_ok=True)
        detail: str = _failure_detail(err.stderr)
        raise _error(
            "voice_convert_failed", f"ffmpeg voice conversion failed{detail}", exit_code=5
        ) from err
    return tmp_path, True


def _is_incompatible_session_error(err: Exception) -> bool:
    message: str = str(err).lower()
    return any(
        fragment in message
        for fragment in (
            "no such column: version",
            "database disk image is malformed",
            "file is not a database",
        )
    )


def _remove_session_files(config: ResolvedTgConfig) -> None:
    for candidate in [
        config.session_file,
        Path(f"{config.session_file}-journal"),
        Path(f"{config.session_file}-shm"),
        Path(f"{config.session_file}-wal"),
    ]:
        if candidate.exists():
            candidate.unlink()


async def _connect_with_recovery(client: TelegramClient, config: ResolvedTgConfig) -> None:
    try:
        await client.connect()
    except Exception as err:
        if _is_incompatible_session_error(err):
            _remove_session_files(config)
            await client.connect()
            return
        raise


async def auth_status(config: ResolvedTgConfig) -> CommandResult:
    try:
        async with telegram_client(config) as client:
            me: Any = await client.get_me()
            if me is None:
                raise _error("auth_not_configured", "Telegram session is not authorized")
            return _ok(
                "tg.auth.status",
                {
                    "authorized": True,
                    "session_file": str(config.session_file),
                    "profile": config.profile,
                    "user": normalize_user(me),
                },
                {"session_file": str(config.session_file), "profile": config.profile},
            )
    except AssistantToolsError:
        raise
    except Exception as err:
        if _is_incompatible_session_error(err):
            raise _error(
                "auth_not_configured",
                "Telegram session file is incompatible with the current backend; rerun 'kit tg auth login'",
            ) from err
        raise _error("auth_not_configured", f"Telegram session is not ready: {err}") from err


async def auth_export_session(config: ResolvedTgConfig) -> CommandResult:
    async with telegram_client(config) as client:
        session_string: str = StringSession.save(client.session)
        return _ok(
            "tg.auth.export-session",
            {"session_string": session_string},
            {"session_file": str(config.session_file), "profile": config.profile},
        )


async def auth_import_session(config: ResolvedTgConfig, session_string: str) -> CommandResult:
    imported_client = TelegramClient(StringSession(session_string), config.api_id, config.api_hash)
    await imported_client.connect()
    try:
        me: Any = await imported_client.get_me()
        if me is None:
            raise _error("auth_failed", "Imported session string is not authorized")
        clone_client = TelegramClient(str(config.session_file), config.api_id, config.api_hash)
        await _connect_with_recovery(clone_client, config)
        try:
            clone_client.session.set_dc(
                imported_client.session.dc_id,
                imported_client.session.server_address,
                imported_client.session.port,
            )
            clone_client.session.auth_key = imported_client.session.auth_key
            save_result = clone_client.session.save()  # pyright: ignore[reportArgumentType]
            if save_result is not None:
                await save_result
        finally:
            disconnect_result = clone_client.disconnect()
            if disconnect_result is not None:
                await disconnect_result

        return _ok(
            "tg.auth.import-session",
            {
                "authorized": True,
                "session_file": str(config.session_file),
                "profile": config.profile,
                "user": normalize_user(me),
            },
            {"session_file": str(config.session_file), "profile": config.profile},
        )
    finally:
        disconnect_result = imported_client.disconnect()
        if disconnect_result is not None:
            await disconnect_result


async def auth_login(config: ResolvedTgConfig, phone: str | None) -> CommandResult:
    client: TelegramClient = make_client(config)
    phone_number: str = phone or input("Phone number: ").strip()
    await _connect_with_recovery(client, config)
    try:
        sent_code: Any = await client.send_code_request(phone_number)
        code: str = input("Login code: ").strip()
        try:
            await client.sign_in(
                phone=phone_number, code=code, phone_code_hash=sent_code.phone_code_hash
            )
        except SessionPasswordNeededError:
            password: str = getpass("2FA password: ")
            await client.sign_in(password=password)
        except PhoneCodeInvalidError as err:
            raise _error("auth_failed", f"Invalid login code: {err}") from err
        except PasswordHashInvalidError as err:
            raise _error("auth_failed", f"Invalid 2FA password: {err}") from err

        me: Any = await client.get_me()
        if me is None:
            raise _error("auth_failed", "Login did not produce an authorized session")
        return _ok(
            "tg.auth.login",
            {
                "authorized": True,
                "session_file": str(config.session_file),
                "profile": config.profile,
                "user": normalize_user(me),
            },
            {"session_file": str(config.session_file), "profile": config.profile},
        )
    finally:
        disconnect_result = client.disconnect()
        if disconnect_result is not None:
            await disconnect_result


async def auth_logout(config: ResolvedTgConfig) -> CommandResult:
    removed: bool = any(
        candidate.exists()
        for candidate in [
            config.session_file,
            Path(f"{config.session_file}-journal"),
            Path(f"{config.session_file}-shm"),
            Path(f"{config.session_file}-wal"),
        ]
    )
    _remove_session_files(config)
    return _ok(
        "tg.auth.logout",
        {"removed": removed, "session_file": str(config.session_file), "profile": config.profile},
        {"session_file": str(config.session_file), "profile": config.profile},
    )


async def resolve_peer(config: ResolvedTgConfig, peer: str) -> CommandResult:
    async with telegram_client(config) as client:
        entity, matches, match = await _resolve_peer(client, peer, include_partial=True)
        if match is not None:
            candidates = [
                {**normalize_chat(candidate), "peer_id": peer_id}
                for peer_id, candidate in list(matches.items())[:20]
            ]
            data: dict[str, Any] = {
                "candidates": candidates,
                "candidate_count": len(matches),
                "match": match,
            }
        else:
            # The ID and self paths can return an input peer without a title.
            if isinstance(entity, InputPeerSelf) or getattr(entity, "id", None) is None:
                entity = await client.get_entity(entity)
            data = {"chat": normalize_chat(entity), "peer_id": utils.get_peer_id(entity)}
        return _ok("tg.resolve", data, {"peer": peer, "profile": config.profile})


async def miniapp_main_url(
    config: ResolvedTgConfig,
    bot: str,
    start_param: str | None,
    platform: str,
    compact: bool,
    fullscreen: bool,
) -> CommandResult:
    """Get the short-lived Telegram-issued URL for a bot's Main Mini App."""
    from telethon.tl.functions.messages import RequestMainWebViewRequest
    from telethon.tl.types import InputPeerEmpty

    async with telegram_client(config) as client:
        input_bot: Any = await _resolve_peer_entity(client, bot)
        result: Any = await client(
            RequestMainWebViewRequest(
                peer=InputPeerEmpty(),
                bot=input_bot,
                platform=platform,
                start_param=start_param,
                compact=compact or None,
                fullscreen=fullscreen or None,
            )
        )
        return _ok(
            "tg.miniapp.main",
            {"url": result.url, "sensitive": True},
            {
                "bot": bot,
                "profile": config.profile,
                "platform": platform,
                "compact": compact,
                "fullscreen": fullscreen,
                "has_start_param": start_param is not None,
                "sensitive_fields": ["data.url"],
            },
        )


async def miniapp_menu_url(
    config: ResolvedTgConfig,
    bot: str,
    start_param: str | None,
    platform: str,
    compact: bool,
    fullscreen: bool,
) -> CommandResult:
    """Get the short-lived Telegram-issued URL for a bot's menu Mini App."""
    from telethon.tl.functions.messages import RequestWebViewRequest
    from telethon.tl.functions.users import GetFullUserRequest

    async with telegram_client(config) as client:
        input_bot: Any = await _resolve_peer_entity(client, bot)
        full_user: Any = await client(GetFullUserRequest(id=input_bot))
        bot_info: Any = getattr(full_user.full_user, "bot_info", None)
        menu_button: Any = getattr(bot_info, "menu_button", None)
        menu_url: str | None = getattr(menu_button, "url", None)
        if not menu_url:
            raise _error(
                "miniapp_not_found",
                f"Bot {bot} does not expose a Mini App menu button",
                exit_code=3,
            )
        result: Any = await client(
            RequestWebViewRequest(
                peer=input_bot,
                bot=input_bot,
                platform=platform,
                from_bot_menu=True,
                url=menu_url,
                start_param=start_param,
                compact=compact or None,
                fullscreen=fullscreen or None,
            )
        )
        return _ok(
            "tg.miniapp.menu",
            {"url": result.url, "sensitive": True},
            {
                "bot": bot,
                "profile": config.profile,
                "platform": platform,
                "compact": compact,
                "fullscreen": fullscreen,
                "has_start_param": start_param is not None,
                "sensitive_fields": ["data.url"],
            },
        )


async def miniapp_open(
    config: ResolvedTgConfig,
    bot: str,
    identity: str,
    source: str,
    start_param: str | None,
    platform: str,
    compact: bool,
    fullscreen: bool,
    wait_ms: int,
    live: bool,
) -> CommandResult:
    """Fetch a fresh Mini App URL and open it in ShardX with a persistent identity.

    Runs entirely on the ShardX host so the sensitive launch URL never leaves it.
    """
    from urllib.parse import quote

    from assistant_tools.shardx import ShardxClient

    if source == "main":
        url_result = await miniapp_main_url(
            config, bot, start_param, platform, compact, fullscreen
        )
    else:
        url_result = await miniapp_menu_url(
            config, bot, start_param, platform, compact, fullscreen
        )
    url: str = str((url_result.data or {}).get("url", ""))
    if not url:
        raise _error("miniapp_no_url", f"Mini App {bot} returned no launch URL", exit_code=3)

    client = ShardxClient.from_env()
    session = identity
    workspace = os.environ.get("BX_OWNER") is not None
    try:
        if workspace:
            opened = client.request_json(
                "POST", "/workspaces/open",
                json={"identity": identity, "url": url, "live": live, "view": "status"},
            )
            # Native json_ok is flat: {status: "ok", session_id: ..., ...}.
            # Never fall back to the root on malformed/partial scope responses.
            alias = opened.get("session_id") if opened.get("status") == "ok" else None
            if not isinstance(alias, str) or re.fullmatch(r"ws-[A-Za-z0-9._-]{1,60}", alias) is None:
                raise _error(
                    "miniapp_workspace_invalid", "ShardX did not return a valid task workspace",
                    exit_code=3,
                )
            session = alias
        else:
            client.request_json(
                "POST",
                f"/identities/{quote(identity, safe='')}/open",
                json={"url": url, "live": live},
            )
        if wait_ms > 0:
            client.request_json(
                "POST",
                f"/sessions/{quote(session, safe='')}/wait",
                json={"seconds": wait_ms / 1000.0},
            )
        observation: dict[str, Any] = client.request_json(
            "GET", f"/sessions/{quote(session, safe='')}/observe"
        )
    finally:
        client.close()

    # Return only the fields needed to continue through ShardX. In particular,
    # never serialize the Telegram launch URL returned by either API call.
    safe_observation: dict[str, Any] = {
        key: observation[key]
        for key in ("session", "snapshot", "title", "controls", "outcome", "recovery")
        if key in observation
    }
    return _ok(
        "tg.miniapp.open",
        {
            "session": session,
            "identity": identity,
            **({"workspace": True, "browser_session": identity} if workspace else {}),
            "observation": safe_observation,
        },
        {
            "bot": bot,
            "profile": config.profile,
            "identity": identity,
            "source": source,
            "platform": platform,
            "compact": compact,
            "fullscreen": fullscreen,
            "wait_ms": wait_ms,
            "has_start_param": start_param is not None,
            "sensitive_fields": ["data.url"],
        },
    )


async def dialogs(config: ResolvedTgConfig, limit: int, full: bool) -> CommandResult:
    async with telegram_client(config) as client:
        items: list[dict[str, Any]] = []
        async for dialog in client.iter_dialogs(limit=limit):
            items.append(normalize_dialog(dialog, full=full))
        return _ok(
            "tg.dialogs",
            {"items": items},
            {"limit": limit, "profile": config.profile, "full": full},
        )


async def participants(config: ResolvedTgConfig, peer: str, limit: int) -> CommandResult:
    async with telegram_client(config) as client:
        entity: Any = await _resolve_peer_entity(client, peer)
        items: list[dict[str, Any]] = []
        count: int = 0
        async for user in client.iter_participants(entity):
            items.append(normalize_user(user) or {})
            count += 1
            if limit > 0 and count >= limit:
                break
        return _ok(
            "tg.participants",
            {"items": items},
            {"peer": peer, "limit": limit, "profile": config.profile},
        )


async def history(
    config: ResolvedTgConfig,
    peer: str,
    limit: int,
    offset_id: int,
    full: bool,
    *,
    media_only: bool = False,
) -> CommandResult:
    async with telegram_client(config) as client:
        entity: Any = await _resolve_peer_entity(client, peer)
        items: list[dict[str, Any]] = []
        async for message in client.iter_messages(entity, limit=limit, offset_id=offset_id):
            item = normalize_message(message, chat_entity=entity, full=full)
            if not media_only or item["media_type"] is not None:
                items.append(item)
        return _ok(
            "tg.history",
            {"items": items},
            {
                "peer": peer,
                "limit": limit,
                "offset_id": offset_id,
                "profile": config.profile,
                "full": full,
                **({"media_only": True} if media_only else {}),
            },
        )


async def get_messages(
    config: ResolvedTgConfig, peer: str, message_ids: list[int], full: bool
) -> CommandResult:
    async with telegram_client(config) as client:
        entity: Any = await _resolve_peer_entity(client, peer)
        messages: Any = await client.get_messages(entity, ids=message_ids)
        if isinstance(messages, list):
            items: list[dict[str, Any]] = [
                normalize_message(message, chat_entity=entity, full=full)
                for message in messages
                if message
            ]
        else:
            items = [normalize_message(messages, chat_entity=entity, full=full)] if messages else []
        return _ok(
            "tg.get",
            {"items": items},
            {"peer": peer, "message_ids": message_ids, "profile": config.profile, "full": full},
        )


async def send_message(
    config: ResolvedTgConfig,
    peer: str,
    text: str,
    reply_to_message_id: int | None,
    full: bool,
    parse_mode: str | None = None,
) -> CommandResult:
    async with telegram_client(config) as client:
        entity: Any = await _resolve_peer_entity(client, peer)
        kwargs: dict[str, Any] = {}
        if reply_to_message_id is not None:
            kwargs["reply_to"] = reply_to_message_id
        if parse_mode:
            kwargs["parse_mode"] = parse_mode
        message: Any = await client.send_message(entity, text, **kwargs)
        return _ok(
            "tg.send",
            {"message": normalize_message(message, chat_entity=entity, full=full)},
            {
                "peer": peer,
                "reply_to_message_id": reply_to_message_id,
                "profile": config.profile,
                "full": full,
                "parse_mode": parse_mode,
            },
        )


async def send_file(
    config: ResolvedTgConfig,
    peer: str,
    path_value: str,
    caption: str | None,
    reply_to_message_id: int | None,
    full: bool,
) -> CommandResult:
    input_path: Path = _ensure_local_file(path_value)
    async with telegram_client(config) as client:
        entity: Any = await _resolve_peer_entity(client, peer)
        message: Any = await client.send_file(
            entity,
            str(input_path),
            caption=caption,
            reply_to=reply_to_message_id,
            force_document=True,
        )
        return _ok(
            "tg.send-file",
            {
                "path": str(input_path),
                "message": normalize_message(message, chat_entity=entity, full=full),
            },
            {
                "peer": peer,
                "path": str(input_path),
                "caption": caption,
                "reply_to_message_id": reply_to_message_id,
                "profile": config.profile,
                "full": full,
            },
        )


_VIDEO_SUFFIXES: tuple[str, ...] = (".mp4", ".mkv", ".avi", ".mov", ".webm")
_MEDIA_UPLOAD_SEMS: dict[int, asyncio.Semaphore] = {}


def _media_upload_semaphore() -> asyncio.Semaphore:
    loop_id = id(asyncio.get_running_loop())
    sem = _MEDIA_UPLOAD_SEMS.get(loop_id)
    if sem is None:
        sem = asyncio.Semaphore(1)
        _MEDIA_UPLOAD_SEMS[loop_id] = sem
    return sem


def _probe_video_sync(path: Path) -> tuple[bool, float, int, int]:
    import json as _json

    probe = subprocess.run(
        [
            "ffprobe",
            "-v",
            "error",
            "-show_entries",
            "stream=codec_type,width,height,duration:format=duration",
            "-of",
            "json",
            str(path),
        ],
        capture_output=True,
        text=True,
        timeout=30,
    )
    if probe.returncode != 0 or not probe.stdout.strip():
        return False, 0.0, 0, 0
    try:
        info = _json.loads(probe.stdout)
    except ValueError:
        return False, 0.0, 0, 0
    has_audio = False
    width = 0
    height = 0
    duration = 0.0
    for stream in info.get("streams") or ():
        ctype = stream.get("codec_type")
        if ctype == "audio":
            has_audio = True
        elif ctype == "video" and not width:
            width = int(stream.get("width") or 0)
            height = int(stream.get("height") or 0)
            try:
                duration = float(stream.get("duration") or 0.0)
            except (TypeError, ValueError):
                duration = 0.0
    if duration <= 0.0:
        try:
            duration = float((info.get("format") or {}).get("duration") or 0.0)
        except (TypeError, ValueError):
            duration = 0.0
    return has_audio, max(0.0, duration), width, height


def _extract_video_thumb_sync(path: Path, duration: float = 0.0) -> bytes | None:
    # Extract a <=320px JPEG thumbnail for Telegram video preview.
    seek_s = min(max(0.0, duration * 0.15), 2.0) if duration > 1.0 else 0.0
    vf = "scale='if(gte(iw,ih),min(320,iw),-2)':'if(gte(iw,ih),-2,min(320,ih))'"
    for ss in ([seek_s, 0.0] if seek_s > 0.0 else [0.0]):
        try:
            proc = subprocess.run(
                [
                    "ffmpeg",
                    "-nostdin",
                    "-v",
                    "error",
                    "-ss",
                    f"{ss:.2f}",
                    "-i",
                    str(path),
                    "-frames:v",
                    "1",
                    "-vf",
                    vf,
                    "-q:v",
                    "4",
                    "-f",
                    "image2pipe",
                    "-vcodec",
                    "mjpeg",
                    "pipe:1",
                ],
                capture_output=True,
                timeout=15,
            )
            if proc.returncode == 0 and proc.stdout and len(proc.stdout) <= 200 * 1024:
                return proc.stdout
        except Exception:
            continue
    return None


def _prepare_video_upload_sync(
    input_path: Path, force_video: bool
) -> tuple[Path, Path | None, tuple[float, int, int] | None]:
    if input_path.suffix.lower() not in _VIDEO_SUFFIXES:
        return input_path, None, None
    has_audio, duration, width, height = _probe_video_sync(input_path)
    meta = (duration, width, height) if width > 0 and height > 0 else None
    if not force_video or has_audio:
        return input_path, None, meta
    tmp = tempfile.NamedTemporaryFile(suffix=f"_{input_path.name}", delete=False)
    tmp.close()
    tmp_path = Path(tmp.name)
    try:
        ff_result = subprocess.run(
            [
                "ffmpeg",
                "-nostdin",
                "-v",
                "error",
                "-y",
                "-i",
                str(input_path),
                "-f",
                "lavfi",
                "-i",
                "anullsrc=r=44100:cl=mono",
                "-c:v",
                "copy",
                "-c:a",
                "aac",
                "-shortest",
                str(tmp_path),
            ],
            capture_output=True,
            timeout=120,
        )
        if ff_result.returncode == 0:
            return tmp_path, tmp_path, meta
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise
    tmp_path.unlink(missing_ok=True)
    return input_path, None, meta


async def _upload_file_fast(
    client: TelegramClient, path: Path, *, workers: int = 4
) -> Any:
    import hashlib as _hashlib
    from telethon import helpers as _tl_helpers
    from telethon.tl import functions as _tl_functions
    from telethon.tl import types as _tl_types

    file_size = path.stat().st_size
    part_size = int(utils.get_appropriated_part_size(file_size) * 1024)
    if file_size <= part_size or workers <= 1:
        return await client.upload_file(str(path))

    is_big = file_size > 10 * 1024 * 1024
    part_count = (file_size + part_size - 1) // part_size
    file_id = _tl_helpers.generate_random_long()
    file_name = path.name
    hash_md5 = _hashlib.md5() if not is_big else None
    queue: asyncio.Queue[tuple[int, bytes] | None] = asyncio.Queue(maxsize=max(2, workers))

    async def _worker() -> None:
        while True:
            item = await queue.get()
            if item is None:
                return
            part_index, chunk = item
            req = (
                _tl_functions.upload.SaveBigFilePartRequest(
                    file_id, part_index, part_count, chunk
                )
                if is_big
                else _tl_functions.upload.SaveFilePartRequest(
                    file_id, part_index, chunk
                )
            )
            ok = await client(req)
            if not ok:
                raise RuntimeError(f"Failed to upload file part {part_index}.")

    worker_count = min(workers, part_count)
    tasks = [asyncio.create_task(_worker()) for _ in range(worker_count)]
    try:
        with path.open("rb") as fh:
            for part_index in range(part_count):
                chunk = await asyncio.to_thread(fh.read, part_size)
                if not chunk:
                    raise ValueError(f"Unexpected EOF reading {path} at part {part_index}")
                if hash_md5 is not None:
                    hash_md5.update(chunk)
                # Abort early if any sender already failed.
                for t in tasks:
                    if t.done():
                        t.result()
                await queue.put((part_index, chunk))
        for _ in tasks:
            await queue.put(None)
        await asyncio.gather(*tasks)
    except BaseException:
        for t in tasks:
            if not t.done():
                t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        raise

    if is_big:
        return _tl_types.InputFileBig(file_id, part_count, file_name)
    assert hash_md5 is not None
    return _tl_types.InputFile(file_id, part_count, file_name, md5_checksum=hash_md5.hexdigest())


async def _build_uploaded_media(
    client: TelegramClient,
    upload_path: Path,
    orig_path: Path,
    video_meta: tuple[float, int, int] | None,
    *,
    workers: int = 4,
) -> Any:
    import mimetypes as _mimetypes
    from telethon.tl import types as _tl_types

    if utils.is_image(str(upload_path)):
        return str(upload_path)
    is_video = orig_path.suffix.lower() in _VIDEO_SUFFIXES
    if not is_video and upload_path.stat().st_size < 2 * 1024 * 1024:
        return str(upload_path)
    handle = await _upload_file_fast(client, upload_path, workers=workers)
    thumb_handle: Any = None
    if is_video:
        dur = video_meta[0] if video_meta is not None else 0.0
        thumb_bytes = await asyncio.to_thread(_extract_video_thumb_sync, upload_path, dur)
        if thumb_bytes:
            thumb_handle = await client.upload_file(thumb_bytes, file_name="thumb.jpg")
    mime_type = _mimetypes.guess_type(orig_path.name)[0] or (
        "video/mp4" if is_video else "application/octet-stream"
    )
    attrs: list[Any] = [_tl_types.DocumentAttributeFilename(file_name=orig_path.name)]
    if is_video and video_meta is not None:
        duration, width, height = video_meta
        attrs.insert(
            0,
            _tl_types.DocumentAttributeVideo(
                duration=duration,
                w=width,
                h=height,
                supports_streaming=True,
            ),
        )
    return _tl_types.InputMediaUploadedDocument(
        file=handle,
        mime_type=mime_type,
        attributes=attrs,
        thumb=thumb_handle,
        force_file=False,
        nosound_video=True if is_video else None,
    )


async def send_media(
    config: ResolvedTgConfig,
    peer: str,
    path_value: str,
    caption: str | None,
    reply_to_message_id: int | None,
    full: bool,
    force_video: bool = False,
) -> CommandResult:
    input_path: Path = _ensure_local_file(path_value)
    upload_path, tmp_path, video_meta = await asyncio.to_thread(
        _prepare_video_upload_sync, input_path, force_video
    )
    try:
        async with _media_upload_semaphore():
            async with telegram_client(config) as client:
                entity: Any = await _resolve_peer_entity(client, peer)
                media_arg: Any = await _build_uploaded_media(
                    client, upload_path, input_path, video_meta, workers=4
                )
                message: Any = await client.send_file(
                    entity,
                    media_arg,
                    caption=caption,
                    reply_to=reply_to_message_id,
                    force_document=False,
                    supports_streaming=True,
                )
                return _ok(
                    "tg.send-media",
                    {
                        "path": str(input_path),
                        "message": normalize_message(message, chat_entity=entity, full=full),
                    },
                    {
                        "peer": peer,
                        "path": str(input_path),
                        "caption": caption,
                        "reply_to_message_id": reply_to_message_id,
                        "profile": config.profile,
                        "full": full,
                    },
                )
    finally:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)


async def send_voice(
    config: ResolvedTgConfig,
    peer: str,
    path_value: str,
    caption: str | None,
    reply_to_message_id: int | None,
    full: bool,
) -> CommandResult:
    input_path: Path = _ensure_local_file(path_value)
    upload_path: Path
    converted: bool
    upload_path, converted = _voice_upload_path(input_path)
    try:
        async with telegram_client(config) as client:
            entity: Any = await _resolve_peer_entity(client, peer)
            message: Any = await client.send_file(
                entity,
                str(upload_path),
                caption=caption,
                reply_to=reply_to_message_id,
                voice_note=True,
                mime_type="audio/ogg",
            )
            return _ok(
                "tg.send-voice",
                {
                    "input_path": str(input_path),
                    "upload_path": str(upload_path),
                    "converted": converted,
                    "message": normalize_message(message, chat_entity=entity, full=full),
                },
                {
                    "peer": peer,
                    "path": str(input_path),
                    "caption": caption,
                    "reply_to_message_id": reply_to_message_id,
                    "profile": config.profile,
                    "full": full,
                    "converted": converted,
                },
            )
    finally:
        if converted:
            upload_path.unlink(missing_ok=True)


async def react(config: ResolvedTgConfig, peer: str, message_id: int, emoji: str) -> CommandResult:
    from telethon.tl.functions.messages import SendReactionRequest
    from telethon.tl.types import ReactionEmoji

    async with telegram_client(config) as client:
        entity: Any = await _resolve_peer_entity(client, peer)
        await client(
            SendReactionRequest(
                peer=entity,
                msg_id=message_id,
                reaction=[ReactionEmoji(emoticon=emoji)],
            )
        )
        return _ok(
            "tg.react",
            {"peer": peer, "message_id": message_id, "emoji": emoji},
            {"peer": peer, "message_id": message_id, "profile": config.profile},
        )


async def search_messages(
    config: ResolvedTgConfig, peer: str, query: str, limit: int, full: bool
) -> CommandResult:
    async with telegram_client(config) as client:
        entity: Any = await _resolve_peer_entity(client, peer)
        items: list[dict[str, Any]] = []
        async for message in client.iter_messages(entity, search=query, limit=limit):
            items.append(normalize_message(message, chat_entity=entity, full=full))
        return _ok(
            "tg.search",
            {"items": items},
            {"peer": peer, "query": query, "limit": limit, "profile": config.profile, "full": full},
        )


async def send_album(
    config: ResolvedTgConfig,
    peer: str,
    paths: list[str],
    caption: str | None,
    reply_to_message_id: int | None,
    full: bool,
    force_video: bool = False,
) -> CommandResult:
    from telethon.tl import functions as _tl_functions
    from telethon.tl import types as _tl_types

    input_paths: list[Path] = [_ensure_local_file(p) for p in paths]
    prepared_items: list[tuple[Path, Path, tuple[float, int, int] | None]] = []
    temp_files: list[Path] = []
    try:
        for p in input_paths:
            up, tf, meta = await asyncio.to_thread(_prepare_video_upload_sync, p, force_video)
            prepared_items.append((up, p, meta))
            if tf is not None:
                temp_files.append(tf)

        async with _media_upload_semaphore():
            async with telegram_client(config) as client:
                entity: Any = await _resolve_peer_entity(client, peer)
                input_entity: Any = await client.get_input_entity(entity)
                file_sem = asyncio.Semaphore(2)

                async def _upload_one(
                    up: Path, orig: Path, meta: tuple[float, int, int] | None
                ) -> Any:
                    async with file_sem:
                        media = await _build_uploaded_media(
                            client, up, orig, meta, workers=3
                        )
                        if isinstance(media, _tl_types.InputMediaUploadedDocument):
                            r = await client(
                                _tl_functions.messages.UploadMediaRequest(
                                    input_entity, media=media
                                )
                            )
                            return utils.get_input_media(
                                r.document, supports_streaming=True
                            )
                        return media

                ready_media: list[Any] = list(
                    await asyncio.gather(
                        *(_upload_one(up, orig, meta) for up, orig, meta in prepared_items)
                    )
                )
                messages: Any = await client.send_file(
                    entity,
                    ready_media,
                    caption=caption,
                    reply_to=reply_to_message_id,
                    supports_streaming=True,
                )
                items: list[dict[str, Any]] = []
                for msg in messages if isinstance(messages, list) else [messages]:
                    items.append(normalize_message(msg, chat_entity=entity, full=full))
                return _ok(
                    "tg.send-album",
                    {"messages": items},
                    {
                        "peer": peer,
                        "paths": [str(p) for p in input_paths],
                        "caption": caption,
                        "reply_to_message_id": reply_to_message_id,
                        "profile": config.profile,
                        "full": full,
                    },
                )
    finally:
        for tf in temp_files:
            tf.unlink(missing_ok=True)


async def forward_message(
    config: ResolvedTgConfig, from_peer: str, to_peer: str, message_ids: list[int]
) -> CommandResult:
    async with telegram_client(config) as client:
        from_entity: Any = await _resolve_peer_entity(client, from_peer)
        to_entity: Any = await _resolve_peer_entity(client, to_peer)
        fwd: Any = await client.forward_messages(to_entity, message_ids, from_entity)
        items: list[dict[str, Any]] = []
        for msg in fwd if isinstance(fwd, list) else [fwd]:
            if msg:
                items.append(normalize_message(msg, chat_entity=to_entity, full=False))
        return _ok(
            "tg.forward",
            {"messages": items},
            {
                "from_peer": from_peer,
                "to_peer": to_peer,
                "message_ids": message_ids,
                "profile": config.profile,
            },
        )


async def edit_message(
    config: ResolvedTgConfig, peer: str, message_id: int, text: str, parse_mode: str | None = None
) -> CommandResult:
    async with telegram_client(config) as client:
        entity: Any = await _resolve_peer_entity(client, peer)
        kwargs: dict[str, Any] = {}
        if parse_mode:
            kwargs["parse_mode"] = parse_mode
        message: Any = await client.edit_message(entity, message_id, text, **kwargs)
        return _ok(
            "tg.edit",
            {"message": normalize_message(message, chat_entity=entity, full=False)},
            {"peer": peer, "message_id": message_id, "profile": config.profile},
        )


async def delete_message(
    config: ResolvedTgConfig, peer: str, message_ids: list[int]
) -> CommandResult:
    async with telegram_client(config) as client:
        entity: Any = await _resolve_peer_entity(client, peer)
        await client.delete_messages(entity, message_ids)
        return _ok(
            "tg.delete",
            {"deleted": message_ids},
            {"peer": peer, "message_ids": message_ids, "profile": config.profile},
        )


async def find_dialog(
    config: ResolvedTgConfig,
    *,
    query: str,
    limit: int,
) -> CommandResult:
    """Search Telegram globally for unverified peer candidates."""
    from telethon.tl.functions.contacts import SearchRequest

    async with telegram_client(config) as client:
        result: Any = await client(SearchRequest(q=query, limit=limit))
        matches: list[dict[str, Any]] = []
        seen: set[tuple[str | None, int | None]] = set()
        for entity in [*(result.users or []), *(result.chats or [])]:
            chat = normalize_chat(entity)
            identity = (chat.get("type"), chat.get("id"))
            if identity in seen:
                continue
            seen.add(identity)
            matches.append(
                {
                    "type": chat.get("type"),
                    "chat": chat,
                    "source": "native-search",
                    "match": "native",
                }
            )

    return _ok(
        "tg.find-dialog",
        {"matches": matches[:limit]},
        {"query": query, "limit": limit, "profile": config.profile},
    )


async def wait_next_message(
    config: ResolvedTgConfig, peers: list[str], timeout_seconds: float, full: bool
) -> CommandResult:
    if timeout_seconds < 0:
        raise _error("invalid_timeout", "timeout_seconds must be >= 0 (0 = infinite)", exit_code=2)

    infinite: bool = timeout_seconds == 0
    started_at: datetime = datetime.now(UTC)

    async with telegram_client(config) as client:
        me: Any = await client.get_me()

        peer_data: list[dict[str, Any]] = []
        for peer in peers:
            entity: Any = await _resolve_peer_entity(client, peer)
            is_self_chat: bool = bool(
                peer.lower() in {"me", "self"}
                or isinstance(entity, InputPeerSelf)
                or (me is not None and getattr(entity, "id", None) == getattr(me, "id", None))
            )
            latest: Any = await client.get_messages(entity, limit=1)
            baseline_id: int = 0
            if latest:
                first: Any = latest[0] if isinstance(latest, list) else latest
                baseline_id = _message_id(getattr(first, "id", 0))
            peer_data.append(
                {
                    "peer": peer,
                    "entity": entity,
                    "is_self_chat": is_self_chat,
                    "baseline_id": baseline_id,
                }
            )

        loop: asyncio.AbstractEventLoop = asyncio.get_running_loop()
        deadline: float = loop.time() + timeout_seconds if not infinite else math.inf
        while True:
            remaining: float = deadline - loop.time()
            if not infinite and remaining <= 0:
                raise _error(
                    "timeout",
                    f"Timed out waiting for the next incoming message after {timeout_seconds} seconds",
                    exit_code=4,
                )

            for pd in peer_data:
                messages: Any = await client.get_messages(pd["entity"], limit=50)
                candidates: list[Any] = []
                for message in list(messages or []):
                    message_id: int = _message_id(getattr(message, "id", 0))
                    message_date: datetime | None = getattr(message, "date", None)
                    is_after_baseline: bool = message_id > pd["baseline_id"]
                    is_after_start: bool = bool(
                        message_date is not None and message_date.astimezone(UTC) >= started_at
                    )
                    if not is_after_baseline and not is_after_start:
                        continue
                    if not pd["is_self_chat"] and bool(getattr(message, "out", False)):
                        continue
                    candidates.append(message)

                if candidates:
                    message = min(candidates, key=lambda item: _message_id(getattr(item, "id", 0)))
                    return _ok(
                        "tg.wait-next",
                        {
                            "message": normalize_message(
                                message, chat_entity=pd["entity"], full=full
                            )
                        },
                        {
                            "peer": pd["peer"],
                            "peers": peers,
                            "timeout_seconds": timeout_seconds,
                            "profile": config.profile,
                            "full": full,
                            "baseline_message_id": pd["baseline_id"],
                        },
                    )

            await asyncio.sleep(1.0 if infinite else min(1.0, max(0.0, remaining)))


async def media_info(
    config: ResolvedTgConfig, peer: str, message_id: int, full: bool
) -> CommandResult:
    async with telegram_client(config) as client:
        entity: Any = await _resolve_peer_entity(client, peer)
        message: Any = await client.get_messages(entity, ids=message_id)
        if not message:
            raise _error("not_found", "Message not found")
        media: dict[str, Any] | None = normalize_media(message)
        if media is None:
            raise _error("not_found", "Message has no media")
        data: dict[str, Any] = {
            "message_id": message_id,
            "chat": normalize_chat(entity),
            "media": media,
        }
        if full:
            data["message"] = normalize_message(message, chat_entity=entity, full=True)
        return _ok(
            "tg.media-info",
            data,
            {"peer": peer, "message_id": message_id, "profile": config.profile, "full": full},
        )


async def media_download(
    config: ResolvedTgConfig, peer: str, message_ids: list[int], output_dir: str | None, full: bool
) -> CommandResult:
    target_dir: Path = Path(output_dir).expanduser() if output_dir else config.download_dir
    target_dir.mkdir(parents=True, exist_ok=True)

    async with telegram_client(config) as client:
        entity: Any = await _resolve_peer_entity(client, peer)
        results: list[dict[str, Any]] = []
        for mid in message_ids:
            message: Any = await client.get_messages(entity, ids=mid)
            if not message:
                results.append({"message_id": mid, "error": "not_found"})
                continue
            media: dict[str, Any] | None = normalize_media(message)
            if media is None:
                results.append({"message_id": mid, "error": "no_media"})
                continue
            downloaded_any: Any = await client.download_media(message, file=str(target_dir))
            downloaded: str | None = downloaded_any if isinstance(downloaded_any, str) else None
            entry: dict[str, Any] = {
                "path": str(Path(downloaded).expanduser().resolve()) if downloaded else None,
                "message_id": mid,
                "media": media,
            }
            if full:
                entry["message"] = normalize_message(message, chat_entity=entity, full=True)
            results.append(entry)
        return _ok(
            "tg.media-download",
            {"items": results, "chat": normalize_chat(entity)},
            {
                "peer": peer,
                "message_ids": message_ids,
                "output_dir": str(target_dir),
                "profile": config.profile,
                "full": full,
            },
        )


async def copy_message(
    config: ResolvedTgConfig,
    source_peer: str,
    message_id: int,
    target_peer: str,
    full: bool,
) -> CommandResult:
    async with telegram_client(config) as client:
        source_entity: Any = await _resolve_peer_entity(client, source_peer)
        target_entity: Any = await _resolve_peer_entity(client, target_peer)
        message: Any = await client.forward_messages(target_entity, message_id, source_entity)
        normalized: dict[str, Any]
        if isinstance(message, list):
            normalized = (
                normalize_message(message[0], chat_entity=target_entity, full=full)
                if message
                else {}
            )
        else:
            normalized = normalize_message(message, chat_entity=target_entity, full=full)
        return _ok(
            "tg.copy",
            {"message": normalized},
            {
                "source_peer": source_peer,
                "message_id": message_id,
                "target_peer": target_peer,
                "profile": config.profile,
                "full": full,
            },
        )


def run(coro: Any) -> CommandResult:
    try:
        return asyncio.run(coro)
    except FloodWaitError as err:
        raise _error(
            "rate_limited", f"Telegram FloodWait: retry after {err.seconds} seconds"
        ) from err
    except (RPCError, OSError) as err:
        raise _error("telegram_error", f"Telegram request failed: {err}") from err
