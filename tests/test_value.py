"""POST /v1/value through x402: what is charged, what is validated, and what the sales ledger keeps.

SPEC §4.4 (request and response), §5 (errors) and §6 (the internal estimate API, sales ledger). Most
tests run on the stub, as `client` builds the app; the last part runs the internal estimate API's
client against a fake of that API. Developer costs here are illustrative figures, not anyone's rates.
"""

import json
from collections.abc import Iterator
from datetime import datetime

import httpx
import pytest
import respx
from fastapi.testclient import TestClient

from x402.http.utils import decode_payment_response_header

from app.estimate import EstimateServiceError
from app.main import create_app
from fakes import (
    FIXTURE_VALUE,
    NETWORK,
    PAY_TO,
    PAYER,
    SETTLED,
    TX_HASH,
    USDC,
    FakeFacilitator,
    payment_header,
    payment_required,
)

VALUE = "POST /v1/value"
SAMPLES = {k: v for k, v in json.loads((FIXTURE_VALUE / "samples.json").read_text()).items() if k != "_comment"}
ANSWERS = json.loads((FIXTURE_VALUE / "expected.json").read_text())
VENDOR_ANSWERS = json.loads((FIXTURE_VALUE / "expected_vendor_figure.json").read_text())
PRICE_BOOK_VERSION = "anthropic-2026-11-16"
EVIDENCE_VERSION = "public-2026-11-12"
NO_DEVELOPER_COST = (
    "Field required: what one developer costs you per month, fully loaded, in USD. "
    "It is your own figure, and there is no default"
)

INTERNAL_URL = "http://estimate.internal"
TOKEN = "placeholder-token"  # not a credential
INTERNAL_META = {
    "price_book_version": PRICE_BOOK_VERSION,
    "models": ["claude-haiku-5-5", "claude-opus-5-5", "claude-sonnet-5-5"],
    "profile_id": "illustrative-v1",
    "profile_kind": "illustrative",
    "seat_prices_verified_on": "2026-10-27",
    "evidence_version": EVIDENCE_VERSION,
}


@pytest.fixture
def calls(estimate, monkeypatch: pytest.MonkeyPatch) -> list[dict]:
    """Each body the stub was asked to value."""
    calls = []
    answer = estimate.value

    async def spy(body):
        calls.append(body)
        return await answer(body)

    monkeypatch.setattr(estimate, "value", spy)
    return calls


def buy(client: TestClient, body: object = None, content: bytes | None = None) -> httpx.Response:
    """A paid POST /v1/value with a JSON `body`, or raw JSON `content`."""
    headers = payment_header(client, VALUE)
    if content is not None:
        return client.post("/v1/value", content=content, headers=headers | {"Content-Type": "application/json"})
    return client.post("/v1/value", json=body, headers=headers)


def without_generated_at(response: httpx.Response) -> dict:
    body = response.json()
    datetime.fromisoformat(body.pop("generated_at"))
    return body


def assert_nothing_settled(response: httpx.Response, facilitator: FakeFacilitator, ledger) -> None:
    assert not facilitator.settle.called
    assert "payment-response" not in response.headers
    assert ledger() == []


# ---------- price: $0.06, and only on a 200 ----------


def test_unpaid_value_is_402_for_60000(client, facilitator, calls, ledger):
    """§2 a value result costs $0.06 (not the estimate's $0.05, review F2), §3 "No payment, no work"."""
    response = client.post("/v1/value", json=SAMPLES["default"])

    assert response.status_code == 402
    (accepted,) = payment_required(response).accepts
    assert (accepted.scheme, accepted.network, accepted.asset) == ("exact", NETWORK, USDC)
    assert (accepted.amount, accepted.pay_to) == ("60000", PAY_TO)
    assert payment_required(response).resource.url.endswith("/v1/value")
    assert calls == []
    assert not facilitator.verify.called
    assert ledger() == []


def test_paid_value_settles_60000_on_a_200(client, facilitator, ledger):
    """§2, §6: one ledger row for the value route, with the price-book version from the header."""
    facilitator.settle.respond(json=SETTLED | {"amount": "60000"})

    response = buy(client, SAMPLES["default"])

    assert response.status_code == 200
    assert response.headers["Price-Book-Version"] == PRICE_BOOK_VERSION
    settled = decode_payment_response_header(response.headers["payment-response"])
    assert (settled.success, settled.transaction) == (True, TX_HASH)
    sent = json.loads(facilitator.settle.calls.last.request.content)["paymentRequirements"]
    assert (sent["amount"], sent["payTo"], sent["network"], sent["asset"]) == ("60000", PAY_TO, NETWORK, USDC)
    (row,) = ledger()
    del row["id"], row["ts"]
    assert row == {
        "route": VALUE,
        "amount": 60000,
        "network": NETWORK,
        "payer": PAYER,
        "tx_hash": TX_HASH,
        "snapshot_date": None,
        "price_book_version": PRICE_BOOK_VERSION,
        "status": "settled",
        "nonce": None,
        "valid_before": None,
    }


