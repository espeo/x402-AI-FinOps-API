"""GET /v1/token-prices through x402: what is charged and what the sales ledger keeps.

SPEC §2 (payment settings), §3 (payment flow), §5 (errors) and §6 (sales ledger).
"""

import json

import httpx
import pytest
from fastapi.testclient import TestClient

from x402.http.utils import decode_payment_response_header

import app.main
from app.ledger import SalesLedger
from app.main import create_app
from fakes import (
    FIXTURE_ESTIMATE,
    FIXTURE_SNAPSHOTS,
    FIXTURE_VALUE,
    NETWORK,
    PAY_TO,
    PAYER,
    SETTLED,
    TX_HASH,
    USDC,
    VERIFIED,
    payment_header,
    payment_required,
    settle_failure,
)

PENDING_TX = "0x" + "cd" * 32


@pytest.fixture
def handler_calls(monkeypatch: pytest.MonkeyPatch) -> list:
    """Each query the /v1/token-prices handler served."""
    calls = []
    select = app.main.select

    def spy(snapshot, query):
        calls.append(query)
        return select(snapshot, query)

    monkeypatch.setattr(app.main, "select", spy)
    return calls


def settlement(response: httpx.Response):
    return decode_payment_response_header(response.headers["payment-response"])


# ---------- §2 and §3: no payment, no work ----------


def test_unpaid_call_is_402_with_the_payment_settings(client, facilitator, handler_calls, ledger):
    """§2 payment settings, §3 "No payment, no work", §8 check 1."""
    response = client.get("/v1/token-prices")

    assert response.status_code == 402
    required = payment_required(response)
    assert required.x402_version == 2
    assert required.error == "Payment required"
    (accepted,) = required.accepts
    assert accepted.scheme == "exact"
    assert accepted.network == NETWORK
    assert accepted.asset == USDC
    assert accepted.amount == "10000"
    assert accepted.pay_to == PAY_TO
    assert accepted.max_timeout_seconds == 300
    assert accepted.extra == {"name": "USDC", "version": "2"}
    assert required.resource.service_name == "Espeo AI SDLC Cost API"
    assert required.resource.tags == ["ai-pricing", "llm", "finops", "cost-estimate"]
    assert handler_calls == []
    assert not facilitator.verify.called
    assert ledger() == []


def test_query_parameters_do_not_change_the_price(client):
    """§2 "Prices are flat"."""
    response = client.get("/v1/token-prices", params={"vendor": "anthropic", "model": "opus", "include_stale": "true"})

    assert response.status_code == 402
    assert payment_required(response).accepts[0].amount == "10000"


@pytest.mark.parametrize(
    "changes",
    [{"amount": "1"}, {"pay_to": PAYER}, {"network": "eip155:8453"}, {"asset": "0x" + "33" * 20}],
    ids=["amount", "payTo", "mainnet", "asset"],
)
def test_payment_for_other_terms_is_refused_before_the_facilitator(client, facilitator, handler_calls, ledger, changes):
    """§3 "No payment, no work", §8 check 4 (wrong amount or recipient)."""
    response = client.get("/v1/token-prices", headers=payment_header(client, **changes))

    assert response.status_code == 402
    assert payment_required(response).error == "No matching payment requirements"
    assert not facilitator.verify.called
    assert handler_calls == []
    assert ledger() == []


def test_payment_the_facilitator_rejects_is_402(client, facilitator, handler_calls, ledger):
    """§3 "No payment, no work", §5 402 (payment invalid), §8 check 4 (tampered signature)."""
    facilitator.verify.respond(
        json={"isValid": False, "invalidReason": "invalid_exact_evm_signature", "payer": PAYER},
    )

    response = client.get("/v1/token-prices", headers=payment_header(client))

    assert response.status_code == 402
    assert payment_required(response).error == "invalid_exact_evm_signature"
    assert handler_calls == []
    assert not facilitator.settle.called
    assert ledger() == []


# ---------- §3: a paid call ----------


