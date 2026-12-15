"""Espeo AI SDLC Cost API: token prices, cost estimates and value results sold per call over x402 v2 (SPEC.md, DECISIONS.md).

The middleware wiring follows handson/server.py, the upstream FastAPI example already
proven with a real payment. Run from x402/ (config comes from .env, see .env.example):

    uv run python -m app.main
"""

import json
import logging
import os
import re
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Annotated, Literal

import httpx
import yaml
from dotenv import load_dotenv
from fastapi import FastAPI, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from pydantic import BaseModel, ValidationError

from x402 import ERR_SETTLEMENT_PENDING
from x402.http import (
    FacilitatorConfig,
    HTTPFacilitatorClient,
    HTTPRequestContext,
    HTTPResponseBody,
    PaymentOption,
    ProcessSettleResult,
)
from x402.http.facilitator_client_base import FacilitatorResponseError
from x402.http.middleware.fastapi import PaymentMiddlewareASGI
from x402.http.types import RouteConfig
from x402.http.utils import decode_payment_response_header, decode_payment_signature_header
from x402.mechanisms.evm.exact import ExactEvmServerScheme
from x402.schemas import Network, PaymentPayload, SettleResponse, SettleResultContext, VerifyResponse
from x402.server import x402ResourceServer

from app.buy import CONTENT_SECURITY_POLICY as BUY_CONTENT_SECURITY_POLICY
from app.buy import BuyPage, ModelHints, model_hints
from app.cdp import CDP_FACILITATOR_URL, CdpAuth, is_cdp
from app.estimate import (
    EstimateRejected,
    EstimateRequest,
    EstimateResponse,
    EstimateService,
    EstimateServiceError,
    InternalEstimateService,
    StubEstimateService,
)
from app.guide import CONTENT_SECURITY_POLICY, Guide
from app.ledger import SalesLedger
from app.token_prices import SnapshotStore, SnapshotUnavailable, TokenPriceSnapshot, TokenPricesQuery, select
from app.value import MISSING_MESSAGES, ValueRequest, ValueResponse

logger = logging.getLogger("app")

ROOT = Path(__file__).resolve().parent.parent  # x402/
CONTRACT = ROOT / "openapi.yaml"
GUIDE = ROOT / "API.md"  # the agent guide, served at /guide and /guide.md

SERVICE_NAME = "Espeo AI SDLC Cost API"
TAGS = ["ai-pricing", "llm", "finops", "cost-estimate"]
# Testnet only (DECISIONS.md row 2): Base Sepolia and its USDC, 6 decimals.
NETWORK: Network = "eip155:84532"
USDC = "0x036CbD53842c5426634e7929541eC2318f3dCF7e"
TOKEN_PRICES = "GET /v1/token-prices"
ESTIMATE = "POST /v1/estimate"
VALUE = "POST /v1/value"
ESTIMATE_DESCRIPTION = "AI-assisted development cost for a team over time, under each Claude billing model"
VALUE_DESCRIPTION = "What a team costs without AI and with AI-assisted development, and the break-even multiplier"
SNAPSHOT_DATE_HEADER = "Snapshot-Date"
PRICE_BOOK_VERSION_HEADER = "Price-Book-Version"
# Whether /v1/meta lists POST /v1/estimate as available, and /docs and /openapi.json show it.
# Off, the route is still served and paid for, as before the internal estimate API answered it.
ESTIMATE_AVAILABLE = True


