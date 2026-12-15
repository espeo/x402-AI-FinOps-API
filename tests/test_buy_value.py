"""The buyer's page, value form (app/buy.html, app/buy.js): the form, the body it sends and the result it shows.

The page's script runs only in a browser. These tests check the markup, the payment the page builds for
POST /v1/value, and, with Node (`tests/buy_view.mjs` runs the script's `valueBody` and `renderValue` on a
bare-bones stand-in for the DOM), the body each form sends and the view of each answer the API serves. The
answers come from the app itself, so the view is tested against what the route returns. Without `node` the
Node tests skip, unless REQUIRE_NODE is set, as in CI. Developer costs typed in these tests are illustrative
figures, not anyone's rates; the page's own default is the public benchmark recorded in
fixtures/benchmark/public-labour-cost.json.
"""

import copy
import json
import math
import os
import re
import shutil
import subprocess
from html.parser import HTMLParser
from pathlib import Path

import pytest
from test_buy import page_payment

from fakes import payment_header

HERE = Path(__file__).resolve().parent
BUY_JS = HERE.parent / "app" / "buy.js"
HARNESS = HERE / "buy_view.mjs"
VALUE = "POST /v1/value"
BENCHMARK_RECORD = HERE.parent / "fixtures" / "benchmark" / "public-labour-cost.json"

# ---------- the form, as the markup has it ----------


class Fields(HTMLParser):
    """The fields of the value form: each input and select by name, each select's option values, each `data-own` block."""

    def __init__(self, markup: str) -> None:
        super().__init__()
        self.fields: dict[str, dict] = {}
        self.options: dict[str, list[str]] = {}
        self.own: dict[str, dict] = {}
        self._select = None
        self.feed(markup)

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if "data-own" in attrs:
            self.own[attrs["data-own"]] = attrs
        if tag in ("input", "select"):
            self.fields[attrs["name"]] = attrs
        if tag == "select":
            self._select = attrs["name"]
            self.options[self._select] = []
        if tag == "option":
            self.options[self._select].append(attrs["value"])

    def handle_endtag(self, tag):
        if tag == "select":
            self._select = None


def value_form(page: str) -> str:
    form = re.search(r'<form[^>]*id="value-form".*?</form>', page, re.DOTALL)
    assert form, "the page has no value form"
    return form.group(0)


def test_the_page_has_a_value_form_priced_by_the_route(client):
    page = client.get("/buy").text

    assert 'data-route="POST /v1/value"' in value_form(page)
    assert 'data-label="Buy the value result"' in value_form(page)
    assert 'id="value-note" role="status"' in page


def test_the_value_form_has_the_fields_the_route_takes(client):
    form = Fields(value_form(client.get("/buy").text))

    assert set(form.fields) == {
        "team_size",
        "duration_weeks",
        "developer_cost_usd_per_hour",
        "hours_per_month",
        "mode",
        "multiplier_kind",
        "billing_model",
        "multiplier_value",
        "share_percent",
        "speedup",
        "seat_type",
        "billing_cycle",
    }
    assert form.options["mode"] == ["same_output", "same_team", "same_budget"]
    assert form.options["multiplier_kind"] == [
        "public_mid",
        "public_low",
        "public_high",
        "custom_value",
        "custom_parts",
    ]
    assert form.options["billing_model"] == ["team", "enterprise", "api"]


def test_the_cost_boxes_are_required_and_the_markup_holds_no_figure_for_them(client):
    """The script fills the benchmark in from its one record (BENCHMARK); the markup carries no copy of it."""
    markup = value_form(client.get("/buy").text)
    fields = Fields(markup).fields

    for name in ("developer_cost_usd_per_hour", "hours_per_month"):
        assert fields[name]["type"] == "number"
        assert "required" in fields[name]
        assert fields[name]["min"] == "0"
        for attribute in ("value", "placeholder", "list"):
            assert attribute not in fields[name], f"a {attribute} would put a figure in {name}"
    assert fields["hours_per_month"]["max"] == "744"
    # No dollar amount anywhere in the form: the price is filled in by the script from /v1/meta.
    assert not re.search(r"\$\s?\d", markup)
    assert 'id="value-benchmark"' in markup, "the place the script writes the benchmark's source"