def test_paid_call_is_verified_served_then_settled(client, facilitator):
    """§3 payment flow (verify → handler → settle), §4.2 response, §8 check 2."""
    response = client.get("/v1/token-prices", headers=payment_header(client))

    assert response.status_code == 200
    assert response.json() == json.loads((FIXTURE_SNAPSHOTS / "token-prices-2026-11-19.json").read_text())
    assert response.headers["Snapshot-Date"] == "2026-11-19"
    settled = settlement(response)
    assert settled.success is True
    assert settled.transaction == TX_HASH
    assert facilitator.verify.call_count == 1
    assert facilitator.settle.call_count == 1
    sent = json.loads(facilitator.settle.calls.last.request.content)["paymentRequirements"]
    assert (sent["amount"], sent["payTo"], sent["network"], sent["asset"]) == ("10000", PAY_TO, NETWORK, USDC)


def test_settled_call_writes_exactly_one_ledger_row(client, ledger):
    """§6 sales ledger, §8 check 3."""
    client.get("/v1/token-prices", headers=payment_header(client))

    (row,) = ledger()
    assert row["ts"].endswith("Z")
    del row["id"], row["ts"]
    assert row == {
        "route": "GET /v1/token-prices",
        "amount": 10000,
        "network": NETWORK,
        "payer": PAYER,
        "tx_hash": TX_HASH,
        "snapshot_date": "2026-11-19",
        "price_book_version": None,
        "status": "settled",
        "nonce": None,
        "valid_before": None,
    }


def test_ledger_write_error_keeps_the_paid_200(client, monkeypatch):
    """§6: the payment has moved, so a ledger error must not turn the 200 into a 402."""

    def broken(self, **row):
        raise OSError("disk full")

    monkeypatch.setattr(SalesLedger, "record", broken)

    response = client.get("/v1/token-prices", headers=payment_header(client))

    assert response.status_code == 200
    assert settlement(response).success is True


# ---------- §3: the agent pays only for a success ----------


@pytest.mark.parametrize(
    ("url", "status"),
    [
        ("/v1/token-prices?include_stale=maybe", 422),
        ("/v1/token-prices?vendr=anthropic", 422),
        ("/v1/token-prices?vendor=", 422),
        ("/v1/token-prices?model=" + "x" * 101, 422),
        ("/v1/token-prices/", 404),
    ],
    ids=["bad-boolean", "unknown-parameter", "empty-vendor", "model-too-long", "trailing-slash"],
)
def test_handler_status_400_or_above_settles_nothing(client, facilitator, ledger, url, status):
    """§3 "The agent pays only for a success", §4.2 strict query parameters, §5 422."""
    response = client.get(url, headers=payment_header(client))

    assert response.status_code == status
    assert facilitator.verify.call_count == 1
    assert not facilitator.settle.called
    assert "payment-response" not in response.headers
    assert ledger() == []
    if status == 422:
        assert {"loc", "msg", "type"} <= response.json()["detail"][0].keys()


def test_no_snapshot_is_503_and_settles_nothing(client, facilitator, ledger, snapshot_dir):
    """§4.2.1 the newest valid snapshot is served, §5 503."""
    for path in snapshot_dir.iterdir():
        path.unlink()

    response = client.get("/v1/token-prices", headers=payment_header(client))

    assert response.status_code == 503
    assert response.json() == {"error": "No token-price snapshot is available"}
    assert not facilitator.settle.called
    assert ledger() == []


def test_handler_crash_is_500_and_settles_nothing(client, facilitator, ledger, monkeypatch):
    """§5 500."""

    def crash(snapshot, query):
        raise RuntimeError("bug")

    monkeypatch.setattr(app.main, "select", crash)

    response = client.get("/v1/token-prices", headers=payment_header(client))

    assert response.status_code == 500
    assert response.json() == {"error": "Internal Server Error"}
    assert not facilitator.settle.called
    assert ledger() == []


# ---------- §3 and §6: settlement failures ----------


def test_failed_settlement_is_402_with_no_body(client, ledger, facilitator):
    """§3 "The body waits for settlement", §5 402 (failed to settle); nothing broadcast, so no row."""
    facilitator.settle.respond(json=settle_failure("invalid_exact_evm_insufficient_balance"))

    response = client.get("/v1/token-prices", headers=payment_header(client))

    assert response.status_code == 402
    assert response.json() == {}
    failed = settlement(response)
    assert failed.success is False
    assert failed.error_reason == "invalid_exact_evm_insufficient_balance"
    assert ledger() == []


