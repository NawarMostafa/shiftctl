"""Tests for the API client: retries, rate limit, pagination, safe writes."""

import threading
import time
from collections.abc import Callable

import pytest
from conftest import MOCK_TOKEN, FakeApi, MockServer, Reply, SeenRequest

from shiftctl.client import (
    ApiError,
    AuthError,
    ConflictError,
    NotFoundError,
    RateLimiter,
    Record,
    RetriesExhaustedError,
    StopRequested,
    TokenError,
    TrafficClient,
    WriteOutcomeUnknown,
    read_token,
)

HOST = "api.streamco.example"
RECORD_PATH = f"/v1/records/{HOST}"
STEP = {"alpha": 75, "bravo": 25}
CHANGE_ID = "p/api/step-1"


def record(weights: dict[str, int], version: int = 1, updated_by: str = "seed") -> dict[str, object]:
    """A record body as the API returns it."""
    return {"hostname": HOST, "ttl": 60, "weights": weights, "version": version, "updated_by": updated_by}


def ok_record(weights: dict[str, int], version: int = 1, updated_by: str = "seed") -> Reply:
    """A 200 reply with a record and its ETag."""
    return 200, record(weights, version, updated_by), {"ETag": f'"{version}"'}


LANDED = ok_record(STEP, 2, CHANGE_ID)  # our step written as version 2
UNCHANGED = ok_record({"alpha": 100, "bravo": 0}, 1)  # still the seed at version 1


def make_client(
    api: FakeApi, **kwargs: object
) -> tuple[TrafficClient, list[tuple[str, float]], list[tuple[str, str]]]:
    """Fast client (tiny backoff, no rate limit) that records (reason, delay) retries and requests."""
    retries: list[tuple[str, float]] = []
    requests: list[tuple[str, str]] = []
    options: dict[str, object] = {
        "timeout": 2.0,
        "limiter": RateLimiter(rate=1000, burst=1000),
        "base_backoff": 0.001,
        "max_backoff": 0.01,
        "on_retry": lambda reason, method, path, attempt, delay: retries.append((reason, delay)),
        "on_request": lambda method, status: requests.append((method, status)),
    }
    options.update(kwargs)
    return TrafficClient(api.url, "secret-token", **options), retries, requests  # type: ignore[arg-type]


def reasons(retries: list[tuple[str, float]]) -> list[str]:
    """Just the retry reasons."""
    return [reason for reason, _ in retries]


def put_step(client: TrafficClient) -> Record:
    """Write STEP with CHANGE_ID over version 1."""
    return client.put_record(HOST, STEP, CHANGE_ID, '"1"')


# --- Token ---


def test_read_token_from_named_env_var() -> None:
    assert read_token("MY_TOKEN", {"MY_TOKEN": "abc"}) == "abc"


@pytest.mark.parametrize("environ", [{}, {"MY_TOKEN": ""}, {"MY_TOKEN": "  "}])
def test_missing_token_is_an_error(environ: dict[str, str]) -> None:
    with pytest.raises(TokenError, match="MY_TOKEN"):
        read_token("MY_TOKEN", environ)


def test_token_is_sent_as_bearer_but_never_shown(fake_api: FakeApi) -> None:
    # Arrange
    fake_api.script("GET", RECORD_PATH, ok_record({"alpha": 100}))
    client, _, _ = make_client(fake_api)
    # Act
    client.get_record(HOST)
    # Expect the header, and no token in repr
    assert fake_api.requests[0].headers["Authorization"] == "Bearer secret-token"
    assert "secret-token" not in repr(client)


# --- Retries ---


def test_429_waits_retry_after_then_succeeds(fake_api: FakeApi) -> None:
    # Arrange: one 429 with a short Retry-After, then success
    fake_api.script(
        "GET", RECORD_PATH, (429, {"error": "rate_limited"}, {"Retry-After": "0.2"}), ok_record({"alpha": 100})
    )
    client, retries, _ = make_client(fake_api)
    # Act
    started = time.monotonic()
    result = client.get_record(HOST)
    # Expect one rate_limited retry that honoured Retry-After
    assert result.weights == {"alpha": 100} and result.etag == '"1"'
    assert reasons(retries) == ["rate_limited"]
    assert retries[0][1] == pytest.approx(0.2)
    assert time.monotonic() - started >= 0.2