def test_value_price_comes_from_its_own_setting(monkeypatch, facilitator):
    """§6 PRICE_VALUE_USD sets the value route's price, apart from the estimate's."""
    from app.estimate import StubEstimateService

    monkeypatch.setenv("PRICE_VALUE_USD", "0.07")
    with TestClient(create_app(estimate=StubEstimateService())) as client:
        (accepted,) = payment_required(client.post("/v1/value", json=SAMPLES["default"])).accepts
        (estimate_offer,) = payment_required(client.post("/v1/estimate", json={})).accepts
        routes = {r["path"]: r for r in client.get("/v1/meta").json()["routes"]}

    assert (accepted.amount, estimate_offer.amount) == ("70000", "50000")
    assert (routes["/v1/value"]["price_usd"], routes["/v1/value"]["amount"]) == ("0.07", "70000")


# ---------- the answer: the service's, plus version and timestamp ----------


@pytest.mark.parametrize("name", list(SAMPLES))
def test_fixed_samples_get_the_service_answer_plus_version_and_timestamp(client, calls, name):
    """§4.4: the body goes to the service unchanged; the API adds only `api_version` and `generated_at`."""
    response = buy(client, SAMPLES[name])

    assert response.status_code == 200
    assert calls == [SAMPLES[name]]
    assert without_generated_at(response) == ANSWERS[name] | {"api_version": "v1"}


@pytest.mark.parametrize("name", list(SAMPLES))
def test_vendor_figure_gets_the_answer_on_that_profile(client, calls, name):
    """§4.4 takes `usage_profile` as /v1/estimate does: AI is priced on the vendor-figure profile, named with its source."""
    body = SAMPLES[name] | {"usage_profile": "vendor_figure"}
    response = buy(client, body)

    assert response.status_code == 200
    assert calls == [body]
    result = without_generated_at(response)
    assert result == VENDOR_ANSWERS[name] | {"api_version": "v1"}
    assert result["inputs"]["usage_profile"] == "vendor_figure"
    used = result["assumptions"]["usage_profile"]
    assert (used["kind"], used["source"]["page_date"]) == ("vendor_figure", None)
    assert "https://code.claude.com/docs/en/costs" in result["assumptions"]["cost_notes"][0]


def test_same_body_twice_gives_the_same_result(client):
    """Deterministic: the same output apart from `generated_at`."""
    first, second = buy(client, SAMPLES["share_speedup"]), buy(client, SAMPLES["share_speedup"])

    assert (first.status_code, second.status_code) == (200, 200)
    assert without_generated_at(first) == without_generated_at(second)


def test_x1_the_baseline_is_team_size_times_cost_times_months(client):
    """X1: team size × developer cost × months, over 12 weeks by default, in USD, with the cost marked as the caller's own."""
    result = buy(client, SAMPLES["default"]).json()

    assert result["inputs"]["duration_weeks"] == 12
    assert result["period"]["weeks"] == 12
    months = 12 * 12 / 52
    assert result["baseline"]["developer_cost_usd"] == pytest.approx(5 * 8_000 * months, abs=0.01)
    assert "Developer cost is the client's own figure." in " ".join(result["assumptions"]["notes"])


def test_x2_cost_with_ai_by_billing_model_level_and_break_even(client):
    """X2: developers, AI cost and total under each billing model; low, mid and high; break-even; versions; Team flagged."""
    result = buy(client, SAMPLES["default"]).json()

    assert set(result["scenarios"]) == {"low", "mid", "high"}
    for scenario in result["scenarios"].values():
        costs = scenario["by_billing_model"]
        assert set(costs) == {"api", "team", "enterprise"}
        assert costs["team"]["extra_usage"] == "not_estimated"
        assert "extra_usage" not in costs["api"] and "extra_usage" not in costs["enterprise"]
        for cost in costs.values():
            assert cost["total_usd"] == pytest.approx(cost["developer_cost_usd"] + cost["ai_cost_usd"], abs=0.02)
    assert result["headline"]["sentence"].startswith("AI pays for itself if each developer delivers at least")
    assert result["break_even"]["team"]["multiplier"] == result["headline"]["break_even_multiplier"]
    assert (result["evidence_tier"], result["evidence_version"], result["price_book_version"]) == (
        "public",
        EVIDENCE_VERSION,
        PRICE_BOOK_VERSION,
    )


