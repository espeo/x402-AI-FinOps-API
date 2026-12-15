"""Build the calculation template, `template/cost-estimate.xlsx` (SPEC §8, Green check 4).

The workbook reproduces `POST /v1/estimate` (SPEC §4.3) with spreadsheet formulas, so anyone can
check an estimate without calling the API. Its prices and profiles come from `template/data.json`;
the three fixed samples and the API's answers to them come from `fixtures/estimate/`.

    uv run python template/build.py          # writes the workbook, then recalculates it with LibreOffice

Recalculating stores every formula's value in the file, so a viewer that never calculates (a file
preview, `openpyxl` with `data_only=True`) shows the numbers. It needs LibreOffice's `soffice` on
PATH; `--no-recalc` skips it, and Excel recalculates on open either way.
"""

import argparse
import json
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.datavalidation import DataValidation
from openpyxl.worksheet.worksheet import Worksheet

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "template" / "data.json"
FIXTURES = ROOT / "fixtures" / "estimate"
WORKBOOK = ROOT / "template" / "cost-estimate.xlsx"

CLASSES = ("input", "output", "cache_write_5m", "cache_write_1h", "cache_read")
# The three fixed samples (SPEC §8, Green 4): sheet name and key in fixtures/estimate/*.json.
SAMPLES = (("Small", "small"), ("Default", "default"), ("Maximum mix", "maximum_mix"))
OWN_SHEET = "Your estimate"
# The API's answers, one fixture per profile kind: expected.json for the illustrative profile the
# API serves by default, and expected_vendor_figure.json for the vendor-figure profile (each sample
# plus `usage_profile: "vendor_figure"`).
ANSWERS = {
    "illustrative": "expected.json",
    "vendor_figure": "expected_vendor_figure.json",
}
NOT_RETURNED = "not returned"
PROFILE_CELL = "B6"  # on every calculation sheet: the usage profile it estimates on

FONT = "Arial"
INPUT_FILL = PatternFill("solid", fgColor="FFFF00")
HEAD_FILL = PatternFill("solid", fgColor="D9D9D9")
BLUE, GREEN, BLACK = "0000FF", "008000", "000000"
TOKENS, USD, RATE, SHARE = "#,##0", "$#,##0.00", "$#,##0.000", "0.0000"
ZERO_DASH = {TOKENS: '#,##0;-#,##0;"–"', USD: '$#,##0.00;-$#,##0.00;"–"', SHARE: '0.0000;-0.0000;"–"'}


def font(color: str = BLACK, bold: bool = False, size: int = 10, italic: bool = False) -> Font:
    return Font(name=FONT, color=color, bold=bold, size=size, italic=italic)


def put(
    ws: Worksheet,
    ref: str,
    value,
    *,
    fmt: str | None = None,
    color: str = BLACK,
    bold: bool = False,
    fill: PatternFill | None = None,
    italic: bool = False,
) -> None:
    cell = ws[ref]
    cell.value = value
    cell.font = font(color, bold, italic=italic)
    if fmt:
        cell.number_format = fmt
    if fill:
        cell.fill = fill


def heading(ws: Worksheet, row: int, text: str, width: int = 4) -> None:
    for col in range(1, width + 1):
        ws.cell(row, col).fill = HEAD_FILL
    put(ws, f"A{row}", text, bold=True, fill=HEAD_FILL)


# ---------- the data sheets ----------


def prices_sheet(wb: Workbook, book: dict, seats: dict) -> dict:
    """Prices: the price-book version's list prices and the public seat price list."""
    ws = wb.create_sheet("Prices")
    put(ws, "A1", "List prices", bold=True)
    ws["A1"].font = font(bold=True, size=14)
    put(ws, "A2", "Price-book version")
    put(ws, "B2", book["version"], color=BLUE)
    put(
        ws,
        "A3",
        f"Token rates in {book['unit']}. Models with a long-prompt tier pay its rates on the profile's "
        "long-prompt share of tokens.",
        italic=True,
    )
    heading(ws, 5, "Model", 12)
    head = [*CLASSES, "Long prompt over (tokens)", *(f"{c} (long prompt)" for c in CLASSES)]
    for col, text in enumerate(head, start=2):
        put(ws, f"{get_column_letter(col)}5", text, bold=True, fill=HEAD_FILL)
    rows = {}
    for row, (model, rates) in enumerate(book["models"].items(), start=6):
        rows[model] = row
        put(ws, f"A{row}", model)
        for col, c in enumerate(CLASSES, start=2):
            put(ws, f"{get_column_letter(col)}{row}", rates[c], fmt=RATE, color=BLUE)
        tier = rates.get("long_prompt")
        if tier:
            put(ws, f"G{row}", tier["over_tokens"], fmt=TOKENS, color=BLUE)
            for col, c in enumerate(CLASSES, start=8):
                put(ws, f"{get_column_letter(col)}{row}", tier[c], fmt=RATE, color=BLUE)
    row = max(rows.values()) + 2
    put(ws, f"A{row}", "Web search, USD per 1,000 requests")
    put(ws, f"B{row}", book["web_search_usd_per_1k"], fmt=USD, color=BLUE)
    web = f"Prices!$B${row}"

    row += 2
    heading(ws, row, "Seat price list, USD per seat per month", 3)
    put(ws, f"B{row}", "annual", bold=True, fill=HEAD_FILL)
    put(ws, f"C{row}", "monthly", bold=True, fill=HEAD_FILL)
    seat_rows = {}
    for seat_type in ("standard", "premium"):
        row += 1
        seat_rows[seat_type] = row
        put(ws, f"A{row}", f"Team {seat_type}")
        put(ws, f"B{row}", seats["team"][seat_type]["annual"], fmt=USD, color=BLUE)
        put(ws, f"C{row}", seats["team"][seat_type]["monthly"], fmt=USD, color=BLUE)
    row += 1
    put(ws, f"A{row}", "Enterprise seat (billed annually), plus usage at API list price")
    put(ws, f"B{row}", seats["enterprise"]["seat_annual"], fmt=USD, color=BLUE)
    enterprise = f"Prices!$B${row}"
    row += 1
    team = seats["team"]["seats"]
    put(
        ws,
        f"A{row}",
        f"Seat limits, recorded but not applied: Team {team['min']} to {team['max']} seats, "
        f"Enterprise at least {seats['enterprise']['seats']['min']} seats",
        italic=True,
    )
    row += 1
    put(ws, f"A{row}", "Seat prices verified on")
    put(ws, f"B{row}", seats["verified_on"], color=BLUE)
    verified = f"Prices!$B${row}"
    row += 1
    put(ws, f"A{row}", "Source")
    put(ws, f"B{row}", seats["source"], color=BLUE)

    ws.column_dimensions["A"].width = 30
    for col in range(2, 13):
        ws.column_dimensions[get_column_letter(col)].width = 16
    return {
        "rows": rows,
        "web": web,
        "enterprise": enterprise,
        "verified": verified,
        "version": "Prices!$B$2",
        "seat_rows": seat_rows,
    }


