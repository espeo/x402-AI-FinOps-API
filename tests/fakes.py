"""The fake facilitator and payment helpers shared by the tests (no key, no network)."""

from pathlib import Path

import httpx
import respx
from fastapi.testclient import TestClient

from x402.http.utils import decode_payment_required_header, encode_payment_signature_header
from x402.schemas import PaymentPayload, PaymentRequired

ROOT = Path(__file__).resolve().parent.parent  # x402/
FIXTURE_SNAPSHOTS = ROOT / "fixtures" / "snapshots"
FIXTURE_ESTIMATE = ROOT / "fixtures" / "estimate"
FIXTURE_VALUE = ROOT / "fixtures" / "value"

FACILITATOR_URL = "https://facilitator.test"
NETWORK = "eip155:84532"
USDC = "0x036CbD53842c5426634e7929541eC2318f3dCF7e"
# Made-up addresses: no key exists for either.
PAY_TO = "0x1111111111111111111111111111111111111111"
PAYER = "0x2222222222222222222222222222222222222222"
TX_HASH = "0x" + "ab" * 32

SUPPORTED = {"kinds": [{"x402Version": 2, "scheme": "exact", "network": NETWORK}], "extensions": [], "signers": {}}
VERIFIED = {"isValid": True, "payer": PAYER}
SETTLED = {"success": True, "payer": PAYER, "transaction": TX_HASH, "network": NETWORK, "amount": "10000"}


def settle_failure(error_reason: str, transaction: str = "") -> dict:
    return {
        "success": False,
        "errorReason": error_reason,
        "payer": PAYER,
        "transaction": transaction,
        "network": NETWORK,
    }


class FakeFacilitator:
    """The three facilitator routes. Change a reply with e.g. `fake.settle.respond(json=...)`.

    `router` mocks every outgoing request, so a test can add a route of its own to it.
    """

    def __init__(self, router: respx.MockRouter) -> None:
        self.router = router
        self.supported = router.get(f"{FACILITATOR_URL}/supported").respond(json=SUPPORTED)
        self.verify = router.post(f"{FACILITATOR_URL}/verify").respond(json=VERIFIED)
        self.settle = router.post(f"{FACILITATOR_URL}/settle").respond(json=SETTLED)


def payment_required(response: httpx.Response) -> PaymentRequired:
    return decode_payment_required_header(response.headers["payment-required"])


def payment_header(client: TestClient, route: str = "GET /v1/token-prices", **changes) -> dict[str, str]:
    """A `PAYMENT-SIGNATURE` for the server's own requirements on `route`, with `changes` applied to them.

    The signature is a placeholder: the fake facilitator decides whether it is valid.
    """
    method, path = route.split(" ", 1)
    required = payment_required(client.request(method, path))
    accepted = required.accepts[0].model_copy(update=changes)
    payload = PaymentPayload(
        payload={
            "signature": "0x" + "11" * 65,
            "authorization": {
                "from": PAYER,
                "to": accepted.pay_to,
                "value": accepted.amount,
                "validAfter": "0",
                "validBefore": "9999999999",
                "nonce": "0x" + "22" * 32,
            },
        },
        accepted=accepted,
        resource=required.resource,
    )
    return {"PAYMENT-SIGNATURE": encode_payment_signature_header(payload)}
