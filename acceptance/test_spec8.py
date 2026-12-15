"""SPEC.md §8 acceptance checks, live against BASE_URL: `make accept BASE_URL=…` (README, "Acceptance run").

Yellow checks 1–4 run in order and pay once ($0.01 of test USDC). Yellow 5 is the snapshot
job's own checks and 6 is the evidence in the PR, so neither runs here. Green checks 1–3 and 5
pay for the three fixed samples and for one of them again, and Green 7 pays for one more: five
estimates, $0.25. Green 4 compares the same three paid estimates with the calculation template,
so it pays nothing more. Value checks 1–3 pay for the four fixed value samples once: $0.24. The
leak hook runs last, over every response the run received.
"""

import asyncio
import json
import re
import time
from datetime import datetime
from functools import partial

import httpx
import pytest

from x402.http.clients import PaymentError
from x402.http.utils import (
    decode_payment_required_header,
    decode_payment_response_header,
    encode_payment_signature_header,
)
from x402.schemas import PaymentPayload, PaymentRequired

from acceptance.conftest import (
    ESTIMATE_PATH,
    EXPECTED,
    PATH,
    ROOT,
    SAMPLES,
    VALUE_EXPECTED,
    VALUE_PATH,
    VALUE_SAMPLES,
    Ledger,
    PaidCall,
    PaidEstimates,
    Payer,
    Report,
    pay_for,
)
from acceptance.leak import find_leaks, load_denylist
from app.cdp import CDP_FACILITATOR_URL
from app.main import served_contract
from client import pay
from template import check

pytestmark = pytest.mark.accept

# SPEC §2: the payment settings every paid route asks for.
NETWORK = "eip155:84532"
USDC = "0x036CbD53842c5426634e7929541eC2318f3dCF7e"
AMOUNT = "10000"  # $0.01 for GET /v1/token-prices
ESTIMATE_AMOUNT = "50000"  # $0.05 for POST /v1/estimate
VALUE_AMOUNT = "60000"  # $0.06 for POST /v1/value
CAP_BELOW_ESTIMATE = "$0.04"  # Green 7: a spend cap the estimate's price is above
# Three problems at once, so one 422 shows the whole body is checked before anything settles.
INVALID_ESTIMATE = {"team_size": 0, "duration_weeks": 105, "model_mix": {"gpt-5": 1}}
RPC_URL = "https://sepolia.base.org"
# keccak256("Transfer(address,address,uint256)"), the first topic of an ERC-20 Transfer log
TRANSFER_TOPIC = "0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef"
FREE_ROUTES = ["/health", "/v1/meta", "/openapi.json", "/docs", "/guide", "/guide.md"]
# Green 6: the agent quick-start in API.md, from the first paid call to an estimate.
QUICK_START_HEADINGS = [
    "## Quick-start: your first paid call",
    "### 8. Pay for an estimate",
    "### `POST /v1/estimate` ($0.05)",
    "### `POST /v1/value` ($0.06)",
]
LEDGER_NOT_LOCAL = "BASE_URL is not on this machine, so its sales ledger can't be read here"


def payment_required(response: httpx.Response) -> PaymentRequired:
    return decode_payment_required_header(response.headers["payment-required"])


def receipt(tx_hash: str) -> dict:
    """The transaction's receipt from Base Sepolia over JSON-RPC (sepolia.basescan.org shows the same chain).

    The public endpoint sometimes answers with an error status or a body that isn't JSON, such as a
    rate-limit page. Those are retried like a receipt that isn't there yet.
    """
    with httpx.Client(timeout=15) as rpc:
        for _ in range(15):
            request = {"jsonrpc": "2.0", "id": 1, "method": "eth_getTransactionReceipt", "params": [tx_hash]}
            try:
                result = rpc.post(RPC_URL, json=request).raise_for_status().json().get("result")
            except (httpx.HTTPError, ValueError):
                result = None
            if result:
                return result
            time.sleep(2)
    pytest.fail(f"no receipt for {tx_hash} on Base Sepolia after 30 s")


def usdc_transfers(receipt: dict) -> list[tuple[str, str, int]]:
    """(from, to, atomic amount) of each USDC Transfer in the receipt, addresses in lower case."""
    return [
        ("0x" + log["topics"][1][-40:], "0x" + log["topics"][2][-40:], int(log["data"], 16))
        for log in receipt["logs"]
        if log["address"].lower() == USDC.lower() and log["topics"][0] == TRANSFER_TOPIC
    ]


