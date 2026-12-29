from __future__ import annotations

import secrets

from fastapi import Header, Request

from .config import Settings
from .errors import ProviderError

# Well-known throwaway keys some local clients send by default. They are only
# honoured when ALLOW_LOCAL_DUMMY_KEY=true (see Settings) and the request is
# genuinely local: behind a same-host reverse proxy every remote client also
# appears to come from 127.0.0.1, so loopback alone is not authentication.
LOCAL_DUMMY_KEYS = frozenset({"dummy", "test", "none", "sk-ant-dummy", "satviknoob"})
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1", "localhost", "testclient"})
_FORWARDING_HEADERS = ("x-forwarded-for", "forwarded", "x-real-ip")


def _bearer_token(authorization: str | None) -> str:
    if not authorization:
        return ""
    scheme, _, token = authorization.partition(" ")
    return token.strip() if scheme.lower() == "bearer" else ""


def key_matches(presented: str | None, expected: str) -> bool:
    if not presented or not expected:
        return False
    # compare_digest rejects str values with non-ASCII characters. Encode both
    # sides so any presented value gets a plain "no match" answer, not a crash.
    return secrets.compare_digest(presented.encode("utf-8"), expected.encode("utf-8"))


def _is_local_dummy_request(request: Request, presented: str) -> bool:
    if presented.lower() not in LOCAL_DUMMY_KEYS:
        return False
    client_host = request.client.host if request.client else ""
    if client_host not in _LOOPBACK_HOSTS:
        return False
    # A forwarding header means a proxy handled this request, so the loopback
    # peer is the proxy, not necessarily the caller.
    return not any(request.headers.get(name) for name in _FORWARDING_HEADERS)


async def require_provider_key(
    request: Request,
    authorization: str | None = Header(default=None),
    api_key: str | None = Header(default=None, alias="api-key"),
    x_api_key: str | None = Header(default=None, alias="x-api-key"),
) -> None:
    settings: Settings = request.app.state.settings
    if not settings.provider_api_key:
        raise ProviderError(
            "The provider API key has not been configured on this server.",
            status_code=503,
            error_type="server_error",
            code="provider_not_configured",
        )

    # Header credentials only. Keys in the query string end up in proxy and
    # server logs, browser history, and Referer headers.
    presented = (
        _bearer_token(authorization)
        or api_key
        or x_api_key
        or request.headers.get("anthropic-auth-token")
        or ""
    )
    if key_matches(presented, settings.provider_api_key):
        return

    if settings.allow_local_dummy_key and _is_local_dummy_request(request, presented):
        return

    raise ProviderError(
        "Invalid API key.",
        status_code=401,
        error_type="authentication_error",
        code="invalid_api_key",
    )


async def require_admin_key(
    request: Request,
    x_admin_key: str | None = Header(default=None, alias="x-admin-key"),
) -> None:
    settings: Settings = request.app.state.settings
    if not settings.admin_api_key:
        raise ProviderError(
            "Dashboard unlock is disabled until ADMIN_API_KEY is configured.",
            status_code=503,
            error_type="server_error",
            code="admin_unlock_disabled",
        )
    if not key_matches(x_admin_key or "", settings.admin_api_key):
        raise ProviderError(
            "Invalid administrator key.",
            status_code=401,
            error_type="authentication_error",
            code="invalid_admin_key",
        )
