"""Read the calculation template's figures and compare them with an API answer (SPEC §8, Green check 4).

tests/test_template.py uses it offline, against the answers in fixtures/estimate/, and the live
acceptance run (acceptance/test_spec8.py) against the estimates it pays for.
"""

import json
import tempfile
from collections.abc import Iterator
from pathlib import Path

from openpyxl import load_workbook

from template import build

DATA = json.loads(build.DATA.read_text())
MODELS = list(DATA["price_book"]["models"])
FIGURES = build.figures(MODELS)
SHEETS = {key: sheet for sheet, key in build.SAMPLES}  # sample name in fixtures/estimate/ -> sheet
# What the API passes through unrounded: the cache inputs and each model's share. A spreadsheet keeps 15
# significant digits (LibreOffice also saves a number with 15), so these compare to 15 significant digits.
UNROUNDED = ("inputs.cache.hit_rate", "inputs.cache.write_1h_share")
# Parts of the answer the template doesn't compute: the request's mix (each model's share carries it), the
# one-line bases and the assumptions, apart from the profile id.
NOT_COMPUTED = ("inputs.model_mix.", "assumptions.")
NOT_COMPUTED_ENDINGS = (".basis", ".extra_usage")


def read(path: Path = build.WORKBOOK) -> dict[str, dict[str, object]]:
    """The values a spreadsheet application stored in the workbook, by sheet: figure -> value."""
    wb = load_workbook(path, data_only=True, read_only=True)
    try:
        names = set(FIGURES)
        return {
            sheet: {row[0]: row[1] for row in wb[sheet].iter_rows(max_col=2, values_only=True) if row[0] in names}
            for sheet in (build.OWN_SHEET, *SHEETS.values())
        }
    finally:
        wb.close()


def recalculate(profile_id: str, path: Path = build.WORKBOOK) -> dict[str, dict[str, object]]:
    """The figures after switching each sample sheet to `profile_id` and recalculating with LibreOffice."""
    wb = load_workbook(path)
    for sheet in SHEETS.values():
        wb[sheet][build.PROFILE_CELL] = profile_id
    with tempfile.TemporaryDirectory() as tmp:
        copy = Path(tmp) / path.name
        wb.save(copy)
        build.recalculate(copy)
        return read(copy)


def same(figure: str, template: object, api: object) -> bool:
    numbers = all(isinstance(v, int | float) and not isinstance(v, bool) for v in (template, api))
    if numbers and (figure in UNROUNDED or figure.endswith(".share")):
        return f"{template:.15g}" == f"{api:.15g}"
    return template == api


def mismatches(values: dict[str, object], body: dict) -> list[str]:
    """Every figure of an API answer that the template doesn't give, one line each; empty when all match."""
    out = []
    unknown = sorted({m["model_id"] for m in body["by_model"]} - set(MODELS))
    if unknown:
        out.append(f"by_model: the template has no row for {', '.join(unknown)}")
    for figure in FIGURES:
        api = build.answer(body, figure)
        template = values.get(figure)
        if api == build.NOT_RETURNED:
            if template:
                out.append(f"{figure}: template {template!r}, but the API returns no row for this model")
        elif not same(figure, template, api):
            out.append(f"{figure}: template {template!r}, API {api!r}")
    return out


def paths(node: object, path: str = "") -> Iterator[str]:
    """The path of every value in an API answer, named as FIGURES names them."""
    if isinstance(node, dict):
        for key, value in node.items():
            yield from paths(value, f"{path}.{key}" if path else key)
    elif path == "by_model":
        for entry in node:
            rest = {k: v for k, v in entry.items() if k != "model_id"}
            yield from paths(rest, f"by_model[{entry['model_id']}]")
    else:
        yield path


def computed(body: dict) -> set[str]:
    """The paths of every figure in an API answer that the template computes."""
    return {
        p
        for p in paths(body)
        if p == "assumptions.usage_profile.profile_id"
        or not (p.startswith(NOT_COMPUTED) or p.endswith(NOT_COMPUTED_ENDINGS))
    }
