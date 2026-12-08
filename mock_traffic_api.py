#!/usr/bin/env python3
"""Mock Traffic API for the shiftctl take-home exercise.

Standard library only (Python 3.9+). This is test scaffolding, not production
code: it exists so you can exercise pagination, rate limits, transient errors,
optimistic concurrency and health-gated rollouts locally.

    export SHIFTCTL_TOKEN=dev-token        # the only token the mock accepts
    python3 mock_traffic_api.py --scenario happy --port 8080

Scenarios:
    happy        everything healthy (transient 503s and 429s still happen)
    degraded     bravo returns 8% 5xx for video.streamco.example once its weight > 40
    list-outage  every page of GET /v1/records after the first returns 500
    chaos        20% of PUTs are applied but answered with 504 after a delay
"""

import argparse
import base64
import binascii
import json
import random
import threading
import time
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

VALID_TOKEN = "dev-token"
KNOWN_CDNS = ("alpha", "bravo", "charlie")
# WHY: a small page cap makes pagination visible with only six records.
MAX_PAGE_SIZE = 2
# WHY: healthy CDNs still return a few 5xx, so a zero baseline would be unrealistic.
BASE_ERROR_RATIO = 0.001

# hostname: (initial weights, requests per minute at 100% weight)
SEED = {
    "api.streamco.example": ({"alpha": 100, "bravo": 0}, 200_000),
    "legacy.streamco.example": ({"alpha": 100}, 1_000),
    "search.streamco.example": ({"alpha": 70, "bravo": 30}, 60_000),
    "status.streamco.example": ({"alpha": 100, "bravo": 0}, 40),
    "video.streamco.example": ({"alpha": 80, "bravo": 20}, 500_000),
    "web.streamco.example": ({"alpha": 60, "bravo": 30, "charlie": 10}, 80_000),
}


def _now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _copy(obj):
    return json.loads(json.dumps(obj))


def _etag(record):
    return f'"{record["version"]}"'


def _encode_cursor(offset):
    return base64.urlsafe_b64encode(f"o:{offset}".encode()).decode()


def _decode_cursor(cursor):
    if not cursor:
        return 0
    try:
        raw = base64.urlsafe_b64decode(cursor.encode()).decode()
    except (binascii.Error, UnicodeDecodeError) as exc:
        raise ValueError("bad cursor") from exc
    if not raw.startswith("o:"):
        raise ValueError("bad cursor")
    return int(raw[2:])


def _validate_weights(weights):
    if not isinstance(weights, dict) or not weights:
        return "weights must be a non-empty object"
    for cdn, value in weights.items():
        if cdn not in KNOWN_CDNS:
            return f"unknown cdn {cdn!r}"
        if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= 100:
            return f"weight for {cdn!r} must be an integer 0-100"
    if sum(weights.values()) != 100:
        return "weights must sum to 100"
    return None


class State:
    def __init__(self, args):
        self.args = args
        self.lock = threading.Lock()
        self.rng = random.Random(args.seed)
        self.tokens = float(args.rate)
        self.last_refill = time.monotonic()
        self.reset()

    def reset(self):
        now = _now()
        self.records = {
            host: {
                "hostname": host,
                "ttl": 60,
                "weights": dict(weights),
                "version": 1,
                "updated_at": now,
                "updated_by": "seed",
            }
            for host, (weights, _) in SEED.items()
        }

    def take_token(self):
        with self.lock:
            now = time.monotonic()
            elapsed = now - self.last_refill
            self.tokens = min(self.args.rate, self.tokens + elapsed * self.args.rate)
            self.last_refill = now
            if self.tokens >= 1:
                self.tokens -= 1
                return True
            return False

    def roll(self, probability):
        with self.lock:
            return self.rng.random() < probability


