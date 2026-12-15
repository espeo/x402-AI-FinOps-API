"""The buyer's page (app/buy.py): /buy and /buy.js are free, and the payment the page builds is one the API takes.

The script itself runs only in a browser. These tests check what the server side can: the page is
served free and locked down, a PAYMENT-SIGNATURE shaped as buy.js shapes it (the decoded 402
offer passed back as it came, a lower-case `from` as wallets report it, standard base64) is decoded,
verified and settled like the agent client's, and /buy/models.json, which feeds the price form's
suggestions and its no-match warning, names what the paid route would serve and never a price.
"""

import base64
import json
from pathlib import Path

import pytest

from fakes import FIXTURE_SNAPSHOTS, PAYER, payment_header

PAGE_SCRIPT_PARTS = ("PAYMENT-REQUIRED", "PAYMENT-SIGNATURE", "PAYMENT-RESPONSE", "eth_signTypedData_v4")


def test_buy_page_is_free_and_locked_down(client, facilitator):
    response = client.get("/buy")

    assert response.status_code == 200
    assert response.headers["content-type"] == "text/html; charset=utf-8"
    policy = response.headers["content-security-policy"]
    assert policy.startswith("default-src 'none';")
    assert "script-src 'self';" in policy
    # The page's own script talks only to this origin. Coinbase Wallet's in-page provider reads the chain
    # through Coinbase's two hosts (review F7); nothing else, and no wildcard.
    assert "connect-src 'self' https://chain-proxy.wallet.coinbase.com wss://www.walletlink.org;" in policy
    assert "*" not in policy
    assert "unsafe-eval" not in policy
    assert "payment-required" not in response.headers
    assert not facilitator.verify.called
    page = response.text
    assert '<script src="/buy.js" defer></script>' in page
    assert "<script>" not in page, "inline scripts would break the policy"
    for route in ("GET /v1/token-prices", "POST /v1/estimate"):
        assert f'data-route="{route}"' in page
    assert 'href="/guide"' in page


def test_buy_script_is_served(client, facilitator):
    response = client.get("/buy.js")

    assert response.status_code == 200
    assert response.headers["content-type"] == "text/javascript; charset=utf-8"
    for part in PAGE_SCRIPT_PARTS:
        assert part in response.text
    assert "payment-required" not in response.headers
    assert not facilitator.verify.called


def test_guide_links_to_the_buy_page(client):
    assert 'href="/buy"' in client.get("/guide").text


def page_payment(offer_response) -> dict[str, str]:
    """PAYMENT-SIGNATURE as buy.js builds it from a 402, with a placeholder signature the fake facilitator accepts."""
    required = json.loads(base64.b64decode(offer_response.headers["payment-required"]))
    offer = next(o for o in required["accepts"] if o["scheme"] == "exact" and o["network"] == "eip155:84532")
    payload = {
        "x402Version": 2,
        "payload": {
            "authorization": {
                "from": PAYER.lower(),
                "to": offer["payTo"],
                "value": str(offer["amount"]),
                "validAfter": "0",
                "validBefore": "9999999999",
                "nonce": "0x" + "22" * 32,
            },
            "signature": "0x" + "11" * 65,
        },
        "accepted": offer,
        "resource": required["resource"],
    }
    if "extensions" in required:
        payload["extensions"] = required["extensions"]
    return {"PAYMENT-SIGNATURE": base64.b64encode(json.dumps(payload).encode()).decode()}


@pytest.mark.parametrize(
    ("method", "path", "body"),
    [
        ("GET", "/v1/token-prices?vendor=anthropic", None),
        (
            "POST",
            "/v1/estimate",
            {
                "team_size": 8,
                "duration_weeks": 13,
                "billing_model": "team",
                "team_plan": {"seat_type": "premium", "billing_cycle": "monthly"},
            },
        ),
        (
            "POST",
            "/v1/estimate",
            {
                "team_size": 8,
                "duration_weeks": 13,
                "billing_model": "team",
                "team_plan": {"seat_type": "premium", "billing_cycle": "monthly"},
                "usage_profile": "vendor_figure",
            },
        ),
    ],
    ids=["token-prices", "estimate", "estimate-generally-accepted-usage"],
)
def test_payment_built_as_the_page_builds_it_is_served_and_settled(client, facilitator, ledger, method, path, body):
    headers = {"Accept": "application/json"}
    offered = client.request(method, path, headers=headers, json=body)
    assert offered.status_code == 402
    assert offered.headers["content-type"].startswith("application/json"), "the page asks for JSON, not the paywall"

    paid = client.request(method, path, headers=headers | page_payment(offered), json=body)

    assert paid.status_code == 200, paid.text
    assert "payment-response" in paid.headers
    assert facilitator.verify.call_count == 1
    sent = json.loads(facilitator.verify.calls[0].request.content)
    assert sent["paymentPayload"]["payload"]["authorization"]["from"] == PAYER.lower()
    assert [row["status"] for row in ledger()] == ["settled"]


