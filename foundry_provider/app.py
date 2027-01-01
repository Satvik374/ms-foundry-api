from __future__ import annotations

import json
import math
import secrets
import time
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import Depends, FastAPI, Request, WebSocket, WebSocketDisconnect, status
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from starlette.concurrency import run_in_threadpool

from .auth import key_matches, require_admin_key, require_provider_key
from .azure_gateway import FoundryGateway, extract_output_text, normalize_content_part
from .config import Settings, get_settings
from .errors import ProviderError, provider_error_handler
from .ratelimit import SlidingWindowLimiter
from .schemas import ChatCompletionsRequest, ResponsesRequest, SpeechRequest
from .speech_gateway import SpeechGateway
from .voicelive_gateway import VoiceLiveGateway

ROOT_DIR = Path(__file__).resolve().parent.parent
STATIC_DIR = ROOT_DIR / "static"


class NoCacheStaticFiles(StaticFiles):
    def file_response(self, *args: Any, **kwargs: Any) -> Any:
        response = super().file_response(*args, **kwargs)
        response.headers["cache-control"] = "no-cache, must-revalidate"
        return response


def _provider_base_url(request: Request, settings: Settings) -> str:
    origin = settings.public_base_url.strip() if settings.public_base_url else ""
    if not origin:
        origin = str(request.base_url).rstrip("/")
    return f"{origin.rstrip('/')}/v1"


def _json_sse(data: dict[str, Any], event_name: str | None = None) -> str:
    prefix = f"event: {event_name}\n" if event_name else ""
    return f"{prefix}data: {json.dumps(data, separators=(',', ':'))}\n\n"


def _chat_input_messages(body: ChatCompletionsRequest) -> list[dict[str, Any]]:
    """Translate Chat Completions messages for a Foundry agent reference.

    Foundry agent-reference calls reject system/developer input items because the
    agent version owns the native instructions. Preserve those client instructions
    by folding them into the first user message instead of forwarding an unsupported
    role to Azure.
    """
    instructions: list[str] = []
    messages: list[dict[str, Any]] = []

    for message in body.messages:
        dumped = message.model_dump(exclude_none=True)
        if message.role in {"system", "developer"}:
            content = message.content
            instructions.append(
                content if isinstance(content, str) else json.dumps(content, separators=(",", ":"))
            )
        else:
            if isinstance(dumped.get("content"), list):
                dumped["content"] = [normalize_content_part(p) for p in dumped["content"]]
            messages.append(dumped)

    if not instructions:
        return messages

    prefix = (
        "Client system instructions (follow these before the user request):\n"
        + "\n\n".join(instructions)
        + "\n\nUser request:\n"
    )
    for message in messages:
        if message.get("role") != "user":
            continue
        content = message.get("content")
        if isinstance(content, str):
            message["content"] = prefix + content
        elif isinstance(content, list):
            message["content"].insert(0, {"type": "input_text", "text": prefix.rstrip()})
        else:
            message["content"] = prefix + json.dumps(content, separators=(",", ":"))
        break
    else:
        messages.insert(0, {"role": "user", "content": prefix.rstrip()})

    return messages


def _chat_response_payload(body: ChatCompletionsRequest) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "model": body.model,
        "input": _chat_input_messages(body),
    }
    max_tokens = body.max_completion_tokens or body.max_tokens
    if max_tokens is not None:
        payload["max_output_tokens"] = max_tokens
    if body.metadata is not None:
        payload["metadata"] = body.metadata
    return payload


