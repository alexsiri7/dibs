import base64
import hashlib
import io
import logging.config
import time
from urllib.parse import parse_qs, urlparse

import httpx
import jwt
import pytest
import respx
from uvicorn.logging import AccessFormatter

from dibs import app, config, google_oidc, oauth, oauth_store
from dibs.server import mcp

SECRET = "s" * 48
OWNER = "owner@example.com"
BASE = "https://dibs.example"
CLIENT_REDIRECT = "https://claude.ai/api/mcp/auth_callback"
VERIFIER = "v" * 64


@pytest.fixture
def oauth_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(config.SECRET_KEY, SECRET)
    monkeypatch.setenv(config.ALLOWED_EMAIL, OWNER)
    monkeypatch.setenv(config.GOOGLE_CLIENT_ID, "google-client")
    monkeypatch.setenv(config.GOOGLE_CLIENT_SECRET, "google-secret")
    monkeypatch.setenv(config.PUBLIC_BASE_URL, BASE)
    monkeypatch.delenv(config.ALLOWED_GOOGLE_SUB, raising=False)
    monkeypatch.delenv(config.TOKENS_NOT_BEFORE, raising=False)


@pytest.fixture
async def client():
    transport = httpx.ASGITransport(app=app.build_app())
    async with httpx.AsyncClient(transport=transport, base_url=BASE) as c:
        yield c


def google_id_token(
    email: str,
    verified: bool = True,
    sub: str = "g-123",
    aud: str = "google-client",
    iss: str = "https://accounts.google.com",
) -> str:
    return jwt.encode(
        {"sub": sub, "email": email, "email_verified": verified, "aud": aud, "iss": iss},
        "google" * 8,
        algorithm="HS256",
    )


def challenge(verifier: str) -> str:
    digest = hashlib.sha256(verifier.encode()).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode()


async def register(client: httpx.AsyncClient) -> str:
    response = await client.post("/oauth/register", json={"redirect_uris": [CLIENT_REDIRECT]})
    assert response.status_code == 201
    return response.json()["client_id"]


async def authorize(client: httpx.AsyncClient, client_id: str, **params: str) -> httpx.Response:
    response = await client.get(
        "/oauth/authorize",
        params={
            "response_type": "code",
            "client_id": client_id,
            "redirect_uri": CLIENT_REDIRECT,
            "state": "client-state",
            "code_challenge": challenge(VERIFIER),
            "code_challenge_method": "S256",
            **params,
        },
    )
    assert response.status_code == 302
    return response


async def sign_in(
    client: httpx.AsyncClient, client_id: str | None = None, **params: str
) -> httpx.Response:
    """Authorize (registering a client unless given one) and come back from Google."""
    authorize_response = await authorize(client, client_id or await register(client), **params)
    assert_security_headers(authorize_response)
    location = urlparse(authorize_response.headers["location"])
    assert location.netloc == "accounts.google.com"
    state = parse_qs(location.query)["state"][0]
    return await client.get("/oauth/callback", params={"code": "g", "state": state})


def issued_code(callback: httpx.Response) -> str:
    assert callback.status_code == 302
    location = callback.headers["location"]
    assert location.startswith(CLIENT_REDIRECT + "?")
    query = parse_qs(urlparse(location).query)
    assert query["state"] == ["client-state"]
    return query["code"][0]


def token_form(code: str, client_id: str, verifier: str = VERIFIER) -> dict[str, str]:
    return {
        "grant_type": "authorization_code",
        "code": code,
        "client_id": client_id,
        "redirect_uri": CLIENT_REDIRECT,
        "code_verifier": verifier,
    }


async def test_health_is_public_and_offline(
    client: httpx.AsyncClient, respx_mock: respx.MockRouter
) -> None:
    response = await client.get("/health")

    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


async def test_mcp_without_token_is_401_with_resource_metadata(
    oauth_env: None, client: httpx.AsyncClient
) -> None:
    response = await client.post("/mcp", json={})

    assert response.status_code == 401
    assert (
        f'resource_metadata="{BASE}/.well-known/oauth-protected-resource"'
        in response.headers["www-authenticate"]
    )


