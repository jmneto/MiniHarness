"""Responses API requests, streaming, response parsing, and retries."""

from __future__ import annotations

import http.client
import json
import socket
import threading
import urllib.parse

from . import auth
from .auth import Cancelled, Emit, TokenProvider, parse_retry_after, redact
from .config import Config

NON_RETRYABLE_CODES = frozenset(
    code.lower()
    for code in (
        "insufficient_quota",
        "quota_exceeded",
        "usage_limit_reached",
        "billing_hard_limit_reached",
        "invalid_api_key",
        "authentication_error",
        "permission_error",
        "invalid_request_error",
        "model_not_found",
        "DeploymentNotFound",
        "content_policy_violation",
        "content_filter",
    )
)
CONTEXT_CODE = "context_length_exceeded"
RETRYABLE_STATUS = frozenset({429, 500, 502, 503, 504})
RETRYABLE_STREAM_CODES = frozenset(
    {"rate_limit_exceeded", "server_error", "internal_error", "server_overloaded", "overloaded",
     "service_unavailable", "timeout", "too_many_requests"}
)
STRIP_ID_TYPES = frozenset({"message", "reasoning", "function_call"})


class ApiError(Exception):
    """A model call that will not be retried here.

    kind is "context" (the context does not fit), "bad_request" (an HTTP 400 the
    agent examines), or "fatal" (end the turn).
    """

    def __init__(self, kind: str, status: int | None, code: str | None, message: str):
        super().__init__(message)
        self.kind = kind
        self.status = status
        self.code = code
        self.message = message

    def describe(self) -> str:
        head = " ".join(part for part in (f"HTTP {self.status}" if self.status else "", self.code or "") if part)
        return f"{head}: {self.message}" if head else self.message


class _Transient(Exception):
    def __init__(self, status: int | None, code: str | None, message: str, retry_after: float | None = None,
                 lost: bool = False):
        super().__init__(message)
        self.status, self.code, self.message, self.retry_after, self.lost = status, code, message, retry_after, lost

    def describe(self) -> str:
        if self.lost:
            return "connection lost"
        parts = [f"HTTP {self.status}" if self.status else "", self.code or ""]
        head = " ".join(part for part in parts if part)
        return head or self.message


class _Unauthorized(Exception):
    def __init__(self, code: str | None, message: str):
        super().__init__(message)
        self.code, self.message = code, message


class _NotJson(Exception):
    def __init__(self, status: int):
        super().__init__("the response body is not JSON")
        self.status = status


def outbound_items(items: list[dict]) -> list[dict]:
    """The copy of the transcript that is sent: ids removed, unusable reasoning omitted."""
    result = []
    for item in items:
        kind = item.get("type")
        if kind == "reasoning" and not item.get("encrypted_content"):
            continue
        if kind in STRIP_ID_TYPES and "id" in item:
            item = {key: value for key, value in item.items() if key != "id"}
        result.append(item)
    return result


def build_request(config: Config, instructions: str, tools: list[dict], items: list[dict]) -> dict:
    return {
        "model": config.deployment,
        "instructions": instructions,
        "input": outbound_items(items),
        "tools": tools,
        "parallel_tool_calls": True,
        "reasoning": {"effort": config.reasoning_effort},
        "store": False,
        "include": ["reasoning.encrypted_content"],
        "stream": True,
    }


def _error_fields(body: bytes) -> tuple[str | None, str]:
    text = body.decode("utf-8", "replace")
    try:
        data = json.loads(text)
    except ValueError:
        return None, text.strip()[:1000] or "no details"
    error = data.get("error") if isinstance(data, dict) else None
    if isinstance(error, dict):
        code = error.get("code")
        return (str(code) if code is not None else None), str(error.get("message") or text[:1000])
    if isinstance(error, str):
        return None, error
    return None, text.strip()[:1000]


def _classify_code(code: str | None, status: int | None, message: str) -> ApiError | None:
    lowered = (code or "").lower()
    if lowered == CONTEXT_CODE:
        return ApiError("context", status, code, message)
    if lowered in NON_RETRYABLE_CODES:
        return ApiError("fatal", status, code, message)
    return None


def _classify_http(status: int, body: bytes, retry_after: str | None) -> Exception:
    code, message = _error_fields(body)
    by_code = _classify_code(code, status, message)
    if by_code:
        return by_code
    if status in RETRYABLE_STATUS:
        return _Transient(status, code, message, parse_retry_after(retry_after))
    if status == 401:
        return _Unauthorized(code, message)
    if status == 400:
        return ApiError("bad_request", status, code, message)
    return ApiError("fatal", status, code, message)


def _classify_event_error(error: dict) -> Exception:
    code = error.get("code")
    code = str(code) if code is not None else None
    message = str(error.get("message") or "the model call failed")
    by_code = _classify_code(code, None, message)
    if by_code:
        return by_code
    if code is None or code.lower() in RETRYABLE_STREAM_CODES:
        return _Transient(None, code, message)
    return ApiError("fatal", None, code, message)


