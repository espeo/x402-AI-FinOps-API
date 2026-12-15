"""client/pay.py, the agent client, paying the real app behind the fake facilitator.

SPEC §7 (agent client) and §8 Yellow check 2, offline: the client signs with a throwaway key, and
the fake facilitator decides that the payment is valid and settled. No USDC moves.
"""

import asyncio
import base64
import io
import json
from datetime import UTC, datetime
from types import SimpleNamespace

import httpx
import pytest
import respx
from eth_account import Account

from x402.http.clients import PaymentError
from x402.http.utils import encode_payment_required_header
from x402.schemas import PaymentRequired, PaymentRequirements, ResourceInfo

from app.estimate import StubEstimateService
from app.main import create_app
from client import pay
from fakes import FIXTURE_ESTIMATE, FIXTURE_VALUE, PAYER, SETTLED, TX_HASH, settle_failure

API_URL = "http://api.test"
SAMPLES = FIXTURE_ESTIMATE / "samples.json"
VALUE_SAMPLES = FIXTURE_VALUE / "samples.json"


@pytest.fixture
def key() -> str:
    return "0x" + Account.create().key.hex()


@pytest.fixture
def api(facilitator) -> str:
    """The app as `python -m app.main` builds it, served at API_URL to the client's own HTTP stack."""
    facilitator.router.route(host="api.test").mock(side_effect=respx.ASGIHandler(create_app()))
    return API_URL


def serve_estimates(facilitator) -> respx.Route:
    """The app with estimates from the stub, served at API_URL, settling 50000 as the facilitator would.

    Call it after changing a price: the app reads its prices when it is built.
    """
    facilitator.settle.respond(json=SETTLED | {"amount": "50000"})
    app = create_app(estimate=StubEstimateService())
    return facilitator.router.route(host="api.test").mock(side_effect=respx.ASGIHandler(app))


def test_pays_for_the_report_and_gets_the_transaction(api, key, facilitator, ledger):
    """§7, §8 check 2: an unpaid call is answered 402, paid once, and the report comes back."""
    paid = asyncio.run(pay.get_token_prices(api, key, {"vendor": "anthropic"}))

    assert paid.status_code == 200
    assert paid.body["count"] == len(paid.body["items"]) > 0
    assert {item["vendor"] for item in paid.body["items"]} == {"anthropic"}
    assert paid.settlement.success
    assert paid.settlement.transaction == TX_HASH
    assert paid.settlement.network == pay.NETWORK
    assert facilitator.verify.call_count == facilitator.settle.call_count == 1
    sent = json.loads(facilitator.verify.calls.last.request.content)["paymentPayload"]
    assert sent["payload"]["authorization"]["from"] == Account.from_key(key).address
    assert sent["accepted"]["amount"] == "10000"
    (row,) = ledger()
    assert (row["tx_hash"], row["status"]) == (TX_HASH, "settled")


def test_pays_for_an_estimate_and_sends_the_body(key, facilitator, ledger):
    """§7 "from Green it also sends a /v1/estimate body": paid at 50000, the body sent as JSON."""
    serve_estimates(facilitator)
    body = json.loads(SAMPLES.read_text())["small"]

    paid = asyncio.run(pay.post_estimate(API_URL, key, body))

    assert paid.status_code == 200
    assert paid.body["inputs"]["team_size"] == body["team_size"]
    assert paid.body["headline"]["billing_model"] == body["billing_model"]
    assert (paid.settlement.success, paid.signed_amount) == (True, "50000")
    sent = json.loads(facilitator.verify.calls.last.request.content)["paymentPayload"]
    assert sent["accepted"]["amount"] == "50000"
    (row,) = ledger()
    assert (row["route"], row["amount"]) == ("POST /v1/estimate", 50000)


def test_a_price_above_the_spend_cap_is_refused_before_signing(monkeypatch, key, facilitator, ledger):
    """§7: at most $1 per payment (§8 Green check 7 asks the same of the estimate)."""
    monkeypatch.setenv("PRICE_TOKEN_PRICES_USD", "1.01")
    facilitator.router.route(host="api.test").mock(side_effect=respx.ASGIHandler(create_app()))

    with pytest.raises(PaymentError, match="spend"):
        asyncio.run(pay.get_token_prices(API_URL, key))

    assert not facilitator.verify.called
    assert ledger() == []


