"""The server refuses to start on a configuration it must never run with (SPEC §6, DECISIONS.md)."""

import pytest

import app.main
from app.main import create_app

KEY_PLACEHOLDER = "not-a-real-key"


def test_starts_from_its_environment(tmp_path):
    """§6 configuration: LEDGER_PATH decides where the sales ledger goes."""
    create_app()

    assert (tmp_path / "sales.sqlite").exists()


@pytest.mark.parametrize("pay_to", [None, "", "0x1234", "1111111111111111111111111111111111111111"])
def test_refuses_to_start_without_a_receiving_address(monkeypatch, pay_to):
    """§6 `PAY_TO`: required, and a 0x address."""
    if pay_to is None:
        monkeypatch.delenv("PAY_TO")
    else:
        monkeypatch.setenv("PAY_TO", pay_to)

    with pytest.raises(ValueError, match="PAY_TO"):
        create_app()


@pytest.mark.parametrize("value", [KEY_PLACEHOLDER, ""])
def test_refuses_to_start_with_a_private_key_in_its_environment(monkeypatch, value):
    """§2 the resource server holds no key, §6 `EVM_PRIVATE_KEY` belongs only to the client."""
    monkeypatch.setenv("EVM_PRIVATE_KEY", value)

    with pytest.raises(ValueError, match="EVM_PRIVATE_KEY") as refused:
        create_app()
    assert KEY_PLACEHOLDER not in str(refused.value)


def test_refuses_to_start_with_a_private_key_in_dotenv(monkeypatch):
    """§6: the key check runs after .env is loaded."""
    monkeypatch.setattr(app.main, "load_dotenv", lambda path: monkeypatch.setenv("EVM_PRIVATE_KEY", KEY_PLACEHOLDER))

    with pytest.raises(ValueError, match="EVM_PRIVATE_KEY"):
        create_app()


@pytest.mark.parametrize("network", ["eip155:8453", "eip155:1", "solana:mainnet"])
def test_refuses_to_start_off_testnet(monkeypatch, network):
    """§2 network `eip155:84532` only (DECISIONS.md: testnet only)."""
    monkeypatch.setenv("NETWORK", network)

    with pytest.raises(ValueError, match="testnet only"):
        create_app()


def test_refuses_to_start_without_a_snapshot_folder(monkeypatch):
    """§6 `SNAPSHOT_DIR`: required, no default."""
    monkeypatch.delenv("SNAPSHOT_DIR")

    with pytest.raises(ValueError, match="SNAPSHOT_DIR"):
        create_app()


@pytest.mark.parametrize("price", ["0", "-0.01", "0.0000001"])
def test_refuses_a_price_that_is_not_whole_atomic_usdc(monkeypatch, price):
    """§2 prices are a positive whole number of atomic USDC (6 decimals)."""
    monkeypatch.setenv("PRICE_TOKEN_PRICES_USD", price)

    with pytest.raises(ValueError, match="atomic USDC"):
        create_app()


def test_refuses_to_start_with_an_estimate_url_but_no_token(monkeypatch):
    """§6 `ESTIMATE_URL` and `ESTIMATE_TOKEN` come together: every call to the internal estimate API carries it."""
    monkeypatch.setenv("ESTIMATE_URL", "http://estimate.internal")
    monkeypatch.delenv("ESTIMATE_TOKEN", raising=False)

    with pytest.raises(ValueError, match="ESTIMATE_TOKEN"):
        create_app()


def test_estimate_token_and_cdp_secrets_stay_out_of_repr():
    """§6: shared secrets never reach a log through repr."""
    from pathlib import Path

    from app.main import Settings

    settings = Settings(
        pay_to="0x" + "1" * 40,
        facilitator_url="https://x",
        price_token_prices_usd=1,
        price_estimate_usd=1,
        snapshot_dir=Path("."),
        ledger_path=Path("."),
        estimate_url="http://est",
        estimate_token="tok-secret-1",
        cdp_api_key_id="id-secret-2",
        cdp_api_key_secret="sec-secret-3",
    )

    shown = repr(settings)
    for secret in ("tok-secret-1", "id-secret-2", "sec-secret-3"):
        assert secret not in shown


@pytest.mark.parametrize("pay_to", ["0x" + "0" * 40, "0X" + "0" * 40])
def test_refuses_the_zero_receiving_address(monkeypatch, pay_to):
    """§6 `PAY_TO`: the zero address would send payments nowhere."""
    monkeypatch.setenv("PAY_TO", pay_to)

    with pytest.raises(ValueError, match="PAY_TO"):
        create_app()


@pytest.mark.parametrize("name", ["PAYER_PRIVATE_KEY", "wallet_private_key", "PRIVATE_KEY", "X_PRIVATE_KEY_2"])
def test_refuses_to_start_with_any_private_key_variable(monkeypatch, name):
    """§6: any variable named like a private key is refused, by name, never by value."""
    monkeypatch.setenv(name, KEY_PLACEHOLDER)

    with pytest.raises(ValueError, match=name) as refused:
        create_app()
    assert KEY_PLACEHOLDER not in str(refused.value)


@pytest.mark.parametrize(
    ("setting", "routes"),
    [
        ("PRICE_VALUE_USD", "POST /v1/estimate and POST /v1/value"),
        ("PRICE_TOKEN_PRICES_USD", "GET /v1/token-prices and POST /v1/estimate"),
    ],
)
def test_refuses_to_start_when_two_paid_routes_share_their_signed_terms(monkeypatch, setting, routes):
    """Review F2: a signed EIP-3009 payment names no route, so equal terms would let one route's payment buy the other."""
    monkeypatch.setenv(setting, "0.05")  # the estimate's price

    with pytest.raises(ValueError, match="identical signed terms") as refused:
        create_app()
    assert routes in str(refused.value)