# ---------- Yellow ----------


def test_yellow_1_unpaid_call(http: httpx.Client, pay_to: str, note) -> None:
    """Yellow 1: an unpaid GET /v1/token-prices returns 402 with the payment settings"""
    response = http.get(PATH)

    assert response.status_code == 402, f"got {response.status_code}, want 402"
    required = payment_required(response)
    assert required.x402_version == 2
    offers = [(a.scheme, a.network, a.asset.lower(), a.amount, a.pay_to.lower()) for a in required.accepts]
    assert ("exact", NETWORK, USDC.lower(), AMOUNT, pay_to.lower()) in offers, f"PAYMENT-REQUIRED offers {offers}"
    note(f"PAYMENT-REQUIRED: amount {AMOUNT}, network {NETWORK}, asset {USDC}, payTo {pay_to}")


def test_yellow_2_paid_call(paid_call: PaidCall, payer: Payer, pay_to: str, note) -> None:
    """Yellow 2: client/pay.py pays with test USDC, gets 200, and the transaction is on Base Sepolia"""
    paid = paid_call.last
    settlement = paid.settlement

    assert paid.status_code == 200 and settlement and settlement.success, (
        f"got {paid.status_code}, settlement {settlement.model_dump_json() if settlement else None}"
    )
    assert settlement.network == NETWORK
    assert re.fullmatch(r"0x[0-9a-fA-F]{64}", settlement.transaction), settlement.transaction
    assert paid.body["count"] == len(paid.body["items"]) > 0
    note(f"200: {paid.body['count']} prices from the {paid.body['snapshot_date']} snapshot")
    tx = receipt(settlement.transaction)
    assert tx["status"] == "0x1", f"transaction status {tx['status']}"
    transfer = (payer.address.lower(), pay_to.lower(), int(AMOUNT))
    assert transfer in usdc_transfers(tx), f"no 0.01 USDC transfer payer -> payTo in {usdc_transfers(tx)}"
    note(f"PAYMENT-RESPONSE: success, transaction {settlement.transaction}")
    note(f"on chain: status 1 in block {int(tx['blockNumber'], 16)}, 0.01 USDC from the payer to payTo")
    note(f"{pay.EXPLORER}{settlement.transaction}")


def test_yellow_3_one_ledger_row(request: pytest.FixtureRequest, ledger: Ledger | None, payer: Payer, note) -> None:
    """Yellow 3: the sales ledger has exactly one new row, for that call"""
    if ledger is None:
        pytest.skip(f"{LEDGER_NOT_LOCAL}: check the row on that server")
    # Only now, so a run that skips this check never pays for it.
    paid_call: PaidCall = request.getfixturevalue("paid_call")
    settlement = paid_call.last.settlement
    if not (settlement and settlement.success):
        pytest.fail("no settled payment to look for: see Yellow 2")

    rows = ledger.rows_after(paid_call.ledger_before)
    assert len(rows) == 1, f"{len(rows)} new ledger rows since the paid call began, want 1"
    (row,) = rows
    assert row["tx_hash"].lower() == settlement.transaction.lower()
    assert (row["route"], row["amount"], row["network"], row["status"]) == (
        "GET /v1/token-prices",
        int(AMOUNT),
        NETWORK,
        "settled",
    )
    assert row["payer"].lower() == payer.address.lower()
    assert row["snapshot_date"] == paid_call.last.body["snapshot_date"]
    note(f"row {row['id']}: {row['route']}, {row['amount']}, {row['status']}, snapshot {row['snapshot_date']}")


# Each case either pays the payer itself or signs for 1 atomic unit, so a server that wrongly
# accepted it would move next to nothing. The payer is the funded one, so an insufficient
# balance can't hide a payment the server should have refused.
TAMPERED = {
    "wrong amount": lambda payer: ({"amount": "1"}, {}),
    "wrong payTo": lambda payer: ({"pay_to": payer}, {}),
    "amount changed after signing": lambda payer: ({}, {"value": "1"}),
    "payTo changed after signing": lambda payer: ({}, {"to": payer}),
}