@pytest.mark.parametrize(
    ("price", "spend_cap"),
    [("1.01", pay.SPEND_CAP), ("0.05", "$0.04")],
    ids=["price above the $1 cap", "cap lowered below the price"],
)
def test_an_estimate_above_the_spend_cap_is_refused_before_signing(
    price, spend_cap, monkeypatch, key, facilitator, ledger
):
    """§8 Green check 7: nothing signed, so nothing verified or settled. The live check lowers the cap."""
    monkeypatch.setenv("PRICE_ESTIMATE_USD", price)
    api = serve_estimates(facilitator)

    with pytest.raises(PaymentError, match="spend"):
        asyncio.run(pay.post_estimate(API_URL, key, json.loads(SAMPLES.read_text())["small"], spend_cap))

    (unpaid,) = api.calls  # the 402, and no second request carrying a payment
    assert "payment-signature" not in unpaid.request.headers
    assert not (facilitator.verify.called or facilitator.settle.called)
    assert ledger() == []


@pytest.mark.parametrize("spend_cap", ["$1.01", "$0"])
def test_the_spend_cap_can_be_lowered_but_never_raised(key, spend_cap):
    with pytest.raises(ValueError, match="at most \\$1"):
        pay.payment_client(key, spend_cap)


USDC_SEPOLIA = "0x036CbD53842c5426634e7929541eC2318f3dCF7e"
YEAR = 365 * 24 * 3600


def offer_with_window(facilitator, window: int | None) -> respx.Route:
    """A server that asks for a test-USDC payment on Base Sepolia valid for `window` s (None: leaves it out)."""
    required = PaymentRequired(
        x402_version=2,
        error="Payment required",
        resource=ResourceInfo(url=f"{API_URL}/v1/token-prices"),
        accepts=[
            PaymentRequirements(
                scheme="exact",
                network=pay.NETWORK,
                asset=USDC_SEPOLIA,
                amount="10000",
                pay_to="0x1111111111111111111111111111111111111111",
                max_timeout_seconds=window or 1,
                extra={"name": "USDC", "version": "2"},
            )
        ],
    )
    raw = json.loads(required.model_dump_json(by_alias=True))
    if window is None:
        del raw["accepts"][0]["maxTimeoutSeconds"]
    elif window == 0:
        raw["accepts"][0]["maxTimeoutSeconds"] = 0
    header = base64.b64encode(json.dumps(raw).encode()).decode()
    return facilitator.router.get(f"{API_URL}/v1/token-prices").respond(
        402, headers={"PAYMENT-REQUIRED": header}, json={}
    )


def test_an_offer_of_300_seconds_is_signed_and_the_signature_expires_within_600(api, key, facilitator):
    """Review F6: the API asks for 300 s; what the client signed expires within that window."""
    paid = asyncio.run(pay.get_token_prices(api, key, {"vendor": "anthropic"}))

    assert paid.status_code == 200
    window = paid.signed.valid_before - datetime.now(UTC).timestamp()
    assert 0 < window <= 300


@pytest.mark.parametrize(
    ("window", "asked"),
    [(YEAR, "31536000 s"), (601, "601 s"), (0, "no time limit"), (None, "no time limit")],
    ids=["one year", "601 seconds", "zero", "missing"],
)
def test_a_signing_window_above_600_seconds_is_refused_before_signing(window, asked, key, facilitator):
    """Review F6: whoever holds a signed payment could settle it until it expires, so the client signs nothing."""
    server = offer_with_window(facilitator, window)

    with pytest.raises(PaymentError):
        asyncio.run(pay.get_token_prices(API_URL, key))

    assert server.call_count == 1  # never retried with a payment
    assert not (facilitator.verify.called or facilitator.settle.called)


