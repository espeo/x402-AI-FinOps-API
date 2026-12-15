"""The CDP facilitator's auth (SPEC §6, Green check 8), offline: a throwaway key, a fake CDP.

Every call to CDP carries a Bearer JWT signed with the CDP API key and scoped to that call's method
and path. The key goes to CDP only, and no error or repr ever shows the secret.
"""

import base64
import uuid

import jwt
import pytest
import respx
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ed25519
from fastapi.testclient import TestClient

from app.cdp import CDP_FACILITATOR_URL, CdpAuth, is_cdp
from app.main import Settings, create_app
from fakes import SETTLED, SUPPORTED, VERIFIED, payment_header

KEY_ID = str(uuid.uuid4())


@pytest.fixture
def key() -> tuple[str, ed25519.Ed25519PublicKey]:
    """A throwaway Ed25519 key in CDP's secret format (base64 of seed + public key), and its public key."""
    private = ed25519.Ed25519PrivateKey.generate()
    seed = private.private_bytes(
        serialization.Encoding.Raw, serialization.PrivateFormat.Raw, serialization.NoEncryption()
    )
    public = private.public_key()
    raw_public = public.public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    return base64.b64encode(seed + raw_public).decode(), public


def claims(header: str, public: ed25519.Ed25519PublicKey) -> dict:
    scheme, token = header.split(" ", 1)
    assert scheme == "Bearer"
    assert jwt.get_unverified_header(token)["kid"] == KEY_ID
    return jwt.decode(token, public, algorithms=["EdDSA"], options={"verify_aud": False})


def test_each_call_gets_a_jwt_scoped_to_its_method_and_path(key):
    secret, public = key
    headers = CdpAuth(CDP_FACILITATOR_URL, KEY_ID, secret).get_auth_headers()

    for headers_for, uri in (
        (headers.verify, "POST api.cdp.coinbase.com/platform/v2/x402/verify"),
        (headers.settle, "POST api.cdp.coinbase.com/platform/v2/x402/settle"),
        (headers.supported, "GET api.cdp.coinbase.com/platform/v2/x402/supported"),
    ):
        token = claims(headers_for["Authorization"], public)
        assert token["uris"] == [uri]
        assert token["sub"] == KEY_ID
        assert token["iss"] == "cdp"
        assert token["exp"] - token["nbf"] <= 120


@pytest.mark.parametrize(
    "url", ["https://x402.org/facilitator", "http://api.cdp.coinbase.com/platform/v2/x402", "https://cdp.test"]
)
def test_the_key_is_only_sent_to_cdp_over_https(key, url):
    with pytest.raises(ValueError, match="only sent to https://api.cdp.coinbase.com"):
        CdpAuth(url, KEY_ID, key[0])


def test_a_secret_that_cannot_sign_fails_at_startup_without_showing_it():
    secret = "not-a-cdp-secret-" + "x" * 20

    with pytest.raises(ValueError, match="CDP_API_KEY_SECRET can't sign") as refused:
        CdpAuth(CDP_FACILITATOR_URL, KEY_ID, secret)
    assert secret not in str(refused.value)


def test_is_cdp():
    assert is_cdp(CDP_FACILITATOR_URL)
    assert not is_cdp("https://x402.org/facilitator")


def test_refuses_to_start_on_cdp_without_its_key(monkeypatch):
    monkeypatch.setenv("FACILITATOR_URL", CDP_FACILITATOR_URL)

    with pytest.raises(ValueError, match="set CDP_API_KEY_ID and CDP_API_KEY_SECRET"):
        create_app()


def test_refuses_a_cdp_key_with_another_facilitator(monkeypatch, key):
    """The key would never be used, and a wrong FACILITATOR_URL would go unnoticed."""
    monkeypatch.setenv("CDP_API_KEY_ID", KEY_ID)
    monkeypatch.setenv("CDP_API_KEY_SECRET", key[0])

    with pytest.raises(ValueError, match="FACILITATOR_URL isn't") as refused:
        create_app()
    assert key[0] not in str(refused.value)


def test_settings_never_show_the_key(monkeypatch, key):
    monkeypatch.setenv("FACILITATOR_URL", CDP_FACILITATOR_URL)
    monkeypatch.setenv("CDP_API_KEY_ID", KEY_ID)
    monkeypatch.setenv("CDP_API_KEY_SECRET", key[0])

    settings = Settings.from_env()

    assert key[0] not in repr(settings)
    assert KEY_ID not in repr(settings)


def test_a_paid_call_through_cdp_sends_its_jwts(monkeypatch, key):
    """§3 payment flow with the CDP facilitator: /supported, /verify and /settle each carry their own JWT."""
    secret, public = key
    monkeypatch.setenv("FACILITATOR_URL", CDP_FACILITATOR_URL)
    monkeypatch.setenv("CDP_API_KEY_ID", KEY_ID)
    monkeypatch.setenv("CDP_API_KEY_SECRET", secret)

    with respx.mock(assert_all_called=False) as router:
        supported = router.get(f"{CDP_FACILITATOR_URL}/supported").respond(json=SUPPORTED)
        verify = router.post(f"{CDP_FACILITATOR_URL}/verify").respond(json=VERIFIED)
        settle = router.post(f"{CDP_FACILITATOR_URL}/settle").respond(json=SETTLED)
        with TestClient(create_app()) as client:
            response = client.get("/v1/token-prices", headers=payment_header(client))
            meta = client.get("/v1/meta").json()

    assert response.status_code == 200
    assert meta["facilitator_url"] == CDP_FACILITATOR_URL
    for route, uri in (
        (supported, "GET api.cdp.coinbase.com/platform/v2/x402/supported"),
        (verify, "POST api.cdp.coinbase.com/platform/v2/x402/verify"),
        (settle, "POST api.cdp.coinbase.com/platform/v2/x402/settle"),
    ):
        assert route.called, uri
        assert claims(route.calls.last.request.headers["authorization"], public)["uris"] == [uri]
