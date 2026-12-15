"""The sales ledger's schema and its upgrade (SPEC §6): an existing data/sales.sqlite keeps every row."""

import shutil
import sqlite3
from pathlib import Path

import pytest

from app.ledger import VERSION, SalesLedger

# The schema the live ledger was created with before `unknown` existed (PRAGMA user_version 0).
SCHEMA_V0 = """
CREATE TABLE IF NOT EXISTS sales (
    id                 INTEGER PRIMARY KEY,
    ts                 TEXT    NOT NULL,  -- UTC, ISO 8601
    route              TEXT    NOT NULL,  -- e.g. "GET /v1/token-prices"
    amount             INTEGER NOT NULL,  -- atomic USDC (6 decimals)
    network            TEXT    NOT NULL,  -- CAIP-2
    payer              TEXT,
    tx_hash            TEXT    NOT NULL,
    snapshot_date      TEXT,              -- what /v1/token-prices served
    price_book_version TEXT,              -- what /v1/estimate used (Green)
    status             TEXT    NOT NULL CHECK (status IN ('settled', 'pending', 'failed'))
)
"""
NETWORK = "eip155:84532"
PAYER = "0x2222222222222222222222222222222222222222"
NONCE = "0x" + "22" * 32
V0_ROWS = [
    (
        1,
        "2026-11-20T10:00:00Z",
        "GET /v1/token-prices",
        10000,
        NETWORK,
        PAYER,
        "0x" + "ab" * 32,
        "2026-11-19",
        None,
        "settled",
    ),
    (2, "2026-11-21T10:00:00Z", "POST /v1/estimate", 50000, NETWORK, PAYER, "0x" + "cd" * 32, None, "pb-1", "pending"),
    (5, "2026-11-22T10:00:00Z", "POST /v1/value", 50000, NETWORK, None, "0x" + "ef" * 32, None, None, "failed"),
]
COLUMNS_V0 = "id, ts, route, amount, network, payer, tx_hash, snapshot_date, price_book_version, status"


def old_ledger(path: Path) -> Path:
    with sqlite3.connect(path) as db:
        db.execute(SCHEMA_V0)
        db.executemany(f"INSERT INTO sales ({COLUMNS_V0}) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", V0_ROWS)
    sqlite3.connect(path).close()
    return path


def rows(path: Path, columns: str = "*") -> list[tuple]:
    with sqlite3.connect(path) as db:
        return db.execute(f"SELECT {columns} FROM sales ORDER BY id").fetchall()


def version(path: Path) -> int:
    with sqlite3.connect(path) as db:
        return db.execute("PRAGMA user_version").fetchone()[0]


def unknown(**changes) -> dict:
    return {
        "route": "GET /v1/token-prices",
        "amount": 10000,
        "network": NETWORK,
        "payer": PAYER,
        "tx_hash": None,
        "status": "unknown",
        "nonce": NONCE,
        "valid_before": 1764245100,
    } | changes


def test_a_new_ledger_is_created_at_the_current_version(tmp_path):
    path = tmp_path / "data" / "sales.sqlite"
    ledger = SalesLedger(path)
    ledger.record(**unknown())

    assert version(path) == VERSION == 1
    assert rows(path, "status, tx_hash, payer, nonce, valid_before") == [("unknown", None, PAYER, NONCE, 1764245100)]


def test_an_old_ledger_is_upgraded_and_keeps_every_row(tmp_path):
    """A copy made with the old schema, as the live server has it: same ids, same values, and `unknown` now fits."""
    path = old_ledger(tmp_path / "sales.sqlite")
    before = rows(path)

    ledger = SalesLedger(path)

    assert version(path) == 1
    assert rows(path, COLUMNS_V0) == before == V0_ROWS
    assert rows(path, "nonce, valid_before") == [(None, None)] * 3
    ledger.record(**unknown())
    ledger.record(
        route="GET /v1/token-prices", amount=10000, network=NETWORK, payer=PAYER, tx_hash="0x01", status="settled"
    )
    assert [(row[0], row[9]) for row in rows(path)] == [
        (1, "settled"),
        (2, "pending"),
        (5, "failed"),
        (6, "unknown"),
        (7, "settled"),
    ]
    with sqlite3.connect(path) as db:
        tables = [name for (name,) in db.execute("SELECT name FROM sqlite_master WHERE type = 'table'")]
    assert tables == ["sales"]


def test_upgrading_twice_changes_nothing(tmp_path):
    path = old_ledger(tmp_path / "sales.sqlite")
    SalesLedger(path).record(**unknown())
    first = rows(path)

    SalesLedger(path)

    assert rows(path) == first
    assert version(path) == 1


def test_a_failed_upgrade_leaves_the_old_ledger_as_it_was(tmp_path, monkeypatch):
    path = old_ledger(tmp_path / "sales.sqlite")
    copy = shutil.copy(path, tmp_path / "before.sqlite")
    monkeypatch.setattr("app.ledger._MIGRATE_0_TO_1", ["ALTER TABLE sales RENAME TO sales_v0", "NOT SQL"])

    with pytest.raises(sqlite3.OperationalError):
        SalesLedger(path)

    assert rows(path) == rows(copy)
    assert version(path) == 0
    with sqlite3.connect(path) as db, pytest.raises(sqlite3.IntegrityError):
        db.execute(f"INSERT INTO sales ({COLUMNS_V0}) VALUES (9, 't', 'r', 1, 'n', NULL, 'h', NULL, NULL, 'unknown')")


def test_a_ledger_from_newer_code_is_refused(tmp_path):
    path = tmp_path / "sales.sqlite"
    SalesLedger(path)
    with sqlite3.connect(path) as db:
        db.execute("PRAGMA user_version = 2")

    with pytest.raises(RuntimeError, match="newer than this code"):
        SalesLedger(path)


@pytest.mark.parametrize(
    "row",
    [
        unknown(status="settled"),  # only `unknown` may lack a hash
        unknown(nonce=None),  # `unknown` must say which payment to check
        unknown(payer=None),
        unknown(status="refunded"),
    ],
    ids=["hash-missing", "nonce-missing", "payer-missing", "unknown-status"],
)
def test_the_schema_refuses_rows_that_cannot_be_reconciled(tmp_path, row):
    ledger = SalesLedger(tmp_path / "sales.sqlite")

    with pytest.raises(sqlite3.IntegrityError):
        ledger.record(**row)
