"""POST /v1/estimate through x402: what is charged, what is validated, and what the sales ledger keeps.

SPEC §4.3 (request and response), §5 (errors), §6 (the internal estimate API, sales ledger) and
§8 Green checks 1–3. Most tests run on the stub, as `client` builds the app; the last part runs
the internal estimate API's client against a fake of that API.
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
    FIXTURE_ESTIMATE,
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

ESTIMATE = "POST /v1/estimate"
SAMPLES = json.loads((FIXTURE_ESTIMATE / "samples.json").read_text())
del SAMPLES["_comment"]
ANSWERS = json.loads((FIXTURE_ESTIMATE / "expected.json").read_text())
VENDOR_ANSWERS = json.loads((FIXTURE_ESTIMATE / "expected_vendor_figure.json").read_text())
VENDOR_FIGURE = {"usage_profile": "vendor_figure"}
VALID = {"team_size": 8, "duration_weeks": 13}
STUB_MODELS = sorted(SAMPLES["maximum_mix"]["model_mix"])
PRICE_BOOK_VERSION = "anthropic-2026-11-16"

INTERNAL_URL = "http://estimate.internal"
TOKEN = "placeholder-token"  # not a credential
INTERNAL_META = {
    "price_book_version": PRICE_BOOK_VERSION,
    "models": STUB_MODELS,
    "profile_id": "illustrative-v1",
    "profile_kind": "illustrative",
    "seat_prices_verified_on": "2026-10-27",
}


@pytest.fixture
def calls(estimate, monkeypatch: pytest.MonkeyPatch) -> list[dict]:
    """Each body the stub was asked to estimate."""
    calls = []
    answer = estimate.estimate

    async def spy(body):
        calls.append(body)
        return await answer(body)

    monkeypatch.setattr(estimate, "estimate", spy)
    return calls


@pytest.fixture
def settles_50000(facilitator: FakeFacilitator) -> None:
    """The fake facilitator settles the estimate's amount, as a real one would."""
    facilitator.settle.respond(json=SETTLED | {"amount": "50000"})


def buy(client: TestClient, body: object = None, content: bytes | None = None) -> httpx.Response:
    """A paid POST /v1/estimate with a JSON `body`, or raw JSON `content`."""
    headers = payment_header(client, ESTIMATE)
    if content is not None:
        return client.post("/v1/estimate", content=content, headers=headers | {"Content-Type": "application/json"})
    return client.post("/v1/estimate", json=body, headers=headers)


def without_generated_at(response: httpx.Response) -> dict:
    body = response.json()
    datetime.fromisoformat(body.pop("generated_at"))
    return body


def assert_nothing_settled(response: httpx.Response, facilitator: FakeFacilitator, ledger) -> None:
    assert not facilitator.settle.called
    assert "payment-response" not in response.headers
    assert ledger() == []


# ---------- §2 and §3: no payment, no work ----------


def test_unpaid_estimate_is_402_for_50000(client, facilitator, calls, ledger):
    """§2 the estimate costs $0.05, §3 "No payment, no work"."""
    response = client.post("/v1/estimate", json=SAMPLES["default"])

    assert response.status_code == 402
    (accepted,) = payment_required(response).accepts
    assert (accepted.scheme, accepted.network, accepted.asset) == ("exact", NETWORK, USDC)
    assert (accepted.amount, accepted.pay_to) == ("50000", PAY_TO)
    assert payment_required(response).resource.url.endswith("/v1/estimate")
    assert calls == []
    assert not facilitator.verify.called
    assert ledger() == []


# ---------- §8 Green check 1: $0.05, and only on a 200 ----------