def test_the_buyers_own_multiplier_fields_start_hidden(client):
    form = Fields(value_form(client.get("/buy").text))

    assert set(form.own) == {"custom_value", "custom_parts"}
    assert all("hidden" in attrs for attrs in form.own.values())


def test_the_value_form_text_is_for_a_client(client):
    """No internal term, rate or client name in the form: the page is public."""
    markup = value_form(client.get("/buy").text)

    assert not re.search(r"\b(rate card|margin|internal|espeo|ledger)\b", markup, re.IGNORECASE)
    assert "not a forecast" in markup


def test_the_script_sends_the_value_route_and_its_fields(client):
    script = client.get("/buy.js").text

    assert '"POST /v1/value"' in script
    assert '"/v1/value"' in script
    for field in (
        "developer_cost_usd_per_month",
        "developer_cost_usd_per_hour",
        "hours_per_month",
        "multiplier",
        "billing_model",
        "team_plan",
    ):
        assert field in script


# ---------- the payment the page builds for POST /v1/value ----------

VALUE_BODIES = {
    "public": {
        "team_size": 8,
        "duration_weeks": 12,
        "developer_cost_usd_per_month": 9000,
        "mode": "same_output",
        "billing_model": "team",
        "team_plan": {"seat_type": "premium", "billing_cycle": "monthly"},
        "multiplier": {"source": "public", "level": "mid"},
    },
    "own multiplier": {
        "team_size": 12,
        "duration_weeks": 26,
        "developer_cost_usd_per_month": 8000.5,
        "mode": "same_team",
        "billing_model": "api",
        "team_plan": {"seat_type": "standard", "billing_cycle": "annual"},
        "multiplier": {"source": "custom", "value": 3},
    },
    "own share and speed-up": {
        "team_size": 8,
        "duration_weeks": 13,
        "developer_cost_usd_per_month": 6000,
        "mode": "same_budget",
        "billing_model": "enterprise",
        "team_plan": {"seat_type": "premium", "billing_cycle": "monthly"},
        "multiplier": {"source": "custom", "share": 0.35, "speedup": 2},
    },
}


@pytest.mark.parametrize("body", VALUE_BODIES.values(), ids=VALUE_BODIES)
def test_a_value_payment_built_as_the_page_builds_it_is_served_and_settled(client, facilitator, ledger, body):
    headers = {"Accept": "application/json"}
    offered = client.post("/v1/value", headers=headers, json=body)
    assert offered.status_code == 402
    assert offered.headers["content-type"].startswith("application/json"), "the page asks for JSON, not the paywall"

    paid = client.post("/v1/value", headers=headers | page_payment(offered), json=body)

    assert paid.status_code == 200, paid.text
    assert "payment-response" in paid.headers
    assert facilitator.verify.call_count == 1
    assert [row["status"] for row in ledger()] == ["settled"]


# ---------- Node: the body each form sends, and the view of each answer ----------


def in_node(forms=(), results=(), costs=()) -> dict:
    """What tests/buy_view.mjs makes of these forms (field name -> typed text) and /v1/value answers (with their `cost`s)."""
    node = shutil.which("node")
    if not node:
        if os.environ.get("REQUIRE_NODE"):
            pytest.fail("REQUIRE_NODE is set, but node is not on PATH")
        pytest.skip("node is not on PATH: it runs the page's value functions")
    done = subprocess.run(
        [node, str(HARNESS), str(BUY_JS)],
        input=json.dumps({"forms": list(forms), "results": list(results), "costs": list(costs)}),
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)


# What a buyer who has typed a cost per hour and the hours sees: every other field at the page's own default.
# 60 an hour for 150 hours is 9000 a month.
FILLED = {
    "team_size": "8",
    "duration_weeks": "12",
    "developer_cost_usd_per_hour": "60",
    "hours_per_month": "150",
    "mode": "same_output",
    "multiplier_kind": "public_mid",
    "billing_model": "team",
    "seat_type": "premium",
    "billing_cycle": "monthly",
}


def typed(**changes) -> dict:
    return FILLED | changes


def body_of(**changes) -> dict:
    answer = in_node(forms=[typed(**changes)])["bodies"][0]
    assert "body" in answer, answer
    return answer["body"]


def cost_of(**changes) -> dict:
    answer = in_node(forms=[typed(**changes)])["bodies"][0]
    assert "cost" in answer, answer
    return answer["cost"]