def test_failed_settlement_with_a_transaction_is_recorded_as_failed(client, ledger, facilitator):
    """§5 402 (failed to settle), §6 failures with a transaction hash go to the ledger."""
    facilitator.settle.respond(json=settle_failure("transaction_failed", TX_HASH))

    response = client.get("/v1/token-prices", headers=payment_header(client))

    assert response.status_code == 402
    assert settlement(response).success is False
    (row,) = ledger()
    assert (row["status"], row["tx_hash"], row["amount"], row["payer"]) == ("failed", TX_HASH, 10000, PAYER)
    assert row["route"] == "GET /v1/token-prices"


def test_settlement_pending_is_retried_once_then_recorded_as_pending(client, ledger, facilitator):
    """§3 `settlement_pending`: one retry, then a failure; §6 its hash is kept as `pending`."""
    facilitator.settle.respond(json=settle_failure("settlement_pending", PENDING_TX))

    response = client.get("/v1/token-prices", headers=payment_header(client))

    assert response.status_code == 402
    assert settlement(response).error_reason == "settlement_pending"
    assert facilitator.settle.call_count == 2
    (row,) = ledger()
    assert (row["status"], row["tx_hash"]) == ("pending", PENDING_TX)


def test_settlement_pending_then_settled_on_the_retry(client, ledger, facilitator):
    """§3 `settlement_pending`: the retry settles, so the call is served and recorded once."""
    facilitator.settle.side_effect = [
        httpx.Response(200, json=settle_failure("settlement_pending", TX_HASH)),
        httpx.Response(200, json=SETTLED),
    ]

    response = client.get("/v1/token-prices", headers=payment_header(client))

    assert response.status_code == 200
    assert facilitator.settle.call_count == 2
    (row,) = ledger()
    assert (row["status"], row["tx_hash"]) == ("settled", TX_HASH)


# ---------- §5: a refusal or failure sent with status 400, as the CDP facilitator sends it ----------


def test_refusal_with_status_400_is_402_with_its_reason(client, facilitator, handler_calls, ledger):
    """§5 402 (payment invalid): the reason is the facilitator's own, as when it answers 200."""
    facilitator.verify.respond(400, json={"isValid": False, "invalidReason": "insufficient_funds", "payer": PAYER})

    response = client.get("/v1/token-prices", headers=payment_header(client))

    assert response.status_code == 402
    assert payment_required(response).error == "insufficient_funds"
    assert handler_calls == []
    assert not facilitator.settle.called
    assert ledger() == []


def test_reverted_settlement_with_status_400_keeps_its_hash_and_is_recorded(client, ledger, facilitator):
    """§5 402 (failed to settle), §6: the hash of a reverted transaction reaches the client and the ledger.

    The reply is the one the CDP facilitator sent when two copies of one payment settled at once.
    """
    facilitator.settle.respond(400, json=settle_failure("settle_exact_failed_onchain", TX_HASH))

    response = client.get("/v1/token-prices", headers=payment_header(client))

    assert response.status_code == 402
    failed = settlement(response)
    assert (failed.success, failed.error_reason, failed.transaction) == (False, "settle_exact_failed_onchain", TX_HASH)
    (row,) = ledger()
    assert (row["status"], row["tx_hash"], row["amount"], row["payer"]) == ("failed", TX_HASH, 10000, PAYER)


def test_settlement_pending_with_status_400_is_retried_once(client, ledger, facilitator):
    """§3 `settlement_pending` is retried whatever status the facilitator sends it with."""
    facilitator.settle.respond(400, json=settle_failure("settlement_pending", PENDING_TX))

    response = client.get("/v1/token-prices", headers=payment_header(client))

    assert response.status_code == 402
    assert facilitator.settle.call_count == 2
    (row,) = ledger()
    assert (row["status"], row["tx_hash"]) == ("pending", PENDING_TX)


def test_settlement_pending_with_status_400_then_settled_on_the_retry(client, ledger, facilitator):
    """§3 `settlement_pending` sent with 400: the retry settles, so the call is served and recorded once."""
    facilitator.settle.side_effect = [
        httpx.Response(400, json=settle_failure("settlement_pending", TX_HASH)),
        httpx.Response(200, json=SETTLED),
    ]

    response = client.get("/v1/token-prices", headers=payment_header(client))

    assert response.status_code == 200
    assert facilitator.settle.call_count == 2
    (row,) = ledger()
    assert (row["status"], row["tx_hash"]) == ("settled", TX_HASH)