PROFILE_FIELDS = (
    # (key, label, number format)
    ("kind", "Kind", None),
    ("label", "Label", None),
    ("window.start", "Measured from", None),
    ("window.end", "Measured to", None),
    ("window.days", "Days in the window", TOKENS),
    ("window.active_days", "Active days in the window", TOKENS),
    *((f"tokens.{c}", f"Tokens per active day: {c}", TOKENS) for c in CLASSES),
    ("web_search_per_active_day", "Web searches per active day", "0.0000"),
    ("active_days_per_week", "Active days per developer-week", "0.0000"),
    ("cache_hit_rate", "Cache hit rate (default)", "0.0000000000"),
    ("write_1h_share", "1-hour cache-write share (default)", "0.0000000000"),
    ("long_prompt_over_tokens", "Long prompt: over this many prompt tokens", TOKENS),
    ("long_prompt_share", "Long prompt: share of tokens", SHARE),
)


def profile_value(profile: dict, key: str):
    if key.startswith("window."):
        window = profile["window"]
        return window[key.split(".", 1)[1]] if window else "—"
    if key.startswith("tokens."):
        return profile["tokens_per_active_day"][key.split(".", 1)[1]]
    return profile[key]


def profiles_sheet(wb: Workbook, profiles: list[dict], models: list[str]) -> dict:
    """Profiles: each usage profile's aggregates, one column per profile."""
    ws = wb.create_sheet("Profiles")
    put(ws, "A1", "Usage profiles", bold=True)
    ws["A1"].font = font(bold=True, size=14)
    put(
        ws,
        "A2",
        "Per active developer-day, as the API returns them in assumptions.usage_profile. A calculation "
        "sheet picks one by its id.",
        italic=True,
    )
    last = get_column_letter(1 + len(profiles))
    heading(ws, 3, "Profile id", 1 + len(profiles))
    for col, profile in enumerate(profiles, start=2):
        put(ws, f"{get_column_letter(col)}3", profile["profile_id"], bold=True, fill=HEAD_FILL)
    rows = {}
    row = 3
    for key, label, fmt in PROFILE_FIELDS:
        row += 1
        rows[key] = row
        put(ws, f"A{row}", label)
        for col, profile in enumerate(profiles, start=2):
            put(ws, f"{get_column_letter(col)}{row}", profile_value(profile, key), fmt=fmt, color=BLUE)
    row += 2
    heading(ws, row, "Default model mix", 1 + len(profiles))
    mix_rows = {}
    for model in models:
        row += 1
        mix_rows[model] = row
        put(ws, f"A{row}", model)
        for col, profile in enumerate(profiles, start=2):
            put(
                ws,
                f"{get_column_letter(col)}{row}",
                profile["model_mix"].get(model, 0),
                fmt=ZERO_DASH[SHARE],
                color=BLUE,
            )

    measured = sorted({m for p in profiles for m in (p["measured_mix"] or {})})
    if measured:
        row += 2
        width = 1 + 2 * len(profiles)
        heading(ws, row, "Measured mix, for reference (not used in the calculation)", width)
        for col, profile in enumerate(profiles, start=2):
            put(ws, f"{get_column_letter(col)}{row}", f"share, {profile['profile_id']}", bold=True, fill=HEAD_FILL)
            put(
                ws,
                f"{get_column_letter(col + len(profiles))}{row}",
                f"rolled forward to, {profile['profile_id']}",
                bold=True,
                fill=HEAD_FILL,
            )
        for model in measured:
            row += 1
            put(ws, f"A{row}", model)
            for col, profile in enumerate(profiles, start=2):
                share = (profile["measured_mix"] or {}).get(model)
                if share is not None:
                    put(ws, f"{get_column_letter(col)}{row}", share, fmt=SHARE, color=BLUE)
                target = profile["roll_forward"].get(model)
                if target:
                    put(ws, f"{get_column_letter(col + len(profiles))}{row}", target, color=BLUE)

    ws.column_dimensions["A"].width = 44
    for col in range(2, 2 + 2 * len(profiles)):
        ws.column_dimensions[get_column_letter(col)].width = 30
    for col in range(2, 2 + len(profiles)):
        ws.cell(rows["label"], col).alignment = Alignment(wrap_text=True, vertical="top")
    return {"ids": f"Profiles!$B$3:${last}$3", "rows": rows, "mix_rows": mix_rows, "last": last}


# ---------- the figures the API returns ----------