class ModelClient:
    def __init__(self, config: Config, tokens: TokenProvider):
        self.config = config
        self.tokens = tokens
        url = urllib.parse.urlsplit(config.endpoint + "/responses")
        self._https = url.scheme == "https"
        self._host = url.hostname or ""
        self._port = url.port
        self._path = url.path + (f"?{url.query}" if url.query else "")
        self._conn: http.client.HTTPConnection | None = None
        self._conn_lock = threading.Lock()

    def abort(self) -> None:
        """Close the open connection so a blocked read in the worker thread returns."""
        with self._conn_lock:
            conn = self._conn
        if conn is not None and conn.sock is not None:
            try:
                conn.sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                conn.close()
            except OSError:
                pass

    def create(self, body: dict, emit: Emit, cancel: threading.Event) -> dict:
        """One logical model call, with the retries that need no transcript change."""
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        retries = 0
        reauthorized = False
        retried_not_json = False
        while True:
            if cancel.is_set():
                raise Cancelled()
            token = self.tokens.get_token(cancel, emit)
            if cancel.is_set():
                raise Cancelled()
            try:
                return self._attempt(data, token, emit, cancel)
            except _Transient as exc:
                if retries >= auth.MAX_RETRIES:
                    raise ApiError("fatal", exc.status, exc.code,
                                   f"{exc.message} (gave up after {auth.MAX_RETRIES} retries)") from None
                retries += 1
                wait = exc.retry_after if exc.retry_after is not None else auth.BACKOFF_S[retries - 1]
                emit(("retry", {"status": exc.status, "code": exc.code, "wait_s": wait, "attempt": retries,
                                "reason": redact(exc.describe(), self.tokens.secrets()), "lost": exc.lost}))
                if cancel.wait(wait):
                    raise Cancelled() from None
            except _Unauthorized as exc:
                if reauthorized:
                    raise ApiError("fatal", 401, exc.code, exc.message) from None
                reauthorized = True
                self.tokens.invalidate()
            except _NotJson as exc:
                if retried_not_json:
                    raise ApiError("fatal", exc.status, None, "the response body is not JSON") from None
                retried_not_json = True

    def _attempt(self, data: bytes, token: str, emit: Emit, cancel: threading.Event) -> dict:
        timeout = self.config.request_timeout_s
        if self._https:
            conn: http.client.HTTPConnection = http.client.HTTPSConnection(self._host, self._port, timeout=timeout)
        else:
            conn = http.client.HTTPConnection(self._host, self._port, timeout=timeout)
        streaming = False
        try:
            conn.connect()
            with self._conn_lock:
                self._conn = conn
            # abort() runs after cancel is set: either it sees this connection or this check sees the cancel.
            if cancel.is_set():
                raise Cancelled()
            headers = {
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json",
                "User-Agent": "miniharness",
                "Accept": "text/event-stream",
            }
            conn.request("POST", self._path, body=data, headers=headers)
            response = conn.getresponse()
            if response.status != 200:
                raise _classify_http(response.status, response.read(), response.getheader("Retry-After"))
            if "text/event-stream" in (response.getheader("Content-Type") or ""):
                streaming = True
                return self._read_stream(response, emit, cancel)
            raw = response.read()
            try:
                result = json.loads(raw)
            except ValueError:
                raise _NotJson(response.status) from None
            if not isinstance(result, dict):
                raise _NotJson(response.status)
            if result.get("status") == "failed":
                raise _classify_event_error(result.get("error") or {})
            return result
        except (OSError, http.client.HTTPException) as exc:
            if cancel.is_set():
                raise Cancelled() from None
            raise _Transient(None, None, f"{type(exc).__name__}: {exc}", lost=streaming) from None
        finally:
            with self._conn_lock:
                if self._conn is conn:
                    self._conn = None
            conn.close()

    def _read_stream(self, response: http.client.HTTPResponse, emit: Emit, cancel: threading.Event) -> dict:
        data_lines: list[str] = []
        while True:
            if cancel.is_set():
                raise Cancelled()
            raw = response.readline()
            if not raw:
                break
            line = raw.decode("utf-8", "replace").rstrip("\r\n")
            if line:
                name, _, value = line.partition(":")
                if name == "data":
                    data_lines.append(value[1:] if value.startswith(" ") else value)
                continue
            if data_lines:
                final = self._dispatch("\n".join(data_lines), emit)
                data_lines = []
                if final is not None:
                    return final
        if data_lines:
            final = self._dispatch("\n".join(data_lines), emit)
            if final is not None:
                return final
        raise _Transient(None, None, "the stream ended before its final event", lost=True)

    @staticmethod
    def _dispatch(data: str, emit: Emit) -> dict | None:
        if data == "[DONE]":
            return None
        try:
            event = json.loads(data)
        except ValueError:
            return None
        if not isinstance(event, dict):
            return None
        kind = event.get("type")
        if kind == "response.output_text.delta":
            emit(("delta", str(event.get("delta") or "")))
        elif kind in ("response.completed", "response.incomplete"):
            final = event.get("response")
            if isinstance(final, dict):
                return final
        elif kind == "response.failed":
            raise _classify_event_error((event.get("response") or {}).get("error") or {})
        elif kind == "error":
            nested = event.get("error")
            raise _classify_event_error(nested if isinstance(nested, dict) else event)
        return None
