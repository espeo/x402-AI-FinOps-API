"""Token-price snapshot: response models, loader and filter (SPEC.md §4.2).

The snapshot job runs outside this repo and drops dated files named
`token-prices-YYYY-MM-DD.json` into SNAPSHOT_DIR. The service serves the newest one
and reloads it when a newer file lands or the file changes.
"""

import logging
import re
from datetime import date, datetime
from pathlib import Path
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

logger = logging.getLogger(__name__)

SNAPSHOT_FILE = re.compile(r"^token-prices-(\d{4}-\d{2}-\d{2})\.json$")

Usd = Annotated[float, Field(ge=0)]


class SnapshotUnavailable(Exception):
    """No valid snapshot could be loaded (served as 503, so nothing settles)."""


class UsdPer1M(BaseModel):
    """`null` = not priced; `0` = free."""

    input: Usd | None
    output: Usd | None
    cache_read: Usd | None
    cache_write_5m: Usd | None
    cache_write_1h: Usd | None
    reasoning: Usd | None


class TokenPrice(BaseModel):
    vendor: str
    provider_id: str
    model_id: str
    publisher: str
    serving_mode: str
    context_tier: Literal["default", "le_threshold", "gt_threshold"]
    context_threshold_tokens: int | None = None
    usd_per_1m: UsdPer1M
    confidence: Literal["verified", "single_source"]
    sources_agree: bool | None = None
    source_urls: list[str]
    first_seen: date = Field(description="First snapshot showing this price, not the vendor's effective date")
    is_stale: bool


class Source(BaseModel):
    id: Literal["models.dev", "anthropic"]
    url: str
    retrieved_at: datetime


class TokenPriceSnapshot(BaseModel):
    api_version: Literal["v1"]
    kind: Literal["derived"]
    snapshot_date: date
    generated_at: datetime
    unit: Literal["USD per 1M tokens"]
    normalisation: Literal["token-prices-v1"]
    sources: list[Source]
    count: int = Field(ge=0)
    items: list[TokenPrice]


class TokenPricesQuery(BaseModel):
    """Query parameters. None of them changes the price; an unknown one is a 422, so a typo costs nothing."""

    model_config = ConfigDict(extra="forbid")

    vendor: str | None = Field(
        default=None,
        description="Comma-separated vendor filter, e.g. `anthropic,openai`",
        pattern=r"^[A-Za-z0-9_.-]+(,[A-Za-z0-9_.-]+)*$",
        max_length=200,
    )
    model: str | None = Field(
        default=None,
        description="Case-insensitive substring match on `model_id`",
        min_length=1,
        max_length=100,
    )
    include_stale: bool = Field(
        default=False,
        description="Include rows last observed 14 or more days before the snapshot",
    )


class SnapshotStore:
    """Serves the newest dated snapshot in a folder, re-reading it only when it changes."""

    def __init__(self, directory: Path) -> None:
        self.directory = directory
        self._cached: tuple[Path, int, TokenPriceSnapshot] | None = None

    def current(self) -> TokenPriceSnapshot:
        path = self._newest()
        mtime = path.stat().st_mtime_ns
        if self._cached and self._cached[:2] == (path, mtime):
            return self._cached[2]
        try:
            snapshot = TokenPriceSnapshot.model_validate_json(path.read_bytes())
        except (OSError, ValidationError) as error:
            logger.error("token-price snapshot %s is invalid: %s", path.name, error)
            raise SnapshotUnavailable from error
        if snapshot.snapshot_date.isoformat() != SNAPSHOT_FILE.match(path.name).group(1):
            logger.error("token-price snapshot %s carries snapshot_date %s", path.name, snapshot.snapshot_date)
            raise SnapshotUnavailable
        self._cached = (path, mtime, snapshot)
        return snapshot

    def _newest(self) -> Path:
        try:
            names = [p.name for p in self.directory.iterdir() if SNAPSHOT_FILE.match(p.name)]
        except OSError as error:
            logger.error("snapshot folder %s can't be read: %s", self.directory, error)
            raise SnapshotUnavailable from error
        if not names:
            logger.error("no token-price snapshot in %s", self.directory)
            raise SnapshotUnavailable
        # The ISO date in the name sorts chronologically.
        return self.directory / max(names)


def select(snapshot: TokenPriceSnapshot, query: TokenPricesQuery) -> TokenPriceSnapshot:
    """Apply the query filters; `count` is the number of items left."""
    vendors = {v.lower() for v in query.vendor.split(",")} if query.vendor else None
    needle = query.model.lower() if query.model else None
    items = [
        item
        for item in snapshot.items
        if (query.include_stale or not item.is_stale)
        and (vendors is None or item.vendor.lower() in vendors)
        and (needle is None or needle in item.model_id.lower())
    ]
    return snapshot.model_copy(update={"items": items, "count": len(items)})
