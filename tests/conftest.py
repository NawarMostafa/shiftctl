"""Shared fixtures: an in-process fake API and the real mock as a subprocess."""

import json
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

import pytest

ROOT = Path(__file__).resolve().parent.parent
MOCK_TOKEN = "dev-token"

# A reply is (status, body, headers) or a callable that builds one from the request
Reply = tuple[int, Any, dict[str, str]]
Responder = Callable[["SeenRequest"], Reply]


# --- In-process fake API ---


@dataclass(frozen=True)
class SeenRequest:
    """One request received by the fake API."""

    method: str
    path: str
    query: dict[str, list[str]]
    headers: dict[str, str]
    body: Any


@dataclass
class FakeApi:
    """Scripted HTTP server: each (method, path) replays its replies; the last one repeats."""

    url: str = ""
    routes: dict[tuple[str, str], list[Reply | Responder]] = field(default_factory=dict)
    requests: list[SeenRequest] = field(default_factory=list)
    delay_seconds: float = 0.0

    def script(self, method: str, path: str, *replies: Reply | Responder) -> None:
        """Set the replies for one route."""
        self.routes[(method, path)] = list(replies)

    def calls(self, method: str, path: str) -> list[SeenRequest]:
        """Requests seen for one route."""
        return [r for r in self.requests if r.method == method and r.path == path]

    def handle(self, request: SeenRequest) -> Reply:
        """Pick the next reply for this route (404 if none)."""
        self.requests.append(request)
        replies = self.routes.get((request.method, request.path))
        if not replies:
            return 404, {"error": "not_found"}, {}
        reply = replies.pop(0) if len(replies) > 1 else replies[0]
        return reply(request) if callable(reply) else reply


def _make_handler(api: FakeApi) -> type[BaseHTTPRequestHandler]:
    """Build a request handler bound to one FakeApi."""

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args: Any) -> None:
            pass  # keep test output clean

        def do_GET(self) -> None:
            self._dispatch("GET")

        def do_PUT(self) -> None:
            self._dispatch("PUT")

        def _dispatch(self, method: str) -> None:
            # Read the request
            url = urlparse(self.path)
            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(length) if length else b""
            seen = SeenRequest(
                method, url.path, parse_qs(url.query), dict(self.headers), json.loads(raw) if raw else None
            )
            # Reply (optionally slow, to trigger client timeouts)
            status, body, headers = api.handle(seen)
            if api.delay_seconds:
                time.sleep(api.delay_seconds)
            data = json.dumps(body).encode()
            try:
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                for key, value in headers.items():
                    self.send_header(key, value)
                self.end_headers()
                self.wfile.write(data)
            except (BrokenPipeError, ConnectionResetError):
                pass  # client already gave up (timeout tests)

    return Handler


@pytest.fixture
def fake_api() -> Iterator[FakeApi]:
    """Start a FakeApi on a free local port."""
    api = FakeApi()
    server = ThreadingHTTPServer(("127.0.0.1", 0), _make_handler(api))
    api.url = f"http://127.0.0.1:{server.server_address[1]}"
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    yield api
    server.shutdown()
    server.server_close()


# --- Real mock_traffic_api.py subprocess ---


def _free_port() -> int:
    """Ask the OS for a free port."""
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _admin(url: str, method: str, path: str, body: Any = None) -> Any:
    """Call a mock /_admin endpoint (no auth, no rate limit)."""
    data = json.dumps(body).encode() if body is not None else None
    request = urllib.request.Request(url + path, data=data, method=method)
    with urllib.request.urlopen(request, timeout=5) as response:
        return json.loads(response.read())


@dataclass
class MockServer:
    """Handle to a running mock_traffic_api.py."""

    url: str
    process: subprocess.Popen[bytes]

    def reset(self) -> None:
        """Restore the seed records."""
        _admin(self.url, "POST", "/_admin/reset")

    def drift(self, hostname: str, weights: dict[str, int]) -> None:
        """Simulate an engineer editing a record in the console."""
        _admin(self.url, "POST", "/_admin/drift", {"hostname": hostname, "weights": weights})

    def state(self) -> dict[str, Any]:
        """All records as the mock sees them."""
        return dict(_admin(self.url, "GET", "/_admin/state"))


@pytest.fixture
def mock_server() -> Iterator[Callable[..., MockServer]]:
    """Factory: start the real mock with a scenario; stopped after the test."""
    started: list[MockServer] = []

    def start(scenario: str = "happy", error_rate: float = 0.0) -> MockServer:
        # Launch the mock on a free port
        port = _free_port()
        process = subprocess.Popen(
            [sys.executable, str(ROOT / "mock_traffic_api.py"), "--port", str(port),
             "--scenario", scenario, "--error-rate", str(error_rate), "--quiet"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        server = MockServer(f"http://127.0.0.1:{port}", process)
        started.append(server)
        # Wait until it answers, then reset its state
        deadline = time.monotonic() + 10
        while True:
            try:
                server.reset()
                return server
            except (urllib.error.URLError, ConnectionError):
                if time.monotonic() > deadline or process.poll() is not None:
                    raise RuntimeError("mock_traffic_api.py did not start") from None
                time.sleep(0.05)

    yield start
    for server in started:
        server.process.terminate()
        server.process.wait(timeout=5)
