"""Fail-closed authentication: no dummy-key backdoor, no placeholder keys,
no query-string credentials on HTTP, no wildcard CORS, and the realtime
WebSocket fails closed exactly like the HTTP routes."""

from fastapi.testclient import TestClient

from foundry_provider.app import create_app
from foundry_provider.azure_gateway import FoundryGateway
from foundry_provider.config import Settings
from tests.test_api import FakeOpenAIClient

PROVIDER_KEY = "frly_provider_test_secret"
ADMIN_KEY = "frly_admin_test_secret"


def make_client(**overrides) -> TestClient:
    values = {
        "provider_api_key": PROVIDER_KEY,
        "admin_api_key": ADMIN_KEY,
        "app_environment": "test",
        "public_base_url": "",
        "foundry_agent_name": "jarvis",
        "foundry_agent_version": "2",
        "provider_model_id": "jarvis-2",
    }
    values.update(overrides)
    settings = Settings(**values)
    gateway = FoundryGateway(settings, openai_client=FakeOpenAIClient())
    return TestClient(create_app(settings=settings, gateway=gateway))


def test_dummy_keys_are_rejected_by_default() -> None:
    client = make_client()
    for dummy in ("dummy", "test", "none", "sk-ant-dummy", "satviknoob"):
        response = client.get(
            "/v1/models", headers={"Authorization": f"Bearer {dummy}"}
        )
        assert response.status_code == 401, dummy


def test_dummy_key_opt_in_still_refuses_proxied_requests() -> None:
    client = make_client(allow_local_dummy_key=True)
    local = client.get("/v1/models", headers={"Authorization": "Bearer dummy"})
    assert local.status_code == 200
    # A forwarding header means a proxy handled the request: the loopback
    # peer is the proxy, not proof the caller is local.
    proxied = client.get(
        "/v1/models",
        headers={"Authorization": "Bearer dummy", "X-Forwarded-For": "203.0.113.9"},
    )
    assert proxied.status_code == 401


def test_real_key_still_works() -> None:
    client = make_client()
    response = client.get(
        "/v1/models", headers={"Authorization": f"Bearer {PROVIDER_KEY}"}
    )
    assert response.status_code == 200


def test_query_string_key_is_not_accepted_on_http() -> None:
    client = make_client()
    assert client.get(f"/v1/models?api_key={PROVIDER_KEY}").status_code == 401
    assert client.get(f"/v1/models?key={PROVIDER_KEY}").status_code == 401


def test_placeholder_keys_count_as_unconfigured() -> None:
    client = make_client(
        provider_api_key="your-api-key-here",
        admin_api_key="your-admin-key-here",
    )
    response = client.get(
        "/v1/models", headers={"Authorization": "Bearer your-api-key-here"}
    )
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "provider_not_configured"
    reveal = client.get(
        "/api/admin/provider-key", headers={"x-admin-key": "your-admin-key-here"}
    )
    assert reveal.status_code == 503
    assert client.get("/readyz").status_code == 503


def test_cors_is_not_wildcard_by_default() -> None:
    client = make_client()
    response = client.get(
        "/v1/models",
        headers={
            "Authorization": f"Bearer {PROVIDER_KEY}",
            "Origin": "https://evil.example",
        },
    )
    assert response.headers.get("access-control-allow-origin") != "*"
    assert "access-control-allow-origin" not in response.headers


def test_cors_reflects_configured_origin() -> None:
    client = make_client(allowed_origins="https://app.example")
    response = client.get(
        "/v1/models",
        headers={
            "Authorization": f"Bearer {PROVIDER_KEY}",
            "Origin": "https://app.example",
        },
    )
    assert response.headers.get("access-control-allow-origin") == "https://app.example"


def _ws_error_code(client: TestClient, url: str, headers: dict | None = None) -> str:
    with client.websocket_connect(url, headers=headers or {}) as ws:
        data = ws.receive_json()
    assert data["type"] == "error"
    return data["error"]["code"]


def test_realtime_ws_fails_closed_when_provider_key_unconfigured() -> None:
    client = make_client(provider_api_key="", admin_api_key="")
    assert _ws_error_code(client, "/v1/realtime") == "invalid_api_key"


def test_realtime_ws_empty_header_never_matches() -> None:
    # Regression: with ADMIN_API_KEY unset, an empty x-api-key header used to
    # match the empty admin key in the accepted-token set.
    client = make_client(admin_api_key="")
    code = _ws_error_code(client, "/v1/realtime", headers={"x-api-key": ""})
    assert code == "invalid_api_key"


def test_realtime_ws_admin_key_is_not_a_provider_credential() -> None:
    client = make_client()
    assert _ws_error_code(client, f"/v1/realtime?api_key={ADMIN_KEY}") == "invalid_api_key"