@dataclass(frozen=True)
class Settings:
    pay_to: str
    facilitator_url: str
    price_token_prices_usd: Decimal
    price_estimate_usd: Decimal
    snapshot_dir: Path
    ledger_path: Path
    # Not $0.05 like the estimate: no two paid routes may share their signed terms (review F2).
    price_value_usd: Decimal = Decimal("0.06")
    estimate_url: str | None = None
    # A shared secret, kept out of repr like the CDP key.
    estimate_token: str | None = field(default=None, repr=False)
    # The CDP API key, for the CDP facilitator only. Kept out of repr so it never reaches a log.
    cdp_api_key_id: str | None = field(default=None, repr=False)
    cdp_api_key_secret: str | None = field(default=None, repr=False)

    @classmethod
    def from_env(cls) -> "Settings":
        load_dotenv(ROOT / ".env")
        network = os.getenv("NETWORK", NETWORK)
        if network != NETWORK:
            raise ValueError(f"NETWORK must be {NETWORK} (Base Sepolia): this service is testnet only")
        pay_to = os.getenv("PAY_TO", "")
        if not re.fullmatch(r"0x[0-9a-fA-F]{40}", pay_to):
            raise ValueError("PAY_TO must be the receiving address (0x + 40 hex): copy .env.example to .env")
        if int(pay_to, 16) == 0:
            raise ValueError("PAY_TO is the zero address, where payments would be lost: set the real receiving address")
        snapshot_dir = os.getenv("SNAPSHOT_DIR")
        if not snapshot_dir:
            raise ValueError("Missing SNAPSHOT_DIR: the folder holding token-prices-YYYY-MM-DD.json")
        estimate_url = os.getenv("ESTIMATE_URL") or None
        estimate_token = os.getenv("ESTIMATE_TOKEN") or None
        if estimate_url and not estimate_token:
            raise ValueError("ESTIMATE_URL is set without ESTIMATE_TOKEN, the internal estimate API's shared token")
        facilitator_url = os.getenv("FACILITATOR_URL", "https://x402.org/facilitator")
        cdp_key_id = os.getenv("CDP_API_KEY_ID") or None
        cdp_key_secret = os.getenv("CDP_API_KEY_SECRET") or None
        if is_cdp(facilitator_url) and not (cdp_key_id and cdp_key_secret):
            raise ValueError("FACILITATOR_URL is the CDP facilitator: set CDP_API_KEY_ID and CDP_API_KEY_SECRET")
        if not is_cdp(facilitator_url) and (cdp_key_id or cdp_key_secret):
            raise ValueError(
                f"CDP_API_KEY_ID or CDP_API_KEY_SECRET is set, but FACILITATOR_URL isn't {CDP_FACILITATOR_URL}: "
                "remove the key or point FACILITATOR_URL at CDP"
            )
        return cls(
            pay_to=pay_to,
            facilitator_url=facilitator_url,
            price_token_prices_usd=Decimal(os.getenv("PRICE_TOKEN_PRICES_USD", "0.01")),
            price_estimate_usd=Decimal(os.getenv("PRICE_ESTIMATE_USD", "0.05")),
            price_value_usd=Decimal(os.getenv("PRICE_VALUE_USD", "0.06")),
            snapshot_dir=ROOT / snapshot_dir,  # an absolute path stays as it is
            ledger_path=ROOT / os.getenv("LEDGER_PATH", "data/sales.sqlite"),
            estimate_url=estimate_url,
            estimate_token=estimate_token,
            cdp_api_key_id=cdp_key_id,
            cdp_api_key_secret=cdp_key_secret,
        )


# The SDK answers an invalid facilitator reply with 502 only at startup (`/supported`). On
# `/verify` its inner layers turn the same error into a 402, so the client notes it here per
# request and the outer middleware answers 502 (SPEC §5). An invalid `/settle` reply is
# different: the facilitator accepted the settle call, so the transfer has likely gone
# through, and it is answered as an unconfirmed settlement instead (below).
_invalid_facilitator_replies: ContextVar[list[str] | None] = ContextVar("invalid_facilitator_replies", default=None)

# A `settlement_pending` result is retried once (SPEC §3), and the client sees only the
# retry's result. If the retry fails differently (another hash, or none), the pending hash
# would be lost, so the client notes each pending result here per request for the ledger.
_pending_settlements: ContextVar[list[SettleResponse] | None] = ContextVar("pending_settlements", default=None)

# The SDK expects a refused payment or a failed settlement as a 200 reply. The CDP facilitator
# sends it with status 400 instead. The SDK then raises, the 402's reason becomes that whole
# error message, and a reverted settlement's transaction hash is lost. Such a reply is read
# back here as the refusal or failure it is, whatever its status: the body decides, and it is
# only ever read as a refusal or a failure, never as a payment or a settlement (SPEC §5).
_FACILITATOR_ERROR = re.compile(r"Facilitator (verify|settle) failed \(\d{3}\): (.*)", re.DOTALL)


