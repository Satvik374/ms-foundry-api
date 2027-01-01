from __future__ import annotations

from functools import lru_cache
import os

from dotenv import load_dotenv
from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

load_dotenv(override=True)

# Values shipped in .env.example / docs. Copying the example file without
# replacing them must not turn a publicly known string into a working
# credential, so they are treated as "not configured" (fail closed).
PLACEHOLDER_KEYS = frozenset(
    {
        "your-api-key-here",
        "your-admin-key-here",
        "your-provider-api-key",
        "your_admin_api_key",
        "changeme",
        "change-me",
        "placeholder",
        "example",
    }
)


class Settings(BaseSettings):
    """Runtime configuration loaded from environment variables or a local .env file."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    app_name: str = "Foundry Relay"
    app_environment: str = "development"
    app_debug: bool = False

    azure_tenant_id: str = ""
    azure_client_id: str = ""
    azure_client_secret: str = ""
    azure_voicelive_api_key: str = ""

    foundry_project_endpoint: str = (
        "https://satviksingh-resource.services.ai.azure.com/api/projects/satviksingh"
    )
    foundry_agent_name: str = "gpt-6"
    foundry_agent_version: str = "1"
    foundry_model_deployment: str = "gpt-6-astra"

    provider_model_id: str = "gpt-6"
    provider_api_key: str = ""
    admin_api_key: str = ""
    # Explicit opt-in for local development only: accept well-known dummy keys
    # ("dummy", "test", ...) from loopback clients. Never enable behind a
    # reverse proxy -- proxied remote clients also appear to come from
    # loopback. Defaults off; the real provider key works locally too.
    allow_local_dummy_key: bool = False
    public_base_url: str = ""

    azure_tenant_id: str = ""
    azure_client_id: str = ""
    azure_client_secret: str = ""

    azure_speech_key: str = ""
    azure_speech_endpoint: str = ""
    azure_speech_voice: str = "en-US-OnyxTurboMultilingualNeural"

    azure_voicelive_endpoint: str = ""
    azure_voicelive_agent_id: str = ""
    azure_voicelive_project_name: str = ""
    azure_voicelive_api_version: str = "2025-10-01"
    azure_voicelive_model: str = "gpt-realtime"
    azure_voicelive_voice: str = "en-US-Ava:DragonHDLatestNeural"
    azure_voicelive_instructions: str = (
        "You are a helpful AI assistant. Respond naturally and conversationally. "
        "Keep your responses concise but engaging."
    )

    allowed_origins: str = ""
    request_timeout_seconds: float = Field(default=120.0, ge=1, le=600)
    max_request_bytes: int = Field(default=2_000_000, ge=1_024, le=20_000_000)
    # Per-client-IP abuse limits (sliding 60s window, per process).
    # rate_limit_per_minute caps all HTTP requests so one caller cannot
    # burn the Azure quota in a loop; auth_failure_limit_per_minute caps
    # failed key attempts so the provider/admin keys cannot be guessed
    # at line rate. 0 disables a limit. Clients are keyed by peer IP:
    # forwarding headers are not trusted (they are spoofable), so behind
    # a same-host reverse proxy every caller shares one bucket -- raise
    # or disable these there and rely on platform-level limits instead.
    rate_limit_per_minute: int = Field(default=600, ge=0, le=100_000)
    auth_failure_limit_per_minute: int = Field(default=30, ge=0, le=10_000)

    @field_validator("foundry_project_endpoint")
    @classmethod
    def validate_project_endpoint(cls, value: str) -> str:
        endpoint = value.strip().rstrip("/")
        if not endpoint.startswith("https://"):
            raise ValueError("FOUNDRY_PROJECT_ENDPOINT must use HTTPS")
        if "/api/projects/" not in endpoint:
            raise ValueError(
                "FOUNDRY_PROJECT_ENDPOINT must be a Foundry project endpoint"
            )
        return endpoint

    @field_validator("provider_api_key", "admin_api_key")
    @classmethod
    def reject_placeholder_keys(cls, value: str) -> str:
        cleaned = value.strip()
        if cleaned.lower() in PLACEHOLDER_KEYS:
            return ""
        return cleaned

    @field_validator(
        "foundry_agent_name",
        "foundry_agent_version",
        "provider_model_id",
    )
    @classmethod
    def require_non_empty(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("This setting cannot be empty")
        return cleaned

    @field_validator("public_base_url")
    @classmethod
    def normalize_public_url(cls, value: str) -> str:
        return value.strip().rstrip("/")

    @property
    def cors_origins(self) -> list[str]:
        return [origin.strip() for origin in self.allowed_origins.split(",") if origin.strip()]

    @property
    def provider_ready(self) -> bool:
        return bool(self.provider_api_key and self.foundry_project_endpoint)

    @property
    def speech_ready(self) -> bool:
        return bool(self.azure_speech_key and self.azure_speech_endpoint)

    @property
    def admin_unlock_enabled(self) -> bool:
        return bool(self.admin_api_key)

    @property
    def voicelive_ready(self) -> bool:
        return bool(self.azure_voicelive_endpoint)

    def accepted_model_ids(self) -> set[str]:
        return {
            self.provider_model_id,
            self.foundry_agent_name,
            f"{self.foundry_agent_name}:{self.foundry_agent_version}",
            f"{self.foundry_agent_name}@{self.foundry_agent_version}",
            self.foundry_model_deployment,
            "jarvis-2",
            "jarvis",
            "gpt-realtime",
            "claude-3-7-sonnet-20250219",
            "claude-3-5-sonnet-20241022",
            "claude-3-5-sonnet-latest",
            "claude-3-5-haiku-20241022",
            "claude-3-opus-20240229",
        }


@lru_cache
def get_settings() -> Settings:
    return Settings()
