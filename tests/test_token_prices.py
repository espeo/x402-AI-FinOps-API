"""What GET /v1/token-prices serves: query filters (SPEC §4.2) and snapshot rules (§4.2.1)."""

import json
from pathlib import Path

import pytest

from app.token_prices import SnapshotStore, SnapshotUnavailable, TokenPriceSnapshot, TokenPricesQuery, select
from fakes import FIXTURE_SNAPSHOTS, payment_header

FIXTURE = FIXTURE_SNAPSHOTS / "token-prices-2026-11-19.json"


def snapshot_json(snapshot_date: str = "2026-11-19") -> dict:
    data = json.loads(FIXTURE.read_text())
    data["snapshot_date"] = snapshot_date
    return data


def write_snapshot(folder: Path, name: str, data: dict | str) -> None:
    (folder / name).write_text(data if isinstance(data, str) else json.dumps(data))


@pytest.fixture
def snapshot() -> TokenPriceSnapshot:
    """The fixture with two vendors added and two rows marked stale."""
    data = snapshot_json()
    items = data["items"]
    items[0] |= {"vendor": "aws_bedrock", "provider_id": "aws_bedrock_us"}
    items[1] |= {"vendor": "openai", "provider_id": "openai_global"}
    items[2]["is_stale"] = True
    items[3]["is_stale"] = True
    return TokenPriceSnapshot.model_validate(data)


def model_ids(result: TokenPriceSnapshot) -> list[str]:
    return [item.model_id for item in result.items]


# ---------- §4.2 query parameters ----------


def test_default_query_serves_every_current_row(snapshot):
    """§4.2 `include_stale` defaults to false; `count` is the number of items."""
    result = select(snapshot, TokenPricesQuery())

    assert result.count == len(result.items) == 13
    assert not any(item.is_stale for item in result.items)


def test_include_stale_adds_the_stale_rows(snapshot):
    """§4.2 `include_stale`."""
    result = select(snapshot, TokenPricesQuery(include_stale=True))

    assert result.count == len(result.items) == 15


def test_vendor_filter_takes_a_comma_separated_list_in_any_case(snapshot):
    """§4.2 `vendor`."""
    result = select(snapshot, TokenPricesQuery(vendor="AWS_Bedrock,openai"))

    assert {item.vendor for item in result.items} == {"aws_bedrock", "openai"}
    assert result.count == 2


def test_model_filter_is_a_case_insensitive_substring(snapshot):
    """§4.2 `model`."""
    result = select(snapshot, TokenPricesQuery(model="OPUS-5"))

    assert model_ids(result) == ["claude-opus-5", "claude-opus-5-5"]


def test_filters_combine(snapshot):
    """§4.2: every filter given applies."""
    result = select(snapshot, TokenPricesQuery(vendor="anthropic", model="haiku", include_stale=True))

    assert model_ids(result) == ["claude-haiku-4-5", "claude-haiku-5-5", "claude-haiku-5-5"]


def test_filtering_keeps_the_snapshot_fields(snapshot):
    """§4.2 response: only `items` and `count` depend on the query."""
    result = select(snapshot, TokenPricesQuery(vendor="nobody"))

    assert result.count == 0
    assert result.model_dump(exclude={"items", "count"}) == snapshot.model_dump(exclude={"items", "count"})


def test_paid_call_applies_the_query(client, facilitator):
    """§4.2 over HTTP, and §2: the filtered call costs the same."""
    response = client.get("/v1/token-prices?vendor=anthropic&model=haiku", headers=payment_header(client))

    assert response.status_code == 200
    assert response.json()["count"] == 3
    assert json.loads(facilitator.settle.calls.last.request.content)["paymentRequirements"]["amount"] == "10000"


# ---------- §4.2.1 snapshot files ----------


def test_the_newest_dated_file_is_served(snapshot_dir):
    """§4.2.1 the API serves the newest file. Other names in the folder are ignored."""
    write_snapshot(snapshot_dir, "token-prices-2026-11-26.json", snapshot_json("2026-11-26"))
    write_snapshot(snapshot_dir, "token-prices-latest.json", "not a snapshot")
    write_snapshot(snapshot_dir, "notes.json", "{}")

    assert SnapshotStore(snapshot_dir).current().snapshot_date.isoformat() == "2026-11-26"


def test_a_newer_file_is_picked_up_without_a_restart(client, snapshot_dir):
    """§4.2.1, as /v1/meta shows it."""
    assert client.get("/v1/meta").json()["snapshot_date"] == "2026-11-19"

    write_snapshot(snapshot_dir, "token-prices-2026-11-26.json", snapshot_json("2026-11-26"))

    assert client.get("/v1/meta").json()["snapshot_date"] == "2026-11-26"


@pytest.mark.parametrize(
    "content",
    [
        "{not json",
        json.dumps(snapshot_json() | {"kind": "live"}),
        json.dumps(snapshot_json("2026-11-25")),
    ],
    ids=["not-json", "fails-the-schema", "date-differs-from-the-name"],
)
def test_an_invalid_newest_file_is_unavailable(snapshot_dir, content):
    """§4.2.1 and §5 503: no fallback to an older file, so stale data is never sold as current."""
    write_snapshot(snapshot_dir, "token-prices-2026-11-26.json", content)

    with pytest.raises(SnapshotUnavailable):
        SnapshotStore(snapshot_dir).current()


def test_an_empty_or_missing_folder_is_unavailable(tmp_path):
    """§5 503: no snapshot could be loaded."""
    with pytest.raises(SnapshotUnavailable):
        SnapshotStore(tmp_path).current()
    with pytest.raises(SnapshotUnavailable):
        SnapshotStore(tmp_path / "missing").current()


def test_the_fixture_is_a_valid_snapshot():
    """§4.2: the fixture the tests and the local server use passes the response schema."""
    assert SnapshotStore(FIXTURE_SNAPSHOTS).current().count == 15