@pytest.mark.parametrize("window", [YEAR, 601])
def test_cli_says_why_a_long_signing_window_was_refused(window, key, monkeypatch, capsys, facilitator):
    offer_with_window(facilitator, window)
    monkeypatch.setenv("EVM_PRIVATE_KEY", key)

    assert pay.main(["--url", API_URL, "token-prices"]) == 1

    err = capsys.readouterr().err
    assert f"stays valid for {window} s" in err
    assert "signs only for 600 s or less" in err
    assert "Nothing was signed" in err
    assert "UNCONFIRMED" not in err


def test_the_policy_drops_a_missing_zero_or_long_window_and_keeps_a_short_one():
    refusals: list[str] = []
    policy = pay.signing_window_at_most(600, refusals)
    offers = [SimpleNamespace(max_timeout_seconds=w) for w in (None, 0, 601, YEAR, True, 300, 600)]

    kept = policy(2, offers)

    assert [o.max_timeout_seconds for o in kept] == [300, 600]
    assert len(refusals) == 5


def test_a_caller_may_lower_the_signing_window_for_a_call(api, key, facilitator):
    """The API asks for 300 s: a caller who allows 200 s gets nothing signed, one who allows 300 s is served."""
    with pytest.raises(PaymentError, match="300 s"):
        asyncio.run(pay.get_token_prices(api, key, max_window=200))
    assert not facilitator.verify.called

    assert asyncio.run(pay.get_token_prices(api, key, max_window=300)).status_code == 200


@pytest.mark.parametrize("window", [601, YEAR, 0, -1])
def test_the_signing_window_can_be_lowered_but_never_raised(key, window):
    with pytest.raises(ValueError, match="at most 600"):
        pay.payment_client(key, max_window=window)


def test_a_request_to_pay_on_mainnet_is_refused(key, facilitator):
    """DECISIONS row 2: testnet only, whatever a server asks for."""
    mainnet = PaymentRequired(
        x402_version=2,
        error="Payment required",
        resource=ResourceInfo(url=f"{API_URL}/v1/token-prices"),
        accepts=[
            PaymentRequirements(
                scheme="exact",
                network="eip155:8453",
                asset="0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913",
                amount="10000",
                pay_to="0x1111111111111111111111111111111111111111",
                max_timeout_seconds=300,
                extra={"name": "USD Coin", "version": "2"},
            )
        ],
    )
    server = facilitator.router.get(f"{API_URL}/v1/token-prices").respond(
        402, headers={"PAYMENT-REQUIRED": encode_payment_required_header(mainnet)}, json={}
    )

    with pytest.raises(PaymentError):
        asyncio.run(pay.get_token_prices(API_URL, key))

    assert server.call_count == 1  # never retried with a payment


def test_cli_prints_the_report_and_the_payment(api, key, monkeypatch, capsys, ledger):
    """The report on stdout as JSON; the status, payment and transaction on stderr."""
    monkeypatch.setenv("EVM_PRIVATE_KEY", key)

    assert pay.main(["--url", api, "token-prices", "--model", "opus"]) == 0

    out, err = capsys.readouterr()
    report = json.loads(out)
    assert report["items"] and all("opus" in item["model_id"].lower() for item in report["items"])
    assert f"GET {API_URL}/v1/token-prices -> 200" in err
    assert f"Payment: settled, 0.01 USDC from {PAYER} on eip155:84532" in err
    assert f"Transaction: {TX_HASH}" in err
    assert f"https://sepolia.basescan.org/tx/{TX_HASH}" in err
    assert key[2:] not in out + err
    assert len(ledger()) == 1


def test_cli_shows_the_signed_amount_when_the_facilitator_leaves_it_out(api, key, monkeypatch, capsys, facilitator):
    """The x402.org facilitator settles with `amount: null` (HANDSON.md, "Result")."""
    facilitator.settle.respond(json={**SETTLED, "amount": None})
    monkeypatch.setenv("EVM_PRIVATE_KEY", key)

    assert pay.main(["--url", api, "token-prices"]) == 0

    assert f"Payment: settled, 0.01 USDC from {PAYER}" in capsys.readouterr().err


def test_cli_without_a_key_pays_nothing(api, monkeypatch, capsys, facilitator):
    monkeypatch.delenv("EVM_PRIVATE_KEY", raising=False)

    assert pay.main(["--url", api, "token-prices"]) == 2

    assert "EVM_PRIVATE_KEY is not set" in capsys.readouterr().err
    assert not facilitator.verify.called