@pytest.mark.parametrize("failures", [2, 5])
def test_5xx_is_retried_up_to_the_cap(fake_api: FakeApi, failures: int) -> None:
    # Arrange: N failures (502 / 503 / 504), then success
    errors = [(502 + i % 3, None, {}) for i in range(failures)]
    fake_api.script("GET", RECORD_PATH, *errors, ok_record({"alpha": 100}))
    client, retries, _ = make_client(fake_api)
    # Expect success below the cap ...
    if failures < 5:
        assert client.get_record(HOST).version == 1
        assert reasons(retries) == ["server_error"] * failures
        return
    # ... or exactly 5 attempts, then a clear error
    with pytest.raises(RetriesExhaustedError) as caught:
        client.get_record(HOST)
    assert caught.value.reason == "server_error"
    assert len(fake_api.calls("GET", RECORD_PATH)) == 5
    assert len(retries) == 4  # no sleep after the last attempt


def test_backoff_grows_and_is_capped() -> None:
    # Arrange: base 0.5 s, cap 8 s
    client = TrafficClient("http://unused", "t", timeout=1, base_backoff=0.5, max_backoff=8.0)
    # Expect jitter between half and full ceiling
    for attempt, ceiling in [(1, 0.5), (2, 1.0), (3, 2.0), (4, 4.0), (5, 8.0), (9, 8.0)]:
        delays = [client._backoff(attempt) for _ in range(50)]
        assert all(ceiling / 2 <= d <= ceiling for d in delays)


def test_timeout_is_retried(fake_api: FakeApi) -> None:
    # Arrange: replies slower than the client timeout
    fake_api.script("GET", RECORD_PATH, ok_record({"alpha": 100}))
    fake_api.delay_seconds = 0.5
    client, retries, _ = make_client(fake_api, timeout=0.1, max_attempts=2)
    # Expect a timeout reason after the cap
    with pytest.raises(RetriesExhaustedError) as caught:
        client.get_record(HOST)
    assert caught.value.reason == "timeout"
    assert reasons(retries) == ["timeout"]


@pytest.mark.parametrize(
    "status, error",
    [(400, ApiError), (401, AuthError), (403, ApiError), (404, NotFoundError), (422, ApiError), (428, ApiError)],
)
def test_4xx_is_a_typed_error_and_not_retried(fake_api: FakeApi, status: int, error: type[ApiError]) -> None:
    fake_api.script("GET", RECORD_PATH, (status, {"error": "nope"}, {}))
    client, retries, _ = make_client(fake_api)
    with pytest.raises(error) as caught:
        client.get_record(HOST)
    assert caught.value.status == status
    assert len(fake_api.requests) == 1 and retries == []


def test_stop_interrupts_backoff(fake_api: FakeApi) -> None:
    # Arrange: long backoff, stop already requested
    fake_api.script("GET", RECORD_PATH, (503, None, {}))
    stop = threading.Event()
    stop.set()
    client, _, _ = make_client(fake_api, stop=stop, base_backoff=30, max_backoff=30)
    # Expect an immediate stop instead of a 30 s sleep
    started = time.monotonic()
    with pytest.raises(StopRequested):
        client.get_record(HOST)
    assert time.monotonic() - started < 2


# --- Pagination ---


def test_list_follows_cursor_until_null(fake_api: FakeApi) -> None:
    # Arrange: three pages keyed by cursor
    pages = {
        None: {"items": [record({"alpha": 100}) | {"hostname": "a.example"}], "next_cursor": "c1"},
        "c1": {"items": [record({"alpha": 100}) | {"hostname": "b.example"}], "next_cursor": "c2"},
        "c2": {"items": [record({"alpha": 100}) | {"hostname": "c.example"}], "next_cursor": None},
    }

    def page(request: SeenRequest) -> Reply:
        cursor = request.query.get("cursor", [None])[0]
        return 200, pages[cursor], {}

    fake_api.script("GET", "/v1/records", page)
    client, _, _ = make_client(fake_api)
    # Expect all records, in order, from three requests
    assert [r.hostname for r in client.list_records()] == ["a.example", "b.example", "c.example"]
    assert [r.query.get("cursor") for r in fake_api.requests] == [None, ["c1"], ["c2"]]


def test_list_page_failure_surfaces_an_error(fake_api: FakeApi) -> None:
    # Arrange: first page fine, second page always 500 (like list-outage)
    def page(request: SeenRequest) -> Reply:
        if "cursor" in request.query:
            return 500, {"error": "internal_error"}, {}
        return 200, {"items": [record({"alpha": 100})], "next_cursor": "c1"}, {}

    fake_api.script("GET", "/v1/records", page)
    client, _, _ = make_client(fake_api)
    # Expect an error, never a partial list
    with pytest.raises(RetriesExhaustedError):
        client.list_records()


