"""Agent client for the Espeo AI SDLC Cost API: pays per call with test USDC over x402 v2 (SPEC.md §7).

The payer key comes from EVM_PRIVATE_KEY in this command's environment only, never from a file in
this repo. Run from x402/, with the key taken from Keychain at run time (HANDSON.md step 5):

    EVM_PRIVATE_KEY="$(security find-generic-password -s x402-payer-testnet -w)" \
        uv run python -m client.pay token-prices --vendor anthropic

`estimate` sends a JSON body from a file, or from stdin with `-`. `--sample` picks one body from a
file of named bodies, such as fixtures/estimate/samples.json:

    EVM_PRIVATE_KEY="$(security find-generic-password -s x402-payer-testnet -w)" \
        uv run python -m client.pay estimate fixtures/estimate/samples.json --sample default

`value` does the same for POST /v1/value, e.g. with fixtures/value/samples.json.

The report goes to stdout as JSON; the status and the payment go to stderr. The client pays only on
Base Sepolia, at most $1 per payment, and only for an offer whose signed payment expires within
600 seconds (`maxTimeoutSeconds`; a missing, zero or longer one is refused): any other payment
request is refused before signing. A caller may lower the cap and the window for a call, never raise
them.

Exit status: 0 paid and served; 1 nothing paid, or the payment was refused or failed; 2 nothing
sent (no key, no body); 3 unconfirmed: the payment was sent but its settlement wasn't confirmed
(the API said `settlement_unconfirmed`, answered 5xx, or never answered), so it may have been
charged. Check on chain before paying again: the lines on stderr say how.
"""

import argparse
import asyncio
import json
import os
import sys
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from functools import partial
from pathlib import Path

import httpx
from eth_account import Account

from x402 import x402Client
from x402.http import x402HTTPClient
from x402.http.clients import PaymentError, x402HttpxClient
from x402.mechanisms.evm import EthAccountSigner
from x402.mechanisms.evm.exact.register import register_exact_evm_client
from x402.schemas import SettleResponse
from x402.schemas.helpers import parse_money

DEFAULT_API_URL = "http://127.0.0.1:4021"
# Testnet only (DECISIONS.md row 2), at most $1 per payment (SPEC §7).
NETWORK = "eip155:84532"
SPEND_CAP = "$1"
# A signed payment is like cash to pay_to until validBefore, so the client signs only short windows (review F6).
# The SDK signs for maxTimeoutSeconds, and for 3600 s when the offer leaves it out.
MAX_SIGNING_WINDOW = 600
USDC_DECIMALS = 6
EXPLORER = "https://sepolia.basescan.org/tx/"
ADDRESS_EXPLORER = "https://sepolia.basescan.org/address/"
# Settlement waits for the transaction on chain before the response comes back.
TIMEOUT_SECONDS = 60
# The API's reason when the facilitator never confirmed a settlement (API.md, "Unconfirmed").
SETTLEMENT_UNCONFIRMED = "settlement_unconfirmed"
EXIT_UNCONFIRMED = 3


@dataclass(frozen=True)
class Signed:
    """The EIP-3009 authorization the client signed: what to check on chain if the outcome is unknown."""

    amount: str  # atomic USDC
    payer: str
    nonce: str
    valid_before: int
    asset: str


@dataclass(frozen=True)
class PaidResponse:
    status_code: int
    body: object  # the parsed JSON, or the text when the body isn't JSON
    settlement: SettleResponse | None  # the decoded PAYMENT-RESPONSE; None when the server sent none
    signed_amount: str | None  # atomic USDC the client signed for; None when it signed nothing
    signed: Signed | None = None  # the payment the client signed and sent; None when it signed nothing

    @property
    def unconfirmed(self) -> bool:
        """A signed payment whose settlement nobody confirmed or refused: it may have been charged."""
        if self.signed is None:
            return False
        if self.settlement is None:
            return self.status_code >= 500  # can't tell whether settlement was tried
        return not self.settlement.success and self.settlement.error_reason == SETTLEMENT_UNCONFIRMED


class PaymentUnconfirmed(Exception):
    """The client signed and sent a payment, then got no answer (a timeout or a lost connection)."""

    def __init__(self, signed: Signed, error: BaseException) -> None:
        super().__init__(str(error))
        self.signed = signed


def testnet_only(version: int, requirements: list) -> list:
    """Payment policy: keep only Base Sepolia. It also drops the legacy v1 networks the helper registers."""
    return [requirement for requirement in requirements if requirement.network == NETWORK]


def signing_window_at_most(limit: int = MAX_SIGNING_WINDOW, refusals: list[str] | None = None):
    """Payment policy: drop an offer whose `max_timeout_seconds` is missing, zero or above `limit` (review F6).

    A missing value counts as too long: the SDK would sign for 3600 s. Each refusal is added to `refusals`.
    """

    def policy(version: int, requirements: list) -> list:
        kept = []
        for requirement in requirements:
            window = requirement.max_timeout_seconds
            if isinstance(window, int) and not isinstance(window, bool) and 0 < window <= limit:
                kept.append(requirement)
            elif refusals is not None:
                asked = f"{window} s" if window else "no time limit"
                refusals.append(
                    f"the API asked for a payment that stays valid for {asked}; this client signs only for"
                    f" {limit} s or less, because a signed payment is like cash to the receiver until it expires"
                )
        return kept

    return policy