# ---------- the price form's suggestions: GET /buy/models.json ----------

FIXTURE_MODELS = [
    "claude-fable-5",
    "claude-fable-5-1",
    "claude-fable-5-2",
    "claude-haiku-4-5",
    "claude-haiku-5-5",  # two rows, one per prompt-length tier
    "claude-opus-4-5",
    "claude-opus-4-6",
    "claude-opus-4-7",
    "claude-opus-4-8",
    "claude-opus-5",
    "claude-opus-5-5",
    "claude-sonnet-4-6",
    "claude-sonnet-5",
    "claude-sonnet-5-5",
]


def newer_snapshot(folder: Path) -> None:
    """A newer snapshot file: the fixture with two vendors added, one of whose rows is stale, and one stale Anthropic row.

    openai: claude-fable-5 (current). aws_bedrock: claude-fable-5-1 (stale only). anthropic: claude-haiku-4-5 stale.
    """
    data = json.loads((FIXTURE_SNAPSHOTS / "token-prices-2026-11-19.json").read_text())
    data["snapshot_date"] = "2026-11-26"
    items = data["items"]
    items[0] |= {"vendor": "openai", "provider_id": "openai_global"}
    items[1] |= {"vendor": "aws_bedrock", "provider_id": "aws_bedrock_us", "is_stale": True}
    items[3]["is_stale"] = True  # claude-haiku-4-5; items[2] is now claude-fable-5-2
    (folder / "token-prices-2026-11-26.json").write_text(json.dumps(data))


def hints(client, query: str = "") -> dict:
    response = client.get(f"/buy/models.json{query}")
    assert response.status_code == 200, response.text
    return response.json()


def test_model_hints_are_free_and_name_the_snapshot_vendors_and_models(client, facilitator):
    response = client.get("/buy/models.json")

    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-cache", "a new snapshot shows without a stale copy"
    assert "payment-required" not in response.headers
    assert not facilitator.verify.called
    assert response.json() == {
        "snapshot_date": "2026-11-19",
        "vendors": ["anthropic"],
        "models": FIXTURE_MODELS,
        "count": 15,
    }


def test_model_hints_never_show_a_price(client, snapshot_dir):
    newer_snapshot(snapshot_dir)
    for query in ("", "?include_stale=true", "?vendor=openai&model=fable"):
        body = hints(client, query)
        assert set(body) == {"snapshot_date", "vendors", "models", "count"}
        assert all(isinstance(name, str) for name in body["vendors"] + body["models"])


def test_model_hints_follow_a_new_snapshot(client, snapshot_dir):
    newer_snapshot(snapshot_dir)

    body = hints(client)

    assert body["snapshot_date"] == "2026-11-26"
    assert body["vendors"] == ["anthropic", "openai"], "aws_bedrock has only a stale row"


def test_model_hints_list_the_models_of_the_picked_vendors(client, snapshot_dir):
    newer_snapshot(snapshot_dir)

    assert hints(client, "?vendor=openai")["models"] == ["claude-fable-5"]
    assert hints(client, "?vendor=OpenAI,nobody")["models"] == ["claude-fable-5"], "any case, unknown names ignored"
    assert hints(client, "?vendor=nobody")["models"] == []
    every = hints(client)["models"]
    assert every[0] == "claude-fable-5", "no vendor picked: every vendor's models"
    assert "claude-sonnet-5-5" in every
    # The vendor list stays whole, so another vendor can still be added.
    assert hints(client, "?vendor=openai")["vendors"] == ["anthropic", "openai"]
    # The model text narrows the count, not the list the browser filters as the buyer types.
    assert hints(client, "?vendor=anthropic&model=opus")["models"] == hints(client, "?vendor=anthropic")["models"]