def test_list_rejects_a_repeating_cursor(fake_api: FakeApi) -> None:
    fake_api.script("GET", "/v1/records", (200, {"items": [], "next_cursor": "same"}, {}))
    client, _, _ = make_client(fake_api)
    with pytest.raises(ApiError, match="repeated"):
        client.list_records()


def test_malformed_record_is_an_error(fake_api: FakeApi) -> None:
    fake_api.script("GET", RECORD_PATH, (200, {"hostname": HOST, "weights": {"alpha": "50"}}, {}))
    client, _, _ = make_client(fake_api)
    with pytest.raises(ApiError, match="malformed"):
        client.get_record(HOST)


# --- Writes ---


def test_put_sends_if_match_and_change_id(fake_api: FakeApi) -> None:
    fake_api.script("PUT", RECORD_PATH, LANDED)
    client, _, _ = make_client(fake_api)
    assert put_step(client).etag == '"2"'
    sent = fake_api.requests[0]
    assert sent.headers["If-Match"] == '"1"'
    assert sent.body == {"weights": STEP, "change_id": CHANGE_ID}


def test_put_412_is_a_conflict_and_not_retried(fake_api: FakeApi) -> None:
    # Arrange: someone else wrote version 2
    current = record({"alpha": 90, "bravo": 10}, 2, "console:operator")
    fake_api.script("PUT", RECORD_PATH, (412, {"error": "precondition_failed", "current": current}, {"ETag": '"2"'}))
    client, _, _ = make_client(fake_api)
    # Expect a conflict carrying the current record
    with pytest.raises(ConflictError) as caught:
        put_step(client)
    assert caught.value.current is not None and caught.value.current.updated_by == "console:operator"
    assert len(fake_api.requests) == 1


def test_put_429_is_retried(fake_api: FakeApi) -> None:
    fake_api.script("PUT", RECORD_PATH, (429, None, {"Retry-After": "0"}), LANDED)
    client, retries, _ = make_client(fake_api)
    assert put_step(client).version == 2
    assert reasons(retries) == ["rate_limited"]


def test_put_504_that_landed_is_a_success(fake_api: FakeApi) -> None:
    # Arrange: chaos-style 504, but the record shows our change_id
    fake_api.script("PUT", RECORD_PATH, (504, {"error": "gateway_timeout"}, {}))
    fake_api.script("GET", RECORD_PATH, LANDED)
    client, _, _ = make_client(fake_api)
    # Act: send charlie 0 explicitly; the record omits it (missing = 0)
    result = client.put_record(HOST, STEP | {"charlie": 0}, CHANGE_ID, '"1"')
    # Expect success with the new ETag and no second PUT
    assert result.etag == '"2"'
    assert len(fake_api.calls("PUT", RECORD_PATH)) == 1


def test_put_503_that_did_not_land_is_sent_again(fake_api: FakeApi) -> None:
    # Arrange: first PUT fails before applying; record still at version 1
    fake_api.script("PUT", RECORD_PATH, (503, None, {}), LANDED)
    fake_api.script("GET", RECORD_PATH, UNCHANGED)
    client, retries, _ = make_client(fake_api)
    # Expect a re-read, then a second PUT with the same If-Match
    assert put_step(client).version == 2
    puts = fake_api.calls("PUT", RECORD_PATH)
    assert len(puts) == 2 and all(p.headers["If-Match"] == '"1"' for p in puts)
    assert reasons(retries) == ["unconfirmed_write"]


def test_put_5xx_with_foreign_change_is_a_conflict(fake_api: FakeApi) -> None:
    # Arrange: after the 503, someone else's write is visible
    fake_api.script("PUT", RECORD_PATH, (503, None, {}))
    fake_api.script("GET", RECORD_PATH, ok_record({"alpha": 90, "bravo": 10}, 2, "console:operator"))
    client, _, _ = make_client(fake_api)
    # Expect a conflict and no second PUT
    with pytest.raises(ConflictError):
        put_step(client)
    assert len(fake_api.calls("PUT", RECORD_PATH)) == 1


def test_put_never_landing_hits_the_cap(fake_api: FakeApi) -> None:
    fake_api.script("PUT", RECORD_PATH, (503, None, {}))
    fake_api.script("GET", RECORD_PATH, UNCHANGED)
    client, _, _ = make_client(fake_api)
    with pytest.raises(RetriesExhaustedError):
        put_step(client)
    assert len(fake_api.calls("PUT", RECORD_PATH)) == 5


