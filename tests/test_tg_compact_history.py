from __future__ import annotations

import asyncio
import json
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from telethon.tl.functions.messages import CheckChatInviteRequest
from telethon.tl.types import (
    Chat,
    ChatInviteAlready,
    InputPeerSelf,
    InputPeerUser,
    PeerChannel,
    PeerUser,
    User,
)
from telethon.utils import get_peer_id

from assistant_tools import cli
from assistant_tools.tg import commands, daemon, ipc
from assistant_tools.tg.normalize import normalize_dialog
from assistant_tools.utils import AssistantToolsError


NAME = "Neko-ryder Hirasawa 𓆏"
TITLE = f"{NAME} | 死"


class FakeTelegram:
    def __init__(self) -> None:
        self.dialogs: list[Any] = [
            User(id=701, first_name=TITLE),
            Chat(
                id=702,
                title=f"{NAME} chat",
                photo=None,
                participants_count=1,
                date=datetime(2026, 1, 1, tzinfo=UTC),
                version=1,
            ),
        ]
        self.users = {"test_user": User(id=703, username="test_user", first_name="Test")}
        self.lookups: list[Any] = []
        self.history_window: list[tuple[int, int]] = []
        self.mutations: list[Any] = []

    async def __call__(self, request: CheckChatInviteRequest) -> Any:
        assert request.hash == "test-invite"
        return ChatInviteAlready(self.dialogs[1])

    async def get_input_entity(self, peer: Any) -> Any:
        self.lookups.append(peer)
        if isinstance(peer, PeerUser):
            return InputPeerUser(peer.user_id, 0)
        if peer in {"me", "self"}:
            return InputPeerSelf()
        raise AssertionError(f"Unexpected Telethon cache lookup: {peer!r}")

    async def get_entity(self, peer: Any) -> Any:
        self.lookups.append(peer)
        if isinstance(peer, InputPeerSelf):
            return User(id=704, first_name="Me")
        if isinstance(peer, InputPeerUser):
            return User(id=peer.user_id, first_name="Known")
        # Simulates Telethon returning an exact cached title for a missing handle.
        return self.users.get(peer.removeprefix("@").removeprefix("https://t.me/"), self.dialogs[0])

    async def iter_dialogs(self) -> Any:
        for entity in self.dialogs:
            yield SimpleNamespace(entity=entity)

    async def iter_messages(self, entity: Any, *, limit: int, offset_id: int) -> Any:
        self.history_window.append((limit, offset_id))
        for message_id in [i for i in range(50, 0, -1) if not offset_id or i < offset_id][:limit]:
            message = SimpleNamespace(
                id=message_id,
                date=datetime(2026, 1, 1, tzinfo=UTC),
                sender=User(id=704, first_name="Neko\nHirasawa") if message_id != 17 else None,
                photo=object() if message_id in (49, 17, 7) else None,
                video=None,
                document=None,
                text="reply\nline\x1b plus " + "x" * 170 if message_id == 49 else None,
            )
            if message_id != 17:
                message.out = {49: True, 48: False}.get(message_id)
            yield message

    async def send_message(self, entity: Any, text: str, **kwargs: Any) -> Any:
        self.mutations.append(entity)
        raise AssertionError("Mutation must not run with an unresolved peer")


@pytest.fixture
def fake(monkeypatch: pytest.MonkeyPatch) -> FakeTelegram:
    client = FakeTelegram()

    @asynccontextmanager
    async def telegram_client(config: Any) -> Any:
        yield client

    monkeypatch.setattr(commands, "telegram_client", telegram_client)
    monkeypatch.setattr(cli, "resolve_tg_config", lambda *a: SimpleNamespace(profile="test"))
    monkeypatch.setattr(cli, "load_config", lambda *a: None)
    monkeypatch.setattr(cli, "_daemon_middleware", lambda *a: None)
    return client


def run_cli(monkeypatch: pytest.MonkeyPatch, *args: str) -> None:
    monkeypatch.setattr("sys.argv", ["kit", "tg", *args])
    cli.main()