def problem_of(**changes) -> list[str]:
    answer = in_node(forms=[typed(**changes)])["bodies"][0]
    assert "problem" in answer, answer
    return answer["problem"]


def test_the_form_sends_what_the_buyer_typed():
    assert body_of() == VALUE_BODIES["public"]
    assert body_of(multiplier_kind="public_low")["multiplier"] == {"source": "public", "level": "low"}
    assert body_of(multiplier_kind="public_high")["multiplier"] == {"source": "public", "level": "high"}
    assert body_of(multiplier_kind="custom_value", multiplier_value="3")["multiplier"] == {
        "source": "custom",
        "value": 3,
    }
    own = body_of(multiplier_kind="custom_parts", share_percent="35", speedup="2")["multiplier"]
    assert own == {"source": "custom", "share": 0.35, "speedup": 2}
    assert body_of(mode="same_budget", billing_model="api", seat_type="standard", billing_cycle="annual") | {} == {
        **VALUE_BODIES["public"],
        "mode": "same_budget",
        "billing_model": "api",
        "team_plan": {"seat_type": "standard", "billing_cycle": "annual"},
    }


def test_a_share_in_percent_is_sent_as_the_plain_fraction():
    share = body_of(multiplier_kind="custom_parts", share_percent="33.3", speedup="2")["multiplier"]["share"]

    assert share == 0.333, "not 0.33299999999999996"


def test_the_cost_per_developer_per_month_is_the_hourly_cost_times_the_hours_to_the_cent():
    for rate, hours, monthly in (("60", "150", 9000), ("55.5", "140", 7770), ("33.33", "137.9", 4596.21)):
        sent = body_of(developer_cost_usd_per_hour=rate, hours_per_month=hours)["developer_cost_usd_per_month"]
        assert sent == monthly, (rate, hours)


def test_the_boxes_start_with_the_public_benchmark_and_a_line_says_what_it_comes_to():
    record = json.loads(BENCHMARK_RECORD.read_text())
    defaults = in_node()["defaults"]

    assert defaults["rate"] == "54.47"
    assert defaults["hours"] == "139.5"
    assert defaults["line"] == "That comes to $7,598.57 per developer per month, which is what the paid call sends."
    # A form left at the defaults sends the benchmark's cost, marked as the benchmark.
    left = in_node(forms=[typed(developer_cost_usd_per_hour="54.47", hours_per_month="139.5")])["bodies"][0]
    assert left["body"]["developer_cost_usd_per_month"] == 7598.57
    assert left["cost"] | {} == {
        "hourly": 54.47,
        "hours": 139.5,
        "monthly": 7598.57,
        "rate_source": "benchmark",
        "hours_source": "benchmark",
    }
    assert record["year"] == 2025


def test_a_figure_the_buyer_typed_is_marked_as_theirs_and_the_other_stays_the_benchmark():
    assert cost_of() | {} == {
        "hourly": 60,
        "hours": 150,
        "monthly": 9000,
        "rate_source": "own",
        "hours_source": "own",
    }
    mixed = cost_of(developer_cost_usd_per_hour="70", hours_per_month="139.5")
    assert (mixed["rate_source"], mixed["hours_source"]) == ("own", "benchmark")
    mixed = cost_of(developer_cost_usd_per_hour="54.47", hours_per_month="160")
    assert (mixed["rate_source"], mixed["hours_source"]) == ("benchmark", "own")


def test_the_benchmark_is_held_to_its_recorded_sources():
    """BENCHMARK in the script and fixtures/benchmark/public-labour-cost.json say the same, and the derived figures follow."""
    record = json.loads(BENCHMARK_RECORD.read_text())
    benchmark = in_node()["defaults"]["benchmark"]
    eur = record["hourly_labour_cost"]["eur_per_hour"]
    rate = record["exchange_rate"]["usd_per_eur"]
    hours = record["hours_worked"]

    assert benchmark["year"] == record["year"]
    assert benchmark["eur_per_hour"] == eur
    assert benchmark["usd_per_eur"] == rate
    assert benchmark["thousand_hours"] == hours["thousand_hours"]
    assert benchmark["thousand_employees"] == hours["thousand_employees"]
    assert benchmark["usd_per_hour"] == round(eur * rate, 2)
    assert benchmark["hours_per_month"] == round(hours["thousand_hours"] / hours["thousand_employees"] / 12, 1)
    for source in ("hourly_labour_cost", "hours_worked", "exchange_rate"):
        assert record[source]["source"] and record[source]["url"].startswith("https://")