def figures(models: list[str]) -> list[str]:
    """Every figure of the API's answer that the template computes, by its path in the JSON."""
    out = [
        "assumptions.usage_profile.profile_id",
        "price_book_version",
        "seat_prices_verified_on",
        "inputs.team_size",
        "inputs.duration_weeks",
        "inputs.billing_model",
        "inputs.team_plan.seat_type",
        "inputs.team_plan.billing_cycle",
        "inputs.cache.hit_rate",
        "inputs.cache.write_1h_share",
        "inputs.usage_profile",
        *(f"tokens_by_class.{c}" for c in CLASSES),
        *(f"list_cost_by_class.{c}" for c in (*CLASSES, "web")),
        "list_cost_usd",
        "cost_by_billing_model.api.total_usd",
        *(f"cost_by_billing_model.team.{k}" for k in ("seat_months", "seat_price_usd", "total_usd")),
        *(f"cost_by_billing_model.enterprise.{k}" for k in ("seat_months", "seat_price_usd", "total_usd")),
        "headline.billing_model",
        "headline.total_usd",
        "leverage_ratio",
    ]
    for model in models:
        out += [
            f"by_model[{model}].share",
            *(f"by_model[{model}].tokens_by_class.{c}" for c in CLASSES),
            *(f"by_model[{model}].list_cost_by_class.{c}" for c in CLASSES),
            f"by_model[{model}].list_cost_usd",
        ]
    return out


def figure_format(figure: str) -> str | None:
    """How a figure is shown: whole tokens and counts, cents, shares or ratios; None for text."""
    if figure.startswith("inputs.cache."):
        return "0.0000000000"
    if figure.endswith(".share"):
        return SHARE
    if figure == "leverage_ratio":
        return "0.00"
    if "tokens" in figure or "seat_months" in figure or figure in ("inputs.team_size", "inputs.duration_weeks"):
        return TOKENS
    if "cost" in figure or "usd" in figure:
        return USD
    return None


def answer(body: dict, figure: str):
    """One figure of an API answer, or NOT_RETURNED for a model outside the request's mix."""
    if figure.startswith("by_model["):
        model, rest = figure.removeprefix("by_model[").split("].", 1)
        entry = next((m for m in body["by_model"] if m["model_id"] == model), None)
        if entry is None:
            return NOT_RETURNED
        body = entry
        figure = rest
    for part in figure.split("."):
        body = body[part]
    return body


def answers_sheet(wb: Workbook, profiles: list[dict], models: list[str]) -> dict:
    """API answers: what POST /v1/estimate returns for each fixed sample on each profile."""
    ws = wb.create_sheet("API answers")
    put(ws, "A1", "The API's answers to the three fixed samples", bold=True)
    ws["A1"].font = font(bold=True, size=14)
    put(
        ws,
        "A2",
        "From the repo's fixtures/estimate/: expected.json (the illustrative profile the API serves "
        "by default) and expected_vendor_figure.json (the vendor-figure profile, for usage_profile "
        "vendor_figure). Money in USD, tokens whole.",
        italic=True,
    )
    columns = [(sheet, key, profile) for profile in profiles for sheet, key in SAMPLES]
    last = get_column_letter(1 + len(columns))
    for label, row in (("Sample", 3), ("Profile", 4), ("Key", 5)):
        put(ws, f"A{row}", label, bold=True, fill=HEAD_FILL)
    names = figures(models)
    for col, (sheet, key, profile) in enumerate(columns, start=2):
        letter = get_column_letter(col)
        put(ws, f"{letter}3", sheet, bold=True, fill=HEAD_FILL)
        put(ws, f"{letter}4", profile["profile_id"], bold=True, fill=HEAD_FILL)
        put(ws, f"{letter}5", f'={letter}3&"|"&{letter}4', fill=HEAD_FILL)
        body = json.loads((FIXTURES / ANSWERS[profile["kind"]]).read_text())[key]
        if body["assumptions"]["usage_profile"]["profile_id"] != profile["profile_id"]:
            sys.exit(f"{ANSWERS[profile['kind']]} is not on profile {profile['profile_id']}")
        for row, figure in enumerate(names, start=6):
            value = answer(body, figure)
            put(ws, f"{letter}{row}", value, color=BLUE, fmt=figure_format(figure) if value != NOT_RETURNED else None)
    for row, figure in enumerate(names, start=6):
        put(ws, f"A{row}", figure)
    ws.column_dimensions["A"].width = 62
    for col in range(2, 2 + len(columns)):
        ws.column_dimensions[get_column_letter(col)].width = 24
    end = 5 + len(names)
    return {
        "ids": f"'API answers'!$A$6:$A${end}",
        "keys": f"'API answers'!$B$5:${last}$5",
        "values": f"'API answers'!$B$6:${last}${end}",
    }


# ---------- the calculation ----------