def test_exact_name_and_partial_candidates(fake: FakeTelegram) -> None:
    config = SimpleNamespace(profile="test")
    exact = asyncio.run(commands.resolve_peer(config, f"  {NAME.lower()}   | 死  "))
    assert exact.data is not None
    assert exact.data["peer_id"] == 701
    assert exact.data["chat"]["title"] == TITLE

    partial = asyncio.run(commands.resolve_peer(config, NAME))
    assert partial.data is not None
    assert partial.data["match"] == "partial"
    assert "chat" not in partial.data
    assert [item["peer_id"] for item in partial.data["candidates"]] == [701, -702]
    assert not fake.lookups


def test_duplicate_exact_never_selected_and_partial_never_mutates(fake: FakeTelegram) -> None:
    config = SimpleNamespace(profile="test")
    for query, error_type in [(NAME, "peer_not_found"), (TITLE, "peer_ambiguous")]:
        if query == TITLE:
            fake.dialogs.append(User(id=705, first_name=TITLE.lower()))
            result = asyncio.run(commands.resolve_peer(config, TITLE))
            assert result.data is not None
            assert result.data["match"] == "ambiguous"
            assert [item["peer_id"] for item in result.data["candidates"]] == [701, 705]
            assert "chat" not in result.data
        with pytest.raises(AssistantToolsError) as err:
            asyncio.run(commands.send_message(config, query, "never sent", None, False))
        assert err.value.error_type == error_type
    assert not fake.mutations


def test_identifiers_and_cached_username_fallback(fake: FakeTelegram) -> None:
    config = SimpleNamespace(profile="test")
    for peer, expected in [
        ("703", 703),
        ("@test_user", 703),
        ("test_user", 703),
        ("https://t.me/test_user", 703),
        ("https://t.me/+test-invite", -702),
        ("ME", 704),
    ]:
        result = asyncio.run(commands.resolve_peer(config, peer))
        assert result.data is not None
        assert result.data["peer_id"] == expected

    with pytest.raises(AssistantToolsError, match="No exact Telegram peer"):
        asyncio.run(commands.send_message(config, "@wrong_user", "never sent", None, False))
    assert not fake.mutations