class Handler(BaseHTTPRequestHandler):
    server_version = "MockTrafficAPI/1.0"

    def log_message(self, fmt, *args):
        if not self.server.state.args.quiet:
            super().log_message(fmt, *args)

    def do_GET(self):
        self._dispatch("GET")

    def do_PUT(self):
        self._dispatch("PUT")

    def do_POST(self):
        self._dispatch("POST")

    def _dispatch(self, method):
        state = self.server.state
        url = urlparse(self.path)
        if url.path.startswith("/_admin/"):
            return self._admin(method, url.path)

        time.sleep(random.uniform(0.02, state.args.max_latency_ms / 1000))
        if self.headers.get("Authorization") != f"Bearer {VALID_TOKEN}":
            return self._json(401, {"error": "unauthorized"})
        if not state.take_token():
            return self._json(429, {"error": "rate_limited"}, {"Retry-After": "1"})
        if state.roll(state.args.error_rate):
            return self._json(503, {"error": "upstream_unavailable"})

        parts = url.path.strip("/").split("/")
        if method == "GET" and parts == ["v1", "records"]:
            return self._list(parse_qs(url.query))
        if len(parts) == 3 and parts[:2] == ["v1", "records"]:
            if method == "GET":
                return self._get(parts[2])
            if method == "PUT":
                return self._put(parts[2])
        if method == "GET" and len(parts) == 3 and parts[:2] == ["v1", "health"]:
            return self._health(parts[2])
        return self._json(404, {"error": "not_found"})

    def _list(self, query):
        state = self.server.state
        try:
            offset = _decode_cursor(query.get("cursor", [""])[0])
            limit = int(query.get("limit", [str(MAX_PAGE_SIZE)])[0])
        except ValueError:
            return self._json(400, {"error": "bad_cursor_or_limit"})
        limit = max(1, min(limit, MAX_PAGE_SIZE))
        if state.args.scenario == "list-outage" and offset > 0:
            return self._json(500, {"error": "internal_error"})
        with state.lock:
            hosts = sorted(state.records)
            items = [_copy(state.records[h]) for h in hosts[offset : offset + limit]]
        next_offset = offset + limit
        next_cursor = _encode_cursor(next_offset) if next_offset < len(hosts) else None
        return self._json(200, {"items": items, "next_cursor": next_cursor})

    def _get(self, host):
        state = self.server.state
        with state.lock:
            record = _copy(state.records[host]) if host in state.records else None
        if record is None:
            return self._json(404, {"error": "not_found"})
        return self._json(200, record, {"ETag": _etag(record)})

    def _put(self, host):
        state = self.server.state
        body = self._body()
        if not isinstance(body, dict):
            return self._json(400, {"error": "invalid_json"})
        problem = _validate_weights(body.get("weights"))
        if problem:
            return self._json(422, {"error": "invalid_weights", "detail": problem})
        if_match = self.headers.get("If-Match")
        if not if_match:
            return self._json(428, {"error": "if_match_required"})

        # WHY: a gateway can time out after the backend commits the write,
        # so the client cannot tell from the response whether it applied.
        ambiguous = state.args.scenario == "chaos" and state.roll(0.2)
        with state.lock:
            record = state.records.get(host)
            if record is None:
                status, current = 404, None
            elif if_match != _etag(record):
                status, current = 412, _copy(record)
            else:
                record["weights"] = dict(body["weights"])
                record["version"] += 1
                record["updated_at"] = _now()
                record["updated_by"] = str(body.get("change_id") or "unknown")
                status, current = 200, _copy(record)

        if status == 404:
            return self._json(404, {"error": "not_found"})
        if status == 412:
            return self._json(
                412, {"error": "precondition_failed", "current": current}, {"ETag": _etag(current)}
            )
        if ambiguous:
            time.sleep(1.0)
            return self._json(504, {"error": "gateway_timeout"})
        return self._json(200, current, {"ETag": _etag(current)})

    def _health(self, host):
        state = self.server.state
        with state.lock:
            record = _copy(state.records[host]) if host in state.records else None
        if record is None:
            return self._json(404, {"error": "not_found"})
        rpm = SEED[host][1]
        cdns = {}
        for cdn, weight in sorted(record["weights"].items()):
            requests = rpm * weight // 100
            ratio = BASE_ERROR_RATIO
            if host == "status.streamco.example":
                ratio = 0.05
            if (
                state.args.scenario == "degraded"
                and host == "video.streamco.example"
                and cdn == "bravo"
                and weight > 40
            ):
                ratio = 0.08
            cdns[cdn] = {"requests": requests, "errors_5xx": round(requests * ratio)}
        return self._json(200, {"hostname": host, "window_seconds": 60, "cdns": cdns})

    def _admin(self, method, path):
        state = self.server.state
        if method == "GET" and path == "/_admin/state":
            with state.lock:
                records = _copy(state.records)
            return self._json(200, records)
        if method == "POST" and path == "/_admin/reset":
            with state.lock:
                state.reset()
            return self._json(200, {"ok": True})
        if method == "POST" and path == "/_admin/drift":
            body = self._body()
            if not isinstance(body, dict):
                return self._json(400, {"error": "invalid_json"})
            problem = _validate_weights(body.get("weights"))
            if problem:
                return self._json(422, {"error": "invalid_weights", "detail": problem})
            with state.lock:
                record = state.records.get(body.get("hostname"))
                if record is not None:
                    record["weights"] = dict(body["weights"])
                    record["version"] += 1
                    record["updated_at"] = _now()
                    record["updated_by"] = "console:operator"
                    record = _copy(record)
            if record is None:
                return self._json(404, {"error": "not_found"})
            return self._json(200, record)
        return self._json(404, {"error": "not_found"})

    def _body(self):
        length = int(self.headers.get("Content-Length") or 0)
        try:
            return json.loads(self.rfile.read(length) or b"null")
        except (ValueError, UnicodeDecodeError):
            return None

    def _json(self, status, payload, headers=None):
        data = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        for key, value in (headers or {}).items():
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(data)


def main():
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--port", type=int, default=8080)
    parser.add_argument(
        "--scenario", choices=["happy", "degraded", "list-outage", "chaos"], default="happy"
    )
    parser.add_argument("--error-rate", type=float, default=0.05, help="transient 503 probability")
    parser.add_argument("--rate", type=float, default=5.0, help="requests/second before 429")
    parser.add_argument("--max-latency-ms", type=int, default=120)
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--quiet", action="store_true")
    args = parser.parse_args()

    server = ThreadingHTTPServer(("127.0.0.1", args.port), Handler)
    server.state = State(args)
    print(f"mock traffic API on http://127.0.0.1:{args.port} (scenario={args.scenario})", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