def test_paid_estimate_settles_50000_on_a_200(client, facilitator, settles_50000, ledger):
    """§8 Green check 1, §6 the ledger row records the price-book version (Price-Book-Version header)."""
    response = buy(client, SAMPLES["default"])

    assert response.status_code == 200
    assert response.headers["Price-Book-Version"] == PRICE_BOOK_VERSION
    settled = decode_payment_response_header(response.headers["payment-response"])
    assert (settled.success, settled.transaction) == (True, TX_HASH)
    assert facilitator.settle.call_count == 1
    sent = json.loads(facilitator.settle.calls.last.request.content)["paymentRequirements"]
    assert (sent["amount"], sent["payTo"], sent["network"], sent["asset"]) == ("50000", PAY_TO, NETWORK, USDC)
    (row,) = ledger()
    del row["id"], row["ts"]
    assert row == {
        "route": ESTIMATE,
        "amount": 50000,
        "network": NETWORK,
        "payer": PAYER,
        "tx_hash": TX_HASH,
        "snapshot_date": None,
        "price_book_version": PRICE_BOOK_VERSION,
        "status": "settled",
        "nonce": None,
        "valid_before": None,
    }


@pytest.mark.parametrize("name", list(SAMPLES))
def test_fixed_samples_get_the_service_answer_plus_version_and_timestamp(client, calls, name):
    """§4.3: the body goes to the service unchanged; the API adds only `api_version` and `generated_at`."""
    response = buy(client, SAMPLES[name])

    assert response.status_code == 200
    assert calls == [SAMPLES[name]]
    assert without_generated_at(response) == ANSWERS[name] | {"api_version": "v1"}
    assert "seat_months" not in response.json()["cost_by_billing_model"]["api"]


# ---------- §4.3 usage_profile: "generally accepted usage" ----------


@pytest.mark.parametrize("name", list(SAMPLES))
def test_vendor_figure_gets_the_answer_on_that_profile(client, calls, name):
    """The body goes unchanged, and the answer is on the vendor-figure profile, with its source and conversion."""
    response = buy(client, SAMPLES[name] | VENDOR_FIGURE)

    assert response.status_code == 200
    assert calls == [SAMPLES[name] | VENDOR_FIGURE]
    body = without_generated_at(response)
    assert body == VENDOR_ANSWERS[name] | {"api_version": "v1"}
    assert body["inputs"]["usage_profile"] == "vendor_figure"


def test_vendor_figure_names_its_source_and_publishes_the_conversion(client):
    """The vendor-figure profile: the page, its missing date, the retrieval date, and the conversion."""
    used = buy(client, VALID | VENDOR_FIGURE).json()["assumptions"]["usage_profile"]

    assert (used["kind"], used["window"], used["measured_mix"]) == ("vendor_figure", None, None)
    assert used["source"]["url"] == "https://code.claude.com/docs/en/costs"
    assert (used["source"]["page_date"], used["source"]["retrieved_on"]) == (None, "2026-11-18")
    assert used["conversion"]["target_cost_per_active_day_usd"] == 13
    assert used["conversion"]["cost_per_active_day_usd"] == 13.0
    assert used["conversion"]["method"] and used["conversion"]["assumptions"]


@pytest.mark.parametrize("body", [VALID, VALID | {"usage_profile": "reference"}], ids=["left-out", "reference"])
def test_without_vendor_figure_nothing_changes(client, body):
    """Without vendor_figure: the default profile, named in the answer, with no source or conversion."""
    answer = buy(client, body).json()

    assert answer["inputs"]["usage_profile"] == "reference"
    used = answer["assumptions"]["usage_profile"]
    assert used["profile_id"] == "illustrative-sample-v1"
    assert "source" not in used and "conversion" not in used


# ---------- §8 Green check 3: deterministic ----------


def test_same_body_twice_gives_the_same_estimate(client):
    """§8 Green check 3: the same output apart from `generated_at`."""
    first, second = buy(client, SAMPLES["maximum_mix"]), buy(client, SAMPLES["maximum_mix"])

    assert (first.status_code, second.status_code) == (200, 200)
    assert without_generated_at(first) == without_generated_at(second)


# ---------- §8 Green check 2: an invalid body is a free 422 ----------