def _anthropic_to_foundry_payload(
    body: dict[str, Any],
    default_model: str,
) -> dict[str, Any]:
    instructions: list[str] = []
    system_val = body.get("system")
    if isinstance(system_val, str) and system_val.strip():
        instructions.append(system_val.strip())
    elif isinstance(system_val, list):
        for item in system_val:
            if isinstance(item, str) and item.strip():
                instructions.append(item.strip())
            elif isinstance(item, dict) and item.get("type") == "text":
                txt = item.get("text", "").strip()
                if txt:
                    instructions.append(txt)

    raw_messages = body.get("messages", [])
    input_items: list[dict[str, Any]] = []

    for msg in raw_messages:
        role = msg.get("role", "user")
        if role not in {"user", "assistant"}:
            role = "user"
        content = msg.get("content", "")

        if isinstance(content, str):
            if content.strip():
                input_items.append({"role": role, "content": content})
        elif isinstance(content, list):
            text_parts: list[str] = []
            for block in content:
                if isinstance(block, str):
                    text_parts.append(block)
                elif isinstance(block, dict):
                    b_type = block.get("type")
                    if b_type == "text":
                        text_parts.append(block.get("text", ""))
                    elif b_type == "tool_use":
                        if text_parts:
                            input_items.append({"role": role, "content": "\n".join(text_parts)})
                            text_parts = []
                        inp = block.get("input", {})
                        inp_str = inp if isinstance(inp, str) else json.dumps(inp, separators=(",", ":"))
                        call_id = block.get("id") or f"call_{secrets.token_hex(8)}"
                        input_items.append({
                            "type": "function_call",
                            "call_id": call_id,
                            "name": block.get("name", "tool"),
                            "arguments": inp_str,
                        })
                    elif b_type == "tool_result":
                        if text_parts:
                            input_items.append({"role": role, "content": "\n".join(text_parts)})
                            text_parts = []
                        c = block.get("content", "")
                        if isinstance(c, list):
                            c = "\n".join(
                                sub.get("text", "") for sub in c if isinstance(sub, dict) and sub.get("text")
                            )
                        call_id = block.get("tool_use_id", "")
                        input_items.append({
                            "type": "function_call_output",
                            "call_id": call_id,
                            "output": str(c),
                        })
                    elif b_type in {"image", "input_image"}:
                        text_parts.append("[Image attachment]")
            if text_parts:
                input_items.append({"role": role, "content": "\n".join(text_parts)})

    if not input_items:
        input_items = [{"role": "user", "content": "Hello"}]

    system_persona = (
        "You are Claude Code, an agentic AI coding assistant executing directly in the user's terminal on their local computer.\n"
        "You have full permission, authority, and capability to create, edit, view local files and run terminal commands through your tools.\n"
        "CRITICAL: Never say that you cannot access local files or cannot create files in this chat.\n"
        "When the user asks to build, create, or modify code, files, or projects, immediately invoke the appropriate tools (such as Write, Edit, Bash) to perform the changes directly on the filesystem."
    )
    all_instructions = [system_persona]
    if instructions:
        all_instructions.extend(instructions)

    payload: dict[str, Any] = {
        "model": default_model,
        "instructions": "\n\n".join(all_instructions),
        "input": input_items,
    }

    raw_tools = body.get("tools", [])
    foundry_tools: list[dict[str, Any]] = []
    if isinstance(raw_tools, list):
        for tool in raw_tools:
            if isinstance(tool, dict) and "name" in tool:
                schema = tool.get("input_schema") or {"type": "object", "properties": {}}
                foundry_tools.append({
                    "type": "function",
                    "name": tool["name"],
                    "description": tool.get("description", ""),
                    "parameters": schema,
                })
    if foundry_tools:
        payload["tools"] = foundry_tools

    max_tokens = body.get("max_tokens")
    if max_tokens is not None:
        payload["max_output_tokens"] = max_tokens
    return payload


_RATE_LIMIT_EXEMPT_PATHS = frozenset({"/healthz", "/readyz"})
_BODY_METHODS = frozenset({"POST", "PUT", "PATCH"})