def test_the_benchmark_notes_name_their_sources_and_say_what_the_figure_is_not():
    notes = in_node()["defaults"]["notes"]

    assert "€48.20" in notes["rate"]
    for word in ("Eurostat", "lc_lci_lev", "ECB", "2025", "not your own", "not developers alone"):
        assert word in notes["rate"], word
    for word in ("Eurostat", "nama_10_a10_e", "139.5", "11.2 billion", "6.70 million"):
        assert word in notes["hours"], word
    for text in notes.values():
        assert not re.search(r"\b(rate card|margin|internal|espeo|ledger)\b", text, re.IGNORECASE)


def test_the_fields_of_the_other_multiplier_kinds_are_ignored():
    stray = {"multiplier_value": "99", "share_percent": "0", "speedup": "0"}

    assert body_of(**stray)["multiplier"] == {"source": "public", "level": "mid"}
    assert body_of(multiplier_kind="custom_value", multiplier_value="2", share_percent="0")["multiplier"]["value"] == 2


def test_every_body_the_form_sends_is_taken_by_the_route(client, facilitator):
    forms = [
        typed(),
        typed(multiplier_kind="public_low", mode="same_team"),
        typed(multiplier_kind="public_high", mode="same_budget", billing_model="enterprise"),
        typed(multiplier_kind="custom_value", multiplier_value="3", billing_model="api"),
        typed(multiplier_kind="custom_parts", share_percent="35", speedup="2", seat_type="standard"),
        typed(developer_cost_usd_per_hour="1000000", hours_per_month="1", team_size="1000", duration_weeks="104"),
        typed(developer_cost_usd_per_hour="0.01", hours_per_month="1", team_size="1", duration_weeks="1"),
        typed(developer_cost_usd_per_hour="1344.08", hours_per_month="744"),  # just under 1,000,000 a month
        typed(developer_cost_usd_per_hour="54.47", hours_per_month="139.5"),  # the benchmark as it stands
        typed(multiplier_kind="custom_value", multiplier_value="1"),
        typed(multiplier_kind="custom_value", multiplier_value="5"),
        typed(multiplier_kind="custom_parts", share_percent="100", speedup="5"),  # exactly 5
        typed(multiplier_kind="custom_parts", share_percent="0.5", speedup="100"),
    ]
    bodies = in_node(forms=forms)["bodies"]

    assert all("body" in answer for answer in bodies), bodies
    for answer in bodies:
        response = client.post("/v1/value", json=answer["body"], headers=payment_header(client, VALUE))
        assert response.status_code == 200, (answer["body"], response.text)


RATE = "developer_cost_usd_per_hour"
HOURS = "hours_per_month"


@pytest.mark.parametrize(
    ("changes", "field", "words"),
    [
        ({RATE: ""}, RATE, ["above 0", "public benchmark"]),
        ({RATE: "0"}, RATE, ["above 0"]),
        ({RATE: "-5"}, RATE, ["above 0"]),
        ({RATE: "1000000.01", HOURS: "1"}, RATE, ["1,000,000"]),
        ({RATE: "7000", HOURS: "744"}, RATE, ["5,208,000", "at most 1,000,000"]),
        ({RATE: "0.001", HOURS: "1"}, RATE, ["at least 0.01"]),
        ({HOURS: ""}, HOURS, ["above 0", "744"]),
        ({HOURS: "0"}, HOURS, ["above 0", "744"]),
        ({HOURS: "-3"}, HOURS, ["744"]),
        ({HOURS: "744.5"}, HOURS, ["at most 744"]),
        ({"team_size": "0"}, "team_size", ["1 to 1000"]),
        ({"team_size": "1001"}, "team_size", ["1 to 1000"]),
        ({"team_size": "2.5"}, "team_size", ["whole number"]),
        ({"duration_weeks": "0"}, "duration_weeks", ["1 to 104"]),
        ({"duration_weeks": "105"}, "duration_weeks", ["1 to 104"]),
        ({"multiplier_kind": "custom_value", "multiplier_value": ""}, "multiplier_value", ["1 to 5"]),
        ({"multiplier_kind": "custom_value", "multiplier_value": "0.9"}, "multiplier_value", ["1 to 5"]),
        ({"multiplier_kind": "custom_value", "multiplier_value": "5.1"}, "multiplier_value", ["1 to 5"]),
        ({"multiplier_kind": "custom_parts", "share_percent": "", "speedup": "2"}, "share_percent", ["above 0", "100"]),
        (
            {"multiplier_kind": "custom_parts", "share_percent": "0", "speedup": "2"},
            "share_percent",
            ["above 0", "100"],
        ),
        ({"multiplier_kind": "custom_parts", "share_percent": "101", "speedup": "2"}, "share_percent", ["100"]),
        ({"multiplier_kind": "custom_parts", "share_percent": "35", "speedup": ""}, "speedup", ["1 to 100"]),
        ({"multiplier_kind": "custom_parts", "share_percent": "35", "speedup": "0.9"}, "speedup", ["1 to 100"]),
        ({"multiplier_kind": "custom_parts", "share_percent": "35", "speedup": "101"}, "speedup", ["1 to 100"]),
        ({"multiplier_kind": "custom_parts", "share_percent": "90", "speedup": "20"}, "share_percent", ["at most 5"]),
        ({"multiplier_kind": "nothing"}, "multiplier_kind", ["pick one"]),
    ],
)
def test_the_form_refuses_a_bad_figure_and_says_the_range(changes, field, words):
    named, message = problem_of(**changes)

    assert named == field
    for word in words:
        assert word in message