ELEVEN_MODELS = {f"claude-model-{i}": 1 / 11 for i in range(11)}


@pytest.mark.parametrize(
    ("body", "loc"),
    [
        ({"duration_weeks": 13}, ["body", "team_size"]),
        (VALID | {"team_size": 0}, ["body", "team_size"]),
        (VALID | {"team_size": 1001}, ["body", "team_size"]),
        (VALID | {"team_size": "8"}, ["body", "team_size"]),
        (VALID | {"team_size": 8.0}, ["body", "team_size"]),
        (VALID | {"duration_weeks": 0}, ["body", "duration_weeks"]),
        (VALID | {"duration_weeks": 105}, ["body", "duration_weeks"]),
        (VALID | {"billing_model": "free"}, ["body", "billing_model"]),
        (VALID | {"billing_model": None}, ["body", "billing_model"]),
        (VALID | {"discount": 0.1}, ["body", "discount"]),
        (VALID | {"team_plan": {"seat_type": "basic"}}, ["body", "team_plan", "seat_type"]),
        (VALID | {"team_plan": {"billing_cycle": "weekly"}}, ["body", "team_plan", "billing_cycle"]),
        (VALID | {"team_plan": {"seats": 3}}, ["body", "team_plan", "seats"]),
        (VALID | {"model_mix": {}}, ["body", "model_mix"]),
        (VALID | {"model_mix": ELEVEN_MODELS}, ["body", "model_mix"]),
        (VALID | {"model_mix": {"claude-opus-5-5": 0, "claude-sonnet-5-5": 1}}, ["body", "model_mix", "claude-opus-5-5"]),
        (VALID | {"model_mix": {"claude-opus-5-5": 1.5}}, ["body", "model_mix", "claude-opus-5-5"]),
        (VALID | {"model_mix": {"claude-opus-5-5": 0.5, "claude-sonnet-5-5": 0.4}}, ["body", "model_mix"]),
        (VALID | {"model_mix": {"gpt-5": 1}}, ["body", "model_mix"]),
        (VALID | {"model_mix": None}, ["body", "model_mix"]),
        (VALID | {"cache": {"hit_rate": 1.5}}, ["body", "cache", "hit_rate"]),
        (VALID | {"cache": {"write_1h_share": -0.1}}, ["body", "cache", "write_1h_share"]),
        (VALID | {"cache": {"hit_rate": None}}, ["body", "cache", "hit_rate"]),
        (VALID | {"cache": {"miss_rate": 0.1}}, ["body", "cache", "miss_rate"]),
        (VALID | {"cache": None}, ["body", "cache"]),
        (VALID | {"usage_profile": "measured"}, ["body", "usage_profile"]),
        (VALID | {"usage_profile": None}, ["body", "usage_profile"]),
        (VALID | {"usage_profile": True}, ["body", "usage_profile"]),
        ([VALID], ["body"]),
    ],
    ids=[
        "no-team-size", "team-size-0", "team-size-1001", "team-size-string", "team-size-float",
        "weeks-0", "weeks-105", "billing-model-unknown", "billing-model-null", "unknown-field",
        "seat-type-unknown", "billing-cycle-unknown", "team-plan-unknown-field",
        "mix-empty", "mix-11-models", "share-0", "share-above-1", "shares-sum-0.9", "model-unknown", "mix-null",
        "hit-rate-above-1", "write-share-below-0", "hit-rate-null", "cache-unknown-field", "cache-null",
        "usage-profile-unknown", "usage-profile-null", "usage-profile-boolean", "array",
    ],
)  # fmt: skip
def test_invalid_body_is_422_and_settles_nothing(client, facilitator, calls, ledger, body, loc):
    """§8 Green check 2, §4.3 request rules and "Unknown fields are rejected", §5 422."""
    response = buy(client, body)

    assert response.status_code == 422
    assert [problem["loc"] for problem in response.json()["detail"]] == [loc]
    assert {"loc", "msg", "type"} <= response.json()["detail"][0].keys()
    assert facilitator.verify.call_count == 1
    assert calls == []
    assert_nothing_settled(response, facilitator, ledger)