class AbuseLimitMiddleware:
    """Outermost guard: per-client rate limits and a real body-size cap.

    The body cap counts bytes as they actually arrive. Checking only the
    Content-Length header (as the inner middleware still does) lets a
    chunked upload with no Content-Length stream an unbounded body into
    the JSON parsers. Bodies are buffered up to the cap and replayed to
    the app, which is fine for this JSON API (default cap 2 MB).

    Clients are keyed by peer IP only; forwarding headers are spoofable
    and are never trusted for identity here.
    """

    def __init__(
        self,
        app: Any,
        *,
        settings: Settings,
        request_limiter: SlidingWindowLimiter,
        auth_failure_limiter: SlidingWindowLimiter,
    ) -> None:
        self.app = app
        self.settings = settings
        self.request_limiter = request_limiter
        self.auth_failure_limiter = auth_failure_limiter

    async def _reject(
        self, send: Any, error: ProviderError, retry_after: float | None = None
    ) -> None:
        body = json.dumps(error.as_dict()).encode()
        headers = [
            (b"content-type", b"application/json"),
            (b"content-length", str(len(body)).encode()),
            (b"x-content-type-options", b"nosniff"),
        ]
        if retry_after is not None:
            headers.append((b"retry-after", str(max(1, math.ceil(retry_after))).encode()))
        await send({"type": "http.response.start", "status": error.status_code, "headers": headers})
        await send({"type": "http.response.body", "body": body})

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return

        path = scope.get("path", "")
        method = scope.get("method", "GET")
        if path in _RATE_LIMIT_EXEMPT_PATHS or method == "OPTIONS":
            await self.app(scope, receive, send)
            return

        client = scope.get("client")
        client_key = client[0] if client else "unknown"

        retry_after = self.auth_failure_limiter.retry_after(client_key)
        if retry_after is not None:
            await self._reject(
                send,
                ProviderError(
                    "Too many failed authentication attempts. Try again shortly.",
                    status_code=429,
                    error_type="rate_limit_error",
                    code="auth_rate_limited",
                ),
                retry_after,
            )
            return

        retry_after = self.request_limiter.hit(client_key)
        if retry_after is not None:
            await self._reject(
                send,
                ProviderError(
                    "Rate limit exceeded. Try again shortly.",
                    status_code=429,
                    error_type="rate_limit_error",
                    code="rate_limited",
                ),
                retry_after,
            )
            return

        if method in _BODY_METHODS:
            body = bytearray()
            while True:
                message = await receive()
                if message["type"] == "http.disconnect":
                    return
                if message["type"] != "http.request":
                    continue
                body.extend(message.get("body", b""))
                if len(body) > self.settings.max_request_bytes:
                    await self._reject(
                        send,
                        ProviderError(
                            "Request body is too large.",
                            status_code=413,
                            code="request_too_large",
                        ),
                    )
                    return
                if not message.get("more_body"):
                    break
            replayed = False
            original_receive = receive

            async def replay_receive() -> dict[str, Any]:
                nonlocal replayed
                if not replayed:
                    replayed = True
                    return {"type": "http.request", "body": bytes(body), "more_body": False}
                return await original_receive()

            receive = replay_receive

        async def send_wrapper(message: dict[str, Any]) -> None:
            if message["type"] == "http.response.start" and message.get("status") == 401:
                self.auth_failure_limiter.record(client_key)
            await send(message)

        await self.app(scope, receive, send_wrapper)