def _refusal[R: (VerifyResponse, SettleResponse)](error: ValueError, operation: str, model: type[R]) -> R | None:
    """The refusal or failed settlement in a non-200 facilitator reply, or None when the reply is anything else."""
    match = _FACILITATOR_ERROR.fullmatch(str(error))
    if not match or match[1] != operation:
        return None
    try:
        reply = model.model_validate_json(match[2])
    except ValidationError:
        return None
    # Never read a non-200 reply as a valid payment or a settled one.
    accepted = reply.is_valid if isinstance(reply, VerifyResponse) else reply.success
    return None if accepted else reply


# A settle call whose outcome the facilitator never confirmed: it timed out, the connection was
# lost, it answered with a server error that holds no settlement result, or it answered with
# a success status but a body that isn't a valid settlement result. It may have broadcast
# the transfer first, so this is not a refusal: the client gets 402 with this
# reason in PAYMENT-RESPONSE and the details to check on chain, and the ledger keeps it as
# `unknown` (SPEC §3, §5, §6). It is not retried: a second settle can't charge twice (the
# nonce is single-use), but it can't prove the first landed either (DECISIONS.md row 10).
SETTLEMENT_UNCONFIRMED = "settlement_unconfirmed"
UNCONFIRMED_MESSAGE = (
    "The facilitator did not confirm the settlement, so the payment may or may not have settled. "
    "It can still settle until validBefore. Check authorizationState(payer, nonce) on the USDC "
    "contract, or the payer's USDC transfers, before paying again."
)


def _unconfirmed(error: Exception) -> bool:
    """Whether a settle call failed in a way that leaves its outcome unknown."""
    if isinstance(error, httpx.TransportError) or isinstance(error.__cause__, httpx.TransportError):
        return True  # no answer: a timeout or a lost connection, also while the body was read
    status = re.match(r"Facilitator settle failed \((\d{3})\)", str(error))
    return bool(status) and int(status[1]) >= 500  # a server error that isn't a settlement result


@dataclass(frozen=True)
class Authorization:
    """What a buyer needs to check a payment on chain: EIP-3009's `from`, `nonce` and `validBefore`."""

    payer: str
    nonce: str
    valid_before: int

    @classmethod
    def of(cls, payload: PaymentPayload) -> "Authorization | None":
        authorization = payload.payload.get("authorization") if isinstance(payload.payload, dict) else None
        try:
            return cls(str(authorization["from"]), str(authorization["nonce"]), int(authorization["validBefore"]))
        except (KeyError, TypeError, ValueError):
            return None

    @classmethod
    def from_header(cls, header: str | None) -> "Authorization | None":
        """The authorization in a PAYMENT-SIGNATURE header, or None when there is none to read."""
        if not header:
            return None
        try:
            payload = decode_payment_signature_header(header)
        except (TypeError, ValueError):  # bad base64, JSON or shape: pydantic's errors are ValueErrors
            return None
        return cls.of(payload) if isinstance(payload, PaymentPayload) else None

    def details(self) -> dict:
        expires = datetime.fromtimestamp(self.valid_before, UTC).isoformat().replace("+00:00", "Z")
        return {"payer": self.payer, "nonce": self.nonce, "valid_before": self.valid_before, "expires_at": expires}


class Facilitator(HTTPFacilitatorClient):
    async def verify(self, payload, requirements):
        try:
            return await super().verify(payload, requirements)
        except FacilitatorResponseError as error:
            _note_invalid_reply(error)
            raise
        except ValueError as error:
            if refusal := _refusal(error, "verify", VerifyResponse):
                return refusal
            raise

    async def settle(self, payload, requirements):
        try:
            result = await super().settle(payload, requirements)
        except FacilitatorResponseError as error:
            # An invalid body after the facilitator took the settle call: unconfirmed, not a 502.
            result = _unconfirmed_settlement(error, payload, requirements)
        except ValueError as error:
            if not (result := _refusal(error, "settle", SettleResponse)):
                if not _unconfirmed(error):
                    raise
                result = _unconfirmed_settlement(error, payload, requirements)
        except httpx.TransportError as error:
            result = _unconfirmed_settlement(error, payload, requirements)
        _note_pending_settlement(result)
        return result


def _unconfirmed_settlement(error: Exception, payload, requirements) -> SettleResponse:
    # The exception's text stays in the server's log; the client gets a fixed reason and message.
    logger.warning("settlement unconfirmed: %s: %s", type(error.__cause__ or error).__name__, error)
    authorization = Authorization.of(payload) if isinstance(payload, PaymentPayload) else None
    return SettleResponse(
        success=False,
        error_reason=SETTLEMENT_UNCONFIRMED,
        error_message=UNCONFIRMED_MESSAGE,
        payer=authorization.payer if authorization else None,
        transaction="",
        network=requirements.network,
    )