async def sign(payer: Payer, required: PaymentRequired, changes: dict) -> PaymentPayload:
    """A payment for the server's requirements with `changes` applied, signed by client/pay.py's client."""
    tampered = required.model_copy(deep=True)
    tampered.accepts = [offer.model_copy(update=changes) for offer in tampered.accepts]
    return await pay.payment_client(payer.key).create_payment_payload(tampered)


@pytest.mark.parametrize("case", TAMPERED)
def test_yellow_4_tampered_payment(case: str, http: httpx.Client, payer: Payer, ledger: Ledger | None, note) -> None:
    """Yellow 4: a tampered payment returns 402 and adds no ledger row"""
    signed_for, changed_after = TAMPERED[case](payer.address)
    before = ledger.last_id() if ledger else None
    payload = asyncio.run(sign(payer, payment_required(http.get(PATH)), signed_for))
    payload.payload["authorization"].update(changed_after)

    response = http.get(PATH, headers={"PAYMENT-SIGNATURE": encode_payment_signature_header(payload)})

    assert response.status_code == 402, f"got {response.status_code}, want 402"
    settled = response.headers.get("payment-response")
    assert not (settled and decode_payment_response_header(settled).success), "the tampered payment settled"
    reason = payment_required(response).error if "payment-required" in response.headers else "no PAYMENT-REQUIRED"
    note(f"402: {reason}")
    if ledger is None:
        note(f"no ledger check: {LEDGER_NOT_LOCAL}")
    else:
        assert ledger.rows_after(before) == [], "the tampered payment added a ledger row"
        note("no new ledger row")


# ---------- Green (M6) ----------


def without_generated_at(body: dict) -> dict:
    assert datetime.fromisoformat(body["generated_at"]), "no generated_at"
    return {k: v for k, v in body.items() if k != "generated_at"}


def test_green_1_estimate_price(
    request: pytest.FixtureRequest, http: httpx.Client, pay_to: str, payer: Payer, ledger: Ledger | None, note
) -> None:
    """Green 1: POST /v1/estimate charges amount 50000, and only on a 200 response"""
    unpaid = http.post(ESTIMATE_PATH, json=SAMPLES["default"])
    assert unpaid.status_code == 402, f"unpaid: got {unpaid.status_code}, want 402"
    offers = [
        (a.scheme, a.network, a.asset.lower(), a.amount, a.pay_to.lower()) for a in payment_required(unpaid).accepts
    ]
    assert ("exact", NETWORK, USDC.lower(), ESTIMATE_AMOUNT, pay_to.lower()) in offers, (
        f"PAYMENT-REQUIRED offers {offers}"
    )
    note(f"unpaid: 402, PAYMENT-REQUIRED amount {ESTIMATE_AMOUNT}, payTo {pay_to}")

    estimates: PaidEstimates = request.getfixturevalue("estimates")
    for name, paid in estimates.calls.items():
        settlement = paid.settlement
        assert paid.status_code == 200 and settlement and settlement.success, (
            f"{name}: got {paid.status_code}, settlement {settlement.model_dump_json() if settlement else None}"
        )
        tx = receipt(settlement.transaction)
        assert tx["status"] == "0x1", f"{name}: transaction status {tx['status']}"
        transfer = (payer.address.lower(), pay_to.lower(), int(ESTIMATE_AMOUNT))
        assert transfer in usdc_transfers(tx), f"{name}: no 0.05 USDC transfer payer -> payTo in {usdc_transfers(tx)}"
        note(f"{name}: 200, 0.05 USDC payer -> payTo, status 1 in block {int(tx['blockNumber'], 16)}")

    if ledger is None:
        note(f"no ledger check: {LEDGER_NOT_LOCAL}")
        return
    rows = ledger.rows_after(estimates.ledger_before)
    assert len(rows) == len(estimates.calls), f"{len(rows)} new ledger rows for {len(estimates.calls)} estimates"
    for row, (name, paid) in zip(rows, estimates.calls.items(), strict=True):
        assert row["tx_hash"].lower() == paid.settlement.transaction.lower(), name
        assert (row["route"], row["amount"], row["network"], row["status"]) == (
            f"POST {ESTIMATE_PATH}",
            int(ESTIMATE_AMOUNT),
            NETWORK,
            "settled",
        ), name
        assert row["price_book_version"] == paid.body["price_book_version"], name
    note(f"ledger: one row per estimate, amount {ESTIMATE_AMOUNT}, price book {rows[0]['price_book_version']}")