def test_cli_reports_a_refused_payment(monkeypatch, key, capsys, facilitator, ledger):
    monkeypatch.setenv("PRICE_TOKEN_PRICES_USD", "2")
    facilitator.router.route(host="api.test").mock(side_effect=respx.ASGIHandler(create_app()))
    monkeypatch.setenv("EVM_PRIVATE_KEY", key)

    assert pay.main(["--url", API_URL, "token-prices"]) == 1

    out, err = capsys.readouterr()
    assert out == ""
    assert "no payment made" in err
    assert ledger() == []


def test_cli_reports_a_failed_settlement(api, key, monkeypatch, capsys, facilitator, ledger):
    """A settlement the facilitator couldn't complete: 402, its reason and message, exit 1."""
    failed = settle_failure("invalid_exact_evm_transaction_failed")
    facilitator.settle.respond(json={**failed, "errorMessage": "transaction reverted"})
    monkeypatch.setenv("EVM_PRIVATE_KEY", key)

    assert pay.main(["--url", api, "token-prices"]) == 1

    err = capsys.readouterr().err
    assert f"GET {API_URL}/v1/token-prices -> 402" in err
    assert "Payment: failed (invalid_exact_evm_transaction_failed), 0.01 USDC" in err
    assert "  transaction reverted" in err
    assert "Transaction:" not in err
    assert ledger() == []


def test_cli_pays_for_an_estimate_from_a_sample(key, monkeypatch, capsys, facilitator, ledger):
    """`estimate <file> --sample <name>`: fixtures/estimate/samples.json works as it is."""
    serve_estimates(facilitator)
    monkeypatch.setenv("EVM_PRIVATE_KEY", key)

    assert pay.main(["--url", API_URL, "estimate", str(SAMPLES), "--sample", "small"]) == 0

    out, err = capsys.readouterr()
    estimate = json.loads(out)
    assert (estimate["inputs"]["team_size"], estimate["headline"]["billing_model"]) == (1, "api")
    assert f"POST {API_URL}/v1/estimate -> 200" in err
    assert f"Payment: settled, 0.05 USDC from {PAYER} on eip155:84532" in err
    assert f"Transaction: {TX_HASH}" in err
    assert key[2:] not in out + err
    (row,) = ledger()
    assert (row["route"], row["amount"]) == ("POST /v1/estimate", 50000)


def test_pays_for_a_value_result_and_sends_the_body(key, facilitator, ledger):
    """§7: the client pays for /v1/value at 60000, the body sent as JSON."""
    serve_estimates(facilitator)
    facilitator.settle.respond(json=SETTLED | {"amount": "60000"})
    body = json.loads(VALUE_SAMPLES.read_text())["custom_value"]

    paid = asyncio.run(pay.post_value(API_URL, key, body))

    assert paid.status_code == 200
    assert (paid.settlement.success, paid.signed_amount) == (True, "60000")
    sent = [call.request for call in facilitator.router.calls if call.request.url.path == "/v1/value"]
    assert [json.loads(request.content) for request in sent] == [body, body]  # unpaid, then paid
    assert "PAYMENT-SIGNATURE" in sent[-1].headers
    assert paid.body["headline"]["developers"] == 6
    (row,) = ledger()
    assert (row["route"], row["amount"]) == ("POST /v1/value", 60000)


def test_cli_pays_for_a_value_result_from_a_sample(key, monkeypatch, capsys, facilitator, ledger):
    """`value <file> --sample <name>`: fixtures/value/samples.json works as it is."""
    serve_estimates(facilitator)
    facilitator.settle.respond(json=SETTLED | {"amount": "60000"})
    monkeypatch.setenv("EVM_PRIVATE_KEY", key)

    assert pay.main(["--url", API_URL, "value", str(VALUE_SAMPLES), "--sample", "default"]) == 0

    out, err = capsys.readouterr()
    result = json.loads(out)
    assert (result["inputs"]["team_size"], result["evidence_version"]) == (5, "public-2026-11-12")
    assert f"POST {API_URL}/v1/value -> 200" in err
    assert f"Payment: settled, 0.06 USDC from {PAYER} on eip155:84532" in err
    assert key[2:] not in out + err
    (row,) = ledger()
    assert (row["route"], row["amount"]) == ("POST /v1/value", 60000)