def test_x3_custom_multipliers_are_labelled_custom(client):
    """Custom multipliers, a team ratio or share and speed-up, give a custom scenario labelled as the caller's."""
    ratio, parts = buy(client, SAMPLES["custom_value"]).json(), buy(client, SAMPLES["share_speedup"]).json()

    for result in (ratio, parts):
        assert (result["selected"], result["evidence_tier"]) == ("custom", "custom")
        assert set(result["scenarios"]) == {"low", "mid", "high", "custom"}
        assert result["scenarios"]["custom"]["multiplier"]["label"].startswith("Custom: the caller's own figure")
    assert ratio["scenarios"]["custom"]["multiplier"]["value"] == 2.0
    assert ratio["headline"]["developers"] == 6  # 12 developers against 6
    assert parts["scenarios"]["custom"]["multiplier"]["from_parts"] == {"share": 0.4, "speedup": 3}


# ---------- an invalid body is a free 422 ----------

VALID = {"team_size": 6, "developer_cost_usd_per_month": 10_000}


@pytest.mark.parametrize(
    ("body", "loc"),
    [
        ({"team_size": 6}, ["body", "developer_cost_usd_per_month"]),
        ({"developer_cost_usd_per_month": 10_000}, ["body", "team_size"]),
        (VALID | {"developer_cost_usd_per_month": 0}, ["body", "developer_cost_usd_per_month"]),
        (VALID | {"developer_cost_usd_per_month": -1}, ["body", "developer_cost_usd_per_month"]),
        (VALID | {"developer_cost_usd_per_month": 1_000_001}, ["body", "developer_cost_usd_per_month"]),
        (VALID | {"developer_cost_usd_per_month": "10000"}, ["body", "developer_cost_usd_per_month"]),
        (VALID | {"developer_cost_usd_per_month": None}, ["body", "developer_cost_usd_per_month"]),
        (VALID | {"duration_weeks": 0}, ["body", "duration_weeks"]),
        (VALID | {"duration_weeks": None}, ["body", "duration_weeks"]),
        (VALID | {"mode": "fewer"}, ["body", "mode"]),
        (VALID | {"usage_intensity": 0.4}, ["body", "usage_intensity"]),
        (VALID | {"usage_intensity": 5.1}, ["body", "usage_intensity"]),
        (VALID | {"usage_intensity": None}, ["body", "usage_intensity"]),
        (VALID | {"ramp_up_weeks": 27}, ["body", "ramp_up_weeks"]),
        (VALID | {"ramp_up_weeks": 1.5}, ["body", "ramp_up_weeks"]),
        (VALID | {"multiplier": {"source": "espeo"}}, ["body", "multiplier", "source"]),
        (VALID | {"multiplier": {"level": "max"}}, ["body", "multiplier", "level"]),
        (VALID | {"multiplier": {"value": 2}}, ["body", "multiplier"]),
        (VALID | {"multiplier": {"source": "custom"}}, ["body", "multiplier"]),
        (VALID | {"multiplier": {"source": "custom", "level": "mid", "value": 2}}, ["body", "multiplier"]),
        (VALID | {"multiplier": {"source": "custom", "value": 2, "share": 0.5, "speedup": 2}}, ["body", "multiplier"]),
        (VALID | {"multiplier": {"source": "custom", "share": 0.5}}, ["body", "multiplier"]),
        (VALID | {"multiplier": {"source": "custom", "value": 0.9}}, ["body", "multiplier", "value"]),
        (VALID | {"multiplier": {"source": "custom", "value": 5.5}}, ["body", "multiplier", "value"]),
        (VALID | {"multiplier": {"source": "custom", "share": 0, "speedup": 2}}, ["body", "multiplier", "share"]),
        (VALID | {"multiplier": {"source": "custom", "share": 0.5, "speedup": 0.5}}, ["body", "multiplier", "speedup"]),
        (VALID | {"multiplier": {"source": "custom", "share": 0.9, "speedup": 100}}, ["body", "multiplier"]),
        (VALID | {"multiplier": {"source": "public", "factor": 2}}, ["body", "multiplier", "factor"]),
        (VALID | {"multiplier": None}, ["body", "multiplier"]),
        (VALID | {"discount": 0.1}, ["body", "discount"]),
        (VALID | {"model_mix": {"gpt-5": 1}}, ["body", "model_mix"]),
        (VALID | {"usage_profile": "typical"}, ["body", "usage_profile"]),
        ([VALID], ["body"]),
    ],
    ids=[
        "no-developer-cost", "no-team-size", "cost-0", "cost-negative", "cost-above-ceiling", "cost-string",
        "cost-null", "weeks-0", "weeks-null", "mode-unknown", "intensity-below", "intensity-above",
        "intensity-null", "ramp-up-27", "ramp-up-float", "source-unknown", "level-unknown",
        "public-with-value", "custom-without-value", "custom-with-level", "value-and-parts", "share-alone",
        "value-below-1", "value-above-5", "share-0", "speedup-below-1", "parts-above-5", "multiplier-unknown-field",
        "multiplier-null", "unknown-field", "model-unknown", "usage-profile-unknown", "array",
    ],
)  # fmt: skip
def test_invalid_body_is_422_and_settles_nothing(client, facilitator, calls, ledger, body, loc):
    """§4.4 request rules and "Unknown fields are rejected", §5 422: free, and the service is never called."""
    response = buy(client, body)

    assert response.status_code == 422
    assert [problem["loc"] for problem in response.json()["detail"]] == [loc]
    assert {"loc", "msg", "type"} <= response.json()["detail"][0].keys()
    assert calls == []
    assert_nothing_settled(response, facilitator, ledger)