def payment_client(
    private_key: str,
    spend_cap: str = SPEND_CAP,
    max_window: int = MAX_SIGNING_WINDOW,
    refusals: list[str] | None = None,
) -> x402Client:
    """`spend_cap` may lower the $1 cap per payment, never raise it; `max_window` does the same for 600 s."""
    if not isinstance(max_window, int) or not 0 < max_window <= MAX_SIGNING_WINDOW:
        raise ValueError(f"signing window {max_window} must be above 0 and at most {MAX_SIGNING_WINDOW} seconds")
    if not 0 < Decimal(parse_money(spend_cap)["amount"]) <= Decimal(parse_money(SPEND_CAP)["amount"]):
        raise ValueError(f"spend cap {spend_cap} must be above $0 and at most {SPEND_CAP}")
    client = x402Client().set_spend_controls({"max_amount_per_payment": spend_cap})
    signer = EthAccountSigner(Account.from_key(private_key))
    return register_exact_evm_client(
        client, signer, networks=NETWORK, policies=[testnet_only, signing_window_at_most(max_window, refusals)]
    )


async def get_token_prices(
    api_url: str,
    private_key: str,
    params: dict[str, str] | None = None,
    spend_cap: str = SPEND_CAP,
    max_window: int = MAX_SIGNING_WINDOW,
) -> PaidResponse:
    """GET /v1/token-prices, paying when the server answers 402.

    Raises PaymentError when no payment is made, for example a price above the spend cap.
    """
    return await _pay_for(api_url, private_key, spend_cap, "GET", "/v1/token-prices", max_window, params=params)


async def post_estimate(
    api_url: str, private_key: str, body: object, spend_cap: str = SPEND_CAP, max_window: int = MAX_SIGNING_WINDOW
) -> PaidResponse:
    """POST /v1/estimate with `body` as JSON, paying when the server answers 402.

    Raises PaymentError when no payment is made, as get_token_prices does.
    """
    return await _pay_for(api_url, private_key, spend_cap, "POST", "/v1/estimate", max_window, json=body)


async def post_value(
    api_url: str, private_key: str, body: object, spend_cap: str = SPEND_CAP, max_window: int = MAX_SIGNING_WINDOW
) -> PaidResponse:
    """POST /v1/value with `body` as JSON, paying when the server answers 402.

    Raises PaymentError when no payment is made, as get_token_prices does.
    """
    return await _pay_for(api_url, private_key, spend_cap, "POST", "/v1/value", max_window, json=body)


async def _pay_for(
    api_url: str,
    private_key: str,
    spend_cap: str,
    method: str,
    path: str,
    max_window: int = MAX_SIGNING_WINDOW,
    **request,
) -> PaidResponse:
    """Raises PaymentError when nothing was signed, PaymentUnconfirmed when a signed payment got no answer."""
    signed: list[Signed] = []
    refusals: list[str] = []
    client = payment_client(private_key, spend_cap, max_window, refusals)
    client.on_after_payment_creation(lambda ctx: signed.append(_signed(ctx.payment_payload)))
    try:
        async with x402HttpxClient(client, base_url=api_url, timeout=TIMEOUT_SECONDS) as http:
            response = await http.request(method, path, **request)
    except (PaymentError, httpx.TransportError) as error:
        if signed:  # the payment may have been sent: never report this as "no payment made"
            raise PaymentUnconfirmed(signed[-1], error) from error
        if refusals:  # say why, rather than the SDK's "filtered out by policies"
            raise PaymentError(f"{refusals[0]}. Nothing was signed.") from error
        raise
    last = signed[-1] if signed else None
    return PaidResponse(
        response.status_code,
        _body(response),
        _settlement(client, response),
        last.amount if last else None,
        last,
    )


def _signed(payload) -> Signed:
    authorization = payload.payload["authorization"]
    return Signed(
        amount=payload.accepted.amount,
        payer=authorization["from"],
        nonce=authorization["nonce"],
        valid_before=int(authorization["validBefore"]),
        asset=payload.accepted.asset,
    )


def _body(response: httpx.Response) -> object:
    try:
        return response.json()
    except ValueError:
        return response.text


def _settlement(client: x402Client, response: httpx.Response) -> SettleResponse | None:
    try:
        return x402HTTPClient(client).get_payment_settle_response(response.headers.get)
    except ValueError:
        return None