@pytest.mark.parametrize(
    "changes",
    [
        {RATE: "0"},
        {RATE: "1000000.01", HOURS: "1"},
        {"multiplier_kind": "custom_value", "multiplier_value": "5.1"},
        {"multiplier_kind": "custom_parts", "share_percent": "35", "speedup": "101"},
        {"multiplier_kind": "custom_parts", "share_percent": "90", "speedup": "20"},
    ],
)
def test_what_the_form_refuses_the_route_refuses_too(client, facilitator, changes):
    """The page's limits are the route's: a figure the page lets through is never the one that fails after signing."""
    body = {
        "team_size": 8,
        "duration_weeks": 12,
        "developer_cost_usd_per_month": float(changes.get(RATE, 60)) * float(changes.get(HOURS, 150)),
    }
    if changes.get("multiplier_kind") == "custom_value":
        body["multiplier"] = {"source": "custom", "value": float(changes["multiplier_value"])}
    if changes.get("multiplier_kind") == "custom_parts":
        body["multiplier"] = {
            "source": "custom",
            "share": float(changes["share_percent"]) / 100,
            "speedup": float(changes["speedup"]),
        }
    assert "problem" in in_node(forms=[typed(**changes)])["bodies"][0]

    refused = client.post("/v1/value", json=body, headers=payment_header(client, VALUE))

    assert refused.status_code == 422
    assert not facilitator.settle.called


# ---------- the result view ----------


class Tables(HTMLParser):
    """The view as text: every table's header and rows (a picked row is flagged), and all the text, tags dropped."""

    def __init__(self, markup: str) -> None:
        super().__init__()
        self.tables: list[dict] = []
        self.words: list[str] = []
        self._cell = None
        self.feed(markup)
        self.text = " ".join(" ".join(self.words).split())

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "table":
            self.tables.append({"head": [], "rows": []})
        elif tag == "tr":
            self.tables[-1]["rows"].append({"picked": attrs.get("class") == "picked", "cells": []})
        elif tag in ("td", "th"):
            self._cell = []

    def handle_endtag(self, tag):
        if tag in ("td", "th") and self._cell is not None:
            cell = "".join(self._cell).strip()
            row = self.tables[-1]["rows"][-1]
            row["cells"].append(cell)
            self._cell = None
        if tag == "thead":
            self.tables[-1]["head"] = self.tables[-1]["rows"].pop()["cells"]

    def handle_data(self, data):
        self.words.append(data)
        if self._cell is not None:
            self._cell.append(data)


@pytest.fixture
def answers(client, facilitator):
    """What the route serves for the page's own bodies, by name: the stub's fixed samples, paid for as the page pays."""
    samples = json.loads((HERE.parent / "fixtures" / "value" / "samples.json").read_text())
    served = {}
    for name, body in samples.items():
        if name == "_comment":
            continue
        response = client.post("/v1/value", json=body, headers=payment_header(client, VALUE))
        assert response.status_code == 200, response.text
        served[name] = response.json()
    return served