def test_cli_history_media_text_and_json_default(
    fake: FakeTelegram,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    run_cli(monkeypatch, "history", "701", "--limit", "40", "--media-only", "--format", "text")
    output = capsys.readouterr()
    rows = output.out.splitlines()
    assert output.err == ""
    assert [row.split()[0] for row in rows] == ["49", "17"]
    assert "[outgoing]  Neko Hirasawa  [photo]  reply line" in rows[0]
    assert "[unknown]  —  [photo]" in rows[1]
    assert rows[0].endswith("…")
    assert "\x1b" not in output.out
    assert fake.history_window == [(40, 0)]

    run_cli(monkeypatch, "history", "701", "--limit", "3", "--offset-id", "50")
    payload = json.loads(capsys.readouterr().out)
    assert set(payload) == {"ok", "command", "provider", "data", "error", "meta"}
    assert payload["ok"]
    items = payload["data"]["items"]
    assert [item["message_id"] for item in items] == [49, 48, 47]
    assert [item["outgoing"] for item in items] == [True, False, None]
    assert items[0]["text"].startswith("reply\nline\x1b")
    assert "media_only" not in payload["meta"]

    run_cli(monkeypatch, "history", "701", "--limit", "3", "--full", "--format", "text")
    rows = capsys.readouterr().out.splitlines()
    assert [row.split()[2] for row in rows] == ["[unknown]", "[outgoing]", "[incoming]"]


def test_compact_dialog_last_message_direction_and_author() -> None:
    dialog = SimpleNamespace(entity=User(id=701), unread_count=1)
    assert normalize_dialog(dialog)["last_message"] is None

    dialog.message = SimpleNamespace(
        id=49,
        date=None,
        sender=User(id=704, first_name="Test", username="test_user"),
        out=True,
        photo=object(),
        video=None,
        document=None,
        text="reply\nline",
    )
    assert normalize_dialog(dialog)["last_message"] == {
        "message_id": 49,
        "date": None,
        "text": "reply line",
        "media_type": "photo",
        "from": {"id": 704, "username": "test_user", "display_name": "Test"},
        "outgoing": True,
    }

    dialog.message.sender = SimpleNamespace(id=705, title="Posting channel")
    assert normalize_dialog(dialog)["last_message"]["from"]["display_name"] == "Posting channel"

    del dialog.message.out
    dialog.message.sender = None
    last = normalize_dialog(dialog)["last_message"]
    assert last["outgoing"] is None
    assert last["from"] is None

    dialog.message.sender_id = get_peer_id(PeerChannel(705))
    dialog.message.out = False
    last = normalize_dialog(dialog)["last_message"]
    assert last["outgoing"] is False
    assert last["from"] == {"id": 705, "username": None, "display_name": None}


def test_cli_history_errors_are_readable_and_nonzero(
    fake: FakeTelegram,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    with pytest.raises(SystemExit) as err:
        run_cli(monkeypatch, "history", NAME, "--format", "text")
    assert err.value.code == 3
    output = capsys.readouterr()
    assert output.out == ""
    assert "kit tg resolve" in output.err

    with pytest.raises(SystemExit) as err:
        run_cli(monkeypatch, "history", NAME)
    assert err.value.code == 3
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is False
    assert payload["data"] is None
    assert payload["error"]["type"] == "peer_not_found"
    assert not fake.history_window


def test_daemon_window_compatibility_and_safe_name_commands(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))
    ipc.socket_path("test").touch()
    monkeypatch.setattr(cli, "resolve_tg_config", lambda *a: SimpleNamespace(profile="test"))
    monkeypatch.setattr(cli, "load_config", lambda *a: None)

    def old_daemon(request: dict[str, Any], config: Any) -> dict[str, Any]:
        if request["cmd"] == "history":
            assert request["limit"] == 40
            assert request["media_only"]
            return {
                "ok": True,
                "data": {
                    "items": [
                        {"message_id": 49, "media_type": "photo"},
                        {"message_id": 48, "media_type": None},
                    ]
                },
            }
        assert request["cmd"] == ipc.SAFE_PEER_PREFIX + "send"
        return {"ok": False, "error": f"unknown command: {request['cmd']}"}

    monkeypatch.setattr(cli, "_request_daemon_with_recovery", old_daemon)
    run_cli(
        monkeypatch,
        "history",
        "-1001234567890",
        "--limit",
        "40",
        "--media-only",
        "--format",
        "text",
    )
    row = capsys.readouterr().out
    assert row.split()[0] == "49"
    assert "[unknown]" in row

    with pytest.raises(SystemExit) as err:
        run_cli(monkeypatch, "send", NAME, "never sent")
    assert err.value.code == 1
    error = json.loads(capsys.readouterr().out)["error"]
    assert error["type"] == "telegram_daemon_outdated"
    assert "Restart" in error["message"]


def test_daemon_routes_and_filters_before_serializing(fake: FakeTelegram, tmp_path: Path) -> None:
    async def run() -> None:
        config = SimpleNamespace(profile="test")
        path = tmp_path / "daemon.sock"
        server = await asyncio.start_unix_server(
            lambda r, w: daemon.handle_client(r, w, config), path=str(path)
        )
        async with server:
            history = await cli._daemon_request(
                {
                    "cmd": ipc.SAFE_PEER_PREFIX + "history",
                    "peer": TITLE,
                    "limit": 40,
                    "media_only": True,
                },
                path,
            )
            assert [item["message_id"] for item in history["data"]["items"]] == [49, 17]
            assert [item["outgoing"] for item in history["data"]["items"]] == [True, None]
            result = await cli._daemon_request(
                {"cmd": ipc.SAFE_PEER_PREFIX + "resolve", "peer": NAME}, path
            )
            assert result["data"]["candidate_count"] == 2
            error = await cli._daemon_request(
                {"cmd": ipc.SAFE_PEER_PREFIX + "history", "peer": NAME}, path
            )
            assert error["ok"] is False
            assert error["exit_code"] == 3
            assert error["error_type"] == "peer_not_found"

    asyncio.run(run())