def test_x1_without_a_developer_cost_the_message_says_why(client):
    """X1: no default rate, and the message says what to send."""
    (problem,) = buy(client, {"team_size": 6}).json()["detail"]

    assert (problem["type"], problem["msg"]) == ("missing", NO_DEVELOPER_COST)


def test_invalid_body_lists_every_problem_at_once(client):
    """§4.4 "An invalid body returns 422, listing every problem at once"."""
    body = {"team_size": 0, "duration_weeks": 105, "mode": "fewer", "usage_intensity": 9, "model_mix": {"gpt-5": 0.5}}

    problems = {tuple(problem["loc"]) for problem in buy(client, body).json()["detail"]}

    assert problems == {
        ("body", "team_size"),
        ("body", "duration_weeks"),
        ("body", "developer_cost_usd_per_month"),
        ("body", "mode"),
        ("body", "usage_intensity"),
        ("body", "model_mix"),
    }


@pytest.mark.parametrize("content", [b"", b"team_size=6", b'{"team_size": 6,'])
def test_body_that_is_not_json_is_422_and_settles_nothing(client, facilitator, calls, ledger, content):
    response = buy(client, content=content)

    assert response.status_code == 422
    assert response.json()["detail"][0]["type"] == "json_invalid"
    assert calls == []
    assert_nothing_settled(response, facilitator, ledger)


@pytest.mark.parametrize(
    "multiplier",
    [
        {},
        {"source": "public"},
        {"level": "high"},
        {"source": "custom", "value": 1},
        {"source": "custom", "value": 5},
        {"source": "custom", "share": 1, "speedup": 5},
        {"source": "custom", "share": 0.8, "speedup": 100},
    ],
    ids=["default", "public", "level-only", "value-1", "value-5", "share-1-speedup-5", "parts-just-under-5"],
)
def test_valid_multipliers_are_accepted(client, multiplier):
    assert buy(client, VALID | {"multiplier": multiplier}).status_code == 200


# ---------- §5: a failing estimate service settles nothing ----------


@pytest.mark.parametrize(
    ("method", "error"),
    [
        ("value", EstimateServiceError(503, "The estimate service timed out")),
        ("value", EstimateServiceError(502, "The estimate service returned an invalid reply")),
        ("meta", EstimateServiceError(503, "The estimate service is unreachable")),
    ],
    ids=["value-timeout", "value-invalid", "meta-unreachable"],
)
def test_estimate_service_failure_is_502_or_503_and_settles_nothing(
    client, estimate, facilitator, ledger, monkeypatch, method, error
):
    async def fail(*args):
        raise error

    monkeypatch.setattr(estimate, method, fail)

    response = buy(client, SAMPLES["default"])

    assert response.status_code == error.status
    assert response.json() == {"error": str(error)}
    assert_nothing_settled(response, facilitator, ledger)


@pytest.mark.parametrize(
    "reply",
    [
        {},
        {k: v for k, v in ANSWERS["default"].items() if k != "evidence_version"},
        ANSWERS["default"] | {"selected": "max"},
    ],
    ids=["empty", "no-evidence-version", "unknown-scenario"],
)
def test_invalid_value_from_the_service_is_502_and_settles_nothing(
    client, estimate, facilitator, ledger, monkeypatch, reply
):
    async def answer(body):
        return reply

    monkeypatch.setattr(estimate, "value", answer)

    response = buy(client, SAMPLES["default"])

    assert response.status_code == 502
    assert response.json() == {"error": "The estimate service returned an invalid value result"}
    assert_nothing_settled(response, facilitator, ledger)