@pytest.mark.parametrize(
    ("retry", "client_sees", "rows"),
    [
        (
            httpx.Response(400, json=settle_failure("settle_exact_failed_onchain", TX_HASH)),
            TX_HASH,
            [("failed", TX_HASH), ("pending", PENDING_TX)],
        ),
        (httpx.Response(500, text="Internal Server Error"), "", [("pending", PENDING_TX)]),
        (
            httpx.Response(400, json=settle_failure("settle_exact_failed_onchain", PENDING_TX)),
            PENDING_TX,
            [("failed", PENDING_TX)],
        ),
    ],
    ids=["another-hash", "no-reply", "same-hash"],
)
def test_pending_hash_is_kept_when_the_retry_fails_differently(client, ledger, facilitator, retry, client_sees, rows):
    """§3, §6: the client sees only the retry's result, and the ledger still keeps the pending hash.

    A hash both results share is recorded once, with the retry's status.
    """
    facilitator.settle.side_effect = [httpx.Response(400, json=settle_failure("settlement_pending", PENDING_TX)), retry]

    response = client.get("/v1/token-prices", headers=payment_header(client))

    assert response.status_code == 402
    assert facilitator.settle.call_count == 2
    assert settlement(response).transaction == client_sees
    assert [(row["status"], row["tx_hash"]) for row in ledger()] == rows
    assert all((row["amount"], row["payer"]) == (10000, PAYER) for row in ledger())


@pytest.mark.parametrize(
    ("route", "reply"),
    [
        ("verify", httpx.Response(500, json={"isValid": False, "invalidReason": "insufficient_funds", "payer": PAYER})),
        ("settle", httpx.Response(503, json=settle_failure("settle_exact_failed_onchain", TX_HASH))),
    ],
    ids=["verify-refusal-with-500", "settle-failure-with-503"],
)
def test_refusal_with_any_non_200_status_is_read_as_a_refusal(client, facilitator, ledger, route, reply):
    """§5: the body decides, not the status; a refusal or failure is never read as a success."""
    getattr(facilitator, route).return_value = reply

    response = client.get("/v1/token-prices", headers=payment_header(client))

    assert response.status_code == 402
    if route == "verify":
        assert payment_required(response).error == "insufficient_funds"
        assert ledger() == []
    else:
        assert (settlement(response).error_reason, settlement(response).transaction) == (
            "settle_exact_failed_onchain",
            TX_HASH,
        )
        (row,) = ledger()
        assert (row["status"], row["tx_hash"]) == ("failed", TX_HASH)


@pytest.mark.parametrize(
    ("route", "reply"),
    [
        ("verify", httpx.Response(401, json={"errorType": "unauthorized", "errorMessage": "Invalid API key"})),
        ("verify", httpx.Response(400, json=VERIFIED)),
        ("settle", httpx.Response(400, json=SETTLED)),
        ("settle", httpx.Response(401, json={"errorType": "unauthorized", "errorMessage": "Invalid API key"})),
    ],
    ids=["verify-other-error", "verify-valid-with-400", "settle-success-with-400", "settle-other-error"],
)
def test_other_facilitator_errors_stay_errors(client, facilitator, ledger, route, reply):
    """§5 402: a non-200 reply that is not a refusal or a failed settlement is never read as a success."""
    getattr(facilitator, route).return_value = reply

    response = client.get("/v1/token-prices", headers=payment_header(client))

    assert response.status_code == 402
    reason = payment_required(response).error if route == "verify" else settlement(response).error_reason
    assert reason.startswith(f"Facilitator {route} failed ({reply.status_code})")
    assert ledger() == []


# ---------- §4.2: an empty report is never sold (review F3) ----------


