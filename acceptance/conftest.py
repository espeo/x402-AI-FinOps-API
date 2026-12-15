"""Live acceptance run of SPEC.md §8 against a running server: `make accept BASE_URL=…`.

It pays real test USDC on Base Sepolia: $0.50 per full run, one token-price call ($0.01), five
estimates ($0.05 each) and four value results ($0.06 each). CI never runs it, because every test here carries the `accept` marker
and pyproject.toml deselects that marker unless `-m accept` is given.

Each setting comes from the environment, else from `accept.env`, else from the server's `.env`
(both files in x402/, both gitignored):

    BASE_URL            the server under test (environment only; make passes it)
    EVM_PRIVATE_KEY     the payer's testnet key. Never printed, and never in `.env`, which the
                        server reads: it refuses to start with a private key in its environment
    PAY_TO              the receiving address the server must ask for
    LEDGER_PATH         the server's sales ledger, read only when BASE_URL is on this machine
    LEAK_DENYLIST_PATH  optional: a local file of strings no response may contain

At the end the run prints a short report: pass or fail per check, and the transaction hashes.
"""

import asyncio
import json
import os
import sqlite3
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from urllib.parse import urlsplit

import httpx
import pytest
from dotenv import dotenv_values
from eth_account import Account

from x402.http.utils import decode_payment_required_header, decode_payment_response_header

from client import pay

ROOT = Path(__file__).resolve().parent.parent  # x402/
LOCAL_HOSTS = {"127.0.0.1", "localhost", "::1"}
PATH = "/v1/token-prices"
ESTIMATE_PATH = "/v1/estimate"
# The three fixed samples (small, default, maximum mix) and the internal estimate API's answers
# to them, by the profile they were made on (SPEC §6): profile id -> (answers, fixture file).
SAMPLES = {
    k: v for k, v in json.loads((ROOT / "fixtures/estimate/samples.json").read_text()).items() if k != "_comment"
}
EXPECTED = {
    answers["default"]["assumptions"]["usage_profile"]["profile_id"]: (answers, name)
    for name in ("expected.json",)
    for answers in [json.loads((ROOT / "fixtures/estimate" / name).read_text())]
}
# The fixed samples of POST /v1/value and the expected answers, by profile, as for the estimate.
VALUE_PATH = "/v1/value"
VALUE_SAMPLES = {
    k: v for k, v in json.loads((ROOT / "fixtures/value/samples.json").read_text()).items() if k != "_comment"
}
VALUE_EXPECTED = {
    answers["default"]["assumptions"]["usage_profile"]["profile_id"]: (answers, name)
    for name in ("expected.json",)
    for answers in [json.loads((ROOT / "fixtures/value" / name).read_text())]
}
# A failed settlement that broadcast nothing moved no funds, so check 2 retries it once (README).
RETRY_AFTER_SECONDS = 5


def setting(name: str) -> str | None:
    for source in (os.environ, dotenv_values(ROOT / "accept.env"), dotenv_values(ROOT / ".env")):
        if source.get(name):
            return source[name]
    return None


# ---------- the report ----------


@dataclass
class Report:
    started: str = field(default_factory=lambda: datetime.now(UTC).isoformat(timespec="seconds").replace("+00:00", "Z"))
    titles: dict[str, str] = field(default_factory=dict)  # nodeid -> check, in collection order
    outcomes: dict[str, tuple[str, str]] = field(default_factory=dict)  # nodeid -> (outcome, reason)
    details: dict[str, list[str]] = field(default_factory=dict)  # nodeid -> lines
    context: dict[str, str] = field(default_factory=dict)  # payer, payTo, ledger
    transactions: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)


REPORT = pytest.StashKey[Report]()


def pytest_configure(config: pytest.Config) -> None:
    config.stash[REPORT] = Report()


def pytest_itemcollected(item: pytest.Item) -> None:
    doc = (getattr(getattr(item, "function", None), "__doc__", None) or item.name).strip().splitlines()[0]
    case = f" ({item.callspec.id})" if hasattr(item, "callspec") else ""
    item.config.stash[REPORT].titles[item.nodeid] = doc.rstrip(".") + case


@pytest.hookimpl(wrapper=True)
def pytest_runtest_makereport(item: pytest.Item, call: pytest.CallInfo):
    report = yield
    outcomes = item.config.stash[REPORT].outcomes
    if report.when == "call" or report.outcome != "passed":
        if report.skipped:
            reason = report.longrepr[2].removeprefix("Skipped: ") if isinstance(report.longrepr, tuple) else ""
            outcomes.setdefault(item.nodeid, ("skip", reason))
        elif report.failed:
            crash = getattr(report.longrepr, "reprcrash", None)
            outcomes[item.nodeid] = ("fail", crash.message.splitlines()[0] if crash else str(report.longrepr))
        else:
            outcomes.setdefault(item.nodeid, ("pass", ""))
    return report