def _note_invalid_reply(error: FacilitatorResponseError) -> None:
    replies = _invalid_facilitator_replies.get()
    if replies is not None:
        replies.append(str(error))


def _note_pending_settlement(result: SettleResponse) -> None:
    if not result.success and result.error_reason == ERR_SETTLEMENT_PENDING and result.transaction:
        pending = _pending_settlements.get()
        if pending is not None:
            pending.append(result)


def refuse_shared_terms(routes: dict[str, RouteConfig], amounts: dict[str, int]) -> None:
    """Refuse two paid routes whose payments would be signed on identical terms (review F2).

    An EIP-3009 authorization names only who pays whom, how much and when. It names no route, and
    the SDK matches a payment to a route on these terms alone, so a payment signed for one such
    route would be accepted and settled on the other.
    """
    seen: dict[tuple, str] = {}
    for name, config in routes.items():
        for option in config.accepts if isinstance(config.accepts, list) else [config.accepts]:
            terms = (option.scheme, option.network, USDC.lower(), amounts[name], str(option.pay_to).lower())
            if terms in seen:
                raise ValueError(
                    f"{seen[terms]} and {name} would be paid on identical signed terms ({option.scheme}, "
                    f"{option.network}, USDC, {amounts[name]} atomic, the same pay_to), so a payment signed for "
                    "one could buy the other: give each paid route its own price"
                )
            seen[terms] = name


def atomic_usdc(price_usd: Decimal) -> int:
    amount = price_usd * 10**6
    if amount <= 0 or amount != amount.to_integral_value():
        raise ValueError(f"price ${price_usd} is not a positive whole number of atomic USDC")
    return int(amount)


class NoPricesMatch(Exception):
    """GET /v1/token-prices matched no row: answered 404, so nothing settles (review F3)."""

    def __init__(self, query: TokenPricesQuery, snapshot_date: str) -> None:
        super().__init__("no prices match these filters")
        self.query = query
        self.snapshot_date = snapshot_date


# ---------- /v1/meta ----------


class PaidRoute(BaseModel):
    method: Literal["GET", "POST"]
    path: str
    price_usd: str
    amount: str
    available: bool
    description: str


class Meta(BaseModel):
    service: str
    api_version: Literal["v1"]
    network: str
    asset: str
    pay_to: str
    facilitator_url: str
    routes: list[PaidRoute]
    snapshot_date: str | None
    price_book_version: str | None
    estimate_models: list[str]
    profile_id: str | None
    usage_profiles: dict[str, str] | None
    evidence_version: str | None


# ---------- /openapi.json ----------


def served_contract(unavailable: set[str]) -> dict:
    """openapi.yaml as /openapi.json serves it, so /docs shows the contract's own descriptions and examples.

    Routes in `unavailable` ("POST /v1/estimate") are left out, with the components only they
    use. `servers` is dropped, so /docs sends its requests to the host it was loaded from.
    """
    contract = yaml.safe_load(CONTRACT.read_text())
    contract.pop("servers", None)
    for route in unavailable:
        method, path = route.split(" ", 1)
        del contract["paths"][path][method.lower()]
        if not contract["paths"][path]:
            del contract["paths"][path]
    used = _references(contract["paths"], contract["components"], set())
    contract["components"] = {
        kind: {
            name: component
            for name, component in entries.items()
            if kind == "securitySchemes" or f"#/components/{kind}/{name}" in used
        }
        for kind, entries in contract["components"].items()
    }
    return contract


def _references(node: object, components: dict, found: set[str]) -> set[str]:
    """Every `#/components/...` reference reachable from `node`, following references into components."""
    if isinstance(node, dict):
        ref = node.get("$ref")
        if isinstance(ref, str) and ref not in found:
            found.add(ref)
            _, _, kind, name = ref.split("/")
            _references(components[kind][name], components, found)
        for value in node.values():
            _references(value, components, found)
    elif isinstance(node, list):
        for value in node:
            _references(value, components, found)
    return found


# ---------- app ----------