@pytest.mark.parametrize("source", ["file", "stdin"])
def test_cli_sends_the_body_from_a_file_or_stdin(source, tmp_path, key, monkeypatch, capsys, facilitator):
    body = json.loads(SAMPLES.read_text())["maximum_mix"]
    api = serve_estimates(facilitator)
    monkeypatch.setenv("EVM_PRIVATE_KEY", key)
    if source == "stdin":
        monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(body)))
        path = "-"
    else:
        path = tmp_path / "body.json"
        path.write_text(json.dumps(body))

    assert pay.main(["--url", API_URL, "estimate", str(path)]) == 0

    assert json.loads(api.calls.last.request.content) == body
    assert json.loads(capsys.readouterr().out)["inputs"]["team_size"] == body["team_size"]


def test_cli_pays_nothing_for_a_body_it_cannot_read(tmp_path, key, monkeypatch, capsys, facilitator):
    api = serve_estimates(facilitator)
    monkeypatch.setenv("EVM_PRIVATE_KEY", key)
    (tmp_path / "body.yaml").write_text("team_size: 8\n")

    assert pay.main(["--url", API_URL, "estimate", str(tmp_path / "body.yaml")]) == 2
    assert pay.main(["--url", API_URL, "estimate", str(tmp_path / "missing.json")]) == 2
    assert pay.main(["--url", API_URL, "estimate", str(SAMPLES), "--sample", "huge"]) == 2

    err = capsys.readouterr().err
    assert err.count("no request body, nothing paid") == 3
    assert (
        "no sample 'huge'" in err
        and "it has default, small, team_standard_annual, enterprise_own_mix, maximum_mix" in err
    )
    assert not api.called


def test_cli_reports_a_refused_estimate(monkeypatch, key, capsys, facilitator, ledger):
    monkeypatch.setenv("PRICE_ESTIMATE_USD", "2")
    serve_estimates(facilitator)
    monkeypatch.setenv("EVM_PRIVATE_KEY", key)

    assert pay.main(["--url", API_URL, "estimate", str(SAMPLES), "--sample", "default"]) == 1

    out, err = capsys.readouterr()
    assert out == ""
    assert f"POST {API_URL}/v1/estimate: no payment made" in err
    assert ledger() == []


def test_cli_pays_nothing_for_an_invalid_estimate_body(tmp_path, key, monkeypatch, capsys, facilitator, ledger):
    """§8 Green check 2 through the command: the 422 and its problems, no settlement, exit 1."""
    serve_estimates(facilitator)
    body = tmp_path / "invalid.json"
    body.write_text(json.dumps({"team_size": 0, "duration_weeks": 13}))
    monkeypatch.setenv("EVM_PRIVATE_KEY", key)

    assert pay.main(["--url", API_URL, "estimate", str(body)]) == 1

    out, err = capsys.readouterr()
    assert [problem["loc"] for problem in json.loads(out)["detail"]] == [["body", "team_size"]]
    assert f"POST {API_URL}/v1/estimate -> 422" in err
    assert "Payment: none settled (no PAYMENT-RESPONSE)" in err
    assert not facilitator.settle.called
    assert ledger() == []


# ---------- an unconfirmed settlement (review F1): exit 3, never "no payment made" ----------


def signed_by(facilitator) -> dict:
    return json.loads(facilitator.verify.calls.last.request.content)["paymentPayload"]["payload"]["authorization"]


