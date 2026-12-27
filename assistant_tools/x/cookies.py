"""Cookie loading, XDG 0600 caching, and stdlib Chromium CDP extraction for `kit x`."""

from __future__ import annotations

import base64
from dataclasses import dataclass
import json
import os
from pathlib import Path
import socket
import struct
import time
from typing import Any
import urllib.error
import urllib.parse
import urllib.request
import uuid

from assistant_tools.models import XConfig
from assistant_tools.x.errors import XError

_OWNER_ONLY_FILE = 0o600
_OWNER_ONLY_DIR = 0o700
_X_DOMAINS = ("x.com", "twitter.com")


@dataclass(slots=True)
class XCookieBundle:
    auth_token: str
    ct0: str
    cookie_string: str
    source: str
    fetched_at: float | None = None
    stale_cache: bool = False
    cookie_count: int = 0


def default_cookie_cache_path(config: XConfig) -> Path:
    if config.cookies_path:
        return Path(config.cookies_path).expanduser()
    xdg_config = os.environ.get("XDG_CONFIG_HOME")
    base = Path(xdg_config).expanduser() if xdg_config else (Path.home() / ".config")
    return base / "assistant-tools" / "x-cookies.json"


def default_x_cache_dir() -> Path:
    xdg_cache = os.environ.get("XDG_CACHE_HOME")
    base = Path(xdg_cache).expanduser() if xdg_cache else (Path.home() / ".cache")
    return base / "assistant-tools" / "x"


def write_owner_only_json(path: Path, payload: dict[str, Any]) -> None:
    """Atomically write JSON with 0600 file and 0700 parent directory permissions."""
    path.parent.mkdir(mode=_OWNER_ONLY_DIR, parents=True, exist_ok=True)
    try:
        os.chmod(path.parent, _OWNER_ONLY_DIR)
    except OSError:
        pass

    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    tmp_path = path.parent / f".{path.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp"
    fd = os.open(str(tmp_path), flags, _OWNER_ONLY_FILE)
    handle = None
    try:
        try:
            os.fchmod(fd, _OWNER_ONLY_FILE)
        except OSError:
            pass
        handle = os.fdopen(fd, "w", encoding="utf-8")
        fd = -1
        json.dump(payload, handle, ensure_ascii=False, indent=2)
        handle.flush()
        handle.close()
        handle = None
        os.replace(str(tmp_path), str(path))
    except BaseException:
        if handle is not None:
            try:
                handle.close()
            except OSError:
                pass
        elif fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass
        try:
            tmp_path.unlink()
        except OSError:
            pass
        raise


def parse_cookie_string(raw: str) -> dict[str, str]:
    cookies: dict[str, str] = {}
    for part in raw.split(";"):
        piece = part.strip()
        if not piece or "=" not in piece:
            continue
        name, value = piece.split("=", 1)
        key = name.strip()
        if key:
            cookies[key] = value.strip()
    return cookies


def _bundle_from_cookie_map(
    cookies: dict[str, str],
    *,
    source: str,
    fetched_at: float | None = None,
    stale_cache: bool = False,
) -> XCookieBundle | None:
    auth_token = cookies.get("auth_token", "").strip()
    ct0 = cookies.get("ct0", "").strip()
    if not auth_token or not ct0:
        return None
    cookie_string = "; ".join(f"{k}={v}" for k, v in cookies.items() if k and v)
    return XCookieBundle(
        auth_token=auth_token,
        ct0=ct0,
        cookie_string=cookie_string,
        source=source,
        fetched_at=fetched_at,
        stale_cache=stale_cache,
        cookie_count=len(cookies),
    )