def pytest_terminal_summary(terminalreporter, exitstatus: int, config: pytest.Config) -> None:
    report = config.stash[REPORT]
    if not report.outcomes:
        return
    write = terminalreporter.write_line
    terminalreporter.write_sep("=", f"SPEC §8 acceptance run against {os.environ.get('BASE_URL')}")
    write("  ".join([report.started, *(f"{k} {v}" for k, v in report.context.items())]))
    for nodeid, title in report.titles.items():
        if nodeid in report.outcomes:
            outcome, reason = report.outcomes[nodeid]
            write(f"{outcome.upper():<5} {title}")
            for line in [*report.details.get(nodeid, []), *([reason] if reason else [])]:
                write(f"      {line}")
    write("Transactions (Base Sepolia):" if report.transactions else "Transactions: none")
    for line in report.transactions:
        write(f"  {line}")
    for line in report.notes:
        write(f"Note: {line}")
    counts = {o: sum(1 for outcome, _ in report.outcomes.values() if outcome == o) for o in ("pass", "fail", "skip")}
    verdict = "FAIL" if counts["fail"] else "PASS"
    write(f"Result: {verdict} ({counts['pass']} passed, {counts['fail']} failed, {counts['skip']} skipped)")


@pytest.fixture
def note(request: pytest.FixtureRequest):
    """Adds a line under the current check in the report."""
    return request.config.stash[REPORT].details.setdefault(request.node.nodeid, []).append


@pytest.fixture(scope="session")
def report(pytestconfig: pytest.Config) -> Report:
    return pytestconfig.stash[REPORT]


# ---------- the server under test ----------


@pytest.fixture(scope="session")
def base_url() -> str:
    url = os.environ.get("BASE_URL")
    if not url:
        pytest.fail("BASE_URL is not set: run `make accept BASE_URL=http://127.0.0.1:4021`")
    return url.rstrip("/")


@pytest.fixture(scope="session")
def responses() -> list[tuple[str, str]]:
    """Every response of the run as (label, text): bodies and decoded payment headers, for the leak hook."""
    return []


@pytest.fixture(scope="session")
def http(base_url: str, responses: list[tuple[str, str]]):
    def record(response: httpx.Response) -> None:
        response.read()
        label = f"{response.request.method} {response.request.url.path} {response.status_code}"
        responses.append((f"{label} body", response.text))
        for name, decode in (
            ("payment-required", decode_payment_required_header),
            ("payment-response", decode_payment_response_header),
        ):
            if name in response.headers:
                responses.append((f"{label} {name.upper()}", decode(response.headers[name]).model_dump_json()))

    with httpx.Client(base_url=base_url, timeout=60, event_hooks={"response": [record]}) as client:
        try:
            client.get("/health").raise_for_status()
        except httpx.HTTPError as error:
            pytest.fail(f"no API answering at {base_url}/health: {error}")
        yield client


@pytest.fixture(scope="session")
def pay_to(report: Report) -> str:
    address = setting("PAY_TO")
    if not address:
        pytest.fail("PAY_TO is not set: the receiving address the server must ask for (accept.env or .env)")
    report.context["payTo"] = address
    return address


@dataclass(frozen=True)
class Payer:
    key: str = field(repr=False)  # never printed

    @property
    def address(self) -> str:
        return Account.from_key(self.key).address


@pytest.fixture(scope="session")
def payer(report: Report) -> Payer:
    key = setting("EVM_PRIVATE_KEY")
    if not key:
        pytest.fail("EVM_PRIVATE_KEY is not set: your funded testnet payer key, at run time or in accept.env")
    payer = Payer(key)
    report.context["payer"] = payer.address
    return payer


class Ledger:
    """The server's sales ledger, read only."""

    def __init__(self, path: Path) -> None:
        if not path.is_file():
            pytest.fail(f"no sales ledger at {path}: set LEDGER_PATH to the one the server writes")
        self.path = path

    def last_id(self) -> int:
        return self._query("SELECT COALESCE(MAX(id), 0) AS id FROM sales")[0]["id"]

    def rows_after(self, last_id: int) -> list[dict]:
        return self._query("SELECT * FROM sales WHERE id > ? ORDER BY id", last_id)

    def _query(self, sql: str, *args) -> list[dict]:
        with sqlite3.connect(f"{self.path.as_uri()}?mode=ro", uri=True) as db:
            db.row_factory = sqlite3.Row
            return [dict(row) for row in db.execute(sql, args)]