@pytest.mark.parametrize(
    ("query", "filters"),
    [
        ("vendor=nosuchvendor", {"vendor": "nosuchvendor", "model": None, "include_stale": False}),
        ("model=no-such-model", {"vendor": None, "model": "no-such-model", "include_stale": False}),
        (
            "vendor=anthropic&model=gpt&include_stale=true",
            {"vendor": "anthropic", "model": "gpt", "include_stale": True},
        ),
    ],
    ids=["vendor", "model", "vendor-and-model"],
)
def test_filters_that_match_nothing_are_404_and_settle_nothing(client, facilitator, ledger, query, filters):
    response = client.get(f"/v1/token-prices?{query}", headers=payment_header(client))

    assert response.status_code == 404
    assert response.json() == {
        "error": "No prices match these filters",
        "filters": filters,
        "snapshot_date": "2026-11-19",
    }
    assert response.headers["Snapshot-Date"] == "2026-11-19"
    assert "payment-response" not in response.headers
    assert facilitator.verify.called  # the payment was checked, then the handler refused before settling
    assert not facilitator.settle.called
    assert ledger() == []


# ---------- §2: a payment buys only the route it was signed for (review F2) ----------


def test_a_payment_signed_for_the_estimate_does_not_buy_a_value_result(client, facilitator, ledger, estimate):
    """The signed authorization names no route, so the routes' amounts differ: $0.05 and $0.06."""
    signed_for_estimate = payment_header(client, "POST /v1/estimate")
    body = json.loads((FIXTURE_VALUE / "samples.json").read_text())["default"]
    served = []
    estimate.value = lambda *args, **kwargs: served.append(args)  # never reached

    response = client.post("/v1/value", json=body, headers=signed_for_estimate)

    assert response.status_code == 402
    assert "payment-required" in response.headers
    assert "payment-response" not in response.headers
    assert served == []
    assert not facilitator.verify.called
    assert not facilitator.settle.called
    assert ledger() == []


# ---------- §3, §5, §6: a settlement the facilitator never confirmed (review F1) ----------

NONCE = "0x" + "22" * 32  # what payment_header signs
VALID_BEFORE = 9999999999


@pytest.mark.parametrize(
    "outcome",
    [
        httpx.ReadTimeout("facilitator did not answer in time"),
        httpx.ConnectError("connection lost"),
        httpx.RemoteProtocolError("server disconnected without sending a response"),
        httpx.Response(500, text="Internal Server Error"),
        httpx.Response(504, text="<html>gateway timeout</html>"),
        httpx.Response(200, text="<html>bad gateway</html>"),
        httpx.Response(200, json={"settled": "yes"}),
    ],
    ids=[
        "timeout",
        "connect-error",
        "disconnected",
        "500-not-a-reply",
        "504-gateway",
        "200-not-json",
        "200-wrong-shape",
    ],
)
def test_unconfirmed_settlement_is_402_with_what_to_check_and_an_unknown_row(client, ledger, facilitator, outcome):
    """§3 unconfirmed settlement: not a refusal. The facilitator may have broadcast, so the buyer is told
    what to check on chain, and the ledger keeps the payer and nonce as `unknown`. Not retried."""
    if isinstance(outcome, Exception):
        facilitator.settle.side_effect = outcome
    else:
        facilitator.settle.return_value = outcome

    response = client.get("/v1/token-prices", headers=payment_header(client))

    assert response.status_code == 402
    assert facilitator.settle.call_count == 1
    assert "payment-required" not in response.headers
    unconfirmed = settlement(response)
    assert (unconfirmed.success, unconfirmed.error_reason, unconfirmed.transaction) == (
        False,
        "settlement_unconfirmed",
        "",
    )
    assert unconfirmed.payer == PAYER
    assert "validBefore" in unconfirmed.error_message
    # The exception's own text stays in the server's log.
    assert "facilitator did not answer" not in response.headers["payment-response"] + response.text
    assert response.json() == {
        "error": "Settlement unconfirmed: the payment may have settled. Check it on chain before paying again.",
        "reason": "settlement_unconfirmed",
        "payer": PAYER,
        "nonce": NONCE,
        "valid_before": VALID_BEFORE,
        "expires_at": "2286-11-20T17:46:39Z",
        "network": NETWORK,
        "asset": USDC,
        "pay_to": PAY_TO,
    }
    (row,) = ledger()
    assert (row["status"], row["tx_hash"], row["payer"], row["nonce"], row["valid_before"]) == (
        "unknown",
        None,
        PAYER,
        NONCE,
        VALID_BEFORE,
    )
    assert (row["route"], row["amount"], row["network"]) == ("GET /v1/token-prices", 10000, NETWORK)