def _ws_cdp_call(
    ws_url: str,
    method: str,
    params: dict[str, Any] | None = None,
    timeout: float = 5.0,
) -> dict[str, Any]:
    """Minimal RFC 6455 stdlib WebSocket RPC client for local Chromium CDP."""
    parsed = urllib.parse.urlparse(ws_url)
    host = parsed.hostname or "127.0.0.1"
    port = parsed.port or (443 if parsed.scheme == "wss" else 80)
    path = parsed.path or "/"
    if parsed.query:
        path += "?" + parsed.query

    sock = socket.create_connection((host, port), timeout=timeout)
    try:
        sock.settimeout(timeout)
        key = base64.b64encode(os.urandom(16)).decode("ascii")
        req = (
            f"GET {path} HTTP/1.1\r\n"
            f"Host: {host}:{port}\r\n"
            f"Upgrade: websocket\r\n"
            f"Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            f"Sec-WebSocket-Version: 13\r\n\r\n"
        )
        sock.sendall(req.encode("ascii"))

        buf = b""
        while b"\r\n\r\n" not in buf:
            chunk = sock.recv(4096)
            if not chunk:
                raise RuntimeError("CDP WebSocket handshake closed")
            buf += chunk
        header_bytes, extra = buf.split(b"\r\n\r\n", 1)
        status_line = header_bytes.splitlines()[0] if header_bytes else b""
        if b"101 " not in status_line:
            raise RuntimeError(f"CDP WebSocket upgrade failed: {status_line.decode('latin-1', 'replace')}")

        payload = json.dumps({"id": 1, "method": method, "params": params or {}}).encode("utf-8")
        mask = os.urandom(4)
        header = bytearray([0x81])
        length = len(payload)
        if length < 126:
            header.append(0x80 | length)
        elif length < 65536:
            header.append(0x80 | 126)
            header.extend(struct.pack("!H", length))
        else:
            header.append(0x80 | 127)
            header.extend(struct.pack("!Q", length))
        header.extend(mask)
        masked = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
        sock.sendall(bytes(header) + masked)

        rx = bytearray(extra)

        def read_exact(n: int) -> bytes:
            while len(rx) < n:
                chunk = sock.recv(65536)
                if not chunk:
                    raise RuntimeError("CDP WebSocket closed before response completed")
                rx.extend(chunk)
            out = bytes(rx[:n])
            del rx[:n]
            return out

        fragments = bytearray()
        frag_opcode: int | None = None
        while True:
            b0, b1 = read_exact(2)
            fin = bool(b0 & 0x80)
            opcode = b0 & 0x0F
            is_masked = bool(b1 & 0x80)
            plen = b1 & 0x7F
            if plen == 126:
                plen = struct.unpack("!H", read_exact(2))[0]
            elif plen == 127:
                plen = struct.unpack("!Q", read_exact(8))[0]
            mask_key = read_exact(4) if is_masked else b""
            data = read_exact(plen)
            if is_masked:
                data = bytes(b ^ mask_key[i % 4] for i, b in enumerate(data))
            if opcode == 0x8:
                raise RuntimeError("CDP WebSocket closed by browser")
            if opcode == 0x9:
                # Control frames (ping) may arrive between fragmented data frames.
                pong = bytearray([0x8A, 0x80 | min(len(data), 125)])
                pmask = os.urandom(4)
                pong.extend(pmask)
                pong.extend(bytes(b ^ pmask[i % 4] for i, b in enumerate(data[:125])))
                sock.sendall(bytes(pong))
                continue
            if opcode == 0xA:
                # Ignore unsolicited pong frames.
                continue
            if opcode in (0x1, 0x2):
                fragments = bytearray(data)
                frag_opcode = opcode
            elif opcode == 0x0 and frag_opcode is not None:
                fragments.extend(data)
            else:
                continue

            if not fin:
                continue

            payload_bytes = bytes(fragments)
            fragments.clear()
            frag_opcode = None
            msg = json.loads(payload_bytes.decode("utf-8"))
            if isinstance(msg, dict) and msg.get("id") == 1:
                if "error" in msg:
                    raise RuntimeError(f"CDP RPC error: {msg['error']}")
                result = msg.get("result")
                return result if isinstance(result, dict) else {}
    finally:
        sock.close()