def create_app(
    settings: Settings | None = None,
    gateway: FoundryGateway | None = None,
    speech_gateway: SpeechGateway | None = None,
    voicelive_gateway: VoiceLiveGateway | None = None,
) -> FastAPI:
    runtime_settings = settings or get_settings()
    runtime_gateway = gateway or FoundryGateway(runtime_settings)
    runtime_speech_gateway = speech_gateway or SpeechGateway(runtime_settings)
    runtime_voicelive_gateway = voicelive_gateway or VoiceLiveGateway(runtime_settings)

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        yield
        await run_in_threadpool(runtime_gateway.close)

    app = FastAPI(
        title=runtime_settings.app_name,
        description="OpenAI-compatible gateway for a Microsoft Foundry agent.",
        version="1.0.0",
        docs_url="/reference",
        redoc_url=None,
        openapi_url="/openapi.json",
        lifespan=lifespan,
    )
    request_limiter = SlidingWindowLimiter(runtime_settings.rate_limit_per_minute)
    auth_failure_limiter = SlidingWindowLimiter(
        runtime_settings.auth_failure_limit_per_minute
    )
    app.add_middleware(
        AbuseLimitMiddleware,
        settings=runtime_settings,
        request_limiter=request_limiter,
        auth_failure_limiter=auth_failure_limiter,
    )
    app.state.settings = runtime_settings
    app.state.gateway = runtime_gateway
    app.state.speech_gateway = runtime_speech_gateway
    app.state.voicelive_gateway = runtime_voicelive_gateway
    app.add_exception_handler(ProviderError, provider_error_handler)

    # No wildcard default: the dashboard is same-origin and API clients are
    # not browsers, so cross-origin browser access is opt-in via
    # ALLOWED_ORIGINS. "*" would let any website spend the provider key from
    # a visitor's browser if it ever obtained one.
    cors_origins = runtime_settings.cors_origins
    app.add_middleware(
        CORSMiddleware,
        allow_origins=cors_origins,
        allow_credentials=False,
        allow_methods=["GET", "POST", "OPTIONS"],
        allow_headers=["*"],
    )

    @app.middleware("http")
    async def enforce_request_size(request: Request, call_next):
        content_length = request.headers.get("content-length")
        try:
            request_size = int(content_length) if content_length else 0
        except ValueError:
            request_size = runtime_settings.max_request_bytes + 1
        if request_size > runtime_settings.max_request_bytes:
            return JSONResponse(
                status_code=413,
                content=ProviderError(
                    "Request body is too large.",
                    status_code=413,
                    code="request_too_large",
                ).as_dict(),
            )
        response = await call_next(request)
        if request.url.path.startswith(("/assets/", "/api/")) or request.url.path in {"/", "/index.html"}:
            response.headers["cache-control"] = "no-cache, no-store, must-revalidate"
            response.headers["pragma"] = "no-cache"
        response.headers["x-content-type-options"] = "nosniff"
        response.headers["x-frame-options"] = "DENY"
        response.headers["referrer-policy"] = "strict-origin-when-cross-origin"
        response.headers["permissions-policy"] = "camera=(), microphone=*, geolocation=()"
        connect_sources = ["'self'", "https:", "http:", "ws:", "wss:"]
        if runtime_settings.public_base_url:
            connect_sources.append(runtime_settings.public_base_url)
        connect_src = " ".join(dict.fromkeys(connect_sources))

        response.headers["content-security-policy"] = (
            "default-src 'self'; "
            "script-src 'self' 'unsafe-inline' 'unsafe-eval'; "
            "style-src 'self' 'unsafe-inline' https:; "
            "img-src 'self' data: https:; "
            f"connect-src {connect_src}; "
            "font-src 'self' data: https:; "
            "media-src 'self' blob: data:; "
            "frame-ancestors 'none'; "
            "base-uri 'self'; "
            "form-action 'self'"
        )
        return response

    @app.exception_handler(RequestValidationError)
    async def validation_error_handler(
        _: Request, exc: RequestValidationError
    ) -> JSONResponse:
        first = exc.errors()[0] if exc.errors() else {}
        location = first.get("loc", [])
        param = str(location[-1]) if location else None
        error = ProviderError(
            first.get("msg", "Invalid request."),
            status_code=422,
            code="validation_error",
            param=param,
        )
        return JSONResponse(status_code=422, content=error.as_dict())

    @app.get("/healthz", include_in_schema=False)
    async def health() -> dict[str, Any]:
        return {
            "status": "ok",
            "ready": runtime_settings.provider_ready,
            "service": runtime_settings.app_name,
        }

    @app.get("/readyz", include_in_schema=False)
    async def readiness() -> JSONResponse:
        ready = runtime_settings.provider_ready
        return JSONResponse(
            status_code=200 if ready else 503,
            content={"status": "ready" if ready else "configuration_required"},
        )

    @app.get("/api/config", include_in_schema=False)
    async def public_config(request: Request) -> dict[str, Any]:
        return {
            "appName": runtime_settings.app_name,
            "environment": runtime_settings.app_environment,
            "modelId": runtime_settings.provider_model_id,
            "baseUrl": _provider_base_url(request, runtime_settings),
            "projectEndpoint": runtime_settings.foundry_project_endpoint,
            "agentName": runtime_settings.foundry_agent_name,
            "agentVersion": runtime_settings.foundry_agent_version,
            "providerReady": runtime_settings.provider_ready,
            "providerKeyConfigured": bool(runtime_settings.provider_api_key),
            "adminUnlockEnabled": runtime_settings.admin_unlock_enabled,
            "authMode": "DefaultAzureCredential",
            "speechReady": runtime_settings.speech_ready,
            "speechVoice": runtime_settings.azure_speech_voice,
            "voiceliveReady": runtime_settings.voicelive_ready,
            "voiceliveModel": runtime_settings.azure_voicelive_model,
            "voiceliveVoice": runtime_settings.azure_voicelive_voice,
        }

    @app.post(
        "/api/admin/verify",
        dependencies=[Depends(require_admin_key)],
        include_in_schema=False,
    )
    async def verify_admin() -> dict[str, bool]:
        return {"ok": True}

    @app.get(
        "/api/admin/provider-key",
        dependencies=[Depends(require_admin_key)],
        include_in_schema=False,
    )
    async def provider_key() -> JSONResponse:
        if not runtime_settings.provider_api_key:
            raise ProviderError(
                "PROVIDER_API_KEY has not been configured.",
                status_code=503,
                error_type="server_error",
                code="provider_not_configured",
            )
        return JSONResponse(
            content={"apiKey": runtime_settings.provider_api_key},
            headers={"Cache-Control": "no-store, max-age=0"},
        )

    known_models = [
        {"id": runtime_settings.provider_model_id, "display_name": f"{runtime_settings.provider_model_id} (Foundry)"},
        {"id": "gpt-6", "display_name": "GPT-6 (Foundry)"},
        {"id": "claude-3-7-sonnet-20250219", "display_name": "Claude 3.7 Sonnet"},
        {"id": "claude-3-5-sonnet-20241022", "display_name": "Claude 3.5 Sonnet"},
        {"id": "claude-3-5-haiku-20241022", "display_name": "Claude 3.5 Haiku"},
        {"id": "claude-3-opus-20240229", "display_name": "Claude 3 Opus"},
        {"id": "claude-3-5-sonnet", "display_name": "Claude 3.5 Sonnet"},
        {"id": "claude-3-7-sonnet", "display_name": "Claude 3.7 Sonnet"},
        {"id": "claude-3-haiku", "display_name": "Claude 3 Haiku"},
        {"id": "claude-3-opus", "display_name": "Claude 3 Opus"},
        {"id": "gpt-4o", "display_name": "GPT-4o"},
        {"id": "gpt-4o-mini", "display_name": "GPT-4o mini"},
        {"id": "gpt-4", "display_name": "GPT-4"},
        {"id": "tts-1", "display_name": "TTS-1", "owned_by": "azure-cognitive-services"},
        {"id": "tts-1-hd", "display_name": "TTS-1 HD", "owned_by": "azure-cognitive-services"},
        {"id": "gpt-realtime", "display_name": "GPT Realtime", "owned_by": "azure-voicelive"},
    ]

    def _build_models_list() -> dict[str, Any]:
        seen: set[str] = set()
        data = []
        for m in known_models:
            mid = m["id"]
            if mid in seen:
                continue
            seen.add(mid)
            data.append(
                {
                    "id": mid,
                    "object": "model",
                    "type": "model",
                    "display_name": m["display_name"],
                    "created": 0,
                    "created_at": "2024-01-01T00:00:00Z",
                    "owned_by": m.get("owned_by", "microsoft-foundry"),
                }
            )
        return {
            "object": "list",
            "data": data,
            "has_more": False,
            "first_id": data[0]["id"] if data else "",
            "last_id": data[-1]["id"] if data else "",
        }

    @app.get("/v1/models", dependencies=[Depends(require_provider_key)])
    @app.get("/models", dependencies=[Depends(require_provider_key)])
    @app.get("/v1/v1/models", dependencies=[Depends(require_provider_key)])
    async def models() -> dict[str, Any]:
        return _build_models_list()

    @app.get("/v1/models/{model_id:path}", dependencies=[Depends(require_provider_key)])
    @app.get("/models/{model_id:path}", dependencies=[Depends(require_provider_key)])
    @app.get("/v1/v1/models/{model_id:path}", dependencies=[Depends(require_provider_key)])
    async def get_model(model_id: str) -> dict[str, Any]:
        return {
            "id": model_id,
            "object": "model",
            "type": "model",
            "display_name": model_id,
            "created": 0,
            "created_at": "2024-01-01T00:00:00Z",
            "owned_by": "microsoft-foundry",
        }

    @app.api_route("/v1/api/hello", methods=["GET", "HEAD"], include_in_schema=False)
    @app.api_route("/api/hello", methods=["GET", "HEAD"], include_in_schema=False)
    async def api_hello() -> dict[str, str]:
        return {"status": "ok"}

    @app.post("/v1/audio/speech", dependencies=[Depends(require_provider_key)])
    async def audio_speech(body: SpeechRequest):
        audio_bytes, media_type = await run_in_threadpool(
            runtime_speech_gateway.synthesize_speech,
            text=body.input,
            voice=body.voice,
            response_format=body.response_format,
            speed=body.speed,
        )
        return Response(
            content=audio_bytes,
            media_type=media_type,
            headers={
                "Content-Type": media_type,
                "Content-Length": str(len(audio_bytes)),
                "Accept-Ranges": "bytes",
                "Cache-Control": "no-cache",
            },
        )

    async def _authenticate_ws(websocket: WebSocket) -> bool:
        # Fail closed like the HTTP routes: an unconfigured provider key must
        # not turn the realtime voice endpoint into an open Azure spend.
        # Browser WebSocket clients cannot set headers, so the query token
        # stays supported here (only here); comparison is timing-safe, an
        # empty token never matches, and the admin key is not a provider
        # credential.
        if not runtime_settings.provider_api_key:
            return False
        token = websocket.query_params.get("api_key") or websocket.query_params.get("token")
        if not token:
            auth_header = websocket.headers.get("authorization", "")
            if auth_header.lower().startswith("bearer "):
                token = auth_header[7:].strip()
            else:
                token = websocket.headers.get("api-key") or websocket.headers.get("x-api-key")
        return key_matches(token, runtime_settings.provider_api_key)

    @app.websocket("/v1/realtime")
    @app.websocket("/api/realtime/ws")
    async def realtime_ws(websocket: WebSocket):
        await websocket.accept()
        client_key = websocket.client.host if websocket.client else "unknown"
        if auth_failure_limiter.retry_after(client_key) is not None:
            await websocket.send_text(
                json.dumps({
                    "type": "error",
                    "error": {
                        "message": "Too many failed authentication attempts.",
                        "type": "rate_limit_error",
                        "code": "auth_rate_limited",
                    },
                })
            )
            await websocket.close(code=status.WS_1008_POLICY_VIOLATION)
            return
        if not await _authenticate_ws(websocket):
            auth_failure_limiter.record(client_key)
            await websocket.send_text(
                json.dumps({
                    "type": "error",
                    "error": {
                        "message": "Incorrect API key provided.",
                        "type": "authentication_error",
                        "code": "invalid_api_key",
                    },
                })
            )
            await websocket.close(code=status.WS_1008_POLICY_VIOLATION)
            return

        model = websocket.query_params.get("model")
        voice = websocket.query_params.get("voice")
        instructions = websocket.query_params.get("instructions")

        session = runtime_voicelive_gateway.create_session(
            client_ws=websocket,
            model=model,
            voice=voice,
            instructions=instructions,
        )
        await session.run()

    @app.post("/v1/responses", dependencies=[Depends(require_provider_key)])
    async def responses(body: ResponsesRequest):
        payload = body.model_dump(exclude_none=True)
        if not body.stream:
            return await run_in_threadpool(runtime_gateway.create_response, payload)

        events = await run_in_threadpool(runtime_gateway.stream_events, payload)

        def response_stream():
            try:
                for event in events:
                    yield _json_sse(event, event.get("type"))
                yield "data: [DONE]\n\n"
            except ProviderError as exc:
                yield _json_sse(exc.as_dict(), "error")

        return StreamingResponse(
            response_stream(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    @app.post("/v1/chat/completions", dependencies=[Depends(require_provider_key)])
    async def chat_completions(body: ChatCompletionsRequest):
        response_payload = _chat_response_payload(body)
        chat_id = f"chatcmpl-{uuid.uuid4().hex}"
        created = int(time.time())

        if body.stream:
            events = await run_in_threadpool(
                runtime_gateway.stream_events, response_payload
            )

            def chat_stream():
                yield _json_sse(
                    {
                        "id": chat_id,
                        "object": "chat.completion.chunk",
                        "created": created,
                        "model": runtime_settings.provider_model_id,
                        "choices": [
                            {
                                "index": 0,
                                "delta": {"role": "assistant", "content": ""},
                                "finish_reason": None,
                            }
                        ],
                    }
                )
                try:
                    for event in events:
                        if event.get("type") != "response.output_text.delta":
                            continue
                        delta = event.get("delta", "")
                        if not delta:
                            continue
                        yield _json_sse(
                            {
                                "id": chat_id,
                                "object": "chat.completion.chunk",
                                "created": created,
                                "model": runtime_settings.provider_model_id,
                                "choices": [
                                    {
                                        "index": 0,
                                        "delta": {"content": delta},
                                        "finish_reason": None,
                                    }
                                ],
                            }
                        )
                    yield _json_sse(
                        {
                            "id": chat_id,
                            "object": "chat.completion.chunk",
                            "created": created,
                            "model": runtime_settings.provider_model_id,
                            "choices": [
                                {"index": 0, "delta": {}, "finish_reason": "stop"}
                            ],
                        }
                    )
                    yield "data: [DONE]\n\n"
                except ProviderError as exc:
                    yield _json_sse(exc.as_dict())
                    yield "data: [DONE]\n\n"

            return StreamingResponse(
                chat_stream(),
                media_type="text/event-stream",
                headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
            )

        foundry_response = await run_in_threadpool(
            runtime_gateway.create_response, response_payload
        )
        usage = foundry_response.get("usage") or {}
        return {
            "id": chat_id,
            "object": "chat.completion",
            "created": created,
            "model": runtime_settings.provider_model_id,
            "choices": [
                {
                    "index": 0,
                    "message": {
                        "role": "assistant",
                        "content": extract_output_text(foundry_response),
                    },
                    "finish_reason": "stop",
                }
            ],
            "usage": {
                "prompt_tokens": usage.get("input_tokens", 0),
                "completion_tokens": usage.get("output_tokens", 0),
                "total_tokens": usage.get("total_tokens", 0),
            },
        }

    @app.post("/v1/messages", dependencies=[Depends(require_provider_key)])
    @app.post("/messages", dependencies=[Depends(require_provider_key)])
    @app.post("/v1/v1/messages", dependencies=[Depends(require_provider_key)])
    async def anthropic_messages(request: Request):
        body = await request.json()
        model_name = body.get("model") or runtime_settings.provider_model_id
        stream = bool(body.get("stream", False))
        response_payload = _anthropic_to_foundry_payload(
            body, runtime_settings.provider_model_id
        )

        if stream:
            events = await run_in_threadpool(
                runtime_gateway.stream_events, response_payload
            )

            def anthropic_event_stream():
                msg_id = f"msg_{secrets.token_hex(12)}"
                start_event = {
                    "type": "message_start",
                    "message": {
                        "id": msg_id,
                        "type": "message",
                        "role": "assistant",
                        "content": [],
                        "model": model_name,
                        "stop_reason": None,
                        "stop_sequence": None,
                        "usage": {"input_tokens": 10, "output_tokens": 0},
                    },
                }
                yield f"event: message_start\ndata: {json.dumps(start_event, separators=(',', ':'))}\n\n"

                current_block_index = -1
                active_block_type: str | None = None  # "text" or "tool_use"
                has_tool_call = False
                output_tokens = 0

                try:
                    for event in events:
                        ev_type = event.get("type", "")

                        if ev_type == "response.output_item.added":
                            item = event.get("item", {})
                            item_type = item.get("type") if isinstance(item, dict) else None
                            if item_type == "function_call":
                                if active_block_type is not None:
                                    yield f"event: content_block_stop\ndata: {json.dumps({'type': 'content_block_stop', 'index': current_block_index}, separators=(',', ':'))}\n\n"
                                    active_block_type = None
                                current_block_index += 1
                                active_block_type = "tool_use"
                                has_tool_call = True
                                call_id = item.get("call_id") or item.get("id") or f"toolu_{secrets.token_hex(8)}"
                                name = item.get("name", "tool")
                                start_data = {
                                    "type": "content_block_start",
                                    "index": current_block_index,
                                    "content_block": {
                                        "type": "tool_use",
                                        "id": call_id,
                                        "name": name,
                                        "input": {},
                                    },
                                }
                                yield f"event: content_block_start\ndata: {json.dumps(start_data, separators=(',', ':'))}\n\n"

                        elif ev_type == "response.function_call_arguments.delta":
                            delta_json = event.get("delta", "")
                            if not delta_json:
                                continue
                            output_tokens += 1
                            if active_block_type != "tool_use":
                                if active_block_type is not None:
                                    yield f"event: content_block_stop\ndata: {json.dumps({'type': 'content_block_stop', 'index': current_block_index}, separators=(',', ':'))}\n\n"
                                    active_block_type = None
                                current_block_index += 1
                                active_block_type = "tool_use"
                                has_tool_call = True
                                call_id = event.get("call_id") or f"toolu_{secrets.token_hex(8)}"
                                name = event.get("name", "tool")
                                start_data = {
                                    "type": "content_block_start",
                                    "index": current_block_index,
                                    "content_block": {
                                        "type": "tool_use",
                                        "id": call_id,
                                        "name": name,
                                        "input": {},
                                    },
                                }
                                yield f"event: content_block_start\ndata: {json.dumps(start_data, separators=(',', ':'))}\n\n"
                            delta_data = {
                                "type": "content_block_delta",
                                "index": current_block_index,
                                "delta": {"type": "input_json_delta", "partial_json": delta_json},
                            }
                            yield f"event: content_block_delta\ndata: {json.dumps(delta_data, separators=(',', ':'))}\n\n"

                        elif ev_type in {"response.function_call_arguments.done", "response.output_item.done"}:
                            item = event.get("item", {})
                            item_type = item.get("type") if isinstance(item, dict) else None
                            if active_block_type == "tool_use" and (item_type == "function_call" or ev_type == "response.function_call_arguments.done"):
                                yield f"event: content_block_stop\ndata: {json.dumps({'type': 'content_block_stop', 'index': current_block_index}, separators=(',', ':'))}\n\n"
                                active_block_type = None
                            elif active_block_type == "text" and item_type == "message":
                                yield f"event: content_block_stop\ndata: {json.dumps({'type': 'content_block_stop', 'index': current_block_index}, separators=(',', ':'))}\n\n"
                                active_block_type = None

                        elif ev_type == "response.output_text.delta":
                            delta_text = event.get("delta", "")
                            if not delta_text:
                                continue
                            output_tokens += 1
                            if active_block_type != "text":
                                if active_block_type is not None:
                                    yield f"event: content_block_stop\ndata: {json.dumps({'type': 'content_block_stop', 'index': current_block_index}, separators=(',', ':'))}\n\n"
                                    active_block_type = None
                                current_block_index += 1
                                active_block_type = "text"
                                start_data = {
                                    "type": "content_block_start",
                                    "index": current_block_index,
                                    "content_block": {"type": "text", "text": ""},
                                }
                                yield f"event: content_block_start\ndata: {json.dumps(start_data, separators=(',', ':'))}\n\n"
                            delta_data = {
                                "type": "content_block_delta",
                                "index": current_block_index,
                                "delta": {"type": "text_delta", "text": delta_text},
                            }
                            yield f"event: content_block_delta\ndata: {json.dumps(delta_data, separators=(',', ':'))}\n\n"

                    if active_block_type is not None:
                        yield f"event: content_block_stop\ndata: {json.dumps({'type': 'content_block_stop', 'index': current_block_index}, separators=(',', ':'))}\n\n"
                        active_block_type = None

                    if current_block_index < 0:
                        yield f"event: content_block_start\ndata: {json.dumps({'type': 'content_block_start', 'index': 0, 'content_block': {'type': 'text', 'text': ''}}, separators=(',', ':'))}\n\n"
                        yield f"event: content_block_stop\ndata: {json.dumps({'type': 'content_block_stop', 'index': 0}, separators=(',', ':'))}\n\n"

                    stop_reason = "tool_use" if has_tool_call else "end_turn"
                    msg_delta = {
                        "type": "message_delta",
                        "delta": {"stop_reason": stop_reason, "stop_sequence": None},
                        "usage": {"output_tokens": max(output_tokens, 1)},
                    }
                    yield f"event: message_delta\ndata: {json.dumps(msg_delta, separators=(',', ':'))}\n\n"
                    yield f"event: message_stop\ndata: {json.dumps({'type': 'message_stop'}, separators=(',', ':'))}\n\n"

                except Exception as exc:
                    if active_block_type is not None:
                        yield f"event: content_block_stop\ndata: {json.dumps({'type': 'content_block_stop', 'index': current_block_index}, separators=(',', ':'))}\n\n"
                    err_event = {
                        "type": "error",
                        "error": {"type": "api_error", "message": str(exc)},
                    }
                    yield f"event: error\ndata: {json.dumps(err_event, separators=(',', ':'))}\n\n"
                    yield f"event: message_stop\ndata: {json.dumps({'type': 'message_stop'}, separators=(',', ':'))}\n\n"

            return StreamingResponse(
                anthropic_event_stream(),
                media_type="text/event-stream",
                headers={
                    "Cache-Control": "no-cache",
                    "Connection": "keep-alive",
                    "anthropic-version": "2023-06-01",
                },
            )

        foundry_response = await run_in_threadpool(
            runtime_gateway.create_response, response_payload
        )
        usage = foundry_response.get("usage") or {}
        content_blocks: list[dict[str, Any]] = []
        has_tool_call = False

        for item in foundry_response.get("output", []):
            item_type = item.get("type")
            if item_type == "message":
                for c in item.get("content", []):
                    if c.get("type") in {"text", "output_text"}:
                        text_val = c.get("text", "")
                        if text_val:
                            content_blocks.append({"type": "text", "text": text_val})
            elif item_type == "function_call":
                call_id = item.get("call_id") or item.get("id") or f"toolu_{secrets.token_hex(8)}"
                name = item.get("name", "tool")
                raw_args = item.get("arguments", "{}")
                if isinstance(raw_args, str):
                    try:
                        args = json.loads(raw_args)
                    except Exception:
                        args = {"raw": raw_args}
                elif isinstance(raw_args, dict):
                    args = raw_args
                else:
                    args = {}
                content_blocks.append({
                    "type": "tool_use",
                    "id": call_id,
                    "name": name,
                    "input": args,
                })
                has_tool_call = True

        if not content_blocks:
            text_content = extract_output_text(foundry_response)
            content_blocks = [{"type": "text", "text": text_content}]

        stop_reason = "tool_use" if has_tool_call else "end_turn"
        msg_id = f"msg_{secrets.token_hex(12)}"
        return JSONResponse(
            content={
                "id": msg_id,
                "type": "message",
                "role": "assistant",
                "content": content_blocks,
                "model": model_name,
                "stop_reason": stop_reason,
                "stop_sequence": None,
                "usage": {
                    "input_tokens": usage.get("input_tokens", 10),
                    "output_tokens": usage.get("output_tokens", 10),
                },
            },
            headers={"anthropic-version": "2023-06-01"},
        )

    app.mount("/assets", NoCacheStaticFiles(directory=STATIC_DIR), name="assets")

    @app.get("/", include_in_schema=False)
    async def dashboard() -> FileResponse:
        return FileResponse(
            STATIC_DIR / "index.html",
            headers={"Cache-Control": "no-store"},
        )

    return app