def test_green_2_invalid_body(http: httpx.Client, payer: Payer, ledger: Ledger | None, note) -> None:
    """Green 2: an invalid body returns 422 with no settlement and no ledger row"""
    before = ledger.last_id() if ledger else None
    unpaid = http.post(ESTIMATE_PATH, json=INVALID_ESTIMATE)
    assert unpaid.status_code == 402, f"unpaid: got {unpaid.status_code}, want 402 (no payment, no work)"
    payload = asyncio.run(sign(payer, payment_required(unpaid), {}))  # a real payment for 50000

    response = http.post(
        ESTIMATE_PATH, json=INVALID_ESTIMATE, headers={"PAYMENT-SIGNATURE": encode_payment_signature_header(payload)}
    )

    assert response.status_code == 422, f"got {response.status_code}, want 422"
    problems = sorted(tuple(problem["loc"]) for problem in response.json()["detail"])
    assert problems == [("body", "duration_weeks"), ("body", "model_mix"), ("body", "team_size")], problems
    assert "payment-response" not in response.headers, "the invalid body settled"
    note(f"422 with a signed payment for {ESTIMATE_AMOUNT}: {len(problems)} problems listed, no PAYMENT-RESPONSE")
    if ledger is None:
        note(f"no ledger check: {LEDGER_NOT_LOCAL}")
    else:
        assert ledger.rows_after(before) == [], "the invalid body added a ledger row"
        note("no new ledger row")


def test_green_3_same_body_same_output(
    request: pytest.FixtureRequest,
    base_url: str,
    payer: Payer,
    responses: list[tuple[str, str]],
    report: Report,
    note,
) -> None:
    """Green 3: the same body sent twice gives the same output, apart from generated_at"""
    estimates: PaidEstimates = request.getfixturevalue("estimates")
    first = estimates.calls["default"]
    call = partial(pay.post_estimate, base_url, payer.key, SAMPLES["default"])
    second = pay_for(f"POST {ESTIMATE_PATH} (default, again)", call, responses, report)[-1]

    assert (first.status_code, second.status_code) == (200, 200), (first.status_code, second.status_code)
    assert without_generated_at(first.body) == without_generated_at(second.body), "the two outputs differ"
    note(
        f"default sample twice: equal apart from generated_at ({first.body['generated_at']}, {second.body['generated_at']})"
    )


def test_green_4_calculation_template(request: pytest.FixtureRequest, http: httpx.Client, note) -> None:
    """Green 4: the calculation template gives the API's numbers to the cent for the three fixed inputs"""
    # What anyone opening template/cost-estimate.xlsx sees: the values its spreadsheet application stored.
    template = check.read()
    profile = template[check.SHEETS["default"]]["assumptions.usage_profile.profile_id"]
    serving = http.get("/v1/meta").json()["profile_id"]
    if serving != profile:
        pytest.skip(f"the server estimates on profile {serving}; the template's sample sheets are on {profile}")
    # Only now, so a run on another profile never pays for the estimates here.
    estimates: PaidEstimates = request.getfixturevalue("estimates")

    for name, paid in estimates.calls.items():
        assert paid.status_code == 200, f"{name}: got {paid.status_code}"
        sheet = check.SHEETS[name]
        differs = check.mismatches(template[sheet], paid.body)
        assert not differs, f"{name}: {len(differs)} figures differ from sheet '{sheet}': " + "; ".join(differs[:5])
        note(f"{name}: every figure equals sheet '{sheet}' of the template, headline {paid.body['headline']}")


def test_green_5_leak_test_on_estimates(request: pytest.FixtureRequest, leak_denylist, note) -> None:
    """Green 5: the leak test passes on the three fixed inputs' outputs"""
    if leak_denylist is None:
        pytest.skip("LEAK_DENYLIST_PATH is not set")
    assert leak_denylist.is_file(), "LEAK_DENYLIST_PATH names no file"
    denylist = load_denylist(leak_denylist)
    assert denylist, "the denylist has no entries"
    # Only now, so a run without a denylist never pays for the estimates.
    estimates: PaidEstimates = request.getfixturevalue("estimates")
    outputs = [
        (f"POST {ESTIMATE_PATH} ({name}) {part}", text)
        for name, paid in estimates.calls.items()
        for part, text in (
            ("body", json.dumps(paid.body, ensure_ascii=False)),
            ("PAYMENT-RESPONSE", paid.settlement.model_dump_json() if paid.settlement else ""),
        )
    ]

    findings = find_leaks(denylist, outputs)
    note(f"{len(denylist)} entries checked against the {len(estimates.calls)} outputs and their payment headers")
    assert not findings, "; ".join(findings)


