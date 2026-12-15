"""Sales ledger: one SQLite row per settled call (SPEC.md §6).

Payer addresses are pseudonymous personal data, so a row keeps only what revenue
reconciliation needs. Settlements that failed after broadcasting a transaction are kept
too, as `pending` or `failed`, so their hash can be checked on chain. A settlement whose
outcome the facilitator never confirmed (it timed out, or its answer was lost) has no hash:
it is kept as `unknown` with the payer and the EIP-3009 nonce, so `authorizationState(payer,
nonce)` on the USDC contract can show whether it settled, and `valid_before`, after which
an unused nonce can no longer settle.
"""

import sqlite3
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

# PRAGMA user_version of the schema below. A ledger at version 0 was made before `unknown`
# existed; _migrate brings it up to date, keeping every row.
VERSION = 1

SCHEMA = """
CREATE TABLE IF NOT EXISTS sales (
    id                 INTEGER PRIMARY KEY,
    ts                 TEXT    NOT NULL,  -- UTC, ISO 8601
    route              TEXT    NOT NULL,  -- e.g. "GET /v1/token-prices"
    amount             INTEGER NOT NULL,  -- atomic USDC (6 decimals)
    network            TEXT    NOT NULL,  -- CAIP-2
    payer              TEXT,
    tx_hash            TEXT,              -- none only when the outcome is `unknown`
    snapshot_date      TEXT,              -- what /v1/token-prices served
    price_book_version TEXT,              -- what /v1/estimate used (Green)
    status             TEXT    NOT NULL CHECK (status IN ('settled', 'pending', 'failed', 'unknown')),
    nonce              TEXT,              -- EIP-3009 nonce, kept for `unknown` only
    valid_before       INTEGER,           -- the signed payment's expiry (Unix seconds), `unknown` only
    CHECK (tx_hash IS NOT NULL OR status = 'unknown'),
    CHECK (status <> 'unknown' OR (payer IS NOT NULL AND nonce IS NOT NULL))
)
"""

# Version 0 to 1: `status` gains `unknown`, `tx_hash` may be empty for it, and `nonce` and
# `valid_before` are added. SQLite can't change a CHECK constraint in place, so the table is
# rebuilt and its rows copied, in one transaction.
_MIGRATE_0_TO_1 = [
    "ALTER TABLE sales RENAME TO sales_v0",
    SCHEMA,
    (
        "INSERT INTO sales (id, ts, route, amount, network, payer, tx_hash, snapshot_date, price_book_version, status)"
        " SELECT id, ts, route, amount, network, payer, tx_hash, snapshot_date, price_book_version, status FROM sales_v0"
    ),
    "DROP TABLE sales_v0",
]

Status = Literal["settled", "pending", "failed", "unknown"]


class SalesLedger:
    def __init__(self, path: Path) -> None:
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        self._migrate()

    def record(
        self,
        *,
        route: str,
        amount: int,
        network: str,
        payer: str | None,
        tx_hash: str | None,
        status: Status,
        snapshot_date: str | None = None,
        price_book_version: str | None = None,
        nonce: str | None = None,
        valid_before: int | None = None,
    ) -> None:
        ts = datetime.now(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")
        with self._connect() as db, db:
            db.execute(
                "INSERT INTO sales (ts, route, amount, network, payer, tx_hash, snapshot_date,"
                " price_book_version, status, nonce, valid_before) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    ts,
                    route,
                    amount,
                    network,
                    payer,
                    tx_hash or None,
                    snapshot_date,
                    price_book_version,
                    status,
                    nonce,
                    valid_before,
                ),
            )

    def _migrate(self) -> None:
        """Create the table, or bring an older one up to VERSION, keeping its rows. All or nothing."""
        with closing(sqlite3.connect(self.path, isolation_level=None)) as db:
            # IMMEDIATE takes the write lock first, so two processes starting at once can't both migrate.
            db.execute("BEGIN IMMEDIATE")
            try:
                version = db.execute("PRAGMA user_version").fetchone()[0]
                exists = db.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'sales'").fetchone()
                if version > VERSION:
                    raise RuntimeError(f"{self.path} is at ledger version {version}, newer than this code ({VERSION})")
                if not exists:
                    db.execute(SCHEMA)
                elif version == 0:
                    for statement in _MIGRATE_0_TO_1:
                        db.execute(statement)
                db.execute(f"PRAGMA user_version = {VERSION}")
                db.execute("COMMIT")
            except BaseException:
                db.execute("ROLLBACK")
                raise

    def _connect(self) -> closing[sqlite3.Connection]:
        # One short-lived connection per write, committed on success and always closed.
        return closing(sqlite3.connect(self.path))