def test_stop_during_write_confirmation_is_reported_as_unknown(fake_api: FakeApi) -> None:
    # Arrange: PUT gets a 503, and a signal arrives before the re-read can be sent
    stop = threading.Event()
    fake_api.script("PUT", RECORD_PATH, (503, None, {}))
    fake_api.script("GET", RECORD_PATH, LANDED)
    client, _, _ = make_client(
        fake_api,
        stop=stop,
        limiter=RateLimiter(rate=0.5, burst=1),  # the re-read must wait 2 s for a token
        on_request=lambda method, status: stop.set(),
    )
    # Expect a distinct error: we do not know whether the write landed
    with pytest.raises(WriteOutcomeUnknown):
        put_step(client)
    assert fake_api.calls("GET", RECORD_PATH) == []


# --- Health ---


def test_health_is_parsed_per_cdn(fake_api: FakeApi) -> None:
    body = {"hostname": HOST, "window_seconds": 60, "cdns": {"alpha": {"requests": 1000, "errors_5xx": 3}}}
    fake_api.script("GET", f"/v1/health/{HOST}", (200, body, {}))
    client, _, _ = make_client(fake_api)
    stats = client.get_health(HOST)
    assert stats["alpha"].requests == 1000 and stats["alpha"].errors_5xx == 3


# --- Rate limiter ---


def test_rate_limiter_spaces_requests_across_threads() -> None:
    # Arrange: 4 req/s, no burst, 4 threads x 2 requests
    limiter = RateLimiter(rate=4, burst=1)
    stop = threading.Event()
    stamps: list[float] = []
    lock = threading.Lock()

    def worker() -> None:
        for _ in range(2):
            limiter.acquire(stop)
            with lock:
                stamps.append(time.monotonic())

    # Act
    threads = [threading.Thread(target=worker) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    # Expect 8 requests to take at least (8 - 1) / 4 s
    stamps.sort()
    assert stamps[-1] - stamps[0] >= 7 / 4 - 0.05


def test_rate_limiter_stops_waiting_on_signal() -> None:
    limiter = RateLimiter(rate=0.1, burst=1)
    stop = threading.Event()
    limiter.acquire(stop)  # uses the only token
    stop.set()
    with pytest.raises(StopRequested):
        limiter.acquire(stop)


# --- Against the real mock ---


def mock_client(server: MockServer, **kwargs: object) -> TrafficClient:
    """Client for the real mock with fast backoff."""
    options: dict[str, object] = {"timeout": 5.0, "base_backoff": 0.05, "max_backoff": 0.2}
    options.update(kwargs)
    return TrafficClient(server.url, MOCK_TOKEN, **options)  # type: ignore[arg-type]


def test_mock_lists_all_six_records_despite_errors(mock_server: Callable[..., MockServer]) -> None:
    # Arrange: 20% transient 503s
    server = mock_server("happy", error_rate=0.2)
    # Expect every seed record across the 2-item pages
    hosts = sorted(r.hostname for r in mock_client(server, max_attempts=10).list_records())
    assert hosts == sorted(server.state())


def test_mock_list_outage_raises(mock_server: Callable[..., MockServer]) -> None:
    server = mock_server("list-outage")
    with pytest.raises(RetriesExhaustedError):
        mock_client(server).list_records()


def test_mock_bad_token_is_auth_error(mock_server: Callable[..., MockServer]) -> None:
    server = mock_server("happy")
    with pytest.raises(AuthError):
        TrafficClient(server.url, "wrong", timeout=5).list_records()


def test_mock_chaos_put_is_never_a_false_conflict(mock_server: Callable[..., MockServer]) -> None:
    # Arrange: chaos answers 20% of applied PUTs with 504
    server = mock_server("chaos")
    statuses: list[tuple[str, str]] = []
    client = mock_client(server, on_request=lambda method, status: statuses.append((method, status)))
    current = client.get_record(HOST)
    weights = [{"alpha": 100 - 5 * i, "bravo": 5 * i} for i in range(1, 9)]
    # Act: 8 sequential writes, each using the previous ETag
    for n, step in enumerate(weights, start=1):
        current = client.put_record(HOST, step, f"test/{HOST}/step-{n}", str(current.etag))
    # Expect at least one ambiguous 504, and the final state to be ours
    assert ("PUT", "504") in statuses
    assert server.state()[HOST]["updated_by"] == f"test/{HOST}/step-8"
    assert server.state()[HOST]["weights"] == weights[-1]