def calculation_sheet(wb: Workbook, name: str, index: int, request: dict, refs: dict, check: bool) -> None:
    """One estimate: inputs, every step of SPEC §4.3's calculation, and the figures as the API rounds them."""
    ws = wb.create_sheet(name, index)
    prices, profiles, answers = refs["prices"], refs["profiles"], refs["answers"]
    models = list(prices["rows"])
    v = {}  # step name -> absolute cell reference on this sheet

    def step(
        row: int, key: str, label: str, formula, fmt: str | None = None, note: str = "", color: str = BLACK
    ) -> None:
        put(ws, f"A{row}", label)
        put(ws, f"B{row}", formula, fmt=fmt, color=color)
        if note:
            put(ws, f"C{row}", note, italic=True, color="595959")
        v[key] = f"$B${row}"

    def profile(field: str) -> str:
        row = profiles["rows"][field]
        return f"INDEX(Profiles!$B${row}:${profiles['last']}${row},1,{v['profile_col']})"

    put(ws, "A1", "Cost estimate" if not check else f"Cost estimate: the {name.lower()} sample", bold=True)
    ws["A1"].font = font(bold=True, size=14)
    put(
        ws,
        "A2",
        "Reproduces POST /v1/estimate (SPEC §4.3). Edit the yellow cells; everything else is a formula."
        if not check
        else "One of the three fixed samples of SPEC §8, Green check 4. Its inputs are the "
        "sample's request; switch the profile to compare with the other profile's answers.",
        italic=True,
    )

    # Inputs
    heading(ws, 5, "Inputs (yellow: edit these; leave an optional one empty for its default)")
    inputs = [
        (
            "profile",
            "Usage profile",
            request.get("profile"),
            "A profile id from the Profiles sheet. The API's default is the first one (vendor-figure: usage_profile)",
        ),
        ("team_size", "Team size", request["team_size"], "Developers, 1 to 1000"),
        ("duration_weeks", "Duration", request["duration_weeks"], "Weeks, 1 to 104"),
        (
            "billing_model",
            "Billing model",
            request.get("billing_model"),
            "api, team or enterprise. Empty: team. Picks the headline; all three are computed",
        ),
        (
            "seat_type",
            "Team seat type",
            request.get("team_plan", {}).get("seat_type"),
            "standard or premium. Empty: premium",
        ),
        (
            "billing_cycle",
            "Team billing cycle",
            request.get("team_plan", {}).get("billing_cycle"),
            "annual or monthly. Empty: monthly",
        ),
        (
            "hit_rate",
            "Cache hit rate",
            request.get("cache", {}).get("hit_rate"),
            "0 to 1: the share of prompt tokens read from cache. Empty: the profile's",
        ),
        (
            "write_1h_share",
            "1-hour cache-write share",
            request.get("cache", {}).get("write_1h_share"),
            "0 to 1: the share of cache writes with the 1-hour TTL. Empty: the profile's",
        ),
    ]
    for row, (key, label, value, note) in enumerate(inputs, start=6):
        step(row, f"in_{key}", label, value, color=BLUE, note=note)
        ws[f"B{row}"].fill = INPUT_FILL
    assert v["in_profile"].replace("$", "") == PROFILE_CELL
    put(ws, "A14", "Model mix")
    put(
        ws,
        "C14",
        "Shares of token volume in column B of the model table below, 1 to 10 models adding up to 1. "
        "All empty: the profile's mix",
        italic=True,
        color="595959",
    )
    for key, fmt in (
        ("in_team_size", TOKENS),
        ("in_duration_weeks", TOKENS),
        ("in_hit_rate", "0.0000"),
        ("in_write_1h_share", "0.0000"),
    ):
        ws[v[key].replace("$", "")].number_format = fmt

    # Validation lists, so a typo can't slip through.
    lists = [
        (profiles["ids"], v["in_profile"]),
        ('"api,team,enterprise"', v["in_billing_model"]),
        ('"standard,premium"', v["in_seat_type"]),
        ('"annual,monthly"', v["in_billing_cycle"]),
    ]
    for formula, ref in lists:
        dv = DataValidation(type="list", formula1=formula, allow_blank=True)
        ws.add_data_validation(dv)
        dv.add(ref.replace("$", ""))
    for ref, lo, hi in ((v["in_team_size"], 1, 1000), (v["in_duration_weeks"], 1, 104)):
        dv = DataValidation(type="whole", operator="between", formula1=str(lo), formula2=str(hi))
        ws.add_data_validation(dv)
        dv.add(ref.replace("$", ""))
    fractions = DataValidation(type="decimal", operator="between", formula1="0", formula2="1", allow_blank=True)
    ws.add_data_validation(fractions)
    fractions.add(v["in_hit_rate"].replace("$", ""))
    fractions.add(v["in_write_1h_share"].replace("$", ""))

    # Model table rows, needed by the mix steps above it.
    table_head = 61
    first, last = table_head + 1, table_head + len(models)
    own_shares = f"$B${first}:$B${last}"
    used_shares = f"$C${first}:$C${last}"

    # Values in use
    heading(ws, 16, "Values in use (defaults filled in)")
    step(
        17,
        "profile_col",
        "Profile column",
        f"=MATCH({v['in_profile']},{profiles['ids']},0)",
        note="Which column of the Profiles sheet",
    )
    step(18, "billing_model", "Billing model", f'=IF({v["in_billing_model"]}="","team",{v["in_billing_model"]})')
    step(19, "seat_type", "Team seat type", f'=IF({v["in_seat_type"]}="","premium",{v["in_seat_type"]})')
    step(
        20, "billing_cycle", "Team billing cycle", f'=IF({v["in_billing_cycle"]}="","monthly",{v["in_billing_cycle"]})'
    )
    step(
        21,
        "hit_rate",
        "Cache hit rate",
        f'=IF({v["in_hit_rate"]}="",{profile("cache_hit_rate")},{v["in_hit_rate"]})',
        fmt="0.0000000000",
        color=GREEN,
    )
    step(
        22,
        "write_1h_share",
        "1-hour cache-write share",
        f'=IF({v["in_write_1h_share"]}="",{profile("write_1h_share")},{v["in_write_1h_share"]})',
        fmt="0.0000000000",
        color=GREEN,
    )
    step(23, "mix_source", "Model mix from", f'=IF(COUNT({own_shares})=0,"the profile","your shares")')
    step(24, "mix_total", "Mix total", f"=SUM({used_shares})", fmt=SHARE, note="Must be 1, ± 0.001")
    step(25, "mix_models", "Models in the mix", f'=COUNTIF({used_shares},">0")', note="1 to 10")
    valid = (
        f"=IF(AND(ISNUMBER({v['profile_col']}),"
        f"ISNUMBER({v['in_team_size']}),{v['in_team_size']}=INT({v['in_team_size']}),"
        f"{v['in_team_size']}>=1,{v['in_team_size']}<=1000,"
        f"ISNUMBER({v['in_duration_weeks']}),{v['in_duration_weeks']}=INT({v['in_duration_weeks']}),"
        f"{v['in_duration_weeks']}>=1,{v['in_duration_weeks']}<=104,"
        f'OR({v["billing_model"]}="api",{v["billing_model"]}="team",{v["billing_model"]}="enterprise"),'
        f'OR({v["seat_type"]}="standard",{v["seat_type"]}="premium"),'
        f'OR({v["billing_cycle"]}="annual",{v["billing_cycle"]}="monthly"),'
        f"{v['hit_rate']}>=0,{v['hit_rate']}<=1,{v['write_1h_share']}>=0,{v['write_1h_share']}<=1,"
        f'COUNTIF({own_shares},"<=0")=0,COUNTIF({own_shares},">1")=0,'
        f"ABS({v['mix_total']}-1)<=0.001,{v['mix_models']}>=1,{v['mix_models']}<=10),"
        f'"yes","no: check the inputs against their notes")'
    )
    step(26, "valid", "Inputs valid?", valid, note="The API answers 422 to an invalid request")

    # Profile values
    heading(ws, 28, "From the profile (Profiles sheet)")
    row = 29
    for c in CLASSES:
        step(row, f"base_{c}", f"Tokens per active day: {c}", f"={profile(f'tokens.{c}')}", fmt=TOKENS, color=GREEN)
        row += 1
    step(
        34,
        "web_per_day",
        "Web searches per active day",
        f"={profile('web_search_per_active_day')}",
        fmt="0.0000",
        color=GREEN,
    )
    step(
        35,
        "active_days",
        "Active days per developer-week",
        f"={profile('active_days_per_week')}",
        fmt="0.0000",
        color=GREEN,
    )
    step(
        36, "long_over", "Long prompt: over (tokens)", f"={profile('long_prompt_over_tokens')}", fmt=TOKENS, color=GREEN
    )
    step(37, "long_share", "Long prompt: share of tokens", f"={profile('long_prompt_share')}", fmt=SHARE, color=GREEN)

    # Tokens per active developer-day, with the cache inputs applied
    heading(ws, 39, "Tokens per active developer-day, with the cache inputs applied")
    b = {c: v[f"base_{c}"] for c in CLASSES}
    step(
        40,
        "prompt",
        "Prompt tokens",
        f"={b['input']}+{b['cache_write_5m']}+{b['cache_write_1h']}+{b['cache_read']}",
        fmt=TOKENS,
        note="input + cache_write_5m + cache_write_1h + cache_read, from the profile",
    )
    step(
        41,
        "not_read",
        "Not read from cache, in the profile",
        f"={b['input']}+{b['cache_write_5m']}+{b['cache_write_1h']}",
        fmt=TOKENS,
        note="input + cache writes: the ratio the rest of the prompt keeps",
    )
    step(42, "day_cache_read", "cache_read", f"={v['hit_rate']}*{v['prompt']}", fmt=TOKENS, note="hit rate × prompt")
    step(43, "rest", "Rest of the prompt", f"={v['prompt']}-{v['day_cache_read']}", fmt=TOKENS)
    step(
        44,
        "day_input",
        "input",
        f"=IF({v['not_read']}=0,{v['rest']},{v['rest']}*{b['input']}/{v['not_read']})",
        fmt=TOKENS,
        note="The rest, in the profile's ratio of input to cache writes",
    )
    step(45, "writes", "Cache writes", f"={v['rest']}-{v['day_input']}", fmt=TOKENS)
    step(46, "day_cache_write_1h", "cache_write_1h", f"={v['writes']}*{v['write_1h_share']}", fmt=TOKENS)
    step(47, "day_cache_write_5m", "cache_write_5m", f"={v['writes']}*(1-{v['write_1h_share']})", fmt=TOKENS)
    step(48, "day_output", "output", f"={b['output']}", fmt=TOKENS, note="The profile's output, unchanged")

    # Volume
    heading(ws, 50, "Volume over the whole team and duration")
    step(
        51,
        "dev_days",
        "Developer-days",
        f"={v['in_team_size']}*{v['in_duration_weeks']}*{v['active_days']}",
        fmt="#,##0.0000",
        note="team size × weeks × active days per week",
    )
    row = 52
    for c in CLASSES:
        step(row, f"tokens_{c}", f"Tokens: {c}", f"={v['dev_days']}*{v[f'day_{c}']}", fmt=TOKENS)
        row += 1
    step(57, "web_searches", "Web searches", f"={v['dev_days']}*{v['web_per_day']}", fmt="#,##0.00")

    # Cost by model
    heading(ws, 59, "Cost by model: shares of the token volume at each model's list price", 19)
    put(
        ws,
        "C59",
        "Long-prompt models pay (1 − share) × rate + share × long-prompt rate",
        italic=True,
        fill=HEAD_FILL,
        color="595959",
    )
    head = [
        "Model",
        "Your share",
        "Share used",
        *(f"Tokens: {c}" for c in CLASSES),
        *(f"Rate: {c}" for c in CLASSES),
        *(f"Cost: {c}" for c in CLASSES),
        "Cost: model",
    ]
    for col, text in enumerate(head, start=1):
        cell = ws.cell(table_head, col, text)
        cell.font = font(bold=True)
        cell.fill = HEAD_FILL
        cell.alignment = Alignment(wrap_text=True, vertical="top")
    own = request.get("model_mix", {})
    token_cols = {c: get_column_letter(4 + i) for i, c in enumerate(CLASSES)}
    rate_cols = {c: get_column_letter(9 + i) for i, c in enumerate(CLASSES)}
    cost_cols = {c: get_column_letter(14 + i) for i, c in enumerate(CLASSES)}
    for row, model in enumerate(models, start=first):
        p = prices["rows"][model]
        mix_row = profiles["mix_rows"][model]
        put(ws, f"A{row}", model)
        put(ws, f"B{row}", own.get(model), fmt=SHARE, color=BLUE, fill=INPUT_FILL)
        profile_share = f"INDEX(Profiles!$B${mix_row}:${profiles['last']}${mix_row},1,{v['profile_col']})"
        put(
            ws,
            f"C{row}",
            f'=IF({v["mix_source"]}="the profile",{profile_share},IF(B{row}="",0,B{row}))',
            fmt=ZERO_DASH[SHARE],
        )
        for i, c in enumerate(CLASSES):
            put(ws, f"{token_cols[c]}{row}", f"=$C{row}*{v[f'tokens_{c}']}", fmt=ZERO_DASH[TOKENS])
            base = f"Prices!${get_column_letter(2 + i)}${p}"
            tier = f"Prices!${get_column_letter(8 + i)}${p}"
            over = f"Prices!$G${p}"
            # A tier measured over another threshold than the profile's can't be priced: the API refuses it too.
            put(
                ws,
                f"{rate_cols[c]}{row}",
                f'=IF({over}="",{base},IF({over}<>{v["long_over"]},NA(),'
                f"(1-{v['long_share']})*{base}+{v['long_share']}*{tier}))",
                fmt=RATE,
                color=GREEN,
            )
            put(ws, f"{cost_cols[c]}{row}", f"={token_cols[c]}{row}*{rate_cols[c]}{row}/1000000", fmt=ZERO_DASH[USD])
        put(ws, f"S{row}", f"=SUM(N{row}:R{row})", fmt=ZERO_DASH[USD])
    total = last + 1
    put(ws, f"A{total}", "Total", bold=True)
    for col in ["C", *token_cols.values(), *cost_cols.values(), "S"]:
        fmt = SHARE if col == "C" else TOKENS if col in token_cols.values() else USD
        put(ws, f"{col}{total}", f"=SUM({col}{first}:{col}{last})", fmt=fmt, bold=True)

    # Cost
    row = total + 2
    heading(ws, row, "Cost")
    row += 1
    for c in CLASSES:
        step(row, f"cost_{c}", f"List cost: {c}", f"={cost_cols[c]}{total}", fmt=USD)
        row += 1
    step(
        row,
        "cost_web",
        "List cost: web search",
        f"={v['web_searches']}*{prices['web']}/1000",
        fmt=USD,
        note="Web searches × the price per 1,000",
        color=GREEN,
    )
    row += 1
    step(
        row,
        "list_cost",
        "List cost (API-equivalent)",
        "=" + "+".join(v[f"cost_{c}"] for c in (*CLASSES, "web")),
        fmt=USD,
    )
    row += 1
    step(
        row,
        "seat_months",
        "Seat-months",
        f"={v['in_team_size']}*ROUNDUP({v['in_duration_weeks']}*12/52,0)",
        fmt=TOKENS,
        note="team size × whole months: weeks × 12 / 52, rounded up",
    )
    row += 1
    seat_rows = prices["seat_rows"]
    team_seat = (
        f"=INDEX(Prices!$B${seat_rows['standard']}:$C${seat_rows['premium']},"
        f'IF({v["seat_type"]}="standard",1,2),IF({v["billing_cycle"]}="annual",1,2))'
    )
    step(row, "team_seat", "Team seat price", team_seat, fmt=USD, color=GREEN, note="Per seat per month")
    row += 1
    step(
        row,
        "enterprise_seat",
        "Enterprise seat price",
        f"={prices['enterprise']}",
        fmt=USD,
        color=GREEN,
        note="Per seat per month, billed annually",
    )
    row += 1
    step(
        row,
        "api_total",
        "API: total",
        f"={v['list_cost']}",
        fmt=USD,
        note="Every token at API list price, plus web search",
    )
    row += 1
    step(
        row,
        "team_total",
        "Team: total",
        f"={v['seat_months']}*{v['team_seat']}",
        fmt=USD,
        note="Seat-months × the seat price; usage beyond plan limits not estimated",
    )
    row += 1
    step(
        row,
        "enterprise_total",
        "Enterprise: total",
        f"={v['seat_months']}*{v['enterprise_seat']}+{v['list_cost']}",
        fmt=USD,
        note="Seat-months × the seat price, plus usage at API list price",
    )
    row += 1
    step(row, "headline", "Headline", f"={v['billing_model']}", note="The billing model asked for")
    ws[f"B{row}"].font = font(bold=True)
    row += 1
    step(
        row,
        "headline_total",
        "Headline: total",
        f'=IF({v["billing_model"]}="api",{v["api_total"]},IF({v["billing_model"]}="team",{v["team_total"]},'
        f"{v['enterprise_total']}))",
        fmt=USD,
    )
    ws[f"B{row}"].font = font(bold=True)
    row += 1
    step(
        row,
        "leverage",
        "Leverage ratio",
        f"={v['list_cost']}/{v['team_total']}",
        fmt="0.00",
        note="List cost ÷ Team total: how much API-priced usage one Team dollar buys",
    )

    # Results, rounded as the API rounds them
    row += 2
    heading(
        ws,
        row,
        "Every figure as the API returns it: rounded half up, tokens to whole numbers and money to "
        "cents, each from unrounded parts",
    )
    if check:
        put(ws, f"C{row}", f'="{name}|"&{v["in_profile"]}', fill=HEAD_FILL, color="595959")
    row += 1
    for col, text in enumerate(["Figure", "Template", *(["API answer", "Match"] if check else [])], start=1):
        cell = ws.cell(row, col, text)
        cell.font = font(bold=True)
        cell.fill = HEAD_FILL
    key = f"$C${row - 1}"
    results = {
        "assumptions.usage_profile.profile_id": f"={v['in_profile']}",
        "price_book_version": f"={prices['version']}",
        "seat_prices_verified_on": f"={prices['verified']}",
        "inputs.team_size": f"={v['in_team_size']}",
        "inputs.duration_weeks": f"={v['in_duration_weeks']}",
        "inputs.billing_model": f"={v['billing_model']}",
        "inputs.team_plan.seat_type": f"={v['seat_type']}",
        "inputs.team_plan.billing_cycle": f"={v['billing_cycle']}",
        "inputs.cache.hit_rate": f"={v['hit_rate']}",
        "inputs.cache.write_1h_share": f"={v['write_1h_share']}",
        # What a request names to get this profile: vendor_figure for it, reference for the others.
        "inputs.usage_profile": f'=IF({profile("kind")}="vendor_figure","vendor_figure","reference")',
        **{f"tokens_by_class.{c}": f"=ROUND({v[f'tokens_{c}']},0)" for c in CLASSES},
        **{f"list_cost_by_class.{c}": f"=ROUND({v[f'cost_{c}']},2)" for c in (*CLASSES, "web")},
        "list_cost_usd": f"=ROUND({v['list_cost']},2)",
        "cost_by_billing_model.api.total_usd": f"=ROUND({v['api_total']},2)",
        "cost_by_billing_model.team.seat_months": f"={v['seat_months']}",
        "cost_by_billing_model.team.seat_price_usd": f"=ROUND({v['team_seat']},2)",
        "cost_by_billing_model.team.total_usd": f"=ROUND({v['team_total']},2)",
        "cost_by_billing_model.enterprise.seat_months": f"={v['seat_months']}",
        "cost_by_billing_model.enterprise.seat_price_usd": f"=ROUND({v['enterprise_seat']},2)",
        "cost_by_billing_model.enterprise.total_usd": f"=ROUND({v['enterprise_total']},2)",
        "headline.billing_model": f"={v['headline']}",
        "headline.total_usd": f"=ROUND({v['headline_total']},2)",
        "leverage_ratio": f"=ROUND({v['leverage']},2)",
    }
    for r, model in enumerate(models, start=first):
        results[f"by_model[{model}].share"] = f"=C{r}"
        for c in CLASSES:
            results[f"by_model[{model}].tokens_by_class.{c}"] = f"=ROUND({token_cols[c]}{r},0)"
        for c in CLASSES:
            results[f"by_model[{model}].list_cost_by_class.{c}"] = f"=ROUND({cost_cols[c]}{r},2)"
        results[f"by_model[{model}].list_cost_usd"] = f"=ROUND(S{r},2)"
    names = figures(models)
    assert list(results) == names
    first_result = row + 1
    for figure in names:
        row += 1
        fmt = figure_format(figure)
        put(ws, f"A{row}", figure)
        put(ws, f"B{row}", results[figure], fmt=fmt)
        if check:
            put(
                ws,
                f"C{row}",
                f"=IFERROR(INDEX({answers['values']},MATCH($A{row},{answers['ids']},0),"
                f'MATCH({key},{answers["keys"]},0)),"")',
                fmt=fmt,
                color=GREEN,
            )
            put(
                ws,
                f"D{row}",
                f'=IF(C{row}="","",IF(C{row}="{NOT_RETURNED}",IF(N(B{row})=0,"–","✗"),IF(B{row}=C{row},"✓","✗")))',
            )
    if check:
        matches = f"$D${first_result}:$D${row}"
        put(ws, "A3", "Matches the API's answer?", bold=True)
        put(
            ws,
            "B3",
            f'=IF(COUNTIF({matches},"✗")=0,"✓ all "&COUNTIF({matches},"✓")&" figures the API returns",'
            f'COUNTIF({matches},"✗")&" figures differ")',
            bold=True,
        )
        put(
            ws,
            "C3",
            "Every figure is listed at the bottom of this sheet. –: the API returns no row for a model outside the mix",
            italic=True,
            color="595959",
        )

    ws.column_dimensions["A"].width = 58
    ws.column_dimensions["B"].width = 22
    for col in range(3, 20):
        ws.column_dimensions[get_column_letter(col)].width = 16
    ws.row_dimensions[table_head].height = 30
    ws.freeze_panes = "B5"