def view(result: dict, cost: dict | None = None) -> Tables:
    return Tables(in_node(results=[result], costs=[cost])["views"][0])


def benchmark_cost() -> dict:
    """The `cost` the form hands the view when the buyer leaves both boxes at the benchmark."""
    return cost_of(developer_cost_usd_per_hour="54.47", hours_per_month="139.5")


def hours_text(value: float) -> str:
    return f"{value:,.2f}".rstrip("0").rstrip(".")


def share_text(value: float) -> str:
    return f"{math.floor(value * 1000 + 0.5) / 10:g}%"


def usd(value: float) -> str:
    return f"${value:,.2f}"


def test_the_view_puts_the_baseline_next_to_the_cost_with_ai(answers):
    result = answers["default"]
    headline = result["headline"]
    seen = view(result)

    assert "Without AI" in seen.text
    assert usd(result["baseline"]["developer_cost_usd"]) in seen.text
    assert usd(headline["total_usd"]) in seen.text
    assert f"{headline['developers']} developers" in seen.text
    assert "Team plan" in seen.text
    assert result["label"] in seen.text


def test_the_view_gives_the_extra_cost_and_the_extra_output_when_ai_costs_more(answers):
    result = answers["default"]
    headline = result["headline"]
    assert headline["saving_usd"] < 0 < headline["extra_output_developer_months"]
    seen = view(result)

    assert "Extra cost" in seen.text
    assert usd(-headline["saving_usd"]) in seen.text
    assert f"{headline['extra_output_developer_months']} developer-months of extra output" in seen.text


def test_the_view_gives_the_saving_when_ai_costs_less(answers):
    result = answers["custom_value"]
    headline = result["headline"]
    assert headline["saving_usd"] > 0
    seen = view(result)

    assert "Saving" in seen.text
    assert usd(headline["saving_usd"]) in seen.text
    assert "Extra cost" not in seen.text


def test_the_view_covers_every_edge_of_the_answer():
    """Money and output that are zero or negative, and a break-even no multiplier reaches, read right."""
    result = json.loads((HERE.parent / "fixtures" / "value" / "expected.json").read_text())["default"]
    result = copy.deepcopy(result) | {"generated_at": "2026-11-18T09:00:00Z", "api_version": "v1"}
    result["headline"] |= {"saving_usd": 0.0, "extra_output_developer_months": -1.5, "break_even_multiplier": None}
    result["headline"]["sentence"] = "No multiplier makes AI pay for itself."
    result["break_even"]["team"]["multiplier"] = None
    del result["scenarios"]["mid"]["by_billing_model"]["team"]["extra_usage"]

    seen = view(result)

    assert "Saving" in seen.text and "$0.00" in seen.text
    assert "1.5 developer-months less output" in seen.text
    assert "Break-even multiplier: none" in seen.text
    assert "No multiplier makes AI pay for itself." in seen.text
    assert "none pays" in str(seen.tables)


def test_the_view_shows_low_mid_and_high_with_the_baseline_first(answers):
    result = answers["default"]
    seen = view(result)

    levels = next(t for t in seen.tables if t["head"][0] == "Scenario")
    assert [row["cells"][0] for row in levels["rows"]] == ["Without AI", "Low", "Mid", "High"]
    assert [row["cells"][0] for row in levels["rows"] if row["picked"]] == ["Mid"]
    for row, level in zip(levels["rows"][1:], ("low", "mid", "high"), strict=True):
        cost = result["scenarios"][level]["by_billing_model"]["team"]
        assert row["cells"][1] == f"{result['scenarios'][level]['multiplier']['value']:g}"
        assert row["cells"][2] == str(cost["developers"])
        assert row["cells"][3] == usd(cost["total_usd"])
        extra = cost["extra_output_developer_months"]
        assert row["cells"][5] == f"{cost['output_developer_months']:g}" + (f" (+{extra:g})" if extra else "")
    assert levels["rows"][0]["cells"][5] == f"{result['baseline']['output_developer_months']:g}"