def test_model_hints_show_stale_rows_only_when_asked(client, snapshot_dir):
    newer_snapshot(snapshot_dir)

    current = hints(client)
    with_stale = hints(client, "?include_stale=true")

    assert "claude-fable-5-1" not in current["models"]
    assert "claude-haiku-4-5" not in current["models"]
    assert {"claude-fable-5-1", "claude-haiku-4-5"} <= set(with_stale["models"])
    assert with_stale["vendors"] == ["anthropic", "aws_bedrock", "openai"]
    assert hints(client, "?vendor=aws_bedrock")["count"] == 0
    assert hints(client, "?vendor=aws_bedrock&include_stale=true")["models"] == ["claude-fable-5-1"]


@pytest.mark.parametrize(
    "query",
    ["vendor=anthropic&model=haiku", "vendor=anthropic&model=HAIKU-5&include_stale=true", "model=opus", ""],
)
def test_model_hints_count_what_the_paid_call_returns(client, facilitator, query):
    paid = client.get(f"/v1/token-prices?{query}", headers=payment_header(client))
    assert paid.status_code == 200

    assert hints(client, f"?{query}")["count"] == paid.json()["count"] > 0


@pytest.mark.parametrize("query", ["vendor=openai", "vendor=anthropic&model=gpt", "model=nothing-like-this"])
def test_model_hints_count_zero_when_nothing_matches(client, query):
    """The page warns before the wallet signs when the count is 0: the report would be empty."""
    assert hints(client, f"?{query}")["count"] == 0


@pytest.mark.parametrize("query", ["vendor=anthropic;openai", "model=", "vendors=anthropic", "include_stale=maybe"])
def test_model_hints_refuse_what_the_paid_route_refuses(client, facilitator, query):
    assert client.get(f"/buy/models.json?{query}").status_code == 422
    assert client.get(f"/v1/token-prices?{query}", headers=payment_header(client)).status_code == 422


def test_model_hints_without_a_snapshot_are_unavailable_and_the_page_still_loads(client, snapshot_dir):
    for path in snapshot_dir.iterdir():
        path.unlink()

    assert client.get("/buy/models.json").status_code == 503
    assert client.get("/buy").status_code == 200


def test_the_price_form_offers_the_suggestions(client):
    page = client.get("/buy").text
    script = client.get("/buy.js").text

    assert 'list="vendor-options"' in page
    assert 'list="model-options"' in page
    assert '<datalist id="vendor-options">' in page
    assert '<datalist id="model-options">' in page
    assert 'id="token-prices-note" role="status"' in page
    assert "openai" not in page, "no vendor the snapshot may lack is named in the page itself"
    assert '"/buy/models.json"' in script


# ---------- the estimate form's "Generally accepted usage" box ----------


def test_the_estimate_form_offers_generally_accepted_usage(client):
    """The box is off by default; ticked, the body names the vendor-figure profile, and the report shows its source and steps."""
    page = client.get("/buy").text
    script = client.get("/buy.js").text

    form = page[page.index('id="estimate-form"') : page.index("</form>", page.index('id="estimate-form"'))]
    assert '<input type="checkbox" name="usage_profile" value="vendor_figure"' in form
    assert "Generally accepted usage</label>" in form
    assert "checked" not in form.split('name="usage_profile"', 1)[1].split(">", 1)[0], "unticked by default"
    assert "$13 per developer per active day" in form
    assert '...(form.elements.usage_profile.checked ? { usage_profile: "vendor_figure" } : {})' in script
    assert '"How the usage was derived"' in script
    assert "The page has no date" in script


# ---------- the status while a purchase runs ----------


def test_a_purchase_shows_its_status_before_the_wallet_is_asked(client):
    """The status section comes into view when a purchase starts, and the signing step says where to look.

    A wallet window that stays behind the browser otherwise leaves the buyer at a form where nothing seems to happen.
    """
    script = client.get("/buy.js").text
    body = script[script.index("const buy = async") : script.index("// Unlocked, a form's button")]

    assert 'const showStatus = () => $("result").scrollIntoView(' in body
    first = body.index("showStatus();")
    assert body.index('status("Checking your wallet…")') < first < body.index("try {"), (
        "shown before the first wallet or API call"
    )
    hint = body.index("If no wallet window opened, click your wallet's icon in the browser's toolbar.")
    assert hint < body.index("showStatus();", hint) < body.index("await sign(offer)"), (
        "shown again right before the wallet is asked to sign"
    )