# ---------- the read-me ----------

# "# " starts the title, "## " a heading; paragraphs are separated by blank lines.
README = """
# Claude cost estimate: calculation template

What a team of developers would pay for AI-assisted development over a number of weeks, at list price and
under each Claude billing model (API, Team, Enterprise). It reproduces the x402 Cost API's POST /v1/estimate
(SPEC §4.3) with spreadsheet formulas, so you can check or run an estimate without calling the API.

## How to use it

1. Open the '{own}' sheet and edit the yellow cells: team size, duration and, if you like, the billing model,
seat plan, cache behaviour and model mix. Empty optional cells take the API's defaults.

2. Read the result under 'Cost' (the headline and all three billing models) and, at the bottom, every figure
rounded the way the API rounds it.

3. 'Small', 'Default' and 'Maximum mix' are the three fixed samples (SPEC §8, Green check 4). Each compares
every figure with the API's answer (sheet 'API answers') and says at the top whether all of them match.

## What it uses

Price-book version {version} (sheet 'Prices'): list prices in USD per 1M tokens, and web search per 1,000
requests.

Seat prices verified on {verified} from {source} (sheet 'Prices').

Usage profiles {ids} (sheet 'Profiles'). The API serves the illustrative profile by default: invented numbers,
not anyone's usage, scaled up to the team. A request with usage_profile vendor_figure gets the vendor-figure
profile instead: the illustrative profile's tokens scaled so an active developer-day costs Anthropic's published
average of about $13 at list price. It is a vendor figure converted to tokens, not measured usage; the API's
answer names the source and publishes the conversion.

## How it calculates (SPEC §4.3)

Per active developer-day: cache reads are the hit rate × the profile's prompt tokens. The rest of the prompt
keeps the profile's ratio of uncached input to cache writes, and the writes split by the 1-hour share. Output
is the profile's.

Developer-days = team size × weeks × active days per week. Tokens = developer-days × tokens per day, split
across models by the mix and priced at each model's list rates. Web search = searches × ${web:g} per 1,000.

Seat-months = team size × whole months (weeks × 12 / 52, rounded up). Team = seat-months × the seat price.
Enterprise = seat-months × the Enterprise seat price + the API list cost.

Rounding happens only at the end, half up: tokens to whole numbers and money to cents, each figure from
unrounded parts. A total can therefore differ by a cent from the sum of its rounded parts, as in the API.

The API calculates in decimal, a spreadsheet in binary floating point. ROUND works on 15 significant digits,
so a half cent such as $78.995, which floating point holds as 78.99499999999999, still rounds up to $79.00 as
in the API. This was checked in LibreOffice; in another application, the sample sheets' checks show whether
it rounds the same way. A spreadsheet also keeps numbers to 15 significant digits, so the vendor-figure
profile's cache figures show one digit fewer than the API returns.

## Assumptions (the API returns the same notes)

Usage comes from an invented profile, scaled up to the team. It is not a forecast.

Token volume is assumed not to depend on the model. Real tokenisers and output lengths differ.

On Team, usage beyond plan limits is billed at API rates as extra usage. Plan limits aren't published as
token quotas, so extra usage isn't estimated.

Seats are billed for whole months, and the annual price assumes an annual commitment.

All figures are list prices, excluding tax and any negotiated discount.

Fast mode and US-only inference are not modelled.

Seat limits aren't applied: every billing model is priced for the team's own size.

## Legend

Yellow cell: an input to edit. Blue text: a number typed in (prices, profiles, answers). Green text: looked
up from another sheet. Black text: a formula on this sheet.

Built by template/build.py from template/data.json. To change prices or profiles, edit data.json and rebuild
rather than editing the sheets.
"""