def test_fixed_samples_give_the_expected_answers(request: pytest.FixtureRequest, http: httpx.Client, note) -> None:
    """The three fixed samples give the internal estimate API's expected answers in fixtures/estimate/"""
    serving = http.get("/v1/meta").json()["profile_id"]
    if serving not in EXPECTED:
        pytest.skip(f"the server estimates on profile {serving}; the expected answers are for {', '.join(EXPECTED)}")
    expected, fixture = EXPECTED[serving]
    # Only now, so a run on another profile never pays for the estimates here.
    estimates: PaidEstimates = request.getfixturevalue("estimates")

    for name, paid in estimates.calls.items():
        assert paid.status_code == 200, f"{name}: got {paid.status_code}"
        served = {k: v for k, v in without_generated_at(paid.body).items() if k != "api_version"}
        assert served == expected[name], f"{name}: the served estimate differs from fixtures/estimate/{fixture}"
        note(f"{name}: equal to the expected answer, headline {paid.body['headline']}")


def test_green_6_openapi_and_quick_start(http: httpx.Client, note) -> None:
    """Green 6: the served /openapi.json matches openapi.yaml, and the API serves the agent quick-start, API.md"""
    response = http.get("/openapi.json")
    assert response.status_code == 200, f"/openapi.json: got {response.status_code}"
    served = response.json()
    # What this checkout's openapi.yaml serves with every route live: the contract minus `servers`.
    expected = served_contract(set())
    differs = sorted(key for key in served.keys() | expected.keys() if served.get(key) != expected.get(key))
    assert not differs, f"/openapi.json differs from openapi.yaml in: {', '.join(differs)}"
    routes = sorted(f"{method.upper()} {path}" for path, item in served["paths"].items() for method in item)
    for path in (ESTIMATE_PATH, VALUE_PATH):
        assert f"POST {path}" in routes, f"/openapi.json has no POST {path}: {routes}"
    note(f"/openapi.json equals openapi.yaml without `servers`: {', '.join(routes)}")

    guide = (ROOT / "API.md").read_text(encoding="utf-8")
    for heading in QUICK_START_HEADINGS:
        assert heading in guide, f"API.md has no '{heading}'"
    note(f"API.md has the quick-start and both POST routes: {', '.join(QUICK_START_HEADINGS)}")

    served_guide = http.get("/guide.md")
    assert served_guide.status_code == 200, f"/guide.md: got {served_guide.status_code}"
    assert served_guide.text == guide, "/guide.md differs from this checkout's API.md"
    page = http.get("/guide")
    assert page.status_code == 200, f"/guide: got {page.status_code}"
    note("/guide.md serves this checkout's API.md, and /guide the same guide as a web page")


def test_green_7_client_pays_for_an_estimate(
    base_url: str,
    payer: Payer,
    pay_to: str,
    ledger: Ledger | None,
    responses: list[tuple[str, str]],
    report: Report,
    note,
) -> None:
    """Green 7: client/pay.py pays for an estimate and gets 200; a payment above its cap is refused before signing"""
    before = ledger.last_id() if ledger else None
    call = partial(pay.post_estimate, base_url, payer.key, SAMPLES["small"])
    paid = pay_for(f"POST {ESTIMATE_PATH} (small, Green 7)", call, responses, report)[-1]
    settlement = paid.settlement
    assert paid.status_code == 200 and settlement and settlement.success, (
        f"got {paid.status_code}, settlement {settlement.model_dump_json() if settlement else None}"
    )
    tx = receipt(settlement.transaction)
    assert tx["status"] == "0x1", f"transaction status {tx['status']}"
    transfer = (payer.address.lower(), pay_to.lower(), int(ESTIMATE_AMOUNT))
    assert transfer in usdc_transfers(tx), f"no 0.05 USDC transfer payer -> payTo in {usdc_transfers(tx)}"
    note(f"cap {pay.SPEND_CAP}: 200, 0.05 USDC payer -> payTo, status 1 in block {int(tx['blockNumber'], 16)}")

    # The live price is under the $1 cap, so this call lowers the cap below it instead.
    with pytest.raises(PaymentError, match="spend") as refused:
        asyncio.run(pay.post_estimate(base_url, payer.key, SAMPLES["small"], spend_cap=CAP_BELOW_ESTIMATE))
    note(f"cap {CAP_BELOW_ESTIMATE}: refused before signing: {str(refused.value).split('. ')[0]}")
    if ledger is None:
        note(f"no ledger check: {LEDGER_NOT_LOCAL}")
        return
    rows = ledger.rows_after(before)
    assert [row["tx_hash"].lower() for row in rows] == [settlement.transaction.lower()], (
        f"{len(rows)} new ledger rows, want only the paid estimate's"
    )
    note("ledger: one new row, the paid estimate's; none for the refused one")


