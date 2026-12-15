"""The calculation template gives the API's numbers to the cent for the three fixed inputs (SPEC §8, Green check 4).

template/cost-estimate.xlsx is built by template/build.py and recalculated by LibreOffice, which stores
each formula's value in the file. These tests compare every figure of the API's answers in
fixtures/estimate/ with the template: the values stored in the workbook, then the values LibreOffice
calculates after each sample sheet is switched to each profile. The answers are expected.json for
the illustrative profile the API serves by default, and expected_vendor_figure.json for the
vendor-figure profile a request gets with `usage_profile: "vendor_figure"`.

Recalculating needs LibreOffice's `soffice` on PATH. Without it those tests skip, unless
REQUIRE_SOFFICE is set, as in CI. With ESTIMATE_ENGINE_PATH set to a checkout of the internal estimate
service's code, the last tests also run its engine on the template's data and compare.
"""

import importlib
import json
import os
import shutil
import sys
from types import ModuleType

import pytest
from openpyxl import load_workbook

from fakes import FIXTURE_ESTIMATE
from template import build, check

SAMPLES = json.loads((FIXTURE_ESTIMATE / "samples.json").read_text())
PROFILES = {p["profile_id"]: p for p in check.DATA["profiles"]}
ANSWERS = {pid: json.loads((FIXTURE_ESTIMATE / build.ANSWERS[p["kind"]]).read_text()) for pid, p in PROFILES.items()}
LIVE = check.DATA["profiles"][0]["profile_id"]  # the workbook's default: the profile the live API serves
CASES = [pytest.param(pid, name, id=f"{p['kind']}-{name}") for pid, p in PROFILES.items() for name in check.SHEETS]


@pytest.fixture(scope="module")
def stored() -> dict[str, dict[str, object]]:
    return check.read()


@pytest.fixture(scope="module")
def recalculated() -> dict[str, dict[str, dict[str, object]]]:
    """Profile id -> the figures LibreOffice calculates with every sample sheet on that profile."""
    if not shutil.which("soffice"):
        if os.environ.get("REQUIRE_SOFFICE"):
            pytest.fail("REQUIRE_SOFFICE is set, but soffice is not on PATH")
        pytest.skip("soffice is not on PATH: install LibreOffice to recalculate the workbook")
    return {pid: check.recalculate(pid) for pid in PROFILES}


def test_the_answers_are_on_the_template_profiles_and_price_book() -> None:
    for pid, answers in ANSWERS.items():
        for name, body in answers.items():
            assert body["assumptions"]["usage_profile"]["profile_id"] == pid, name
            assert body["price_book_version"] == check.DATA["price_book"]["version"], name
            assert body["seat_prices_verified_on"] == check.DATA["seat_prices"]["verified_on"], name
            assert body["inputs"]["team_size"] == SAMPLES[name]["team_size"], name


def test_the_template_computes_every_figure_the_api_returns() -> None:
    for answers in ANSWERS.values():
        for name, body in answers.items():
            missing = sorted(check.computed(body) - set(check.FIGURES))
            assert not missing, f"{name}: the template has no row for {missing}"


def test_the_workbook_is_what_build_writes(tmp_path) -> None:
    """The committed workbook is up to date: the same formulas and numbers as a fresh build."""
    fresh = tmp_path / "fresh.xlsx"
    build.build(fresh)
    built, committed = load_workbook(fresh), load_workbook(build.WORKBOOK)
    assert committed.sheetnames == built.sheetnames
    differs = []
    for ws in built:
        for row in ws.iter_rows():
            for cell in row:
                want, got = cell.value, committed[ws.title][cell.coordinate].value
                if isinstance(want, float) and isinstance(got, int | float):
                    # LibreOffice saves numbers with 15 significant digits.
                    want, got = f"{want:.15g}", f"{got:.15g}"
                if want != got and not (want is None and got == ""):
                    differs.append(f"{ws.title}!{cell.coordinate}: build {want!r}, workbook {got!r}")
    assert not differs, f"rebuild with `uv run python template/build.py`: {differs[:5]}"


