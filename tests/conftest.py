"""Offline fixtures: the app as `python -m app.main` builds it (estimates from the stub), behind a fake facilitator.

The fake facilitator answers `/supported`, `/verify` and `/settle` over HTTP with respx,
so the SDK's real facilitator client, parsing included, runs in every test. Any other
outgoing HTTP request fails the test: no wallet, key, chain or network is needed.
"""

import shutil
import sqlite3
from collections.abc import Iterator
from pathlib import Path

import pytest
import respx
from fastapi.testclient import TestClient

import app.main
from app.estimate import StubEstimateService
from app.main import create_app
from fakes import FACILITATOR_URL, FIXTURE_SNAPSHOTS, NETWORK, PAY_TO, FakeFacilitator


@pytest.fixture(autouse=True)
def server_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    """The server's environment, as `.env` would set it. `.env` itself is never read.

    Returns the snapshot folder: a copy of the fixture, which a test may change.
    """
    snapshot_dir = tmp_path / "snapshots"
    shutil.copytree(FIXTURE_SNAPSHOTS, snapshot_dir)
    monkeypatch.setattr(app.main, "load_dotenv", lambda *args, **kwargs: None)
    for name in ("EVM_PRIVATE_KEY", "ESTIMATE_URL", "ESTIMATE_TOKEN", "CDP_API_KEY_ID", "CDP_API_KEY_SECRET"):
        monkeypatch.delenv(name, raising=False)
    for name, value in {
        "NETWORK": NETWORK,
        "PAY_TO": PAY_TO,
        "FACILITATOR_URL": FACILITATOR_URL,
        "PRICE_TOKEN_PRICES_USD": "0.01",
        "PRICE_ESTIMATE_USD": "0.05",
        "PRICE_VALUE_USD": "0.06",
        "SNAPSHOT_DIR": str(snapshot_dir),
        "LEDGER_PATH": str(tmp_path / "sales.sqlite"),
    }.items():
        monkeypatch.setenv(name, value)
    return snapshot_dir


@pytest.fixture
def snapshot_dir(server_env: Path) -> Path:
    return server_env


@pytest.fixture
def facilitator() -> Iterator[FakeFacilitator]:
    # assert_all_mocked (the default) fails any request the routes don't match.
    with respx.mock(assert_all_called=False) as router:
        yield FakeFacilitator(router)


@pytest.fixture
def estimate() -> StubEstimateService:
    """What POST /v1/estimate calls in `client`: the stub, as in a local run. A test may patch its methods."""
    return StubEstimateService()


@pytest.fixture
def client(facilitator: FakeFacilitator, estimate: StubEstimateService) -> Iterator[TestClient]:
    # Server errors come back as responses, so a test can check that a 500 settles nothing.
    with TestClient(create_app(estimate=estimate), raise_server_exceptions=False) as client:
        yield client


@pytest.fixture
def ledger(tmp_path: Path):
    """Reads the sales ledger's rows as dicts."""

    def rows() -> list[dict]:
        with sqlite3.connect(tmp_path / "sales.sqlite") as db:
            db.row_factory = sqlite3.Row
            return [dict(row) for row in db.execute("SELECT * FROM sales ORDER BY id")]

    return rows