def test_green_8_cdp_facilitator(request: pytest.FixtureRequest, http: httpx.Client, pay_to: str, note) -> None:
    """Green 8: the CDP facilitator works on Base Sepolia with Espeo's CDP key"""
    facilitator = http.get("/v1/meta").json()["facilitator_url"]
    if facilitator.rstrip("/") != CDP_FACILITATOR_URL:
        pytest.skip(f"the server settles through {facilitator}, not the CDP facilitator")
    note(f"/v1/meta: facilitator {facilitator}")
    # Only now, so a run on another facilitator never pays here. Yellow 2 shares this call.
    paid = request.getfixturevalue("paid_call").last
    settlement = paid.settlement

    assert paid.status_code == 200 and settlement and settlement.success, (
        f"got {paid.status_code}, settlement {settlement.model_dump_json() if settlement else None}"
    )
    assert settlement.network == NETWORK
    tx = receipt(settlement.transaction)
    assert tx["status"] == "0x1", f"transaction status {tx['status']}"
    payer = request.getfixturevalue("payer")
    transfer = (payer.address.lower(), pay_to.lower(), int(AMOUNT))
    assert transfer in usdc_transfers(tx), f"no 0.01 USDC transfer payer -> payTo in {usdc_transfers(tx)}"
    note(f"settled through CDP: transaction {settlement.transaction}, block {int(tx['blockNumber'], 16)}")


# ---------- Value: POST /v1/value ----------


def test_value_1_price(
    request: pytest.FixtureRequest, http: httpx.Client, pay_to: str, payer: Payer, ledger: Ledger | None, note
) -> None:
    """Value 1: POST /v1/value charges amount 60000, and only on a 200 response"""
    unpaid = http.post(VALUE_PATH, json=VALUE_SAMPLES["default"])
    assert unpaid.status_code == 402, f"unpaid: got {unpaid.status_code}, want 402"
    offers = [
        (a.scheme, a.network, a.asset.lower(), a.amount, a.pay_to.lower()) for a in payment_required(unpaid).accepts
    ]
    assert ("exact", NETWORK, USDC.lower(), VALUE_AMOUNT, pay_to.lower()) in offers, f"PAYMENT-REQUIRED offers {offers}"
    note(f"unpaid: 402, PAYMENT-REQUIRED amount {VALUE_AMOUNT}, payTo {pay_to}")

    values: PaidEstimates = request.getfixturevalue("values")
    for name, paid in values.calls.items():
        settlement = paid.settlement
        assert paid.status_code == 200 and settlement and settlement.success, (
            f"{name}: got {paid.status_code}, settlement {settlement.model_dump_json() if settlement else None}"
        )
        tx = receipt(settlement.transaction)
        assert tx["status"] == "0x1", f"{name}: transaction status {tx['status']}"
        transfer = (payer.address.lower(), pay_to.lower(), int(VALUE_AMOUNT))
        assert transfer in usdc_transfers(tx), f"{name}: no 0.06 USDC transfer payer -> payTo in {usdc_transfers(tx)}"
        note(f"{name}: 200, 0.06 USDC payer -> payTo, status 1 in block {int(tx['blockNumber'], 16)}")

    if ledger is None:
        note(f"no ledger check: {LEDGER_NOT_LOCAL}")
        return
    rows = ledger.rows_after(values.ledger_before)
    assert len(rows) == len(values.calls), f"{len(rows)} new ledger rows for {len(values.calls)} value results"
    for row, (name, paid) in zip(rows, values.calls.items(), strict=True):
        assert row["tx_hash"].lower() == paid.settlement.transaction.lower(), name
        assert (row["route"], row["amount"], row["status"]) == (f"POST {VALUE_PATH}", int(VALUE_AMOUNT), "settled"), (
            name
        )
        assert row["price_book_version"] == paid.body["price_book_version"], name
    note(f"ledger: one row per value result, amount {VALUE_AMOUNT}, price book {rows[0]['price_book_version']}")