@pytest.mark.parametrize("name", list(check.SHEETS))
def test_the_workbook_shows_the_live_api_answers(stored, name: str) -> None:
    """The values stored in the workbook, as anyone opening it sees them, on the profile the live API serves."""
    sheet = check.SHEETS[name]
    values = stored[sheet]
    assert values["assumptions.usage_profile.profile_id"] == LIVE
    assert not check.mismatches(values, ANSWERS[LIVE][name])
    summary = load_workbook(build.WORKBOOK, data_only=True)[sheet]["B3"].value
    assert summary.startswith("✓ all "), f"{sheet}: the sheet's own check says {summary!r}"


def test_your_estimate_starts_as_the_default_sample(stored) -> None:
    assert not check.mismatches(stored[build.OWN_SHEET], ANSWERS[LIVE]["default"])


@pytest.mark.parametrize(("profile_id", "name"), CASES)
def test_recalculated_from_the_inputs_on_each_profile(recalculated, profile_id: str, name: str) -> None:
    values = recalculated[profile_id][check.SHEETS[name]]
    assert values["assumptions.usage_profile.profile_id"] == profile_id
    differs = check.mismatches(values, ANSWERS[profile_id][name])
    assert not differs, "\n".join(differs)


def test_mismatches_finds_a_cent(stored) -> None:
    body = json.loads(json.dumps(ANSWERS[LIVE]["small"]))
    body["list_cost_usd"] = round(body["list_cost_usd"] + 0.01, 2)
    body["by_model"][0]["tokens_by_class"]["output"] += 1
    assert len(check.mismatches(stored["Small"], body)) == 2


# ---------- the estimate service's engine, where its code is checked out ----------


@pytest.fixture(scope="module")
def engine() -> ModuleType:
    path = os.environ.get("ESTIMATE_ENGINE_PATH")
    if not path:
        pytest.skip("ESTIMATE_ENGINE_PATH is not set: the estimate service's code isn't checked out here")
    sys.path.insert(0, path)
    try:
        return importlib.import_module("finops.estimate")
    finally:
        sys.path.remove(path)


def test_the_template_data_is_what_the_engine_uses(engine: ModuleType) -> None:
    """The price-book version in force today, the seat price list and the profiles."""
    in_force = engine.load_price_book()
    book = check.DATA["price_book"]
    assert in_force["version"] == book["version"], "a newer price-book version is in force: rebuild the template"
    assert in_force["web_search_usd_per_1k"] == book["web_search_usd_per_1k"]
    for model, rates in book["models"].items():
        served = in_force["models"][model]
        assert {k: served[k] for k in rates} == rates, model
    assert set(in_force["models"]) == set(book["models"])
    seats = engine.load_seat_prices()
    seats.pop("_comment", None)
    assert seats == check.DATA["seat_prices"]
    for path in (engine.REFERENCE_PROFILE, engine.ILLUSTRATIVE_PROFILE, engine.VENDOR_FIGURE_PROFILE):
        profile = engine.load_profile(path)
        assert {k: profile[k] for k in engine.PROFILE_FIELDS} == PROFILES[profile["profile_id"]]


@pytest.mark.parametrize(("profile_id", "name"), CASES)
def test_the_engine_gives_the_same_answers(
    engine: ModuleType, request: pytest.FixtureRequest, stored, profile_id: str, name: str
) -> None:
    data = check.DATA
    sample, profile, profiles = SAMPLES[name], PROFILES[profile_id], None
    if profile["kind"] == "vendor_figure":
        # A request names it; the engine's own file carries the source and conversion the answer returns.
        sample = dict(sample, usage_profile="vendor_figure")
        profiles = {"vendor_figure": engine.load_profile(engine.VENDOR_FIGURE_PROFILE)}
        profile = PROFILES[LIVE]
    body = engine.estimate(
        sample, price_book=data["price_book"], seat_prices=data["seat_prices"], profile=profile, profiles=profiles
    )
    assert body == ANSWERS[profile_id][name]
    values = (stored if profile_id == LIVE else request.getfixturevalue("recalculated")[profile_id])[check.SHEETS[name]]
    assert not check.mismatches(values, body)