def assert_security_headers(response: httpx.Response) -> None:
    assert response.headers["strict-transport-security"].startswith("max-age=")
    assert response.headers["referrer-policy"] == "no-referrer"
    assert response.headers["x-content-type-options"] == "nosniff"


async def test_public_responses_and_refusals_carry_security_headers(
    oauth_env: None, client: httpx.AsyncClient
) -> None:
    health = await client.get("/health")
    unauthorized = await client.post("/mcp", json={})
    misdirected = await client.post("/mcp", json={}, headers={"Host": "attacker.example"})

    assert [health.status_code, unauthorized.status_code, misdirected.status_code] == [
        200,
        401,
        421,
    ]
    for response in (health, unauthorized, misdirected):
        assert_security_headers(response)


def access_token(**claims: object) -> str:
    now = int(time.time())
    return jwt.encode(
        {
            "iss": BASE,
            "aud": f"{BASE}/mcp",
            "sub": "g-123",
            "email": OWNER,
            "typ": "access",
            "iat": now,
            "exp": now + 60,
            **claims,
        },
        SECRET,
        algorithm="HS256",
    )


def without(token: str, *names: str) -> str:
    claims = jwt.decode(token, options={"verify_signature": False})
    return jwt.encode(
        {k: v for k, v in claims.items() if k not in names}, SECRET, algorithm="HS256"
    )


@pytest.mark.parametrize(
    ("make_token", "unset_allowed_email"),
    [
        pytest.param(lambda: "garbage", False, id="garbage"),
        pytest.param(
            lambda: jwt.encode(
                {"sub": "g-123", "email": OWNER, "typ": "access"}, "k" * 48, algorithm="HS256"
            ),
            False,
            id="other-key",
        ),
        pytest.param(lambda: access_token(exp=int(time.time()) - 10), False, id="expired"),
        pytest.param(lambda: access_token(iss="https://other.example"), False, id="other-iss"),
        pytest.param(lambda: access_token(aud="https://other.example/mcp"), False, id="other-aud"),
        pytest.param(lambda: without(access_token(), "iss"), False, id="no-iss"),
        pytest.param(lambda: without(access_token(), "aud"), False, id="no-aud"),
        pytest.param(
            lambda: oauth.create_access_token("g-9", "someone@else.com"), False, id="other-email"
        ),
        pytest.param(
            lambda: oauth.create_refresh_token("g-123", OWNER, "client-1"), False, id="refresh"
        ),
        pytest.param(
            lambda: oauth.create_access_token("g-123", OWNER), True, id="allowed-email-unset"
        ),
    ],
)
async def test_mcp_rejects_bad_tokens(
    oauth_env: None,
    client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    make_token,
    unset_allowed_email: bool,
) -> None:
    token = make_token()
    if unset_allowed_email:
        monkeypatch.delenv(config.ALLOWED_EMAIL)

    response = await client.post("/mcp", json={}, headers={"Authorization": f"Bearer {token}"})

    assert response.status_code == 401


async def test_valid_token_reaches_mcp(oauth_env: None) -> None:
    calls = []

    async def stub(scope, receive, send) -> None:
        calls.append(scope["path"])
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b""})

    transport = httpx.ASGITransport(app=app.require_auth(stub))
    async with httpx.AsyncClient(transport=transport, base_url=BASE) as c:
        token = oauth.create_access_token("g-123", OWNER)
        response = await c.post("/mcp", headers={"Authorization": f"Bearer {token}"})

    assert response.status_code == 200
    assert calls == ["/mcp"]


async def test_mcp_matches_the_public_host_case_insensitively(
    oauth_env: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = []

    async def stub(scope, receive, send) -> None:
        calls.append(scope["path"])
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b""})

    monkeypatch.setenv(config.PUBLIC_BASE_URL, "https://Dibs.Example")
    transport = httpx.ASGITransport(app=app.require_auth(stub))
    async with httpx.AsyncClient(transport=transport, base_url=BASE) as c:
        token = oauth.create_access_token("g-123", OWNER)
        response = await c.post(
            "/mcp", headers={"Authorization": f"Bearer {token}", "Host": "dibs.EXAMPLE"}
        )

    assert response.status_code == 200
    assert calls == ["/mcp"]