def test_cli_reports_an_unconfirmed_settlement_apart_from_a_refusal(api, key, monkeypatch, capsys, facilitator, ledger):
    """The facilitator timed out: exit 3, and the lines say what to check on chain before paying again."""
    facilitator.settle.side_effect = httpx.ReadTimeout("facilitator did not answer in time")
    monkeypatch.setenv("EVM_PRIVATE_KEY", key)

    assert pay.main(["--url", api, "token-prices"]) == pay.EXIT_UNCONFIRMED == 3

    err = capsys.readouterr().err
    authorization = signed_by(facilitator)
    payer = Account.from_key(key).address
    assert f"GET {API_URL}/v1/token-prices -> 402" in err
    assert f"Payment: UNCONFIRMED (settlement_unconfirmed). You may have been charged 0.01 USDC from {payer}." in err
    assert f"authorizationState({payer}, {authorization['nonce']})" in err
    assert f"https://sepolia.basescan.org/address/{payer}#tokentxns" in err
    assert f"(validBefore {authorization['validBefore']})" in err
    assert "failed (" not in err
    (row,) = ledger()
    assert (row["status"], row["payer"], row["nonce"]) == ("unknown", payer, authorization["nonce"])


def test_unconfirmed_is_not_a_refusal_in_the_paid_response(api, key, facilitator):
    facilitator.settle.side_effect = httpx.ReadTimeout("facilitator did not answer in time")

    paid = asyncio.run(pay.get_token_prices(api, key))

    assert paid.unconfirmed
    assert paid.settlement.error_reason == "settlement_unconfirmed"
    assert paid.signed.nonce == signed_by(facilitator)["nonce"]


def test_a_refusal_is_not_unconfirmed(api, key, facilitator):
    facilitator.settle.respond(json=settle_failure("invalid_exact_evm_insufficient_balance"))

    paid = asyncio.run(pay.get_token_prices(api, key))

    assert not paid.unconfirmed


def test_cli_reports_a_server_error_after_signing_as_unconfirmed(api, key, monkeypatch, capsys, facilitator):
    """A 5xx after the payment was sent can't say whether settlement ran: here it's a bad /verify reply."""
    facilitator.verify.respond(200, text="<html>bad gateway</html>")
    monkeypatch.setenv("EVM_PRIVATE_KEY", key)

    assert pay.main(["--url", api, "token-prices"]) == 3

    err = capsys.readouterr().err
    assert f"GET {API_URL}/v1/token-prices -> 502" in err
    assert "Payment: UNCONFIRMED (the API answered 502)" in err


def test_cli_reports_no_answer_after_signing_as_unconfirmed(key, monkeypatch, capsys, facilitator):
    """The API took the signed payment and never answered (the client's own timeout): not "no payment made"."""
    app = respx.ASGIHandler(create_app())

    def api(request):
        if "payment-signature" in request.headers:
            raise httpx.ReadTimeout("timed out", request=request)
        return app(request)

    facilitator.router.route(host="api.test").mock(side_effect=api)
    monkeypatch.setenv("EVM_PRIVATE_KEY", key)

    assert pay.main(["--url", API_URL, "token-prices"]) == 3

    err = capsys.readouterr().err
    assert "sent a signed payment, then got no answer" in err
    assert "no payment made" not in err
    assert "Payment: UNCONFIRMED (no answer)" in err


def test_cli_reports_an_unreachable_api_as_no_payment(key, monkeypatch, capsys, facilitator):
    facilitator.router.route(host="api.test").mock(side_effect=httpx.ConnectError("connection refused"))
    monkeypatch.setenv("EVM_PRIVATE_KEY", key)

    assert pay.main(["--url", API_URL, "token-prices"]) == 1

    assert "no payment made" in capsys.readouterr().err


def test_cli_reports_an_empty_token_price_result_as_nothing_paid(api, key, monkeypatch, capsys, facilitator, ledger):
    """Review F3: filters that match nothing get 404 before settlement, so the client exits 1 and says nothing was charged."""
    monkeypatch.setenv("EVM_PRIVATE_KEY", key)

    assert pay.main(["--url", api, "token-prices", "--vendor", "nosuchvendor"]) == 1

    out, err = capsys.readouterr()
    assert json.loads(out)["error"] == "No prices match these filters"
    assert f"GET {API_URL}/v1/token-prices -> 404" in err
    assert "Payment: none settled (no PAYMENT-RESPONSE)" in err
    assert "The API answered 404 before settling, so nothing was charged." in err
    assert "UNCONFIRMED" not in err
    assert not facilitator.settle.called
    assert ledger() == []
