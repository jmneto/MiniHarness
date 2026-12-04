"""Entra ID client-credentials token, cached in memory only."""

from __future__ import annotations

import http.client
import json
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Callable

from .config import Config

SCOPE = "https://cognitiveservices.azure.com/.default"
REFRESH_MARGIN_S = 300
# Shared by token and model calls.
BACKOFF_S = [2, 4, 8, 16, 32]
MAX_RETRIES = 5

Emit = Callable[[tuple], None]


class AuthError(Exception):
    """The token service refused or could not be reached; the turn ends."""


class Cancelled(Exception):
    """The user interrupted the call; the worker thread stops quietly."""


def parse_retry_after(value: str | None) -> float | None:
    if not value:
        return None
    try:
        seconds = float(value.strip())
    except ValueError:
        return None
    return seconds if seconds >= 0 else None


def redact(text: str, secrets: list[str | None]) -> str:
    """Remove credentials from text shown to the user or written to the journal."""
    for secret in secrets:
        if secret:
            text = text.replace(secret, "***")
    return re.sub(r"(?i)(bearer\s+)[A-Za-z0-9\-._~+/=]+", r"\1***", text)


class TokenProvider:
    def __init__(self, config: Config, clock: Callable[[], float] = time.monotonic):
        self._config = config
        self._clock = clock
        self._lock = threading.Lock()
        self._token: str | None = None
        self._refresh_at = 0.0
        self._issued: list[str] = []

    def secrets(self) -> list[str]:
        return [self._config.client_secret, *self._issued]

    def invalidate(self) -> None:
        with self._lock:
            self._token = None

    def get_token(self, cancel: threading.Event | None = None, emit: Emit | None = None) -> str:
        cancel = cancel or threading.Event()
        with self._lock:
            if self._token and self._clock() < self._refresh_at:
                return self._token
        token, expires_in = self._fetch(cancel, emit or (lambda event: None))
        with self._lock:
            self._token = token
            self._issued.append(token)
            self._refresh_at = self._clock() + expires_in - REFRESH_MARGIN_S
        return token

    def _fetch(self, cancel: threading.Event, emit: Emit) -> tuple[str, float]:
        cfg = self._config
        url = f"{cfg.authority_host}/{urllib.parse.quote(cfg.tenant_id)}/oauth2/v2.0/token"
        form = urllib.parse.urlencode(
            {
                "grant_type": "client_credentials",
                "client_id": cfg.client_id,
                "client_secret": cfg.client_secret,
                "scope": SCOPE,
            }
        ).encode("ascii")
        attempt = 0
        while True:
            if cancel.is_set():
                raise Cancelled()
            status: int | None = None
            retry_after = None
            body = b""
            failure = ""
            request = urllib.request.Request(
                url,
                data=form,
                method="POST",
                headers={"Content-Type": "application/x-www-form-urlencoded", "Accept": "application/json"},
            )
            try:
                with urllib.request.urlopen(request, timeout=min(cfg.request_timeout_s, 60)) as response:
                    status = response.status
                    body = response.read()
            except urllib.error.HTTPError as exc:
                status = exc.code
                retry_after = parse_retry_after(exc.headers.get("Retry-After") if exc.headers else None)
                try:
                    body = exc.read()
                except OSError:
                    body = b""
                finally:
                    exc.close()
            except (OSError, http.client.HTTPException) as exc:
                failure = f"{type(exc).__name__}: {exc}"

            if status == 200:
                try:
                    data = json.loads(body)
                    token = str(data["access_token"])
                    expires_in = float(data.get("expires_in", 3600))
                except (ValueError, KeyError, TypeError):
                    raise AuthError("token service: the response did not contain an access_token") from None
                return token, expires_in

            if status is None or status >= 500:
                reason = f"token service HTTP {status}" if status else f"token service unreachable ({failure})"
                if attempt >= MAX_RETRIES:
                    raise AuthError(redact(f"{reason}; gave up after {MAX_RETRIES} retries", self.secrets()))
                attempt += 1
                wait = retry_after if retry_after is not None else BACKOFF_S[attempt - 1]
                emit(("retry", {"status": status, "code": None, "wait_s": wait, "attempt": attempt,
                                "reason": redact(reason, self.secrets()), "lost": False}))
                if cancel.wait(wait):
                    raise Cancelled()
                continue

            # The request body holds the secret, so only the service's own error fields are shown.
            error, description = "", ""
            try:
                data = json.loads(body)
                error = str(data.get("error") or "")
                description = str(data.get("error_description") or "")
            except (ValueError, AttributeError):
                description = body.decode("utf-8", "replace")[:500]
            detail = ": ".join(part for part in (error, description) if part) or "no details"
            raise AuthError(redact(f"token service HTTP {status}: {detail}", self.secrets()))