def validation_problems(error: ValidationError) -> list[dict]:
    """A request model's errors as FastAPI's 422 lists them, under `body`, with a clearer message where one is set."""
    problems = []
    for problem in json.loads(error.json(include_url=False)):
        loc = ("body", *problem["loc"])
        if problem["type"] == "missing" and loc in MISSING_MESSAGES:
            problem = problem | {"msg": MISSING_MESSAGES[loc]}
        problems.append(problem | {"loc": loc})
    return problems


def create_app(settings: Settings | None = None, estimate: EstimateService | None = None) -> FastAPI:
    """The app. `estimate` is what POST /v1/estimate and /v1/value call: the stub in tests and local runs (see below)."""
    settings = settings or Settings.from_env()
    # The payer key belongs only to the client's environment (SPEC §6). Checked after
    # from_env, which also loads .env.
    # Any name containing PRIVATE_KEY counts. The name is reported, never the value.
    for name in sorted(os.environ):
        if "PRIVATE_KEY" in name.upper():
            raise ValueError(f"{name} is set: the server must never hold a private key, remove it from its environment")
    snapshots = SnapshotStore(settings.snapshot_dir)
    ledger = SalesLedger(settings.ledger_path)
    guide = Guide.load(GUIDE)
    buy_page = BuyPage.load()
    amounts = {
        TOKEN_PRICES: atomic_usdc(settings.price_token_prices_usd),
        ESTIMATE: atomic_usdc(settings.price_estimate_usd),
        VALUE: atomic_usdc(settings.price_value_usd),
    }
    # The seam where the internal estimate API goes in. Without ESTIMATE_URL and a service
    # passed in, /v1/estimate and /v1/value answer 503 and nothing settles.
    if estimate is None and settings.estimate_url:
        estimate = InternalEstimateService(settings.estimate_url, settings.estimate_token)

    # The SDK strips trailing slashes when it matches a paid route, so FastAPI must not
    # answer "/v1/token-prices/" with a 307: that is below 400 and would be charged.
    app = FastAPI(title=SERVICE_NAME, version="0.2.0", redirect_slashes=False)

    # ----- x402: verify, run the handler, settle only if it returned < 400 -----
    auth = None
    if is_cdp(settings.facilitator_url):
        if not (settings.cdp_api_key_id and settings.cdp_api_key_secret):
            raise ValueError("FACILITATOR_URL is the CDP facilitator: set CDP_API_KEY_ID and CDP_API_KEY_SECRET")
        auth = CdpAuth(settings.facilitator_url, settings.cdp_api_key_id, settings.cdp_api_key_secret)
    facilitator = Facilitator(FacilitatorConfig(url=settings.facilitator_url, auth_provider=auth))
    server = x402ResourceServer(facilitator)
    server.register(NETWORK, ExactEvmServerScheme())

    def record_settlement(ctx: SettleResultContext) -> None:
        # Never raise: the payment has already moved, and an error here would turn the
        # client's 200 into a 402.
        try:
            request = ctx.transport_context.request
            headers = {k.lower(): v for k, v in (ctx.transport_context.response_headers or {}).items()}
            ledger.record(
                route=f"{request.method} {request.path}",
                amount=int(ctx.result.amount or ctx.requirements.amount),
                network=ctx.result.network,
                payer=ctx.result.payer,
                tx_hash=ctx.result.transaction,
                status="settled",
                snapshot_date=headers.get(SNAPSHOT_DATE_HEADER.lower()),
                price_book_version=headers.get(PRICE_BOOK_VERSION_HEADER.lower()),
            )
        except Exception:
            logger.exception("sales ledger: settled payment %s not recorded", ctx.result.transaction)

    server.on_after_settle(record_settlement)

    def settlement_failed_body(context: HTTPRequestContext, failure: ProcessSettleResult) -> HTTPResponseBody | None:
        # Every other settlement failure keeps the SDK's empty body. An unconfirmed one carries
        # what the buyer needs to check it on chain, from the payment the buyer signed.
        if failure.error_reason != SETTLEMENT_UNCONFIRMED:
            return None
        authorization = Authorization.from_header(context.payment_header)
        body = {
            "error": "Settlement unconfirmed: the payment may have settled. Check it on chain before paying again.",
            "reason": SETTLEMENT_UNCONFIRMED,
            **(authorization.details() if authorization else {}),
            "network": NETWORK,
            "asset": USDC,
            "pay_to": settings.pay_to,
        }
        return HTTPResponseBody(content_type="application/json", body=body)

    routes = {
        TOKEN_PRICES: RouteConfig(
            accepts=[
                PaymentOption(
                    scheme="exact",
                    pay_to=settings.pay_to,
                    price=f"${settings.price_token_prices_usd}",
                    network=NETWORK,
                ),
            ],
            mime_type="application/json",
            description="Snapshot of LLM list prices in USD per 1M tokens",
            service_name=SERVICE_NAME,
            tags=TAGS,
            settlement_failed_response_body=settlement_failed_body,
        ),
        ESTIMATE: RouteConfig(
            accepts=[
                PaymentOption(
                    scheme="exact",
                    pay_to=settings.pay_to,
                    price=f"${settings.price_estimate_usd}",
                    network=NETWORK,
                ),
            ],
            mime_type="application/json",
            description=ESTIMATE_DESCRIPTION,
            service_name=SERVICE_NAME,
            tags=TAGS,
            settlement_failed_response_body=settlement_failed_body,
        ),
        VALUE: RouteConfig(
            accepts=[
                PaymentOption(
                    scheme="exact",
                    pay_to=settings.pay_to,
                    price=f"${settings.price_value_usd}",
                    network=NETWORK,
                ),
            ],
            mime_type="application/json",
            description=VALUE_DESCRIPTION,
            service_name=SERVICE_NAME,
            tags=TAGS,
            settlement_failed_response_body=settlement_failed_body,
        ),
    }
    refuse_shared_terms(routes, amounts)
    app.add_middleware(PaymentMiddlewareASGI, routes=routes, server=server)

    # Added after the payment middleware, so they wrap it and see its final response.
    @app.middleware("http")
    async def invalid_facilitator_reply(request: Request, call_next):
        replies: list[str] = []
        token = _invalid_facilitator_replies.set(replies)
        try:
            response = await call_next(request)
        finally:
            _invalid_facilitator_replies.reset(token)
        if replies and response.status_code == 402:
            return JSONResponse(status_code=502, content={"error": replies[-1]})
        return response

    @app.middleware("http")
    async def record_failed_settlement(request: Request, call_next):
        # A settlement that broadcast a transaction but didn't settle (still pending, or
        # reverted on chain) reaches the client as 402 + PAYMENT-RESPONSE (success: false)
        # with the hash. No hook carries that hash, so it is read here and kept for checking
        # on chain. A `settlement_pending` result whose retry failed differently is kept too,
        # as `pending`: the client never sees its hash, and the transfer may still land.
        # An unconfirmed settlement has no hash at all, so it is kept as `unknown` with the
        # signed payment's payer and nonce, unless a hash of this payment is already kept.
        pending: list[SettleResponse] = []
        token = _pending_settlements.set(pending)
        try:
            response = await call_next(request)
        finally:
            _pending_settlements.reset(token)
        if response.status_code < 400:
            return response  # served, so settled: the after-settle hook records it
        route = f"{request.method} {request.url.path}"
        failures: list[SettleResponse] = []
        header = response.headers.get("payment-response")
        if response.status_code == 402 and header:
            try:
                failures.append(decode_payment_response_header(header))
            except Exception:
                logger.exception("sales ledger: PAYMENT-RESPONSE on %s not read", route)
        # The final result first, so a hash it shares with a pending one is recorded once,
        # with its final status.
        recorded: set[str] = set()
        for failure in failures + pending:
            if failure.success or not failure.transaction or failure.transaction in recorded:
                continue
            recorded.add(failure.transaction)
            try:
                ledger.record(
                    route=route,
                    amount=int(failure.amount or amounts[route]),
                    network=failure.network,
                    payer=failure.payer,
                    tx_hash=failure.transaction,
                    status="pending" if failure.error_reason == ERR_SETTLEMENT_PENDING else "failed",
                )
            except Exception:
                logger.exception("sales ledger: failed settlement on %s not recorded", route)
        if not recorded and any(f.error_reason == SETTLEMENT_UNCONFIRMED for f in failures):
            authorization = Authorization.from_header(request.headers.get("payment-signature"))
            try:
                if authorization is None:
                    raise ValueError("no EIP-3009 authorization in PAYMENT-SIGNATURE")
                ledger.record(
                    route=route,
                    amount=amounts[route],
                    network=failures[0].network,
                    payer=authorization.payer,
                    tx_hash=None,
                    status="unknown",
                    nonce=authorization.nonce,
                    valid_before=authorization.valid_before,
                )
            except Exception:
                logger.exception("sales ledger: unconfirmed settlement on %s not recorded", route)
        return response

    paid_routes = [
        PaidRoute(
            method="GET",
            path="/v1/token-prices",
            price_usd=str(settings.price_token_prices_usd),
            amount=str(amounts[TOKEN_PRICES]),
            available=True,
            description="Snapshot of LLM list prices in USD per 1M tokens",
        ),
        PaidRoute(
            method="POST",
            path="/v1/estimate",
            price_usd=str(settings.price_estimate_usd),
            amount=str(amounts[ESTIMATE]),
            available=ESTIMATE_AVAILABLE,
            description=ESTIMATE_DESCRIPTION,
        ),
        PaidRoute(
            method="POST",
            path="/v1/value",
            price_usd=str(settings.price_value_usd),
            amount=str(amounts[VALUE]),
            available=True,
            description=VALUE_DESCRIPTION,
        ),
    ]
    contract = served_contract({f"{route.method} {route.path}" for route in paid_routes if not route.available})
    app.openapi = lambda: contract

    @app.exception_handler(SnapshotUnavailable)
    async def snapshot_unavailable(request: Request, exc: SnapshotUnavailable) -> JSONResponse:
        return JSONResponse(status_code=503, content={"error": "No token-price snapshot is available"})

    @app.exception_handler(NoPricesMatch)
    async def no_prices_match(request: Request, exc: NoPricesMatch) -> JSONResponse:
        return JSONResponse(
            status_code=404,
            content={
                "error": "No prices match these filters",
                "filters": exc.query.model_dump(),
                "snapshot_date": exc.snapshot_date,
            },
            headers={SNAPSHOT_DATE_HEADER: exc.snapshot_date},
        )

    @app.exception_handler(EstimateServiceError)
    async def estimate_service_error(request: Request, exc: EstimateServiceError) -> JSONResponse:
        return JSONResponse(status_code=exc.status, content={"error": str(exc)})

    @app.exception_handler(EstimateRejected)
    async def estimate_rejected(request: Request, exc: EstimateRejected) -> JSONResponse:
        return JSONResponse(status_code=422, content=exc.body)

    @app.exception_handler(Exception)
    async def server_error(request: Request, exc: Exception) -> JSONResponse:
        # SPEC §5's body; the error itself is still logged by the server.
        return JSONResponse(status_code=500, content={"error": "Internal Server Error"})

    # ----- free routes -----

    @app.get("/health", tags=["free"], operation_id="getHealth", summary="Liveness check")
    def health() -> dict[str, str]:
        return {"status": "ok"}

    # The agent guide. Documentation, like /docs, so it stays out of the contract.
    @app.get("/", include_in_schema=False)
    def home() -> RedirectResponse:
        return RedirectResponse("/guide")

    @app.get("/guide", include_in_schema=False)
    def guide_page() -> HTMLResponse:
        return HTMLResponse(guide.html, headers={"Content-Security-Policy": CONTENT_SECURITY_POLICY})

    @app.get("/guide.md", include_in_schema=False)
    def guide_markdown() -> Response:
        return Response(guide.markdown, media_type="text/markdown; charset=utf-8")

    # The buyer's page: a person pays from a browser wallet, through the same paid routes (app/buy.py).
    @app.get("/buy", include_in_schema=False)
    def buy() -> HTMLResponse:
        return HTMLResponse(buy_page.html, headers={"Content-Security-Policy": BUY_CONTENT_SECURITY_POLICY})

    @app.get("/buy.js", include_in_schema=False)
    def buy_script() -> Response:
        return Response(
            buy_page.script, media_type="text/javascript; charset=utf-8", headers={"Cache-Control": "no-cache"}
        )

    @app.get("/buy/models.json", include_in_schema=False)
    def buy_model_hints(query: Annotated[TokenPricesQuery, Query()], response: Response) -> ModelHints:
        response.headers["Cache-Control"] = "no-cache"
        return model_hints(snapshots.current(), query)

    @app.get(
        "/v1/meta",
        tags=["free"],
        operation_id="getMeta",
        summary="What the paid routes cost and which data versions they serve",
    )
    async def meta() -> Meta:
        try:
            snapshot_date = snapshots.current().snapshot_date.isoformat()
        except SnapshotUnavailable:
            snapshot_date = None
        try:
            estimate_meta = await estimate.meta() if estimate else None
        except EstimateServiceError:
            estimate_meta = None
        return Meta(
            service=SERVICE_NAME,
            api_version="v1",
            network=NETWORK,
            asset=USDC,
            pay_to=settings.pay_to,
            facilitator_url=settings.facilitator_url,
            routes=paid_routes,
            snapshot_date=snapshot_date,
            price_book_version=estimate_meta.price_book_version if estimate_meta else None,
            estimate_models=estimate_meta.models if estimate_meta else [],
            profile_id=estimate_meta.profile_id if estimate_meta else None,
            usage_profiles=estimate_meta.usage_profiles if estimate_meta else None,
            evidence_version=estimate_meta.evidence_version if estimate_meta else None,
        )

    # ----- paid routes -----

    @app.get(
        "/v1/token-prices",
        tags=["paid"],
        operation_id="getTokenPrices",
        summary="Snapshot of LLM list prices in USD per 1M tokens",
    )
    def token_prices(query: Annotated[TokenPricesQuery, Query()], response: Response) -> TokenPriceSnapshot:
        snapshot = snapshots.current()
        response.headers[SNAPSHOT_DATE_HEADER] = snapshot.snapshot_date.isoformat()
        selected = select(snapshot, query)
        if selected.count == 0:
            # An empty report isn't sold (review F3): any status of 400 or above settles nothing.
            raise NoPricesMatch(query, snapshot.snapshot_date.isoformat())
        return selected

    async def forward[R: (EstimateResponse, ValueResponse)](
        request: Request,
        response: Response,
        request_model: type[BaseModel],
        call: str,
        result_model: type[R],
        what: str,
    ) -> R:
        """Validate the body, send it unchanged to the estimate service's `call`, and serve its reply.

        Validated here rather than by FastAPI, so the model ids /v1/meta lists are checked with
        the rest and a 422 lists every problem at once.
        """
        if estimate is None:
            raise EstimateServiceError(503, "The estimate service is not configured")
        body = await request.body()
        try:
            request_model.model_validate_json(body, context={"models": set((await estimate.meta()).models)})
        except ValidationError as error:
            raise RequestValidationError(validation_problems(error)) from None
        reply = await getattr(estimate, call)(json.loads(body))
        try:
            result = result_model.model_validate(
                reply | {"api_version": "v1", "generated_at": datetime.now(UTC).replace(microsecond=0)}
            )
        except ValidationError as error:
            raise EstimateServiceError(502, f"The estimate service returned an invalid {what}") from error
        response.headers[PRICE_BOOK_VERSION_HEADER] = result.price_book_version
        return result

    @app.post(
        "/v1/estimate",
        tags=["paid"],
        operation_id="createEstimate",
        summary=ESTIMATE_DESCRIPTION,
        include_in_schema=ESTIMATE_AVAILABLE,
        # The service leaves out the seat fields of the `api` cost; so does the response.
        response_model_exclude_unset=True,
    )
    async def create_estimate(request: Request, response: Response) -> EstimateResponse:
        return await forward(request, response, EstimateRequest, "estimate", EstimateResponse, "estimate")

    @app.post(
        "/v1/value",
        tags=["paid"],
        operation_id="createValue",
        summary=VALUE_DESCRIPTION,
        # Fields the service leaves out (extra usage off Team, a custom scenario not asked for) stay out.
        response_model_exclude_unset=True,
    )
    async def create_value(request: Request, response: Response) -> ValueResponse:
        return await forward(request, response, ValueRequest, "value", ValueResponse, "value result")

    return app


if __name__ == "__main__":
    import uvicorn

    logging.basicConfig(level=logging.INFO)
    settings = Settings.from_env()
    # A local run answers /v1/estimate from the stub until ESTIMATE_URL points at the internal estimate API.
    stub = None if settings.estimate_url else StubEstimateService()
    uvicorn.run(create_app(settings, estimate=stub), host="127.0.0.1", port=4021)
