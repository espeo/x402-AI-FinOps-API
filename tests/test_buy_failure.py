"""The buyer's page (app/buy.js): what it says when a purchase fails, and whether money may have moved (review F1).

"Nothing was charged" is said only where it's certain: nothing was signed yet, or the API refused the payment
or the request before it tried to settle. After a settlement attempt that didn't confirm, the page says the
payment may have gone through, links the buyer's address on Basescan and says when the signed payment
expires. `tests/buy_view.mjs` runs the page's `failureMessage` in Node; the API's answers come from the app.
"""

import json
import os
import shutil
import subprocess
from pathlib import Path

import httpx
import pytest

from x402.http.utils import decode_payment_required_header, decode_payment_response_header

from fakes import PAY_TO, PAYER, TX_HASH, payment_header, settle_failure

HERE = Path(__file__).resolve().parent
BUY_JS = HERE.parent / "app" / "buy.js"
HARNESS = HERE / "buy_view.mjs"

NONCE = "0x" + "22" * 32
# What the wallet signed, as app/buy.js keeps it: the same authorization payment_header sends.
SENT = {"from": PAYER, "to": PAY_TO, "value": "10000", "validAfter": "0", "validBefore": "9999999999", "nonce": NONCE}
CERTAIN = "Nothing was charged."
MAY_BE_CHARGED = "You got no report, but the payment may have gone through"


def messages(*failures: dict) -> list[str]:
    """The status line app/buy.js shows for each failure, as HTML, in UTC."""
    node = shutil.which("node")
    if not node:
        if os.environ.get("REQUIRE_NODE"):
            pytest.fail("REQUIRE_NODE is set, but node is not on PATH")
        pytest.skip("node is not on PATH: it runs the page's failure messages")
    done = subprocess.run(
        [node, str(HARNESS), str(BUY_JS)],
        input=json.dumps({"failures": list(failures)}),
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
        env=os.environ | {"TZ": "UTC"},
    )
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)["failures"]


def seen(response: httpx.Response, sent: dict | None = SENT) -> dict:
    """failureMessage's argument for an answer of the API, as the page decodes it."""
    paid = response.headers.get("payment-response")
    required = response.headers.get("payment-required")
    try:
        body = response.json()
    except ValueError:
        body = None
    return {
        "status": response.status_code,
        "statusText": response.reason_phrase,
        "settlement": decode_payment_response_header(paid).model_dump(by_alias=True) if paid else None,
        "required": decode_payment_required_header(required).model_dump(by_alias=True) if required else None,
        "body": None if response.status_code == 402 else body,
        "sent": sent,
    }


def assert_may_be_charged(message: str) -> None:
    assert message.startswith(MAY_BE_CHARGED), message
    assert CERTAIN not in message
    assert f'href="https://sepolia.basescan.org/address/{PAYER}#tokentxns"' in message
    assert "Before you try again, check" in message
    assert "$0.01 sent to 0x1111…1111" in message
    # validBefore 9999999999 (Nov 20, 2286, 17:46:39 UTC), in the buyer's own time zone: UTC here.
    assert "until Nov 20, 5:46" in message and "UTC" in message
    assert message.endswith("If nothing shows by then, nothing was charged.")


# ---------- after a settlement attempt: the buyer may have been charged ----------


def test_unconfirmed_settlement_says_the_buyer_may_have_been_charged(client, facilitator):
    facilitator.settle.side_effect = httpx.ReadTimeout("facilitator did not answer in time")
    response = client.get("/v1/token-prices", headers=payment_header(client))
    assert response.status_code == 402

    (message,) = messages(seen(response))

    assert_may_be_charged(message)
    assert "the API couldn't confirm it settled" in message


def test_settlement_failure_without_a_hash_is_not_said_to_be_free(client, facilitator):
    """The facilitator refused at settle time: it tried, so the page doesn't promise nothing moved."""
    facilitator.settle.respond(json=settle_failure("invalid_exact_evm_insufficient_balance"))
    response = client.get("/v1/token-prices", headers=payment_header(client))

    (message,) = messages(seen(response))

    assert_may_be_charged(message)
    assert "the settlement failed (invalid_exact_evm_insufficient_balance)" in message


def test_server_error_after_the_payment_was_sent_may_have_charged(client, facilitator):
    facilitator.verify.respond(200, text="<html>bad gateway</html>")  # the API answers 502
    response = client.get("/v1/token-prices", headers=payment_header(client))
    assert response.status_code == 502

    (message,) = messages(seen(response))

    assert_may_be_charged(message)
    assert "the API answered 502" in message


@pytest.mark.parametrize("status", [500, 503, 524])
def test_any_server_error_after_signing_may_have_charged(status):
    """Including the tunnel's own timeout page (524), which never reaches the API's answer."""
    (message,) = messages(
        {"status": status, "statusText": "", "settlement": None, "required": None, "body": None, "sent": SENT}
    )

    assert_may_be_charged(message)