@pytest.mark.parametrize("content", [b"", b"team_size=8&duration_weeks=13", b'{"team_size": 8,'])
def test_body_that_is_not_json_is_422_and_settles_nothing(client, facilitator, calls, ledger, content):
    """§8 Green check 2, §5 422."""
    response = buy(client, content=content)

    assert response.status_code == 422
    assert response.json()["detail"][0]["type"] == "json_invalid"
    assert calls == []
    assert_nothing_settled(response, facilitator, ledger)


def test_invalid_body_lists_every_problem_at_once(client):
    """§4.3 "An invalid body returns 422, listing every problem at once"."""
    body = {
        "team_size": 0,
        "duration_weeks": 105,
        "billing_model": "free",
        "model_mix": {"gpt-5": 0.5},
        "cache": {"hit_rate": 2},
    }

    response = buy(client, body)

    assert response.status_code == 422
    problems = {tuple(problem["loc"]): problem["msg"] for problem in response.json()["detail"]}
    assert problems.keys() == {
        ("body", "team_size"),
        ("body", "duration_weeks"),
        ("body", "billing_model"),
        ("body", "model_mix"),
        ("body", "cache", "hit_rate"),
    }
    assert "sum to 1" in problems["body", "model_mix"]
    assert "gpt-5" in problems["body", "model_mix"]


@pytest.mark.parametrize(
    ("mix", "status"),
    [
        ({"claude-opus-5-5": 0.5005, "claude-sonnet-5-5": 0.5004}, 200),
        ({"claude-opus-5-5": 0.4995, "claude-sonnet-5-5": 0.4996}, 200),
        ({"claude-opus-5-5": 0.5006, "claude-sonnet-5-5": 0.5005}, 422),
        ({"claude-opus-5-5": 0.4994, "claude-sonnet-5-5": 0.4995}, 422),
    ],
    ids=["1.0009", "0.9991", "1.0011", "0.9989"],
)
def test_shares_sum_to_one_within_a_thousandth(client, mix, status):
    """§4.3 `model_mix`: sum 1 ± 0.001."""
    assert buy(client, VALID | {"model_mix": mix}).status_code == status


def test_every_model_meta_lists_is_accepted(client):
    """§4.3 `model_mix` accepts any model id `/v1/meta` lists."""
    models = client.get("/v1/meta").json()["estimate_models"]

    assert models == STUB_MODELS
    for model in models:
        assert buy(client, VALID | {"model_mix": {model: 1}}).status_code == 200, model


# ---------- §5: a failing estimate service settles nothing ----------


@pytest.mark.parametrize(
    ("method", "error"),
    [
        ("estimate", EstimateServiceError(503, "The estimate service timed out")),
        ("estimate", EstimateServiceError(502, "The estimate service returned an invalid reply")),
        ("meta", EstimateServiceError(503, "The estimate service is unreachable")),
    ],
    ids=["estimate-timeout", "estimate-invalid", "meta-unreachable"],
)
def test_estimate_service_failure_is_502_or_503_and_settles_nothing(
    client, estimate, facilitator, ledger, monkeypatch, method, error
):
    """§5 502 and 503, §6 "A failed or timed-out call returns 502 or 503, so nothing settles"."""

    async def fail(*args):
        raise error

    monkeypatch.setattr(estimate, method, fail)

    response = buy(client, SAMPLES["default"])

    assert response.status_code == error.status
    assert response.json() == {"error": str(error)}
    assert_nothing_settled(response, facilitator, ledger)


