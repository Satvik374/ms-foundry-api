"""Abuse limits: the body-size cap must count actual bytes (a chunked
upload has no Content-Length to check), requests are rate limited per
client, and failed key attempts are throttled so keys cannot be guessed
at line rate."""

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from foundry_provider.ratelimit import SlidingWindowLimiter
from tests.test_auth_hardening import PROVIDER_KEY, make_client

AUTH = {"Authorization": f"Bearer {PROVIDER_KEY}"}
JSON = {"Content-Type": "application/json"}


def _chunked(payload: bytes):
    # A generator body is sent chunked, without a Content-Length header.
    yield payload[:16]
    yield payload[16:]


def test_chunked_oversized_body_is_rejected() -> None:
    client = make_client(max_request_bytes=1024)
    payload = b'{"model":"jarvis-2","input":"' + b"x" * 5000 + b'"}'
    response = client.post(
        "/v1/responses", content=_chunked(payload), headers={**AUTH, **JSON}
    )
    assert response.status_code == 413
    assert response.json()["error"]["code"] == "request_too_large"


def test_chunked_body_under_limit_still_works() -> None:
    client = make_client(max_request_bytes=1024)
    payload = b'{"model":"jarvis-2","input":"hello"}'
    response = client.post(
        "/v1/responses", content=_chunked(payload), headers={**AUTH, **JSON}
    )
    assert response.status_code == 200


def test_content_length_oversized_body_is_still_rejected() -> None:
    client = make_client(max_request_bytes=1024)
    payload = b'{"model":"jarvis-2","input":"' + b"x" * 5000 + b'"}'
    response = client.post("/v1/responses", content=payload, headers={**AUTH, **JSON})
    assert response.status_code == 413


def test_request_rate_limit_returns_429_with_retry_after() -> None:
    client = make_client(rate_limit_per_minute=3)
    for _ in range(3):
        assert client.get("/v1/models", headers=AUTH).status_code == 200
    response = client.get("/v1/models", headers=AUTH)
    assert response.status_code == 429
    assert response.json()["error"]["code"] == "rate_limited"
    assert int(response.headers["retry-after"]) >= 1
    # Health checks stay available so orchestrators do not kill the app.
    assert client.get("/healthz").status_code == 200
    assert client.get("/readyz").status_code == 200


def test_failed_auth_attempts_are_throttled() -> None:
    client = make_client(auth_failure_limit_per_minute=3)
    for _ in range(3):
        response = client.get(
            "/v1/models", headers={"Authorization": "Bearer wrong"}
        )
        assert response.status_code == 401
    # Further attempts from this client are refused before auth runs,
    # even with the correct key, until the window slides past.
    response = client.get("/v1/models", headers=AUTH)
    assert response.status_code == 429
    assert response.json()["error"]["code"] == "auth_rate_limited"
    assert int(response.headers["retry-after"]) >= 1


def test_successful_requests_do_not_count_as_auth_failures() -> None:
    client = make_client(auth_failure_limit_per_minute=2)
    for _ in range(5):
        assert client.get("/v1/models", headers=AUTH).status_code == 200


def test_zero_disables_limits() -> None:
    client = make_client(rate_limit_per_minute=0, auth_failure_limit_per_minute=0)
    for _ in range(10):
        response = client.get(
            "/v1/models", headers={"Authorization": "Bearer wrong"}
        )
        assert response.status_code == 401
    assert client.get("/v1/models", headers=AUTH).status_code == 200


def test_realtime_ws_failed_auth_is_throttled() -> None:
    client: TestClient = make_client(auth_failure_limit_per_minute=2)
    for _ in range(2):
        with client.websocket_connect("/v1/realtime?api_key=wrong") as ws:
            assert ws.receive_json()["error"]["code"] == "invalid_api_key"
            with pytest.raises(WebSocketDisconnect):
                ws.receive_text()
    with client.websocket_connect(f"/v1/realtime?api_key={PROVIDER_KEY}") as ws:
        assert ws.receive_json()["error"]["code"] == "auth_rate_limited"


def test_limiter_window_slides_and_clients_are_independent() -> None:
    now = [1000.0]
    limiter = SlidingWindowLimiter(2, window_seconds=60, clock=lambda: now[0])
    assert limiter.hit("a") is None
    assert limiter.hit("a") is None
    assert limiter.hit("a") is not None
    assert limiter.hit("b") is None  # other client unaffected
    now[0] += 61
    assert limiter.hit("a") is None  # window slid past the old hits


def test_limiter_caps_tracked_clients() -> None:
    limiter = SlidingWindowLimiter(5, max_clients=3)
    for i in range(10):
        limiter.record(f"client-{i}")
    assert len(limiter._hits) <= 3
