"""Structured error classification for X (Twitter) internal API calls."""

from __future__ import annotations

import json
import time
from typing import Any

from assistant_tools.utils import AssistantToolsError


class XError(AssistantToolsError):
    """Structured error carrying machine-readable code, HTTP/X codes, and recovery hint."""

    def __init__(
        self,
        code: str,
        message: str,
        *,
        exit_code: int = 1,
        http_status: int | None = None,
        x_code: int | None = None,
        retry_after_seconds: int | None = None,
        hint: str | None = None,
        retriable_auth: bool = False,
    ) -> None:
        super().__init__(message, error_type=code, exit_code=exit_code, status_code=http_status)
        self.code = code
        self.http_status = http_status
        self.x_code = x_code
        self.retry_after_seconds = retry_after_seconds
        self.hint = hint
        self.retriable_auth = retriable_auth

    def meta_details(self) -> dict[str, Any]:
        details: dict[str, Any] = {}
        if self.http_status is not None:
            details["http_status"] = self.http_status
        if self.x_code is not None:
            details["x_error_code"] = self.x_code
        if self.retry_after_seconds is not None:
            details["retry_after_seconds"] = self.retry_after_seconds
        if self.hint:
            details["hint"] = self.hint
        return details


def _parse_reset_seconds(headers: dict[str, str] | None) -> int | None:
    if not headers:
        return None
    lower = {k.lower(): v for k, v in headers.items()}
    retry_after = lower.get("retry-after")
    if retry_after:
        try:
            return max(1, int(float(retry_after)))
        except ValueError:
            pass
    reset_ts = lower.get("x-rate-limit-reset")
    if reset_ts:
        try:
            delta = int(float(reset_ts) - time.time())
            return max(1, delta)
        except ValueError:
            pass
    return None


def _extract_x_errors(body_text: str) -> list[dict[str, Any]]:
    try:
        parsed = json.loads(body_text)
    except (ValueError, TypeError):
        return []
    if not isinstance(parsed, dict):
        return []
    errors = parsed.get("errors")
    if isinstance(errors, list):
        return [e for e in errors if isinstance(e, dict)]
    return []


def _looks_like_waf_or_ip_block(status_code: int, body_text: str, headers: dict[str, str] | None) -> bool:
    lower_headers = {k.lower(): v.lower() for k, v in (headers or {}).items()}
    if lower_headers.get("cf-mitigated") == "challenge":
        return True
    head = body_text[:1500].lower()
    if status_code in (403, 429, 503) and (
        "<html" in head or "<!doctype html" in head
    ):
        markers = (
            "just a moment",
            "attention required",
            "cloudflare",
            "access denied",
            "enable javascript and cookies",
            "something went wrong, but don’t fret",
            "verify you are human",
        )
        if any(m in head for m in markers):
            return True
    return False


def classify_x_error_code(
    x_code: int,
    x_message: str,
    *,
    http_status: int | None = None,
    headers: dict[str, str] | None = None,
) -> XError:
    """Map an X API JSON error code into a typed XError with recovery hint."""
    retry_after = _parse_reset_seconds(headers)

    if x_code in (32, 89, 239):
        return XError(
            "x_auth_expired",
            f"X authentication failed (code {x_code}): {x_message}",
            exit_code=2,
            http_status=http_status,
            x_code=x_code,
            hint="Session cookies expired or were revoked. Log into x.com in your browser and run 'kit x auth sync', or refresh TWITTER_AUTH_TOKEN/TWITTER_CT0.",
            retriable_auth=True,
        )

    if x_code == 353:
        return XError(
            "x_csrf_invalid",
            f"X CSRF token (ct0) mismatch (code 353): {x_message}",
            exit_code=2,
            http_status=http_status,
            x_code=x_code,
            hint="Cookie ct0 is out of sync with auth_token. Run 'kit x auth sync' to pull fresh cookies.",
            retriable_auth=True,
        )

    if x_code in (64, 141, 326):
        return XError(
            "x_account_locked",
            f"X account is locked, restricted, or suspended (code {x_code}): {x_message}",
            exit_code=3,
            http_status=http_status,
            x_code=x_code,
            hint="Open x.com in your browser to inspect the lock/captcha or suspension notice before running more actions.",
        )

    if x_code in (226, 344):
        return XError(
            "x_automation_blocked",
            f"X anti-automation rejected the action (code {x_code}): {x_message}",
            exit_code=3,
            http_status=http_status,
            x_code=x_code,
            hint="Stop retrying immediately and cool down (15-60+ minutes). Check x.com in the browser if a verification prompt appeared.",
        )

    if x_code in (88, 348, 349):
        wait_hint = (
            f"Wait ~{retry_after}s before retrying."
            if retry_after
            else "Wait 15+ minutes before retrying."
        )
        return XError(
            "x_rate_limited",
            f"X rate limit reached (code {x_code}): {x_message}",
            exit_code=4,
            http_status=http_status or 429,
            x_code=x_code,
            retry_after_seconds=retry_after,
            hint=wait_hint,
        )

    if x_code in (34, 50, 63, 144):
        return XError(
            "x_not_found",
            f"X resource not found or unavailable (code {x_code}): {x_message}",
            exit_code=3,
            http_status=http_status or 404,
            x_code=x_code,
        )

    if x_code == 187:
        return XError(
            "x_duplicate_tweet",
            f"Duplicate post rejected by X (code 187): {x_message}",
            exit_code=3,
            http_status=http_status,
            x_code=x_code,
        )

    if x_code in (139, 327):
        return XError(
            "x_already_done",
            f"Action was already completed (code {x_code}): {x_message}",
            exit_code=0,
            http_status=http_status,
            x_code=x_code,
        )

    if x_code in (136, 179, 200, 220, 385, 433):
        return XError(
            "x_forbidden",
            f"X denied access to this resource/action (code {x_code}): {x_message}",
            exit_code=3,
            http_status=http_status or 403,
            x_code=x_code,
        )

    return XError(
        "x_api_error",
        f"X API error (code {x_code}): {x_message}",
        exit_code=4,
        http_status=http_status,
        x_code=x_code,
    )