def readme_sheet(wb: Workbook, book: dict, seats: dict, profiles: list[dict]) -> None:
    ws = wb.active
    ws.title = "Read me"
    text = README.format(
        own=OWN_SHEET,
        version=book["version"],
        verified=seats["verified_on"],
        source=seats["source"],
        ids=", ".join(p["profile_id"] for p in profiles),
        web=book["web_search_usd_per_1k"],
    )
    row = 0
    for block in text.strip().split("\n\n"):
        paragraph = " ".join(block.split("\n"))
        level = len(paragraph) - len(paragraph.lstrip("#"))
        row += 1 if row == 0 or not level else 2  # an empty row before each heading
        cell = ws.cell(row, 1, paragraph.lstrip("# "))
        cell.font = font(bold=level > 0, size=14 if level == 1 else 10)
        cell.alignment = Alignment(wrap_text=True, vertical="top")
    ws.column_dimensions["A"].width = 120


def build(path: Path) -> None:
    data = json.loads(DATA.read_text())
    book, seats, profiles = data["price_book"], data["seat_prices"], data["profiles"]
    models = list(book["models"])
    for profile in profiles:
        unpriced = sorted(set(profile["model_mix"]) - set(models))
        if unpriced:
            sys.exit(f"profile {profile['profile_id']}: no price for {', '.join(unpriced)}")
    samples = json.loads((FIXTURES / "samples.json").read_text())

    wb = Workbook()
    readme_sheet(wb, book, seats, profiles)
    refs = {"prices": prices_sheet(wb, book, seats), "profiles": profiles_sheet(wb, profiles, models)}
    refs["answers"] = answers_sheet(wb, profiles, models)
    live = profiles[0]["profile_id"]  # the first profile is the one the API serves
    # The calculation sheets go after the read-me, before the data sheets.
    calculation_sheet(wb, OWN_SHEET, 1, {"profile": live, **samples["default"]}, refs, check=False)
    for index, (sheet, key) in enumerate(SAMPLES, start=2):
        calculation_sheet(wb, sheet, index, {"profile": live, **samples[key]}, refs, check=True)
    wb.save(path)


def recalculate(path: Path) -> None:
    """Calculate every formula with LibreOffice and store the values in the file."""
    soffice = shutil.which("soffice") or shutil.which("libreoffice")
    if not soffice:
        sys.exit("soffice not found: install LibreOffice, or pass --no-recalc")
    with tempfile.TemporaryDirectory() as tmp:
        profile = Path(tmp, "profile").as_uri()
        out = Path(tmp, "out")
        subprocess.run(
            [
                soffice,
                f"-env:UserInstallation={profile}",
                "--headless",
                "--calc",
                "--convert-to",
                "xlsx:Calc MS Excel 2007 XML",
                "--outdir",
                str(out),
                str(path),
            ],
            check=True,
            capture_output=True,
            timeout=120,
        )
        shutil.move(out / path.name, path)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--no-recalc", action="store_true", help="skip LibreOffice; values appear when opened")
    parser.add_argument("--out", type=Path, default=WORKBOOK)
    args = parser.parse_args()
    build(args.out)
    if not args.no_recalc:
        recalculate(args.out)
    print(f"wrote {args.out.relative_to(ROOT) if args.out.is_relative_to(ROOT) else args.out}")


if __name__ == "__main__":
    main()