def test_a_used_nonce_means_this_payment_was_already_settled(client, facilitator):
    facilitator.verify.respond(
        json={"isValid": False, "invalidReason": "invalid_exact_evm_nonce_already_used", "payer": PAYER}
    )
    response = client.get("/v1/token-prices", headers=payment_header(client))

    (message,) = messages(seen(response))

    assert_may_be_charged(message)


def test_settlement_failure_with_a_hash_links_the_transaction(client, facilitator):
    facilitator.settle.respond(json=settle_failure("transaction_failed", TX_HASH))
    response = client.get("/v1/token-prices", headers=payment_header(client))

    (message,) = messages(seen(response))

    assert message.startswith(("The payment didn&#39;t settle on chain", "The payment didn't settle on chain"))
    assert f'href="https://sepolia.basescan.org/tx/{TX_HASH}"' in message
    assert CERTAIN not in message


def test_no_answer_after_sending_the_payment_may_have_charged():
    """A network error on the paid request: the page can't call failureMessage, so check it says the same."""
    script = BUY_JS.read_text()

    assert 'status(mayBeCharged(payload.authorization, "the API didn\'t answer"), "bad");' in script


# ---------- before settlement: nothing was charged ----------


def test_refused_payment_says_nothing_was_charged(client, facilitator):
    """The facilitator refused at verify: the API never tried to settle."""
    facilitator.verify.respond(json={"isValid": False, "invalidReason": "insufficient_funds", "payer": PAYER})
    response = client.get("/v1/token-prices", headers=payment_header(client))

    (message,) = messages(seen(response))

    assert message.endswith(CERTAIN)
    assert "test USDC" in message


def test_rejected_request_says_nothing_was_charged(client, facilitator):
    """422 and 4xx come from the handler, before settlement; the SDK settles only below 400."""
    rejected = client.get("/v1/token-prices?include_stale=maybe", headers=payment_header(client))
    missing = client.get("/v1/nothing-here", headers=payment_header(client))
    assert (rejected.status_code, missing.status_code) == (422, 404)
    assert not facilitator.settle.called

    for message in messages(seen(rejected), seen(missing)):
        assert "nothing was charged" in message.lower()
        assert MAY_BE_CHARGED not in message


def test_an_empty_token_price_result_says_nothing_was_charged(client, facilitator):
    """Review F3: the API answers 404 before settling when the filters match nothing."""
    response = client.get("/v1/token-prices?vendor=nosuchvendor", headers=payment_header(client))
    assert response.status_code == 404
    assert not facilitator.settle.called

    (message,) = messages(seen(response))

    assert message == f"The API answered 404: No prices match these filters. {CERTAIN}"


def test_a_server_error_before_signing_says_nothing_was_charged():
    (message,) = messages(
        {
            "status": 503,
            "statusText": "Service Unavailable",
            "settlement": None,
            "required": None,
            "body": None,
            "sent": None,
        }
    )

    assert message == f"The API answered 503: Service Unavailable. {CERTAIN}"


def test_every_nothing_was_charged_is_one_reviewed_for_certainty():
    """A new "nothing was charged" in the page must be checked: is it before signing, or before settlement?

    The reviewed ones: four facilitator refusals at verify, a wallet decline, the conditional after an
    unconfirmed payment expires, the comment above failureMessage, any other refusal at verify, a 422, the signing
    window refused before signing (review F6), and a
    status the handler answered (or, with nothing signed, any status).
    """
    script = BUY_JS.read_text()

    assert script.lower().count("nothing was charged") == 11


def windows(*offers: dict) -> list[str | None]:
    """What the page's signingWindowProblem says about each offer: None when it may be signed."""
    node = shutil.which("node")
    if not node:
        if os.environ.get("REQUIRE_NODE"):
            pytest.fail("REQUIRE_NODE is set, but node is not on PATH")
        pytest.skip("node is not on PATH: it runs the page's signing-window check")
    done = subprocess.run(
        [node, str(HARNESS), str(BUY_JS)],
        input=json.dumps({"windows": list(offers)}),
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)["windows"]


def test_the_page_signs_only_for_a_window_of_1_to_600_seconds():
    """Review F6: before the wallet signs, a missing, non-whole, zero or longer-than-600 s window is refused."""
    ok = [{"maxTimeoutSeconds": 300}, {"maxTimeoutSeconds": 1}, {"maxTimeoutSeconds": 600}]
    refused = [
        {},
        {"maxTimeoutSeconds": None},
        {"maxTimeoutSeconds": 0},
        {"maxTimeoutSeconds": -5},
        {"maxTimeoutSeconds": 601},
        {"maxTimeoutSeconds": 31536000},
        {"maxTimeoutSeconds": 300.5},
        {"maxTimeoutSeconds": "300"},
    ]

    assert windows(*ok) == [None, None, None]
    for message in windows(*refused):
        assert message.endswith("Nothing was charged.")
        assert "600 seconds or less" in message


def test_the_page_names_the_window_the_api_asked_for():
    (message,) = windows({"maxTimeoutSeconds": 31536000})
    assert "31536000 seconds" in message


def test_the_page_has_no_default_signing_window():
    """Review F6: `|| 3600` let an offer without a window be signed for an hour."""
    assert "3600" not in BUY_JS.read_text()