def test_value_2_no_developer_cost(http: httpx.Client, payer: Payer, ledger: Ledger | None, note) -> None:
    """Value 2: without a developer cost the body is refused with 422, no settlement and no ledger row"""
    body = {"team_size": 6}
    before = ledger.last_id() if ledger else None
    unpaid = http.post(VALUE_PATH, json=body)
    assert unpaid.status_code == 402, f"unpaid: got {unpaid.status_code}, want 402 (no payment, no work)"
    payload = asyncio.run(sign(payer, payment_required(unpaid), {}))  # a real payment for 60000

    response = http.post(VALUE_PATH, json=body, headers={"PAYMENT-SIGNATURE": encode_payment_signature_header(payload)})

    assert response.status_code == 422, f"got {response.status_code}, want 422"
    (problem,) = response.json()["detail"]
    assert problem["loc"] == ["body", "developer_cost_usd_per_month"], problem["loc"]
    assert "no default" in problem["msg"], problem["msg"]
    assert "payment-response" not in response.headers, "the invalid body settled"
    note(f"422 with a signed payment for {VALUE_AMOUNT}: {problem['msg']!r}, no PAYMENT-RESPONSE")
    if ledger is None:
        note(f"no ledger check: {LEDGER_NOT_LOCAL}")
    else:
        assert ledger.rows_after(before) == [], "the invalid body added a ledger row"
        note("no new ledger row")


def test_value_3_fixed_samples(request: pytest.FixtureRequest, http: httpx.Client, note) -> None:
    """Value 3: the fixed value samples give the expected answers in fixtures/value/, with tier and versions"""
    meta = http.get("/v1/meta").json()
    serving = meta["profile_id"]
    if serving not in VALUE_EXPECTED:
        pytest.skip(f"the server values on profile {serving}; the expected answers are for {', '.join(VALUE_EXPECTED)}")
    expected, fixture = VALUE_EXPECTED[serving]
    versions = (expected["default"]["price_book_version"], expected["default"]["evidence_version"])
    if (meta["price_book_version"], meta["evidence_version"]) != versions:
        pytest.skip(
            f"the server serves {meta['price_book_version']} and {meta['evidence_version']}; "
            f"fixtures/value/{fixture} is on {versions[0]} and {versions[1]}"
        )
    values: PaidEstimates = request.getfixturevalue("values")

    for name, paid in values.calls.items():
        assert paid.status_code == 200, f"{name}: got {paid.status_code}"
        served = {k: v for k, v in without_generated_at(paid.body).items() if k != "api_version"}
        assert served == expected[name], f"{name}: the served value result differs from fixtures/value/{fixture}"
        team = paid.body["scenarios"][paid.body["selected"]]["by_billing_model"]["team"]
        assert team["extra_usage"] == "not_estimated", f"{name}: Team extra usage isn't flagged"
        note(
            f"{name}: equal to the expected answer; {paid.body['evidence_tier']} tier, "
            f"{paid.body['evidence_version']}, {paid.body['price_book_version']}; {paid.body['headline']['sentence']}"
        )


# ---------- leak hook: last, over every response of the run ----------


def test_leak_hook(leak_denylist, http: httpx.Client, responses: list[tuple[str, str]], note) -> None:
    """Leak hook: no response contains an entry of the denylist at LEAK_DENYLIST_PATH"""
    if leak_denylist is None:
        pytest.skip("LEAK_DENYLIST_PATH is not set")
    assert leak_denylist.is_file(), "LEAK_DENYLIST_PATH names no file"
    denylist = load_denylist(leak_denylist)
    assert denylist, "the denylist has no entries"
    for route in FREE_ROUTES:
        http.get(route)

    findings = find_leaks(denylist, responses)
    note(f"{len(denylist)} entries checked against {len(responses)} response bodies and payment headers")
    assert not findings, "; ".join(findings)