@pytest.fixture(scope="session")
def ledger(base_url: str, report: Report) -> Ledger | None:
    """None when BASE_URL is another machine: its ledger is on that server, and no route serves it."""
    if urlsplit(base_url).hostname not in LOCAL_HOSTS:
        report.context["ledger"] = "not read (BASE_URL is not on this machine)"
        return None
    path = ROOT / (setting("LEDGER_PATH") or "data/sales.sqlite")  # resolved as the server does
    report.context["ledger"] = str(path.relative_to(ROOT) if path.is_relative_to(ROOT) else path)
    return Ledger(path)


@pytest.fixture(scope="session")
def leak_denylist() -> Path | None:
    path = setting("LEAK_DENYLIST_PATH")
    return Path(path).expanduser() if path else None


# ---------- paid calls ----------


def pay_for(
    label: str, call: Callable[[], Awaitable[pay.PaidResponse]], responses: list[tuple[str, str]], report: Report
) -> list[pay.PaidResponse]:
    """One call paid by client/pay.py, retried once if its settlement failed before broadcasting.

    Each attempt's body and settlement go to `responses` for the leak hook, and each transaction
    hash to the report.
    """
    attempts = []
    for attempt in (1, 2):
        paid = asyncio.run(call())
        attempts.append(paid)
        body = paid.body if isinstance(paid.body, str) else json.dumps(paid.body, ensure_ascii=False)
        responses.append((f"{label} {paid.status_code} body (paid)", body))
        settlement = paid.settlement
        if settlement is None:
            break
        responses.append((f"{label} {paid.status_code} PAYMENT-RESPONSE (paid)", settlement.model_dump_json()))
        if settlement.transaction:
            outcome = "settled" if settlement.success else f"failed ({settlement.error_reason})"
            report.transactions.append(
                f"{settlement.transaction} {outcome}  {label}  {pay.EXPLORER}{settlement.transaction}"
            )
        if settlement.success or settlement.transaction or attempt == 2:
            break
        report.notes.append(
            f"{label} attempt 1 got {paid.status_code}: settlement failed ({settlement.error_reason}) "
            f"with nothing broadcast, so no funds moved; retried once after {RETRY_AFTER_SECONDS} s"
        )
        time.sleep(RETRY_AFTER_SECONDS)
    return attempts


@dataclass
class PaidCall:
    attempts: list[pay.PaidResponse]
    ledger_before: int | None  # the ledger's last row id before paying

    @property
    def last(self) -> pay.PaidResponse:
        return self.attempts[-1]


@pytest.fixture(scope="session")
def paid_call(
    base_url: str,
    http: httpx.Client,  # its /health check runs before anything is paid
    payer: Payer,
    ledger: Ledger | None,
    responses: list[tuple[str, str]],
    report: Report,
) -> PaidCall:
    """One GET /v1/token-prices paid by client/pay.py (Yellow checks 2 and 3), $0.01."""
    before = ledger.last_id() if ledger else None
    attempts = pay_for(f"GET {PATH}", partial(pay.get_token_prices, base_url, payer.key), responses, report)
    return PaidCall(attempts, before)


@dataclass
class PaidEstimates:
    calls: dict[str, pay.PaidResponse]  # sample name -> the last attempt of its paid call
    ledger_before: int | None  # the ledger's last row id before the first estimate was paid


@pytest.fixture(scope="session")
def estimates(
    base_url: str,
    http: httpx.Client,
    payer: Payer,
    ledger: Ledger | None,
    responses: list[tuple[str, str]],
    report: Report,
) -> PaidEstimates:
    """The three fixed samples, each sent once to POST /v1/estimate and paid by client/pay.py, $0.15."""
    before = ledger.last_id() if ledger else None
    calls = {}
    for name, body in SAMPLES.items():
        call = partial(pay.post_estimate, base_url, payer.key, body)
        calls[name] = pay_for(f"POST {ESTIMATE_PATH} ({name})", call, responses, report)[-1]
    return PaidEstimates(calls, before)


@pytest.fixture(scope="session")
def values(
    base_url: str,
    http: httpx.Client,
    payer: Payer,
    ledger: Ledger | None,
    responses: list[tuple[str, str]],
    report: Report,
) -> PaidEstimates:
    """The four fixed value samples, each sent once to POST /v1/value and paid by client/pay.py, $0.24."""
    before = ledger.last_id() if ledger else None
    calls = {}
    for name, body in VALUE_SAMPLES.items():
        call = partial(pay.post_value, base_url, payer.key, body)
        calls[name] = pay_for(f"POST {VALUE_PATH} ({name})", call, responses, report)[-1]
    return PaidEstimates(calls, before)