def fetch_cookies_from_cdp(cdp_url: str, timeout: float = 4.0) -> dict[str, str]:
    """Fetch x.com/twitter.com cookies via Chromium DevTools Protocol `Storage.getCookies`."""
    base = cdp_url.strip().rstrip("/")
    if not base:
        raise XError("x_cdp_unavailable", "No CDP URL configured", exit_code=2)
    try:
        with urllib.request.urlopen(f"{base}/json/version", timeout=timeout) as resp:
            info = json.loads(resp.read().decode("utf-8"))
    except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
        raise XError(
            "x_cdp_unavailable",
            f"Browser CDP endpoint {base} is unreachable: {exc}",
            exit_code=2,
            hint=f"Make sure your Chromium browser is running with remote debugging enabled at {base}.",
        ) from exc

    ws_url = info.get("webSocketDebuggerUrl") if isinstance(info, dict) else None
    if not isinstance(ws_url, str) or not ws_url:
        raise XError(
            "x_cdp_unavailable",
            f"Browser CDP endpoint {base}/json/version did not expose webSocketDebuggerUrl",
            exit_code=2,
        )

    try:
        result = _ws_cdp_call(ws_url, "Storage.getCookies", timeout=timeout)
    except Exception as exc:
        raise XError(
            "x_cdp_unavailable",
            f"Failed to read cookies from CDP ({base}): {exc}",
            exit_code=2,
        ) from exc

    raw_cookies = result.get("cookies")
    if not isinstance(raw_cookies, list):
        return {}

    extracted: dict[str, str] = {}
    for item in raw_cookies:
        if not isinstance(item, dict):
            continue
        domain = str(item.get("domain") or "").lstrip(".").lower()
        if not any(domain == d or domain.endswith("." + d) for d in _X_DOMAINS):
            continue
        name = str(item.get("name") or "").strip()
        value = str(item.get("value") or "").strip()
        if not name or not value:
            continue
        # Prefer x.com cookies over legacy twitter.com cookies when names collide.
        if name not in extracted or domain == "x.com":
            extracted[name] = value
    return extracted


def _load_cookies_from_file(path: Path) -> tuple[dict[str, str], float | None]:
    if not path.is_file():
        return {}, None
    try:
        raw = path.read_text(encoding="utf-8").strip()
    except OSError:
        return {}, None
    if not raw:
        return {}, None

    try:
        parsed = json.loads(raw)
    except ValueError:
        return parse_cookie_string(raw), path.stat().st_mtime

    if isinstance(parsed, dict):
        fetched_at_raw = parsed.get("fetched_at")
        fetched_at = float(fetched_at_raw) if isinstance(fetched_at_raw, (int, float)) else None
        if isinstance(parsed.get("cookies"), dict):
            return (
                {str(k): str(v) for k, v in parsed["cookies"].items() if k and v},
                fetched_at,
            )
        if isinstance(parsed.get("cookie_string"), str):
            return parse_cookie_string(parsed["cookie_string"]), fetched_at
        if "auth_token" in parsed and "ct0" in parsed:
            return (
                {str(k): str(v) for k, v in parsed.items() if isinstance(v, str) and v},
                fetched_at,
            )
    elif isinstance(parsed, list):
        # Support browser cookie JSON export format: [{"name": ..., "value": ..., "domain": ...}]
        out: dict[str, str] = {}
        for item in parsed:
            if not isinstance(item, dict):
                continue
            name = str(item.get("name") or "").strip()
            value = str(item.get("value") or "").strip()
            if name and value:
                out[name] = value
        return out, path.stat().st_mtime

    return {}, None


def save_cookie_cache(path: Path, cookies: dict[str, str], *, source: str) -> float:
    now = time.time()
    write_owner_only_json(
        path,
        {
            "fetched_at": now,
            "source": source,
            "cookies": cookies,
        },
    )
    return now


def resolve_cdp_url(config: XConfig, cdp_url_override: str | None = None) -> str:
    if cdp_url_override is not None:
        return cdp_url_override.strip()
    env_cdp = os.environ.get("KIT_X_CDP_URL", "").strip()
    if env_cdp:
        return env_cdp
    return config.cdp_url.strip()