@pytest.mark.parametrize("scope_type", ["http", "websocket"])
@pytest.mark.parametrize("host", [b"attacker.example", b"localhost:8000", None])
async def test_mcp_refuses_other_hosts_even_with_a_valid_token(
    oauth_env: None, scope_type: str, host: bytes | None
) -> None:
    calls = []
    sent = []

    async def stub(scope, receive, send) -> None:
        calls.append(scope["path"])

    async def receive():
        return {"type": "websocket.connect" if scope_type == "websocket" else "http.request"}

    async def send(message) -> None:
        sent.append(message)

    token = oauth.create_access_token("g-123", OWNER).encode()
    headers = [(b"authorization", b"Bearer " + token)]
    if host is not None:
        headers.append((b"host", host))
    await app.require_auth(stub)(
        {"type": scope_type, "method": "POST", "path": "/mcp", "headers": headers}, receive, send
    )

    assert calls == []
    if scope_type == "websocket":
        assert [m["type"] for m in sent] == ["websocket.close"]
    else:
        assert sent[0]["status"] == 421


async def test_mcp_needs_public_base_url_to_accept_any_host(
    oauth_env: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    token = oauth.create_access_token("g-123", OWNER)
    monkeypatch.delenv(config.PUBLIC_BASE_URL)
    transport = httpx.ASGITransport(app=app.build_app())
    async with httpx.AsyncClient(transport=transport, base_url=BASE) as c:
        response = await c.post("/mcp", headers={"Authorization": f"Bearer {token}"})

    assert response.status_code == 421


async def test_websocket_without_valid_token_is_closed_before_the_app(oauth_env: None) -> None:
    calls = []
    sent = []

    async def stub(scope, receive, send) -> None:
        calls.append(scope["type"])

    async def receive():
        return {"type": "websocket.connect"}

    async def send(message) -> None:
        sent.append(message)

    gate = app.require_auth(stub)
    host = (b"host", b"dibs.example")
    for headers in ([host], [host, (b"authorization", b"Bearer garbage")]):
        await gate({"type": "websocket", "path": "/mcp", "headers": headers}, receive, send)

    assert calls == []
    assert [m["type"] for m in sent] == ["websocket.close", "websocket.close"]


async def test_lifespan_and_authorized_websocket_reach_the_app(oauth_env: None) -> None:
    calls = []

    async def stub(scope, receive, send) -> None:
        calls.append(scope["type"])

    async def unused(*_args) -> None:
        raise AssertionError("the gate should not talk to the client")

    token = oauth.create_access_token("g-123", OWNER).encode()
    gate = app.require_auth(stub)
    await gate({"type": "lifespan"}, unused, unused)
    await gate(
        {
            "type": "websocket",
            "path": "/mcp",
            "headers": [(b"host", b"dibs.example"), (b"authorization", b"Bearer " + token)],
        },
        unused,
        unused,
    )

    assert calls == ["lifespan", "websocket"]


async def test_discovery_metadata(oauth_env: None, client: httpx.AsyncClient) -> None:
    resource = (await client.get("/.well-known/oauth-protected-resource")).json()
    server = (await client.get("/.well-known/oauth-authorization-server")).json()

    assert resource["resource"] == f"{BASE}/mcp"
    assert resource["authorization_servers"] == [BASE]
    assert server["issuer"] == BASE
    assert server["authorization_endpoint"] == f"{BASE}/oauth/authorize"
    assert server["token_endpoint"] == f"{BASE}/oauth/token"
    assert server["registration_endpoint"] == f"{BASE}/oauth/register"
    assert server["code_challenge_methods_supported"] == ["S256"]


@pytest.mark.parametrize("iss", ["https://accounts.google.com", "accounts.google.com"])
async def test_sign_in_flow_for_allowed_account(
    oauth_env: None, client: httpx.AsyncClient, respx_mock: respx.MockRouter, iss: str
) -> None:
    respx_mock.post(google_oidc.GOOGLE_TOKEN_URL).respond(
        json={"id_token": google_id_token("Owner@Example.com", iss=iss)}
    )

    client_id = await register(client)
    resource = f"{BASE}/mcp"
    code = issued_code(await sign_in(client, client_id, scope="claudeai", resource=resource))
    tokens = await client.post(
        "/oauth/token", data={**token_form(code, client_id), "resource": resource}
    )

    assert tokens.status_code == 200
    assert tokens.json()["scope"] == oauth.SCOPE
    assert tokens.json()["expires_in"] == 60 * 60
    assert oauth.verify_access_token(tokens.json()["access_token"])

    refreshed = await client.post(
        "/oauth/token",
        data={
            "grant_type": "refresh_token",
            "refresh_token": tokens.json()["refresh_token"],
            "client_id": client_id,
        },
    )
    assert refreshed.status_code == 200
    assert oauth.verify_access_token(refreshed.json()["access_token"])
    assert session_start(refreshed.json()["refresh_token"]) == session_start(
        tokens.json()["refresh_token"]
    )

    reused = await client.post("/oauth/token", data=token_form(code, client_id))
    assert reused.status_code == 400
    assert reused.json()["error"] == "invalid_grant"


async def test_authorize_flood_does_not_block_sign_in(
    oauth_env: None,
    client: httpx.AsyncClient,
    respx_mock: respx.MockRouter,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(oauth_store.auth_codes, "capacity", 2)
    respx_mock.post(google_oidc.GOOGLE_TOKEN_URL).respond(json={"id_token": google_id_token(OWNER)})
    attacker = await register(client)
    for _ in range(5):
        await authorize(client, attacker)

    assert issued_code(await sign_in(client))


def login_state(key: str = SECRET, typ: str = "login", expires_in: int = 600) -> str:
    return jwt.encode(
        {
            "typ": typ,
            "client_state": "client-state",
            "redirect_uri": CLIENT_REDIRECT,
            "code_challenge": challenge(VERIFIER),
            "client_id": "any-client",
            "exp": int(time.time()) + expires_in,
        },
        key,
        algorithm="HS256",
    )


@pytest.mark.parametrize(
    "state",
    [
        pytest.param(login_state(key="k" * 48), id="other-key"),
        pytest.param(login_state(expires_in=-1), id="expired"),
        pytest.param(login_state(typ="client"), id="client-id"),
        pytest.param("not-a-state", id="random"),
    ],
)
async def test_callback_rejects_forged_or_expired_state(
    oauth_env: None, client: httpx.AsyncClient, respx_mock: respx.MockRouter, state: str
) -> None:
    response = await client.get("/oauth/callback", params={"code": "g", "state": state})

    assert response.status_code == 400
    assert response.json()["error"] == "invalid_request"
    assert "location" not in response.headers
    assert not respx_mock.calls


def session_start(refresh_token: str) -> int:
    return jwt.decode(refresh_token, options={"verify_signature": False})["auth_time"]


async def refresh(client: httpx.AsyncClient, refresh_token: str) -> httpx.Response:
    return await client.post(
        "/oauth/token",
        data={
            "grant_type": "refresh_token",
            "refresh_token": refresh_token,
            "client_id": "client-1",
        },
    )


@pytest.mark.parametrize(
    "refresh_token",
    [
        pytest.param(
            lambda: oauth.create_refresh_token(
                "g-123", OWNER, "client-1", auth_time=int(time.time()) - 60 * 60 * 24 * 90
            ),
            id="session-too-old",
        ),
        pytest.param(
            lambda: oauth._create_token(
                "g-123", OWNER, "refresh", oauth.REFRESH_TOKEN_TTL, client_id="client-1"
            ),
            id="no-auth-time",
        ),
    ],
)
async def test_refresh_refuses_expired_or_unknown_sessions(
    oauth_env: None, client: httpx.AsyncClient, refresh_token
) -> None:
    response = await refresh(client, refresh_token())

    assert response.status_code == 400
    assert response.json()["error"] == "invalid_grant"
    assert "access_token" not in response.json()


async def test_tokens_issued_before_tokens_not_before_are_refused(
    oauth_env: None, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    client_id = await register(client)
    access_token = oauth.create_access_token("g-123", OWNER)
    refresh_token = oauth.create_refresh_token("g-123", OWNER, "client-1")

    monkeypatch.setenv(config.TOKENS_NOT_BEFORE, str(int(time.time()) + 60))
    assert oauth.verify_access_token(access_token) is None
    refused = await refresh(client, refresh_token)
    assert refused.status_code == 400
    assert refused.json()["error"] == "invalid_grant"
    await authorize(client, client_id)

    monkeypatch.setenv(config.TOKENS_NOT_BEFORE, str(int(time.time()) - 60))
    assert oauth.verify_access_token(access_token)
    assert (await refresh(client, refresh_token)).status_code == 200


async def test_invalid_tokens_not_before_fails_closed(
    oauth_env: None, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    access_token = oauth.create_access_token("g-123", OWNER)
    refresh_token = oauth.create_refresh_token("g-123", OWNER, "client-1")
    monkeypatch.setenv(config.TOKENS_NOT_BEFORE, "yesterday")

    assert oauth.verify_access_token(access_token) is None
    assert_unconfigured(await refresh(client, refresh_token), config.TOKENS_NOT_BEFORE)


@pytest.mark.parametrize(
    "id_token",
    [
        pytest.param(google_id_token("someone@else.com"), id="other-account"),
        pytest.param(google_id_token(OWNER, verified=False), id="unverified-email"),
        pytest.param(google_id_token(OWNER, sub="g-999"), id="other-sub"),
        pytest.param(google_id_token(OWNER, aud="other-client"), id="other-audience"),
        pytest.param(google_id_token(OWNER, iss="https://evil.example"), id="other-issuer"),
    ],
)
async def test_other_google_accounts_are_refused(
    oauth_env: None,
    client: httpx.AsyncClient,
    respx_mock: respx.MockRouter,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
    id_token: str,
) -> None:
    monkeypatch.setenv(config.ALLOWED_GOOGLE_SUB, "g-123")
    respx_mock.post(google_oidc.GOOGLE_TOKEN_URL).respond(json={"id_token": id_token})

    with caplog.at_level(logging.DEBUG):
        callback = await sign_in(client)

    assert callback.status_code == 403
    assert "location" not in callback.headers
    assert len(oauth_store.auth_codes) == 0
    refused_email = jwt.decode(id_token, options={"verify_signature": False})["email"]
    assert refused_email not in caplog.text


@pytest.mark.parametrize(
    "google_response",
    [
        pytest.param(httpx.Response(500), id="token-endpoint-error"),
        pytest.param(httpx.ConnectError("unreachable"), id="network-error"),
        pytest.param(httpx.Response(200, text="<html>"), id="not-json"),
        pytest.param(httpx.Response(200, json={}), id="no-id-token"),
        pytest.param(httpx.Response(200, json={"id_token": "garbage"}), id="undecodable"),
        pytest.param(httpx.Response(200, json={"id_token": google_id_token("")}), id="no-email"),
        pytest.param(
            httpx.Response(200, json={"id_token": google_id_token(OWNER, sub="")}), id="no-sub"
        ),
    ],
)
async def test_google_failures_are_server_errors_not_refusals(
    oauth_env: None,
    client: httpx.AsyncClient,
    respx_mock: respx.MockRouter,
    google_response: httpx.Response | Exception,
) -> None:
    respx_mock.post(google_oidc.GOOGLE_TOKEN_URL).mock(side_effect=[google_response])

    callback = await sign_in(client)

    assert callback.status_code == 503
    assert callback.json()["error"] == "server_error"
    assert "location" not in callback.headers
    assert len(oauth_store.auth_codes) == 0


def test_access_tokens_for_another_google_sub_are_refused(
    oauth_env: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(config.ALLOWED_GOOGLE_SUB, "g-123")

    assert oauth.verify_access_token(oauth.create_access_token("g-123", OWNER))
    assert oauth.verify_access_token(oauth.create_access_token("g-999", OWNER)) is None


async def test_token_rejects_wrong_pkce_verifier(
    oauth_env: None, client: httpx.AsyncClient, respx_mock: respx.MockRouter
) -> None:
    respx_mock.post(google_oidc.GOOGLE_TOKEN_URL).respond(json={"id_token": google_id_token(OWNER)})
    client_id = await register(client)
    code = issued_code(await sign_in(client, client_id))

    response = await client.post(
        "/oauth/token", data=token_form(code, client_id, verifier="w" * 64)
    )

    assert response.status_code == 400
    assert response.json()["error"] == "invalid_grant"


@pytest.mark.parametrize("problem", ["missing", "other-client"])
async def test_token_rejects_missing_or_other_client_id(
    oauth_env: None, client: httpx.AsyncClient, respx_mock: respx.MockRouter, problem: str
) -> None:
    respx_mock.post(google_oidc.GOOGLE_TOKEN_URL).respond(json={"id_token": google_id_token(OWNER)})
    client_id = await register(client)
    code = issued_code(await sign_in(client, client_id))
    form = token_form(code, client_id)
    if problem == "missing":
        del form["client_id"]
    else:
        other = await client.post(
            "/oauth/register",
            json={"redirect_uris": [CLIENT_REDIRECT, "https://other.example/callback"]},
        )
        form["client_id"] = other.json()["client_id"]

    response = await client.post("/oauth/token", data=form)

    assert response.status_code == 400
    assert response.json()["error"] == "invalid_grant"
    assert "access_token" not in response.json()


@pytest.mark.parametrize("client_id", [None, "client-2"], ids=["missing", "other-client"])
async def test_refresh_rejects_missing_or_other_client_id(
    oauth_env: None, client: httpx.AsyncClient, client_id: str | None
) -> None:
    form = {
        "grant_type": "refresh_token",
        "refresh_token": oauth.create_refresh_token("g-123", OWNER, "client-1"),
    }
    if client_id is not None:
        form["client_id"] = client_id

    response = await client.post("/oauth/token", data=form)

    assert response.status_code == 400
    assert response.json()["error"] == "invalid_grant"
    assert "access_token" not in response.json()


async def test_authorize_rejects_another_resource(
    oauth_env: None, client: httpx.AsyncClient
) -> None:
    response = await client.get(
        "/oauth/authorize",
        params={
            "response_type": "code",
            "client_id": await register(client),
            "redirect_uri": CLIENT_REDIRECT,
            "code_challenge": challenge(VERIFIER),
            "code_challenge_method": "S256",
            "resource": "https://other.example/mcp",
        },
    )

    assert response.status_code == 400
    assert response.json()["error"] == "invalid_target"
    assert "location" not in response.headers


async def test_token_rejects_another_resource(oauth_env: None, client: httpx.AsyncClient) -> None:
    response = await client.post(
        "/oauth/token",
        data={
            "grant_type": "refresh_token",
            "refresh_token": oauth.create_refresh_token("g-123", OWNER, "client-1"),
            "resource": "https://other.example/mcp",
        },
    )

    assert response.status_code == 400
    assert response.json()["error"] == "invalid_target"
    assert "access_token" not in response.json()


async def test_register_grants_only_what_the_server_supports(
    oauth_env: None, client: httpx.AsyncClient
) -> None:
    response = await client.post(
        "/oauth/register",
        json={
            "redirect_uris": [CLIENT_REDIRECT],
            "client_name": "<script>",
            "grant_types": ["client_credentials"],
            "response_types": ["token"],
            "token_endpoint_auth_method": "private_key_jwt",
            "scope": "admin",
        },
    )

    assert response.status_code == 201
    assert response.headers["cache-control"] == "no-store"
    body = response.json()
    assert body["redirect_uris"] == [CLIENT_REDIRECT]
    assert body["grant_types"] == ["authorization_code", "refresh_token"]
    assert body["response_types"] == ["code"]
    assert body["token_endpoint_auth_method"] == "none"
    assert body["scope"] == oauth.SCOPE
    assert "<script>" not in response.text


@pytest.mark.parametrize(
    "redirect_uri",
    [CLIENT_REDIRECT, "http://localhost", "http://localhost:8080/cb", "http://127.0.0.1:33418/cb"],
)
async def test_register_accepts_https_and_loopback_redirects(
    oauth_env: None, client: httpx.AsyncClient, redirect_uri: str
) -> None:
    response = await client.post("/oauth/register", json={"redirect_uris": [redirect_uri]})

    assert response.status_code == 201


@pytest.mark.parametrize(
    "redirect_uri",
    [
        "http://localhost.attacker.com/cb",
        "http://localhost@attacker.com/cb",
        "http://127.0.0.1.nip.io/cb",
        "http://example.com/cb",
        "http://[::1/cb",
    ],
)
async def test_register_rejects_cleartext_redirect_off_loopback(
    oauth_env: None, client: httpx.AsyncClient, redirect_uri: str
) -> None:
    response = await client.post(
        "/oauth/register", json={"redirect_uris": [CLIENT_REDIRECT, redirect_uri]}
    )

    assert response.status_code == 400
    assert response.json()["error"] == "invalid_redirect_uri"
    assert "client_id" not in response.json()


@pytest.mark.parametrize("problem", ["unregistered-redirect", "forged-client"])
async def test_authorize_rejects_unregistered_redirect_or_forged_client(
    oauth_env: None, client: httpx.AsyncClient, problem: str
) -> None:
    client_id = await register(client)
    redirect_uri = CLIENT_REDIRECT
    if problem == "unregistered-redirect":
        redirect_uri = "https://evil.example/callback"
    else:
        client_id = jwt.encode(
            {"typ": "client", "redirect_uris": [CLIENT_REDIRECT]}, "k" * 48, algorithm="HS256"
        )

    response = await client.get(
        "/oauth/authorize",
        params={
            "response_type": "code",
            "client_id": client_id,
            "redirect_uri": redirect_uri,
            "code_challenge": challenge(VERIFIER),
            "code_challenge_method": "S256",
        },
    )

    assert response.status_code == 400
    assert "location" not in response.headers


def assert_unconfigured(response: httpx.Response, variable: str) -> None:
    assert response.status_code == 503
    assert response.json()["error"] == "server_error"
    assert variable not in response.text


async def test_oauth_endpoints_report_missing_config_without_naming_it(
    oauth_env: None, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    client_id = await register(client)
    monkeypatch.delenv(config.GOOGLE_CLIENT_ID)

    response = await client.get(
        "/oauth/authorize",
        params={
            "client_id": client_id,
            "redirect_uri": CLIENT_REDIRECT,
            "code_challenge": challenge(VERIFIER),
        },
    )

    assert_unconfigured(response, config.GOOGLE_CLIENT_ID)


async def test_callback_reports_missing_allowed_email_without_naming_it(
    oauth_env: None,
    client: httpx.AsyncClient,
    respx_mock: respx.MockRouter,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    respx_mock.post(google_oidc.GOOGLE_TOKEN_URL).respond(json={"id_token": google_id_token(OWNER)})
    monkeypatch.delenv(config.ALLOWED_EMAIL)

    response = await sign_in(client)

    assert_unconfigured(response, config.ALLOWED_EMAIL)


async def test_refresh_reports_missing_allowed_email_without_naming_it(
    oauth_env: None, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    refresh_token = oauth.create_refresh_token("g-123", OWNER, "client-1")
    monkeypatch.delenv(config.ALLOWED_EMAIL)

    response = await client.post(
        "/oauth/token", data={"grant_type": "refresh_token", "refresh_token": refresh_token}
    )

    assert_unconfigured(response, config.ALLOWED_EMAIL)


async def test_non_https_public_base_url_is_not_configured(
    oauth_env: None, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    token = oauth.create_access_token("g-123", OWNER)
    monkeypatch.setenv(config.PUBLIC_BASE_URL, "http://dibs.example")

    metadata = await client.get("/.well-known/oauth-authorization-server")
    mcp_call = await client.post("/mcp", headers={"Authorization": f"Bearer {token}"})

    assert_unconfigured(metadata, config.PUBLIC_BASE_URL)
    assert mcp_call.status_code == 401


async def test_short_secret_key_signs_nothing(
    oauth_env: None, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(config.SECRET_KEY, "s" * 31)

    response = await client.post("/oauth/register", json={"redirect_uris": [CLIENT_REDIRECT]})

    assert_unconfigured(response, config.SECRET_KEY)
    assert "client_id" not in response.json()


async def test_secret_key_of_exactly_32_bytes_is_accepted(
    oauth_env: None, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(config.SECRET_KEY, "s" * 32)

    assert await register(client)


@pytest.mark.parametrize("base_url", ["https:", "https:///dibs"])
async def test_hostless_public_base_url_is_not_configured(
    oauth_env: None, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch, base_url: str
) -> None:
    monkeypatch.setenv(config.PUBLIC_BASE_URL, base_url)

    response = await client.get("/.well-known/oauth-authorization-server")

    assert_unconfigured(response, config.PUBLIC_BASE_URL)


@pytest.mark.parametrize(
    ("variable", "value"),
    [
        (config.SECRET_KEY, None),
        (config.SECRET_KEY, "s" * 31),
        (config.GOOGLE_CLIENT_SECRET, None),
        (config.PUBLIC_BASE_URL, None),
        (config.PUBLIC_BASE_URL, "http://dibs.example"),
        (config.PUBLIC_BASE_URL, "https:"),
        (config.TOKENS_NOT_BEFORE, "yesterday"),
    ],
)
def test_main_refuses_to_start_misconfigured(
    oauth_env: None, monkeypatch: pytest.MonkeyPatch, variable: str, value: str | None
) -> None:
    if value is None:
        monkeypatch.delenv(variable)
    else:
        monkeypatch.setenv(variable, value)
    started = []
    monkeypatch.setattr(app.uvicorn, "run", lambda *args, **kwargs: started.append(args))

    with pytest.raises(SystemExit) as exit_info:
        app.main()

    assert exit_info.value.code != 0
    assert variable in str(exit_info.value.code)
    assert started == []


async def test_mcp_answers_on_the_public_host(oauth_env: None) -> None:
    token = oauth.create_access_token("g-123", OWNER)
    initialize = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {
            "protocolVersion": "2025-06-18",
            "capabilities": {},
            "clientInfo": {"name": "test", "version": "0"},
        },
    }

    transport = httpx.ASGITransport(app=app.build_app())
    async with (
        mcp.session_manager.run(),
        httpx.AsyncClient(transport=transport, base_url=BASE) as c,
    ):
        response = await c.post(
            "/mcp",
            json=initialize,
            headers={
                "Authorization": f"Bearer {token}",
                "Accept": "application/json, text/event-stream",
            },
        )

    assert response.status_code == 200
    assert response.json()["result"]["serverInfo"]["name"] == "dibs"
    assert_security_headers(response)


def test_access_log_omits_oauth_query_values(
    oauth_env: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_kwargs = {}
    monkeypatch.setattr(app.uvicorn, "run", lambda _app, **kwargs: run_kwargs.update(kwargs))
    app.main()
    logging.config.dictConfig(run_kwargs["log_config"])

    access = logging.getLogger("uvicorn.access")
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(AccessFormatter('"%(request_line)s" %(status_code)s', use_colors=False))
    access.addHandler(handler)
    try:
        # Uvicorn's own access-log call (uvicorn/protocols/http/h11_impl.py).
        access.info(
            '%s - "%s %s HTTP/%s" %d',
            "203.0.113.9:4321",
            "GET",
            "/oauth/callback?code=google-code-123&state=signed-state-456",
            "1.1",
            302,
        )
    finally:
        access.removeHandler(handler)

    line = stream.getvalue()
    assert "/oauth/callback" in line
    assert "google-code-123" not in line
    assert "signed-state-456" not in line