def test_timeout_while_reading_the_settle_answer_is_unconfirmed(client, ledger, facilitator):
    """The SDK wraps an error while it reads the answer's body in a ValueError; the cause still decides."""

    class Stalls(httpx.AsyncByteStream):
        async def __aiter__(self):
            raise httpx.ReadTimeout("body stalled")
            yield b""

    facilitator.settle.return_value = httpx.Response(200, stream=Stalls())

    response = client.get("/v1/token-prices", headers=payment_header(client))

    assert response.status_code == 402
    assert settlement(response).error_reason == "settlement_unconfirmed"
    assert [row["status"] for row in ledger()] == ["unknown"]


@pytest.mark.parametrize("route", ["POST /v1/estimate", "POST /v1/value"])
def test_unconfirmed_settlement_on_each_paid_route(client, ledger, facilitator, route):
    facilitator.settle.side_effect = httpx.ReadTimeout("facilitator did not answer in time")
    method, path = route.split(" ", 1)
    body = json.loads(
        (FIXTURE_ESTIMATE if path == "/v1/estimate" else FIXTURE_VALUE).joinpath("samples.json").read_text()
    )
    sample = next(value for name, value in body.items() if not name.startswith("_"))

    response = client.request(method, path, json=sample, headers=payment_header(client, route))

    assert response.status_code == 402, response.text
    assert response.json()["reason"] == "settlement_unconfirmed"
    (row,) = ledger()
    assert (row["route"], row["status"], row["nonce"]) == (route, "unknown", NONCE)


def test_unconfirmed_retry_of_a_pending_settlement_keeps_only_the_pending_hash(client, ledger, facilitator):
    """A pending hash already makes the payment checkable, so no `unknown` row is added for it."""
    facilitator.settle.side_effect = [
        httpx.Response(200, json=settle_failure("settlement_pending", PENDING_TX)),
        httpx.ReadTimeout("facilitator did not answer in time"),
    ]

    response = client.get("/v1/token-prices", headers=payment_header(client))

    assert response.status_code == 402
    assert settlement(response).error_reason == "settlement_unconfirmed"
    assert [(row["status"], row["tx_hash"]) for row in ledger()] == [("pending", PENDING_TX)]


def test_unconfirmed_settlement_still_answers_when_the_ledger_fails(client, ledger, facilitator, monkeypatch):
    facilitator.settle.side_effect = httpx.ReadTimeout("facilitator did not answer in time")

    def broken(self, **row):
        raise OSError("disk full")

    monkeypatch.setattr(SalesLedger, "record", broken)
    response = client.get("/v1/token-prices", headers=payment_header(client))

    assert response.status_code == 402
    assert response.json()["reason"] == "settlement_unconfirmed"


# ---------- §5: an invalid facilitator reply ----------


NOT_JSON = httpx.Response(200, text="<html>bad gateway</html>")


@pytest.mark.parametrize(
    ("route", "reply"),
    [
        ("verify", NOT_JSON),
        ("verify", httpx.Response(200, json={"valid": "yes"})),
    ],
    ids=["verify-not-json", "verify-wrong-shape"],
)
def test_invalid_facilitator_reply_is_502(client, facilitator, handler_calls, ledger, route, reply):
    """§5 502: the facilitator returned something invalid to /verify, so nothing is served or settled.

    An invalid /settle reply is an unconfirmed settlement instead (§3): see the tests above."""
    getattr(facilitator, route).return_value = reply

    response = client.get("/v1/token-prices", headers=payment_header(client))

    assert response.status_code == 502
    assert response.json()["error"].startswith(f"Facilitator {route} returned invalid")
    assert ledger() == []
    assert handler_calls == []
    assert not facilitator.settle.called


def test_invalid_supported_reply_at_startup_is_502(facilitator):
    """§5 502. The SDK fetches /supported when it starts and again on each paid call until it succeeds."""
    facilitator.supported.return_value = NOT_JSON

    with TestClient(create_app(), raise_server_exceptions=False) as client:
        assert client.get("/health").status_code == 200
        response = client.get("/v1/token-prices")

    assert response.status_code == 502
    assert response.json()["error"].startswith("Facilitator supported returned invalid")
