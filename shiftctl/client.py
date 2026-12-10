"""HTTP client for the traffic API: shared rate limit, retries, pagination, safe writes."""

import http.client
import json
import os
import random
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from email.message import Message
from typing import Any
from urllib.parse import quote, urlencode

MAX_ATTEMPTS = 5
BASE_BACKOFF_SECONDS = 0.5
MAX_BACKOFF_SECONDS = 8.0
MAX_RETRY_AFTER_SECONDS = 60.0  # honour the server, but never hang for minutes
DEFAULT_RATE_PER_SECOND = 4.0  # below the mock's 5 req/s

# Hook signatures used by observability (Phase 5)
RequestHook = Callable[[str, str], None]  # (method, status)
RetryHook = Callable[[str, str, str, int, float], None]  # (reason, method, path, attempt, delay)
# Retry reasons: rate_limited | server_error | timeout | connection | unconfirmed_write


# --- Errors ---


class ApiError(Exception):
    """Non-retryable API failure (or a malformed response)."""

    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


class AuthError(ApiError):
    """401: bad or missing token."""


class NotFoundError(ApiError):
    """404: the record does not exist."""


class ConflictError(ApiError):
    """412 or a foreign change: someone else changed the record."""

    def __init__(self, message: str, current: "Record | None" = None) -> None:
        super().__init__(message, status=412)
        self.current = current


class RetriesExhaustedError(ApiError):
    """Retryable failures continued past the attempt cap."""

    def __init__(self, message: str, reason: str, status: int | None = None) -> None:
        super().__init__(message, status=status)
        self.reason = reason


class TokenError(Exception):
    """The token environment variable is missing or empty."""


class StopRequested(Exception):
    """A shutdown signal arrived while waiting."""


class WriteOutcomeUnknown(StopRequested):
    """Stopped after an unclear PUT, before confirming whether it landed."""