def test_without_an_estimate_service_the_route_is_503(facilitator, ledger):
    with TestClient(create_app(), raise_server_exceptions=False) as client:
        response = buy(client, SAMPLES["default"])
        meta = client.get("/v1/meta").json()

    assert response.status_code == 503
    assert response.json() == {"error": "The estimate service is not configured"}
    assert_nothing_settled(response, facilitator, ledger)
    assert meta["evidence_version"] is None


def test_meta_lists_the_route_and_the_evidence_version(client):
    meta = client.get("/v1/meta").json()

    (route,) = [r for r in meta["routes"] if r["path"] == "/v1/value"]
    assert (route["method"], route["price_usd"], route["amount"], route["available"]) == ("POST", "0.06", "60000", True)
    assert meta["evidence_version"] == EVIDENCE_VERSION


# ---------- §6: the internal estimate API's client, against a fake of that API ----------


class FakeEstimateApi:
    def __init__(self, router: respx.MockRouter) -> None:
        self.meta = router.get(f"{INTERNAL_URL}/meta").respond(json=INTERNAL_META)
        self.value = router.post(f"{INTERNAL_URL}/value").respond(json=ANSWERS["default"])


@pytest.fixture
def internal(facilitator: FakeFacilitator, monkeypatch: pytest.MonkeyPatch) -> FakeEstimateApi:
    monkeypatch.setenv("ESTIMATE_URL", INTERNAL_URL)
    monkeypatch.setenv("ESTIMATE_TOKEN", TOKEN)
    return FakeEstimateApi(facilitator.router)


@pytest.fixture
def internal_client(internal) -> Iterator[TestClient]:
    with TestClient(create_app(), raise_server_exceptions=False) as client:
        yield client


def test_estimate_url_wires_value_to_the_internal_api(internal, internal_client, ledger):
    """§6: the body goes to POST {ESTIMATE_URL}/value as it came in, with the shared token, and the reply is served."""
    body = SAMPLES["default"] | {"mode": "same_team"}

    response = buy(internal_client, body)

    assert response.status_code == 200
    assert without_generated_at(response) == ANSWERS["default"] | {"api_version": "v1"}
    sent = internal.value.calls.last.request
    assert json.loads(sent.content) == body
    assert sent.headers["Authorization"] == f"Bearer {TOKEN}"
    (row,) = ledger()
    assert (row["route"], row["price_book_version"]) == (VALUE, PRICE_BOOK_VERSION)
    assert internal_client.get("/v1/meta").json()["evidence_version"] == EVIDENCE_VERSION


@pytest.mark.parametrize(
    ("reply", "status"),
    [
        (httpx.ReadTimeout("slow"), 503),
        (httpx.ConnectError("refused"), 503),
        (httpx.Response(404, json={"error": "Not Found"}), 502),
        (httpx.Response(200, json={"total": 1}), 502),
    ],
    ids=["timeout", "unreachable", "service-without-value", "wrong-shape"],
)
def test_internal_api_failure_is_502_or_503_and_settles_nothing(
    internal, internal_client, facilitator, ledger, reply, status
):
    if isinstance(reply, Exception):
        internal.value.side_effect = reply
    else:
        internal.value.return_value = reply

    response = buy(internal_client, SAMPLES["default"])

    assert response.status_code == status
    assert response.json()["error"].startswith("The estimate service")
    assert TOKEN not in response.text
    assert_nothing_settled(response, facilitator, ledger)


def test_internal_api_422_is_passed_on_unchanged(internal, internal_client, facilitator, ledger):
    """§5: a 422 from the internal estimate service is passed on unchanged."""
    rejection = {"detail": [{"type": "value_error", "loc": ["body", "multiplier"], "msg": "not in this evidence"}]}
    internal.value.return_value = httpx.Response(422, json=rejection)

    response = buy(internal_client, SAMPLES["default"])

    assert response.status_code == 422
    assert response.json() == rejection
    assert_nothing_settled(response, facilitator, ledger)


def test_meta_from_a_service_without_value_shows_no_evidence_version(internal, internal_client):
    """A service that predates /value leaves `evidence_version` out of its /meta; /v1/meta shows null."""
    internal.meta.return_value = httpx.Response(
        200, json={k: v for k, v in INTERNAL_META.items() if k != "evidence_version"}
    )

    meta = internal_client.get("/v1/meta").json()

    assert (meta["price_book_version"], meta["evidence_version"]) == (PRICE_BOOK_VERSION, None)