@pytest.mark.parametrize(
    "reply",
    [{}, ANSWERS["default"] | {"tokens_by_class": {"input": -1}}, {k: v for k, v in ANSWERS["default"].items() if k != "price_book_version"}],
    ids=["empty", "negative-tokens", "no-price-book-version"],
)  # fmt: skip
def test_invalid_estimate_from_the_service_is_502_and_settles_nothing(
    client, estimate, facilitator, ledger, monkeypatch, reply
):
    """§5 502: the internal estimate service returned something invalid."""

    async def answer(body):
        return reply

    monkeypatch.setattr(estimate, "estimate", answer)

    response = buy(client, SAMPLES["default"])

    assert response.status_code == 502
    assert response.json() == {"error": "The estimate service returned an invalid estimate"}
    assert_nothing_settled(response, facilitator, ledger)


def test_without_an_estimate_service_the_route_is_503(facilitator, ledger):
    """§6: no ESTIMATE_URL and no stub (a deployed server before the internal API exists) settles nothing."""
    with TestClient(create_app(), raise_server_exceptions=False) as client:
        response = buy(client, SAMPLES["default"])
        meta = client.get("/v1/meta").json()

    assert response.status_code == 503
    assert response.json() == {"error": "The estimate service is not configured"}
    assert_nothing_settled(response, facilitator, ledger)
    assert (meta["price_book_version"], meta["estimate_models"], meta["profile_id"]) == (None, [], None)


def test_meta_shows_the_stub_and_the_route_as_available(client):
    """§4.1 /v1/meta: the route is available, and what the estimate runs on."""
    meta = client.get("/v1/meta").json()

    (route,) = [r for r in meta["routes"] if r["path"] == "/v1/estimate"]
    assert route["available"] is True
    assert (meta["price_book_version"], meta["estimate_models"], meta["profile_id"]) == (
        PRICE_BOOK_VERSION,
        STUB_MODELS,
        "illustrative-sample-v1",
    )
    assert meta["usage_profiles"] == {"reference": "illustrative-sample-v1", "vendor_figure": "vendor-figure-sample-v1"}


# ---------- §6: the internal estimate API's client, against a fake of that API ----------


class FakeEstimateApi:
    """The internal estimate API's two routes the client calls. Change a reply as on FakeFacilitator."""

    def __init__(self, router: respx.MockRouter) -> None:
        self.meta = router.get(f"{INTERNAL_URL}/meta").respond(json=INTERNAL_META)
        self.estimate = router.post(f"{INTERNAL_URL}/estimate").respond(json=ANSWERS["default"])


@pytest.fixture
def internal(facilitator: FakeFacilitator, monkeypatch: pytest.MonkeyPatch) -> FakeEstimateApi:
    """The internal estimate API at ESTIMATE_URL, faked on the facilitator's router."""
    monkeypatch.setenv("ESTIMATE_URL", INTERNAL_URL)
    monkeypatch.setenv("ESTIMATE_TOKEN", TOKEN)
    return FakeEstimateApi(facilitator.router)


@pytest.fixture
def internal_client(internal) -> Iterator[TestClient]:
    """The app as a server with ESTIMATE_URL builds it: no stub passed in."""
    with TestClient(create_app(), raise_server_exceptions=False) as client:
        yield client


def test_estimate_url_wires_the_internal_api_client(internal, internal_client, ledger):
    """§6: the body goes as it came in, with the shared token, and the reply is served."""
    body = SAMPLES["default"] | {"cache": {"hit_rate": 0.5}}

    response = buy(internal_client, body)

    assert response.status_code == 200
    assert without_generated_at(response) == ANSWERS["default"] | {"api_version": "v1"}
    sent = internal.estimate.calls.last.request
    assert json.loads(sent.content) == body
    assert sent.headers["Authorization"] == f"Bearer {TOKEN}"
    assert internal.meta.calls.last.request.headers["Authorization"] == f"Bearer {TOKEN}"
    (row,) = ledger()
    assert row["price_book_version"] == PRICE_BOOK_VERSION