def describe(paid: PaidResponse) -> list[str]:
    settlement = paid.settlement
    if paid.unconfirmed:
        why = settlement.error_reason if settlement else f"the API answered {paid.status_code}"
        return check_on_chain(paid.signed, why)
    if settlement is None:
        lines = ["Payment: none settled (no PAYMENT-RESPONSE)"]
        if paid.signed is not None and 400 <= paid.status_code < 500 and paid.status_code != 402:
            lines.append(f"  The API answered {paid.status_code} before settling, so nothing was charged.")
        return lines
    # The x402.org facilitator leaves `amount` empty, so fall back to what the client signed.
    atomic = settlement.amount or paid.signed_amount
    amount = Decimal(atomic) / 10**USDC_DECIMALS if atomic else "?"
    outcome = "settled" if settlement.success else f"failed ({settlement.error_reason})"
    lines = [f"Payment: {outcome}, {amount} USDC from {settlement.payer} on {settlement.network}"]
    if settlement.error_message:
        lines.append(f"  {settlement.error_message}")
    if settlement.transaction:
        lines.append(f"Transaction: {settlement.transaction}")
        lines.append(f"  {EXPLORER}{settlement.transaction}")
    return lines


def check_on_chain(signed: Signed, why: str) -> list[str]:
    """What to tell the buyer when a signed payment may or may not have settled."""
    amount = Decimal(signed.amount) / 10**USDC_DECIMALS
    expires = datetime.fromtimestamp(signed.valid_before, UTC).isoformat().replace("+00:00", "Z")
    return [
        f"Payment: UNCONFIRMED ({why}). You may have been charged {amount} USDC from {signed.payer}.",
        "  Check before paying again. The payment settled if, on the USDC contract",
        f"  {signed.asset}, authorizationState({signed.payer}, {signed.nonce}) is true,",
        f"  or if your USDC transfers show it: {ADDRESS_EXPLORER}{signed.payer}#tokentxns",
        f"  The signed payment can settle until {expires} (validBefore {signed.valid_before}).",
        "  If it hasn't settled by then, it never will, and nothing was charged.",
    ]


def read_body(source: str, sample: str | None = None) -> object:
    """The JSON in the file `source` (`-` reads stdin), or, with `sample`, that entry of it."""
    body = json.loads(sys.stdin.read() if source == "-" else Path(source).read_text())
    if sample is None:
        return body
    if not isinstance(body, dict) or sample not in body:
        names = [name for name in body if not name.startswith("_")] if isinstance(body, dict) else []
        raise ValueError(f"no sample {sample!r} in {source}; it has {', '.join(names) or 'none'}")
    return body[sample]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m client.pay",
        description="Pay for one call to the Espeo AI SDLC Cost API with test USDC (Base Sepolia).",
    )
    parser.add_argument("--url", default=DEFAULT_API_URL, help=f"the API's base URL (default {DEFAULT_API_URL})")
    routes = parser.add_subparsers(dest="route", required=True)
    prices = routes.add_parser("token-prices", help="GET /v1/token-prices: the token-price snapshot")
    prices.add_argument("--vendor", help="comma-separated vendors, e.g. anthropic")
    prices.add_argument("--model", help="case-insensitive part of a model id, e.g. opus")
    prices.add_argument("--include-stale", action="store_true", help="also return stale rows")
    for route, help in (
        ("estimate", "POST /v1/estimate: a team cost estimate"),
        ("value", "POST /v1/value: a team's cost without AI and with AI-assisted development"),
    ):
        sub = routes.add_parser(route, help=help)
        sub.add_argument("body", help="a JSON file holding the request body, or - to read it from stdin")
        sub.add_argument("--sample", help="send this entry of a file of named bodies, e.g. default")
    args = parser.parse_args(argv)

    private_key = os.getenv("EVM_PRIVATE_KEY")
    if not private_key:
        print("EVM_PRIVATE_KEY is not set: give the payer's testnet key to this command only", file=sys.stderr)
        return 2
    if args.route in ("estimate", "value"):
        try:
            body = read_body(args.body, args.sample)
        except (OSError, ValueError) as error:
            print(f"no request body, nothing paid: {error}", file=sys.stderr)
            return 2
        post = post_estimate if args.route == "estimate" else post_value
        method, path, call = "POST", f"/v1/{args.route}", partial(post, args.url, private_key, body)
    else:
        params = {"vendor": args.vendor, "model": args.model, "include_stale": "true" if args.include_stale else None}
        query = {k: v for k, v in params.items() if v}
        method, path, call = "GET", "/v1/token-prices", partial(get_token_prices, args.url, private_key, query)

    url = f"{args.url.rstrip('/')}{path}"
    try:
        paid = asyncio.run(call())
    except PaymentUnconfirmed as error:
        print(f"{method} {url}: sent a signed payment, then got no answer: {error}", file=sys.stderr)
        for line in check_on_chain(error.signed, "no answer"):
            print(line, file=sys.stderr)
        return EXIT_UNCONFIRMED
    except (PaymentError, httpx.TransportError) as error:
        print(f"{method} {url}: no payment made: {error}", file=sys.stderr)
        return 1

    print(f"{method} {url} -> {paid.status_code}", file=sys.stderr)
    print(paid.body if isinstance(paid.body, str) else json.dumps(paid.body, indent=2))
    for line in describe(paid):
        print(line, file=sys.stderr)
    if paid.unconfirmed:
        return EXIT_UNCONFIRMED
    settled = paid.settlement is not None and paid.settlement.success
    return 0 if paid.status_code == 200 and settled else 1


if __name__ == "__main__":
    sys.exit(main())