def classify_http_error(
    status_code: int,
    body_text: str,
    headers: dict[str, str] | None = None,
) -> XError:
    """Classify an HTTP error response from X into a rich XError."""
    if _looks_like_waf_or_ip_block(status_code, body_text, headers):
        return XError(
            "x_ip_or_waf_blocked",
            f"X edge/WAF blocked the request (HTTP {status_code})",
            exit_code=4,
            http_status=status_code,
            hint="IP, VPN exit, or TLS fingerprint was challenged/blocked by Cloudflare/X WAF. Check your IP/routing or open x.com in the browser.",
        )

    x_errors = _extract_x_errors(body_text)
    if x_errors:
        first = x_errors[0]
        raw_code = first.get("code")
        msg = str(first.get("message") or body_text[:200]).strip()
        if isinstance(raw_code, int) and raw_code > 0:
            return classify_x_error_code(raw_code, msg, http_status=status_code, headers=headers)

    retry_after = _parse_reset_seconds(headers)
    snippet = body_text.strip().replace("\n", " ")[:240]

    if status_code == 401:
        return XError(
            "x_auth_expired",
            f"X authentication failed (HTTP 401): {snippet or 'Unauthorized'}",
            exit_code=2,
            http_status=401,
            hint="Session cookies expired or invalid. Run 'kit x auth sync' with your browser logged into x.com.",
            retriable_auth=True,
        )

    if status_code == 403:
        lower = snippet.lower()
        if "csrf" in lower or "ct0" in lower:
            return XError(
                "x_csrf_invalid",
                f"X CSRF validation failed (HTTP 403): {snippet}",
                exit_code=2,
                http_status=403,
                hint="Run 'kit x auth sync' to refresh ct0.",
                retriable_auth=True,
            )
        return XError(
            "x_forbidden",
            f"X rejected request (HTTP 403): {snippet or 'Forbidden'}",
            exit_code=3,
            http_status=403,
            hint="Check if the session expired, account is restricted, or target is private/blocked.",
            retriable_auth=True,
        )

    if status_code == 429:
        wait_hint = (
            f"Rate limited by X. Retry after ~{retry_after}s."
            if retry_after
            else "Rate limited by X. Wait 15+ minutes before retrying."
        )
        return XError(
            "x_rate_limited",
            f"X rate limit exceeded (HTTP 429): {snippet or 'Too Many Requests'}",
            exit_code=4,
            http_status=429,
            retry_after_seconds=retry_after,
            hint=wait_hint,
        )

    if status_code == 404:
        return XError(
            "x_not_found",
            f"X endpoint or resource not found (HTTP 404): {snippet or 'Not Found'}",
            exit_code=3,
            http_status=404,
        )

    return XError(
        "x_api_error",
        f"X API returned HTTP {status_code}: {snippet or 'Unknown error'}",
        exit_code=4,
        http_status=status_code,
    )


def classify_network_error(exc: Exception) -> XError:
    """Classify transport/DNS/TLS/timeout failures clearly."""
    raw = str(exc).strip()
    lower = raw.lower()
    if any(k in lower for k in ("timed out", "timeout")):
        hint = "Request to x.com timed out. Check internet/VPN routing."
    elif any(k in lower for k in ("resolve", "dns", "nodename", "name or service")):
        hint = "Could not resolve x.com DNS. Check network/DNS settings."
    elif any(k in lower for k in ("ssl", "tls", "certificate", "handshake")):
        hint = "TLS handshake with x.com failed. Check VPN/proxy/MITM interception."
    elif any(k in lower for k in ("refused", "reset", "unreachable", "proxy")):
        hint = "Connection to x.com failed or was reset. Check IP/VPN routing."
    else:
        hint = "Network request to x.com failed. Check connectivity and routing."
    return XError(
        "x_network_error",
        f"Network error talking to X: {raw}",
        exit_code=4,
        hint=hint,
    )
