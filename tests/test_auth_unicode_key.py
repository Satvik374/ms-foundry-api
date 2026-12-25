from fastapi.testclient import TestClient

from foundry_provider.app import create_app
from foundry_provider.azure_gateway import FoundryGateway
from foundry_provider.config import Settings


def make_client() -> TestClient:
    settings = Settings(
        provider_api_key="frly_provider_test",
        admin_api_key="frly_admin_test",
        app_environment="test",
        public_base_url="",
        foundry_agent_name="jarvis",
        foundry_agent_version="2",
        provider_model_id="jarvis-2",
    )
    gateway = FoundryGateway(settings, openai_client=object())
    return TestClient(create_app(settings=settings, gateway=gateway))


def test_non_ascii_api_key_is_rejected_with_401() -> None:
    client = make_client()

    response = client.get("/v1/models?api_key=%C3%A9")

    assert response.status_code == 401
    assert response.json()["error"]["code"] == "invalid_api_key"


def test_non_ascii_admin_key_is_rejected_with_401() -> None:
    client = make_client()

    response = client.get(
        "/api/admin/provider-key", headers={b"x-admin-key": "clé".encode("latin-1")}
    )

    assert response.status_code == 401
    assert response.json()["error"]["code"] == "invalid_admin_key"
