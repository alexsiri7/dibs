"""The MCP server over Streamable HTTP, with `/mcp` behind OAuth bearer tokens."""

import copy
import logging
import os
from urllib.parse import urlsplit

import uvicorn
from starlette import status
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.types import ASGIApp, Receive, Scope, Send
from starlette.websockets import WebSocketClose
from uvicorn.config import LOGGING_CONFIG

from dibs import oauth
from dibs.server import mcp

PUBLIC_PREFIXES = ("/.well-known/", "/oauth/")


@mcp.custom_route("/health", methods=["GET"])
async def health(_request: Request) -> Response:
    return JSONResponse({"status": "ok"})


def _is_public(path: str) -> bool:
    return path == "/health" or path.startswith(PUBLIC_PREFIXES)


def _header(scope: Scope, name: bytes) -> str | None:
    for key, value in scope.get("headers", []):
        if key.lower() == name:
            return value.decode("latin-1")
    return None


def _bearer_token(scope: Scope) -> str | None:
    scheme, _, token = (_header(scope, b"authorization") or "").partition(" ")
    return token.strip() if scheme.lower() == "bearer" else None


def _on_public_host(scope: Scope) -> bool:
    # A DNS-rebinding page reaches us under its own hostname, which its Host header carries.
    public_host = urlsplit(os.environ.get(oauth.PUBLIC_BASE_URL, "")).netloc.lower()
    return bool(public_host) and (_header(scope, b"host") or "").lower() == public_host


def _challenge() -> str:
    base = os.environ.get(oauth.PUBLIC_BASE_URL, "").rstrip("/")
    if not base:
        return 'Bearer error="invalid_token"'
    return (
        f'Bearer error="invalid_token", '
        f'resource_metadata="{base}/.well-known/oauth-protected-resource"'
    )


def require_auth(app: ASGIApp) -> ASGIApp:
    """Let only requests to the public host with a valid access token past, except to the
    public paths."""

    async def gate(scope: Scope, receive: Receive, send: Send) -> None:
        # Lifespan must reach the app so the MCP session manager starts.
        if scope["type"] == "lifespan" or _is_public(scope["path"]):
            await app(scope, receive, send)
            return
        if not _on_public_host(scope):
            refusal: ASGIApp = JSONResponse({"error": "misdirected_request"}, status_code=421)
        elif (token := _bearer_token(scope)) and oauth.verify_access_token(token):
            await app(scope, receive, send)
            return
        else:
            refusal = JSONResponse(
                {"error": "unauthorized"},
                status_code=401,
                headers={"www-authenticate": _challenge()},
            )
        if scope["type"] == "websocket":
            refusal = WebSocketClose(code=status.WS_1008_POLICY_VIOLATION)
        await refusal(scope, receive, send)

    return gate


def build_app() -> ASGIApp:
    return require_auth(mcp.streamable_http_app())


class PathOnlyAccessLog(logging.Filter):
    """Drop the query string from uvicorn's access log: OAuth codes and state travel there."""

    def filter(self, record: logging.LogRecord) -> bool:
        client, method, path, http_version, status = record.args
        record.args = (client, method, path.partition("?")[0], http_version, status)
        return True


def log_config() -> dict:
    config = copy.deepcopy(LOGGING_CONFIG)
    config["filters"] = {"path_only": {"()": PathOnlyAccessLog}}
    config["loggers"]["uvicorn.access"]["filters"] = ["path_only"]
    return config


def main() -> None:
    uvicorn.run(
        build_app(),
        host="0.0.0.0",
        port=int(os.environ.get("PORT", "8000")),
        log_config=log_config(),
    )


if __name__ == "__main__":
    main()