def test_meta_repeats_the_internal_api_meta(internal_client):
    """§6 "`/v1/meta` repeats them"."""
    meta = internal_client.get("/v1/meta").json()

    assert (meta["price_book_version"], meta["estimate_models"], meta["profile_id"]) == (
        PRICE_BOOK_VERSION,
        STUB_MODELS,
        "illustrative-v1",
    )
    assert meta["usage_profiles"] is None  # INTERNAL_META comes from a service with one profile


def test_meta_repeats_the_profiles_the_internal_api_serves(internal, internal_client):
    """§6: `usage_profiles` from the service's /meta, as it sent them."""
    profiles = {"reference": "illustrative-sample-v1", "vendor_figure": "vendor-figure-sample-v1"}
    internal.meta.respond(json=INTERNAL_META | {"usage_profiles": profiles})

    assert internal_client.get("/v1/meta").json()["usage_profiles"] == profiles


def test_vendor_figure_goes_to_the_internal_api_unchanged(internal, internal_client):
    """§6: the field is forwarded as sent, and the vendor-figure answer comes back with its source and conversion."""
    internal.estimate.respond(json=VENDOR_ANSWERS["default"])
    body = SAMPLES["default"] | VENDOR_FIGURE

    response = buy(internal_client, body)

    assert response.status_code == 200
    assert json.loads(internal.estimate.calls.last.request.content) == body
    assert without_generated_at(response) == VENDOR_ANSWERS["default"] | {"api_version": "v1"}


def test_meta_stays_up_when_the_internal_api_is_down(internal, internal_client):
    """§4.1 /v1/meta is free and stays up; the estimate fields are empty while the service is down."""
    internal.meta.side_effect = httpx.ConnectError("refused")

    response = internal_client.get("/v1/meta")

    assert response.status_code == 200
    assert (response.json()["price_book_version"], response.json()["estimate_models"]) == (None, [])


@pytest.mark.parametrize(
    ("route", "reply", "status"),
    [
        ("estimate", httpx.ReadTimeout("slow"), 503),
        ("estimate", httpx.ConnectError("refused"), 503),
        ("estimate", httpx.RemoteProtocolError("closed"), 502),
        ("estimate", httpx.Response(500, json={"error": "boom"}), 502),
        ("estimate", httpx.Response(401, json={"detail": "bad token"}), 502),
        ("estimate", httpx.Response(200, text="<html>not json</html>"), 502),
        ("estimate", httpx.Response(200, json=[1, 2]), 502),
        ("estimate", httpx.Response(200, json={"total": 1}), 502),
        ("meta", httpx.ConnectTimeout("slow"), 503),
        ("meta", httpx.Response(200, json={"models": "all"}), 502),
    ],
    ids=[
        "timeout", "unreachable", "connection-dropped", "server-error", "bad-token", "not-json", "not-an-object",
        "wrong-shape", "meta-timeout", "meta-wrong-shape",
    ],
)  # fmt: skip
def test_internal_api_failure_is_502_or_503_and_settles_nothing(
    internal, internal_client, facilitator, ledger, route, reply, status
):
    """§5 502 and 503, §6 "A failed or timed-out call returns 502 or 503, so nothing settles"."""
    if isinstance(reply, Exception):
        getattr(internal, route).side_effect = reply
    else:
        getattr(internal, route).return_value = reply

    response = buy(internal_client, SAMPLES["default"])

    assert response.status_code == status
    assert response.json()["error"].startswith("The estimate service")
    assert TOKEN not in response.text
    assert_nothing_settled(response, facilitator, ledger)


def test_internal_api_422_is_passed_on_unchanged(internal, internal_client, facilitator, ledger):
    """§5 "On `/v1/estimate`, a `422` from the internal estimate service is passed on unchanged"."""
    rejection = {"detail": [{"type": "value_error", "loc": ["body", "model_mix"], "msg": "not in this price book"}]}
    internal.estimate.return_value = httpx.Response(422, json=rejection)

    response = buy(internal_client, SAMPLES["default"])

    assert response.status_code == 422
    assert response.json() == rejection
    assert_nothing_settled(response, facilitator, ledger)