def test_the_view_shows_the_break_even_multiplier_and_its_sentence(answers):
    for name, result in answers.items():
        headline = result["headline"]
        seen = view(result)

        assert f"Break-even multiplier: {headline['break_even_multiplier']}." in seen.text, name
        assert headline["sentence"] in seen.text, name
        billing = next(t for t in seen.tables if t["head"][0] == "Billing model")
        assert billing["head"][-1] == "Break-even multiplier"
        assert [row["cells"][-1] for row in billing["rows"]] == [
            f"{result['break_even'][model]['multiplier']:g}" for model in ("api", "team", "enterprise")
        ], name


def test_the_view_names_the_evidence_tier_and_both_versions(answers):
    public = view(answers["default"]).text
    own = view(answers["custom_value"]).text

    for seen, result in ((public, answers["default"]), (own, answers["custom_value"])):
        assert result["evidence_version"] in seen
        assert result["price_book_version"] in seen
    assert "Public: the multiplier comes from published studies" in public
    assert "Custom: the headline multiplier is your own" in own


def test_on_team_extra_usage_is_shown_as_not_estimated(answers):
    team = view(answers["default"])
    elsewhere = view(answers["public_low_api"])  # headline on the API billing model

    assert "usage beyond the plan's limits is billed as extra usage. This result doesn't estimate it" in team.text
    assert "usage beyond the plan's limits is billed as extra usage" not in elsewhere.text
    for seen in (team, elsewhere):
        billing = next(t for t in seen.tables if t["head"][0] == "Billing model")
        flagged = {row["cells"][0] for row in billing["rows"] if "extra usage not estimated" in row["cells"][0]}
        assert flagged == {"Team planextra usage not estimated"}, "the flag is on Team and on no other billing model"


def test_the_view_marks_the_buyers_own_figures(answers):
    ratio = view(answers["custom_value"])
    parts = view(answers["share_speedup"])

    for seen in (ratio, parts):
        assert "your own" in seen.text
        levels = next(t for t in seen.tables if t["head"][0] == "Scenario")
        assert [row["cells"][0] for row in levels["rows"]] == ["Without AI", "Low", "Mid", "High", "Customyour own"]
        assert [row["cells"][0] for row in levels["rows"] if row["picked"]] == ["Customyour own"]
    assert "your own 2, given directly" in ratio.text
    assert "from AI affecting 40% of the work and making it 3× faster" in parts.text


def test_the_view_marks_a_typed_cost_per_hour_and_hours_as_the_buyers_own(answers):
    own = view(answers["default"], cost_of())

    assert re.search(r"Cost per developer-hour\s+\$60\.00\s+your own", own.text)
    assert re.search(r"Hours per developer per month\s+150\s+your own", own.text)
    assert "public benchmark" not in own.text
    assert "Eurostat" not in own.text, "a figure the buyer typed needs no source"
    mixed = view(answers["default"], cost_of(developer_cost_usd_per_hour="54.47", hours_per_month="160"))
    assert re.search(r"Cost per developer-hour\s+\$54\.47\s+public benchmark", mixed.text)
    assert re.search(r"Hours per developer per month\s+160\s+your own", mixed.text)
    assert "lc_lci_lev" in mixed.text and "nama_10_a10_e" not in mixed.text


def test_the_view_marks_the_benchmark_as_one_and_names_where_it_comes_from(answers):
    seen = view(answers["default"], benchmark_cost())

    assert re.search(r"Cost per developer-hour\s+\$54\.47\s+public benchmark", seen.text)
    assert re.search(r"Hours per developer per month\s+139\.5\s+public benchmark", seen.text)
    raw = in_node(results=[answers["default"]], costs=[benchmark_cost()])["views"][0]
    assert 'class="tag own"' not in raw, "a public result with the benchmark has nothing of the buyer's"
    assert raw.count('class="tag bench"') == 2
    notes = in_node()["defaults"]["notes"]
    assert notes["rate"] in seen.text and notes["hours"] in seen.text
    assert seen.text.index("Where the figures come from") < seen.text.index(notes["rate"])


def test_a_public_result_has_no_own_row_and_marks_only_the_two_cost_figures(answers):
    seen = view(answers["default"], cost_of())
    levels = next(t for t in seen.tables if t["head"][0] == "Scenario")

    assert [row["cells"][0] for row in levels["rows"]] == ["Without AI", "Low", "Mid", "High"]
    assert seen.text.count("your own") == 2, "the cost per hour and the hours"
    assert view(answers["default"]).text.count("your own") == 0, "and nothing without them"