class _AmbiguousWrite(Exception):
    """A PUT got a 5xx or timeout, so it may or may not have landed."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


# --- Data types ---


@dataclass(frozen=True)
class Record:
    """One hostname record; etag is None when it came from the list endpoint."""

    hostname: str
    weights: dict[str, int]
    version: int
    updated_by: str
    etag: str | None


@dataclass(frozen=True)
class CdnStats:
    """Health sample for one CDN."""

    requests: int
    errors_5xx: int


@dataclass(frozen=True)
class _Response:
    """A decoded HTTP response."""

    status: int
    body: Any
    etag: str | None


# --- Token & rate limit ---


def read_token(env_name: str, environ: Mapping[str, str] | None = None) -> str:
    """Read the API token from the named environment variable (never from flags)."""
    env = os.environ if environ is None else environ
    token = env.get(env_name, "").strip()
    if not token:
        raise TokenError(f"environment variable {env_name} is not set")
    return token


class RateLimiter:
    """Thread-safe token bucket shared by all workers."""

    def __init__(self, rate: float = DEFAULT_RATE_PER_SECOND, burst: float = 1.0) -> None:
        self._rate = rate
        self._burst = burst
        self._tokens = burst
        self._last = time.monotonic()
        self._lock = threading.Lock()

    def acquire(self, stop: threading.Event) -> None:
        """Block until a request may be sent; raise StopRequested if stopped meanwhile."""
        while True:
            # Refill and try to take a token
            with self._lock:
                now = time.monotonic()
                self._tokens = min(self._burst, self._tokens + (now - self._last) * self._rate)
                self._last = now
                if self._tokens >= 1:
                    self._tokens -= 1
                    return
                wait = (1 - self._tokens) / self._rate
            # Sleep outside the lock so other workers can refill too
            if stop.wait(wait):
                raise StopRequested("stopped while waiting for the rate limiter")


# --- Client ---


class TrafficClient:
    """Traffic API client; one instance is shared by all worker threads."""

    def __init__(
        self,
        base_url: str,
        token: str,
        *,
        timeout: float,
        limiter: RateLimiter | None = None,
        stop: threading.Event | None = None,
        max_attempts: int = MAX_ATTEMPTS,
        base_backoff: float = BASE_BACKOFF_SECONDS,
        max_backoff: float = MAX_BACKOFF_SECONDS,
        rng: random.Random | None = None,
        on_request: RequestHook | None = None,
        on_retry: RetryHook | None = None,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._token = token
        self._timeout = timeout
        self._limiter = limiter or RateLimiter()
        self._stop = stop or threading.Event()
        self._max_attempts = max_attempts
        self._base_backoff = base_backoff
        self._max_backoff = max_backoff
        self._rng = rng or random.Random()
        self._on_request = on_request or (lambda method, status: None)
        self._on_retry = on_retry or (lambda *event: None)

    def __repr__(self) -> str:
        return f"TrafficClient(base_url={self._base_url!r})"  # never show the token

    # --- Public API ---

    def list_records(self) -> list[Record]:
        """Fetch every record, following next_cursor until null; no partial results."""
        records: list[Record] = []
        cursor: str | None = None
        seen: set[str] = set()
        while True:
            # Fetch one page
            query = {"cursor": cursor} if cursor else None
            body = self._request("GET", "/v1/records", query=query).body
            if not isinstance(body, dict) or not isinstance(body.get("items"), list):
                raise ApiError("malformed list response")
            records.extend(_parse_record(item, etag=None) for item in body["items"])
            # Follow the cursor; guard against a server that loops
            cursor = body.get("next_cursor")
            if cursor is None:
                return records
            if not isinstance(cursor, str) or cursor in seen:
                raise ApiError("invalid or repeated next_cursor")
            seen.add(cursor)

    def get_record(self, hostname: str) -> Record:
        """GET one record with its ETag."""
        response = self._request("GET", _record_path(hostname))
        return _parse_record(response.body, etag=response.etag)

    def put_record(self, hostname: str, weights: dict[str, int], change_id: str, etag: str) -> Record:
        """Write weights with If-Match; after an unclear 5xx/timeout, re-read before retrying."""
        path = _record_path(hostname)
        payload = {"weights": weights, "change_id": change_id}
        for attempt in range(1, self._max_attempts + 1):
            # Try the write; only 429 is retried inside _request
            try:
                response = self._request(
                    "PUT", path, payload=payload, headers={"If-Match": etag}, retry_server_errors=False
                )
                return _parse_record(response.body, etag=response.etag)
            except _AmbiguousWrite as exc:
                reason = exc.reason
            # Re-read to learn whether the write landed
            try:
                current = self.get_record(hostname)
            except StopRequested as exc:
                raise WriteOutcomeUnknown(f"stopped before confirming {change_id}") from exc
            if current.updated_by == change_id and _same_weights(current.weights, weights):
                return current
            if current.etag != etag:
                raise ConflictError(f"{hostname} changed by {current.updated_by!r}", current=current)
            # Unchanged at our version: safe to send again
            if attempt < self._max_attempts:
                self._wait("unconfirmed_write", "PUT", path, attempt, self._backoff(attempt))
        raise RetriesExhaustedError(f"PUT {path} failed after {self._max_attempts} attempts", reason)

    def get_health(self, hostname: str) -> dict[str, CdnStats]:
        """GET the health sample for one hostname, per CDN."""
        body = self._request("GET", f"/v1/health/{quote(hostname, safe='')}").body
        try:
            return {
                str(cdn): CdnStats(requests=int(s["requests"]), errors_5xx=int(s["errors_5xx"]))
                for cdn, s in body["cdns"].items()
            }
        except (KeyError, TypeError, ValueError, AttributeError) as exc:
            raise ApiError(f"malformed health response for {hostname}") from exc

    # --- Request loop ---

    def _request(
        self,
        method: str,
        path: str,
        *,
        query: dict[str, str] | None = None,
        payload: Any = None,
        headers: dict[str, str] | None = None,
        retry_server_errors: bool = True,
    ) -> _Response:
        """Send with rate limiting and retries; raise a typed error on failure."""
        url = self._base_url + path + (f"?{urlencode(query)}" if query else "")
        reason, last_status = "", None
        for attempt in range(1, self._max_attempts + 1):
            # Wait for the shared rate limiter
            self._limiter.acquire(self._stop)

            # Send once; transport failures become a retry reason
            try:
                status, headers_in, raw = self._send(method, url, payload, headers or {})
            except (TimeoutError, urllib.error.URLError, ConnectionError, http.client.HTTPException) as exc:
                reason = "timeout" if _is_timeout(exc) else "connection"
                self._on_request(method, reason)
                if not retry_server_errors:
                    raise _AmbiguousWrite(reason) from exc
                delay = self._backoff(attempt)
            else:
                # Classify the status
                self._on_request(method, str(status))
                last_status = status
                if 200 <= status < 300:
                    return _Response(status, _decode(raw, strict=True), headers_in.get("ETag"))
                if status == 429:
                    reason, delay = "rate_limited", _retry_after(headers_in.get("Retry-After"))
                elif status >= 500:
                    if not retry_server_errors:
                        raise _AmbiguousWrite(f"status {status}")
                    reason, delay = "server_error", self._backoff(attempt)
                else:
                    raise _error_for(status, method, path, _decode(raw, strict=False), headers_in)

            # Wait before the next attempt, unless the cap is reached
            if attempt < self._max_attempts:
                self._wait(reason, method, path, attempt, delay)
        raise RetriesExhaustedError(
            f"{method} {path} failed after {self._max_attempts} attempts ({reason})", reason, last_status
        )

    def _send(
        self, method: str, url: str, payload: Any, headers: dict[str, str]
    ) -> tuple[int, Message, bytes]:
        """One HTTP round trip; error statuses are returned, not raised."""
        data = json.dumps(payload).encode() if payload is not None else None
        all_headers = {"Authorization": f"Bearer {self._token}", "Accept": "application/json", **headers}
        if data is not None:
            all_headers["Content-Type"] = "application/json"
        request = urllib.request.Request(url, data=data, method=method, headers=all_headers)
        try:
            with urllib.request.urlopen(request, timeout=self._timeout) as response:
                return response.status, response.headers, response.read()
        except urllib.error.HTTPError as exc:
            with exc:
                return exc.code, exc.headers, exc.read()

    def _backoff(self, attempt: int) -> float:
        """Exponential backoff with jitter, capped at max_backoff."""
        ceiling = min(self._max_backoff, self._base_backoff * 2 ** (attempt - 1))
        return ceiling * self._rng.uniform(0.5, 1.0)

    def _wait(self, reason: str, method: str, path: str, attempt: int, delay: float) -> None:
        """Report the retry, then sleep; a stop signal cuts the sleep short."""
        self._on_retry(reason, method, path, attempt, delay)
        if self._stop.wait(delay):
            raise StopRequested(f"stopped while retrying {method} {path}")


# --- Helpers ---


def _record_path(hostname: str) -> str:
    """Path of one record."""
    return f"/v1/records/{quote(hostname, safe='')}"


def _same_weights(a: Mapping[str, int], b: Mapping[str, int]) -> bool:
    """Compare weights, treating a missing CDN as 0."""
    return all(a.get(cdn, 0) == b.get(cdn, 0) for cdn in set(a) | set(b))


def _is_timeout(exc: BaseException) -> bool:
    """True for socket timeouts, also when wrapped in URLError."""
    return isinstance(exc, TimeoutError) or isinstance(getattr(exc, "reason", None), TimeoutError)


def _retry_after(value: str | None) -> float:
    """Seconds from a Retry-After header (default 1, clamped)."""
    try:
        seconds = float(value) if value is not None else 1.0
    except ValueError:
        seconds = 1.0  # HTTP-date form is not used by this API
    return min(max(seconds, 0.0), MAX_RETRY_AFTER_SECONDS)


def _decode(raw: bytes, *, strict: bool) -> Any:
    """Parse a JSON body; strict raises ApiError, lenient returns None."""
    try:
        return json.loads(raw) if raw else None
    except (ValueError, UnicodeDecodeError) as exc:
        if strict:
            raise ApiError("response is not valid JSON") from exc
        return None


def _parse_record(body: Any, etag: str | None) -> Record:
    """Validate and convert a record body."""
    try:
        weights = body["weights"]
        if not isinstance(weights, dict) or not all(
            isinstance(v, int) and not isinstance(v, bool) for v in weights.values()
        ):
            raise ValueError("bad weights")
        return Record(
            hostname=str(body["hostname"]),
            weights={str(k): v for k, v in weights.items()},
            version=int(body["version"]),
            updated_by=str(body.get("updated_by", "")),
            etag=etag,
        )
    except (KeyError, TypeError, ValueError) as exc:
        raise ApiError("malformed record in response") from exc


def _error_for(status: int, method: str, path: str, body: Any, headers: Message) -> ApiError:
    """Map a non-retryable status to a typed error."""
    message = f"{method} {path} returned {status}"
    if status == 401:
        return AuthError(f"{message}: check the token", status)
    if status == 404:
        return NotFoundError(message, status)
    if status == 412:
        # The 412 body carries the current record; keep it for the log
        current = None
        if isinstance(body, dict) and isinstance(body.get("current"), dict):
            try:
                current = _parse_record(body["current"], etag=headers.get("ETag"))
            except ApiError:
                current = None
        return ConflictError(message, current=current)
    return ApiError(message, status)  # 400 / 422 / 428 etc.: a bug or bad plan, never retried
