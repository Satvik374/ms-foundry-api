import json
from typing import Any

from fastapi.testclient import TestClient

from foundry_provider.app import create_app
from foundry_provider.azure_gateway import FoundryGateway
from foundry_provider.config import Settings


class FakeVoiceLiveSession:
    def __init__(self, ws: Any) -> None:
        self.ws = ws

    async def run(self) -> None:
        await self.ws.send_text(json.dumps({"type": "session.created"}))
        try:
            while True:
                await self.ws.receive_text()
        except Exception:
            pass


class FakeVoiceLiveGateway:
    def __init__(self) -> None:
        self.sessions: list[FakeVoiceLiveSession] = []

    def create_session(self, client_ws: Any, **kwargs: Any) -> FakeVoiceLiveSession:
        session = FakeVoiceLiveSession(client_ws)
        self.sessions.append(session)
        return session


def make_ws_client(
    provider_api_key: str = "frly_provider_test",
    admin_api_key: str = "",
) -> tuple[TestClient, FakeVoiceLiveGateway]:
    settings = Settings(
        provider_api_key=provider_api_key,
        admin_api_key=admin_api_key,
        app_environment="test",
        public_base_url="",
        foundry_agent_name="jarvis",
        foundry_agent_version="2",
        provider_model_id="jarvis-2",
        azure_voicelive_endpoint="https://fake-voicelive.services.ai.azure.com/",
    )
    fake_voicelive = FakeVoiceLiveGateway()
    gateway = FoundryGateway(settings, openai_client=object())
    client = TestClient(
        create_app(settings=settings, gateway=gateway, voicelive_gateway=fake_voicelive)
    )
    return client, fake_voicelive


def test_blank_bearer_token_is_rejected_when_admin_key_is_unset() -> None:
    client, fake_voicelive = make_ws_client(admin_api_key="")

    with client.websocket_connect(
        "/v1/realtime", headers={"Authorization": "Bearer "}
    ) as ws:
        data = ws.receive_json()
    assert data["type"] == "error"
    assert data["error"]["code"] == "invalid_api_key"
    assert fake_voicelive.sessions == []


def test_whitespace_bearer_token_is_rejected_when_admin_key_is_unset() -> None:
    client, fake_voicelive = make_ws_client(admin_api_key="")

    with client.websocket_connect(
        "/v1/realtime", headers={"Authorization": "Bearer      "}
    ) as ws:
        data = ws.receive_json()
    assert data["type"] == "error"
    assert data["error"]["code"] == "invalid_api_key"
    assert fake_voicelive.sessions == []


def test_missing_key_is_rejected_when_provider_key_is_unset() -> None:
    client, fake_voicelive = make_ws_client(provider_api_key="", admin_api_key="")

    with client.websocket_connect("/v1/realtime") as ws:
        data = ws.receive_json()
    assert data["type"] == "error"
    assert data["error"]["code"] == "provider_not_configured"
    assert fake_voicelive.sessions == []


def test_valid_provider_key_opens_session_when_admin_key_is_unset() -> None:
    client, fake_voicelive = make_ws_client(admin_api_key="")

    with client.websocket_connect("/v1/realtime?api_key=frly_provider_test") as ws:
        data = ws.receive_json()
    assert data["type"] == "session.created"
    assert len(fake_voicelive.sessions) == 1


def test_configured_admin_key_still_opens_session() -> None:
    client, fake_voicelive = make_ws_client(admin_api_key="frly_admin_test")

    with client.websocket_connect(
        "/v1/realtime", headers={"Authorization": "Bearer frly_admin_test"}
    ) as ws:
        data = ws.receive_json()
    assert data["type"] == "session.created"
    assert len(fake_voicelive.sessions) == 1
