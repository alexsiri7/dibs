import time

import pytest

from dibs.oauth_rules import (
    SESSION_MAX_AGE,
    AuthorizationGrant,
    PendingLogin,
    Rejection,
    Session,
    client_redirect_url,
    parse_authorization_request,
    redeem,
    renew,
)
from dibs.oauth_store import ExpiringStore, StoreFullError

RESOURCE = "https://dibs.example/mcp"
REDIRECT = "https://claude.ai/api/mcp/auth_callback"
VERIFIER = "v" * 43
# printf %s "$VERIFIER" | openssl dgst -sha256 -binary | openssl base64 -A | tr '+/' '-_' | tr -d =
CHALLENGE = "7w_YNF9DSfIdPf_pRjSq646_kPr-2-o9NAl16JGghdM"


def registered(client_id: str) -> list[str]:
    return [REDIRECT] if client_id == "client-1" else []


def authorization_request(**overrides: str | None) -> dict[str, str]:
    params = {
        "response_type": "code",
        "client_id": "client-1",
        "redirect_uri": REDIRECT,
        "state": "client-state",
        "code_challenge": CHALLENGE,
        "code_challenge_method": "S256",
        **overrides,
    }
    return {k: v for k, v in params.items() if v is not None}


def test_authorization_request_becomes_a_pending_login() -> None:
    assert parse_authorization_request(
        authorization_request(resource=RESOURCE), registered, RESOURCE
    ) == PendingLogin("client-1", REDIRECT, CHALLENGE, "client-state")


@pytest.mark.parametrize(
    ("overrides", "error"),
    [
        pytest.param({"response_type": "token"}, "invalid_request", id="implicit-flow"),
        pytest.param({"code_challenge": None}, "invalid_request", id="no-pkce"),
        pytest.param({"code_challenge_method": "plain"}, "invalid_request", id="plain-pkce"),
        pytest.param({"redirect_uri": None}, "invalid_request", id="no-redirect-uri"),
        pytest.param(
            {"redirect_uri": "https://evil.example/cb"}, "invalid_request", id="unregistered"
        ),
        pytest.param({"client_id": "client-2"}, "invalid_request", id="unknown-client"),
        pytest.param({"client_id": None}, "invalid_request", id="no-client"),
        pytest.param({"resource": "https://other.example/mcp"}, "invalid_target", id="resource"),
    ],
)
def test_authorization_request_rejections(overrides: dict[str, str | None], error: str) -> None:
    result = parse_authorization_request(authorization_request(**overrides), registered, RESOURCE)

    assert isinstance(result, Rejection)
    assert result.error == error


@pytest.mark.parametrize(
    ("redirect_uri", "client_state", "expected"),
    [
        (REDIRECT, "s 1", f"{REDIRECT}?code=abc&state=s+1"),
        (REDIRECT, None, f"{REDIRECT}?code=abc"),
        (f"{REDIRECT}?x=1", None, f"{REDIRECT}?x=1&code=abc"),
    ],
)
def test_client_redirect_url(redirect_uri: str, client_state: str | None, expected: str) -> None:
    login = PendingLogin("client-1", redirect_uri, CHALLENGE, client_state)

    assert client_redirect_url(login, "abc") == expected


GRANT = AuthorizationGrant("g-123", "owner@example.com", "client-1", REDIRECT, CHALLENGE)


def redemption(**overrides: str | None) -> dict[str, str]:
    form = {"client_id": "client-1", "redirect_uri": REDIRECT, "code_verifier": VERIFIER}
    return {k: v for k, v in {**form, **overrides}.items() if v is not None}


def test_redeeming_a_grant_starts_a_session() -> None:
    assert redeem(GRANT, redemption()) == Session("g-123", "owner@example.com", "client-1")


@pytest.mark.parametrize(
    ("grant", "overrides"),
    [
        pytest.param(None, {}, id="unknown-code"),
        pytest.param(GRANT, {"redirect_uri": "https://evil.example/cb"}, id="other-redirect"),
        pytest.param(GRANT, {"redirect_uri": None}, id="no-redirect"),
        pytest.param(GRANT, {"client_id": "client-2"}, id="other-client"),
        pytest.param(GRANT, {"client_id": None}, id="no-client"),
        pytest.param(GRANT, {"code_verifier": "w" * 43}, id="wrong-verifier"),
        pytest.param(GRANT, {"code_verifier": CHALLENGE}, id="challenge-as-verifier"),
        pytest.param(GRANT, {"code_verifier": None}, id="no-verifier"),
    ],
)
def test_redemption_rejections(
    grant: AuthorizationGrant | None, overrides: dict[str, str | None]
) -> None:
    result = redeem(grant, redemption(**overrides))

    assert isinstance(result, Rejection)
    assert result.error == "invalid_grant"


NOW = 1_800_000_000
REFRESH = {"sub": "g-123", "email": "owner@example.com", "client_id": "client-1"}


def test_renewing_keeps_the_original_sign_in_time() -> None:
    claims = {**REFRESH, "auth_time": NOW - 60}

    assert renew(claims, {"client_id": "client-1"}, NOW) == Session(
        "g-123", "owner@example.com", "client-1", NOW - 60
    )


@pytest.mark.parametrize(
    ("claims", "client_id"),
    [
        pytest.param(None, "client-1", id="invalid-token"),
        pytest.param({**REFRESH, "auth_time": NOW}, "client-2", id="other-client"),
        pytest.param({**REFRESH, "auth_time": NOW}, None, id="no-client"),
        pytest.param(REFRESH, "client-1", id="no-auth-time"),
        pytest.param({**REFRESH, "auth_time": "0"}, "client-1", id="auth-time-not-int"),
        pytest.param(
            {**REFRESH, "auth_time": NOW - SESSION_MAX_AGE}, "client-1", id="session-too-old"
        ),
    ],
)
def test_renewal_rejections(claims: dict[str, object] | None, client_id: str | None) -> None:
    form = {} if client_id is None else {"client_id": client_id}

    result = renew(claims, form, NOW)

    assert isinstance(result, Rejection)
    assert result.error == "invalid_grant"


def test_store_hands_each_value_out_once() -> None:
    store: ExpiringStore[str] = ExpiringStore(ttl=60, capacity=10)
    store.put("k", "v")

    assert store.take("k") == "v"
    assert store.take("k") is None


def test_store_forgets_expired_values(monkeypatch: pytest.MonkeyPatch) -> None:
    store: ExpiringStore[str] = ExpiringStore(ttl=60, capacity=1)
    store.put("k", "v")
    later = time.time() + 61
    monkeypatch.setattr(time, "time", lambda: later)

    assert store.take("k") is None
    store.put("other", "v")


def test_full_store_refuses_new_values() -> None:
    store: ExpiringStore[str] = ExpiringStore(ttl=60, capacity=1)
    store.put("k", "v")

    with pytest.raises(StoreFullError):
        store.put("other", "v")
