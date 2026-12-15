"""Leak hook: no response may contain an entry of a private denylist (SPEC §4.3, §8 Green 5).

The denylist is a local file named by LEAK_DENYLIST_PATH, one entry per line; blank lines and
lines starting with # are ignored. An entry matches as a case-insensitive substring. The file
never enters this repo, and a finding names the entry's line number, never the entry, so a
report can be shared.
"""

from collections.abc import Iterable
from pathlib import Path


def load_denylist(path: Path) -> list[tuple[int, str]]:
    """The entries of the denylist file, each with its line number."""
    entries = []
    for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        entry = line.strip()
        if entry and not entry.startswith("#"):
            entries.append((number, entry))
    return entries


def find_leaks(denylist: list[tuple[int, str]], responses: Iterable[tuple[str, str]]) -> list[str]:
    """One finding per entry found in a response, given as (label, text) pairs."""
    findings = []
    for label, text in responses:
        folded = text.casefold()
        findings += [f"denylist line {number} in {label}" for number, entry in denylist if entry.casefold() in folded]
    return findings