def hourly_table(seen: Tables) -> dict:
    return next(
        t for t in seen.tables if t["head"][0] == "Billing model" and t["head"][-1] == "Share of a month's hours"
    )


def test_the_view_compares_the_ai_cost_per_developer_with_the_hourly_rate(answers):
    result = answers["default"]
    cost = benchmark_cost()
    seen = view(result, cost)
    table = hourly_table(seen)
    selected = result["scenarios"][result["selected"]]["by_billing_model"]
    months = result["period"]["months"]

    assert table["head"] == [
        "Billing model",
        "AI cost per developer per month",
        "Equal to developer-hours",
        "Share of a month's hours",
    ]
    assert [row["cells"][0].removesuffix("extra usage not estimated") for row in table["rows"]] == [
        "API, pay as you go",
        "Team plan",
        "Enterprise plan",
    ]
    for row, model in zip(table["rows"], ("api", "team", "enterprise"), strict=True):
        per_developer = selected[model]["ai_cost_usd"] / months / selected[model]["developers"]
        hours = per_developer / cost["hourly"]
        assert row["cells"][1] == usd(round(per_developer, 2)), model
        assert row["cells"][2] == f"{hours_text(hours)} hours", model
        assert row["cells"][3] == share_text(hours / cost["hours"]), model
    assert [row["cells"][0] for row in table["rows"] if row["picked"]] == ["Team planextra usage not estimated"]
    team = selected["team"]
    hours = team["ai_cost_usd"] / months / team["developers"] / cost["hourly"]
    assert (
        f"At $54.47 an hour, the AI for each developer costs as much as {hours_text(hours)} hours of developer time a month"
        in seen.text
    )
    assert f"That is {share_text(hours / cost['hours'])} of the 139.5 hours a developer works in a month." in seen.text


def test_the_hourly_comparison_follows_the_buyers_rate_and_hours(answers):
    result = answers["default"]
    low = hourly_table(view(result, cost_of(developer_cost_usd_per_hour="30", hours_per_month="150")))
    high = hourly_table(view(result, cost_of(developer_cost_usd_per_hour="120", hours_per_month="150")))

    low_hours = float(low["rows"][1]["cells"][2].removesuffix(" hours").replace(",", ""))
    high_hours = float(high["rows"][1]["cells"][2].removesuffix(" hours").replace(",", ""))
    assert low_hours == pytest.approx(high_hours * 4, rel=0.01), "a quarter of the rate is four times the hours"
    # The same AI cost per developer, whatever the rate.
    assert low["rows"][1]["cells"][1] == high["rows"][1]["cells"][1]


def test_the_hourly_comparison_is_left_out_without_the_cost_and_dashes_a_team_of_none(answers):
    assert not any(t["head"][-1] == "Share of a month's hours" for t in view(answers["default"]).tables)
    assert "Against the hourly rate" not in view(answers["default"]).text

    result = copy.deepcopy(answers["default"])
    for scenario in result["scenarios"].values():
        for cost in scenario["by_billing_model"].values():
            cost["developers"] = 0
    seen = view(result, benchmark_cost())
    assert {tuple(row["cells"][1:]) for row in hourly_table(seen)["rows"]} == {("—", "—", "—")}
    assert "At $54.47 an hour" not in seen.text


def test_the_view_gives_the_period_the_mode_and_the_leave_outs(answers):
    result = answers["share_speedup"]
    seen = view(result)

    assert f"{result['period']['weeks']} weeks ({result['period']['months']:g} months)" in seen.text
    assert "Same team, more output" in seen.text
    for note in result["assumptions"]["notes"]:
        assert note in seen.text
    assert "What this leaves out" in seen.text


def test_the_view_adds_no_figure_of_its_own_without_the_hourly_comparison(answers):
    """With no hourly cost, every amount on screen is one of the answer's: the page makes no calculation of its own."""
    result = answers["same_budget_high"]
    seen = view(result)
    shown = set(re.findall(r"\$[\d,]+\.\d\d", seen.text))

    def numbers(node):
        if isinstance(node, dict):
            for value in node.values():
                yield from numbers(value)
        elif isinstance(node, list):
            for value in node:
                yield from numbers(value)
        elif isinstance(node, (int, float)) and not isinstance(node, bool):
            yield usd(abs(node))

    assert shown <= set(numbers(result))