def sync_cookies_from_cdp(
    config: XConfig,
    *,
    cdp_url_override: str | None = None,
) -> XCookieBundle:
    """Explicitly sync x.com cookies from Chromium CDP into the 0600 local cache."""
    cdp_url = resolve_cdp_url(config, cdp_url_override)
    if not cdp_url:
        raise XError(
            "x_cdp_unavailable",
            "No Chromium CDP URL configured (set [x].cdp_url, KIT_X_CDP_URL, or --cdp-url)",
            exit_code=2,
            hint="Configure [x].cdp_url = 'http://127.0.0.1:9222' in config.toml or pass --cdp-url.",
        )
    cookies = fetch_cookies_from_cdp(cdp_url)
    bundle = _bundle_from_cookie_map(cookies, source="cdp", fetched_at=time.time())
    if bundle is None:
        raise XError(
            "x_auth_missing",
            f"No logged-in x.com session (auth_token + ct0) found in browser at {cdp_url}",
            exit_code=2,
            hint="Open https://x.com in that browser, sign in, and retry 'kit x auth sync'.",
        )
    cache_path = default_cookie_cache_path(config)
    bundle.fetched_at = save_cookie_cache(cache_path, cookies, source="cdp")
    return bundle


def load_cookies(
    config: XConfig,
    *,
    force_refresh: bool = False,
    cdp_url_override: str | None = None,
) -> XCookieBundle:
    """Load X cookies using precedence: env -> fresh cache -> CDP sync -> stale cache."""
    if not force_refresh:
        env_cookie_str = os.environ.get("TWITTER_COOKIE_STRING", "").strip()
        if env_cookie_str:
            parsed = parse_cookie_string(env_cookie_str)
            bundle = _bundle_from_cookie_map(parsed, source="env")
            if bundle is not None:
                return bundle
        env_auth = os.environ.get("TWITTER_AUTH_TOKEN", "").strip()
        env_ct0 = os.environ.get("TWITTER_CT0", "").strip()
        if env_auth and env_ct0:
            return XCookieBundle(
                auth_token=env_auth,
                ct0=env_ct0,
                cookie_string=f"auth_token={env_auth}; ct0={env_ct0}",
                source="env",
                cookie_count=2,
            )

    env_file = os.environ.get("TWITTER_COOKIES_FILE", "").strip()
    if env_file and not force_refresh:
        file_cookies, fetched_at = _load_cookies_from_file(Path(env_file).expanduser())
        bundle = _bundle_from_cookie_map(file_cookies, source="file", fetched_at=fetched_at)
        if bundle is not None:
            return bundle

    cache_path = default_cookie_cache_path(config)
    cached_cookies, cached_at = _load_cookies_from_file(cache_path)
    cached_bundle = _bundle_from_cookie_map(
        cached_cookies,
        source="cache",
        fetched_at=cached_at,
    )
    ttl = max(0, config.cookie_cache_ttl_seconds)
    cache_is_fresh = (
        cached_bundle is not None
        and cached_at is not None
        and (time.time() - cached_at) <= ttl
    )

    if cache_is_fresh and not force_refresh:
        assert cached_bundle is not None
        return cached_bundle

    cdp_url = resolve_cdp_url(config, cdp_url_override)
    cdp_error: XError | None = None
    if cdp_url:
        try:
            return sync_cookies_from_cdp(config, cdp_url_override=cdp_url)
        except XError as exc:
            cdp_error = exc

    if cached_bundle is not None and not force_refresh:
        cached_bundle.stale_cache = True
        return cached_bundle

    if cdp_error is not None:
        raise cdp_error

    raise XError(
        "x_auth_missing",
        "No X session cookies available",
        exit_code=2,
        hint=(
            "Configure [x].cdp_url in config.toml and run 'kit x auth sync', "
            "or set TWITTER_AUTH_TOKEN + TWITTER_CT0 (or TWITTER_COOKIE_STRING)."
        ),
    )
