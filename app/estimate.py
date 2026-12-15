"""POST /v1/estimate: request and response models, and the estimate services it and POST /v1/value call (SPEC.md §4.3, §4.4, §6).

The calculation never runs here. The route validates the body, forwards it unchanged to an
estimate service, and adds `api_version` and `generated_at` to what comes back. The service is
the internal estimate API (`InternalEstimateService`, at ESTIMATE_URL); tests, and local runs
without ESTIMATE_URL, use `StubEstimateService`, which answers from fixtures/estimate/ and
fixtures/value/. The value route's own models are in app/value.py.

A request picks its usage profile with `usage_profile` (SPEC §4.3): "reference", the default, or
"vendor_figure", a profile derived from a vendor's published average cost. The service holds both.
"""

import json
import logging
import math
from datetime import date, datetime
from pathlib import Path
from typing import Annotated, Literal, Protocol

import httpx
from pydantic import BaseModel, ConfigDict, Field, ValidationError, ValidationInfo, field_validator
from pydantic.json_schema import SkipJsonSchema

logger = logging.getLogger(__name__)

FIXTURES = Path(__file__).resolve().parent.parent / "fixtures" / "estimate"
VALUE_FIXTURES = FIXTURES.parent / "value"
# An estimate takes milliseconds; a slow service must not hold the paying client (SPEC §6).
TIMEOUT_SECONDS = 5.0
SHARE_SUM_TOLERANCE = 0.001

BillingModel = Literal["api", "team", "enterprise"]
UsageProfileName = Literal["reference", "vendor_figure"]
SeatType = Literal["standard", "premium"]
BillingCycle = Literal["annual", "monthly"]
Share = Annotated[float, Field(gt=0, le=1)]
Unit = Annotated[float, Field(ge=0, le=1)]
Tokens = Annotated[int, Field(ge=0)]


class EstimateServiceError(Exception):
    """The estimate service failed: 502 (it answered something invalid) or 503 (unreachable or timed out)."""

    def __init__(self, status: Literal[502, 503], message: str) -> None:
        super().__init__(message)
        self.status = status


class EstimateRejected(Exception):
    """The estimate service answered 422 to an estimate or a value request; its body is passed on unchanged (SPEC §5)."""

    def __init__(self, body: object) -> None:
        super().__init__("the estimate service rejected the request")
        self.body = body


# ---------- request ----------
#
# Strict: JSON types only ("8" or 8.0 is not an integer) and no unknown fields, so a typo is a
# free 422. Optional fields default to None without allowing null: a missing field takes the
# service's default, an explicit null is a 422, as in openapi.yaml.


class TeamPlan(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    seat_type: SeatType = "premium"
    billing_cycle: BillingCycle = "monthly"


class Cache(BaseModel):
    """Each field defaults to the usage profile's measured value."""

    model_config = ConfigDict(extra="forbid", strict=True)

    hit_rate: Unit = None
    write_1h_share: Unit = None


class EstimateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    team_size: int = Field(ge=1, le=1000)
    duration_weeks: int = Field(ge=1, le=104)
    billing_model: BillingModel = "team"
    team_plan: TeamPlan = None
    model_mix: dict[str, Share] = Field(default=None, min_length=1, max_length=10)
    cache: Cache = None
    usage_profile: UsageProfileName = "reference"

    @field_validator("model_mix")
    @classmethod
    def _mix_is_whole_and_known(cls, mix: dict[str, float], info: ValidationInfo) -> dict[str, float]:
        """Shares sum to 1 ± 0.001, and every id is one `/v1/meta` lists (passed as the `models` context)."""
        problems = []
        if abs(math.fsum(mix.values()) - 1) > SHARE_SUM_TOLERANCE:
            problems.append(f"shares must sum to 1 ± {SHARE_SUM_TOLERANCE}, not {math.fsum(mix.values()):g}")
        accepted = (info.context or {}).get("models")
        if accepted is not None and (unknown := [model for model in mix if model not in accepted]):
            problems.append(f"unknown model ids {unknown}: GET /v1/meta lists the ones accepted")
        if problems:
            raise ValueError("; ".join(problems))
        return mix


# ---------- response (openapi.yaml EstimateResponse) ----------

# openapi.yaml's BillingModel and UsageProfileName schemas carry the request's default, also where a
# response repeats it.
StatedBillingModel = Annotated[BillingModel, Field(json_schema_extra={"default": "team"})]
StatedUsageProfile = Annotated[UsageProfileName, Field(json_schema_extra={"default": "reference"})]


class PlanInputs(BaseModel):
    seat_type: SeatType
    billing_cycle: BillingCycle


class CacheInputs(BaseModel):
    hit_rate: float
    write_1h_share: float


class EstimateInputs(BaseModel):
    """The request with every default filled in."""

    team_size: int
    duration_weeks: int
    billing_model: StatedBillingModel
    team_plan: PlanInputs
    model_mix: dict[str, float]
    cache: CacheInputs
    usage_profile: StatedUsageProfile


class TokensByClass(BaseModel):
    input: Tokens
    output: Tokens
    cache_write_5m: Tokens
    cache_write_1h: Tokens
    cache_read: Tokens


class TokenCostByClass(BaseModel):
    """List cost in USD by token class."""

    input: float
    output: float
    cache_write_5m: float
    cache_write_1h: float
    cache_read: float


class ListCostByClass(TokenCostByClass):
    """Web search is billed per request, not per model."""

    web: float


class ModelBreakdown(BaseModel):
    model_id: str
    share: float
    tokens_by_class: TokensByClass
    list_cost_by_class: TokenCostByClass
    list_cost_usd: float


class BillingModelCost(BaseModel):
    """The seat fields appear only where they apply, so the route leaves out what the service left out."""

    total_usd: float
    basis: str
    seat_months: int | SkipJsonSchema[None] = None
    seat_price_usd: float | SkipJsonSchema[None] = None
    extra_usage: Literal["not_estimated"] | SkipJsonSchema[None] = None


class CostByBillingModel(BaseModel):
    api: BillingModelCost
    team: BillingModelCost
    enterprise: BillingModelCost


class Headline(BaseModel):
    billing_model: StatedBillingModel
    total_usd: float


class Window(BaseModel):
    start: date
    end: date
    days: int
    active_days: int


class ProfileSource(BaseModel):
    """Where a vendor-figure profile's level comes from. `page_date` is null when the page has no date."""

    publisher: str
    title: str
    url: str
    quote: str
    page_date: date | None
    retrieved_on: date
    basis: str


class ProfileConversion(BaseModel):
    """How a published cost became tokens: the steps and the assumptions, published with every result."""

    from_profile: str
    price_book_version: str
    target_cost_per_active_day_usd: float
    from_cost_per_active_day_usd: float
    scale_factor: float
    cost_per_active_day_usd: float
    target_cost_per_month_usd: list[float]
    cost_per_month_usd: float
    method: list[str]
    assumptions: list[str]


class UsageProfile(BaseModel):
    """`source` and `conversion` appear only on a profile derived from a published figure (`vendor_figure`)."""

    profile_id: str
    kind: Literal["reference", "illustrative", "vendor_figure"]
    label: str
    window: Window | None
    tokens_per_active_day: dict[str, float]
    web_search_per_active_day: float
    active_days_per_week: float
    cache_hit_rate: Unit
    write_1h_share: Unit
    long_prompt_over_tokens: int
    long_prompt_share: Unit
    measured_mix: dict[str, float] | None
    roll_forward: dict[str, str]
    model_mix: dict[str, float]
    source: ProfileSource | SkipJsonSchema[None] = None
    conversion: ProfileConversion | SkipJsonSchema[None] = None


class Assumptions(BaseModel):
    usage_profile: UsageProfile
    notes: list[str]


class EstimateResponse(BaseModel):
    api_version: Literal["v1"]
    inputs: EstimateInputs
    tokens_by_class: TokensByClass
    by_model: list[ModelBreakdown]
    list_cost_usd: float
    list_cost_by_class: ListCostByClass
    cost_by_billing_model: CostByBillingModel
    headline: Headline
    leverage_ratio: float
    assumptions: Assumptions
    price_book_version: str
    seat_prices_verified_on: date
    generated_at: datetime


# ---------- the estimate services ----------


class EstimateMeta(BaseModel):
    """What the service's `GET /meta` returns; `/v1/meta` repeats it."""

    price_book_version: str
    models: list[str]
    profile_id: str
    profile_kind: Literal["reference", "illustrative"]
    seat_prices_verified_on: date
    # The public evidence /v1/value runs on. None from a service that doesn't serve value results.
    evidence_version: str | None = None
    # The profile id behind each `usage_profile` a request may name. None from a service that serves one profile.
    usage_profiles: dict[str, str] | None = None


class EstimateService(Protocol):
    """What /v1/estimate and /v1/value call. Raises EstimateServiceError or EstimateRejected, so nothing settles."""

    async def meta(self) -> EstimateMeta: ...

    async def estimate(self, body: dict) -> dict:
        """The response for `body` (the request as the client sent it), minus `api_version` and `generated_at`."""
        ...

    async def value(self, body: dict) -> dict:
        """The value result for `body`, as `estimate` answers an estimate."""
        ...


class InternalEstimateService:
    """The client of the internal estimate API (SPEC §6), with its shared token on every call."""

    def __init__(self, url: str, token: str, timeout: float = TIMEOUT_SECONDS) -> None:
        self._url = url.rstrip("/")
        self._headers = {"Authorization": f"Bearer {token}"}
        self._timeout = timeout

    async def meta(self) -> EstimateMeta:
        reply = await self._call("GET", "/meta")
        try:
            return EstimateMeta.model_validate(reply)
        except ValidationError as error:
            raise EstimateServiceError(502, "The estimate service returned invalid metadata") from error

    async def estimate(self, body: dict) -> dict:
        return await self._call("POST", "/estimate", json=body)

    async def value(self, body: dict) -> dict:
        return await self._call("POST", "/value", json=body)

    async def _call(self, method: str, path: str, **kwargs) -> dict:
        try:
            async with httpx.AsyncClient(timeout=self._timeout) as http:
                reply = await http.request(method, self._url + path, headers=self._headers, **kwargs)
        except httpx.TimeoutException as error:
            logger.warning("estimate service %s %s timed out", method, path)
            raise EstimateServiceError(503, "The estimate service timed out") from error
        except httpx.ConnectError as error:
            logger.warning("estimate service %s %s unreachable", method, path)
            raise EstimateServiceError(503, "The estimate service is unreachable") from error
        except httpx.HTTPError as error:
            logger.warning("estimate service %s %s failed: %s", method, path, type(error).__name__)
            raise EstimateServiceError(502, "The estimate service failed") from error
        try:
            content = reply.json()
        except ValueError:
            content = None
        if reply.status_code == 422 and path in ("/estimate", "/value") and content is not None:
            raise EstimateRejected(content)
        if reply.status_code != 200 or not isinstance(content, dict):
            logger.warning("estimate service %s %s answered %s", method, path, reply.status_code)
            raise EstimateServiceError(502, "The estimate service returned an invalid reply")
        return content


class _FixedAnswers:
    """The fixed samples in a fixtures folder and the service's answers to them in one answers file."""

    def __init__(self, directory: Path, answers: str = "expected.json") -> None:
        samples = json.loads((directory / "samples.json").read_text())
        self.answers = json.loads((directory / answers).read_text())
        self._pairs = [(samples[name], self.answers[name]) for name in self.answers]
        self.default = self.answers["default"]

    def answer(self, body: dict) -> dict:
        """The answer to the sample equal to `body`, else the default sample's: a copy the caller may change."""
        answer = next((answer for sample, answer in self._pairs if sample == body), self.default)
        return json.loads(json.dumps(answer))


class _ByProfile:
    """The fixed answers of one route on each usage profile: expected.json (illustrative, standing in for the
    reference) and expected_vendor_figure.json (the samples with `usage_profile: "vendor_figure"`)."""

    def __init__(self, directory: Path) -> None:
        self.reference = _FixedAnswers(directory)
        self.vendor_figure = _FixedAnswers(directory, "expected_vendor_figure.json")

    def answer(self, body: dict) -> dict:
        """The answer on the profile `body` names, to the fixed sample equal to the rest of `body`."""
        rest = {key: value for key, value in body.items() if key != "usage_profile"}
        answers = self.vendor_figure if body.get("usage_profile") == "vendor_figure" else self.reference
        return answers.answer(rest)


class StubEstimateService:
    """Fixed answers from fixtures/estimate/ and fixtures/value/, for tests and local runs without the internal estimate API.

    A body equal to one of the fixed samples gets the service's answer for it, on the profile it
    names (`usage_profile`); any other valid body gets the default sample's answer on that profile,
    so its `inputs` don't echo that body.
    """

    def __init__(self, directory: Path = FIXTURES, value_directory: Path = VALUE_FIXTURES) -> None:
        self._estimates = _ByProfile(directory)
        self._values = _ByProfile(value_directory)
        default = self._estimates.reference.default
        profile = default["assumptions"]["usage_profile"]
        vendor_figure = self._estimates.vendor_figure.default["assumptions"]["usage_profile"]
        self._meta = EstimateMeta(
            price_book_version=default["price_book_version"],
            models=sorted(
                {
                    model
                    for answer in self._estimates.reference.answers.values()
                    for model in answer["inputs"]["model_mix"]
                }
            ),
            profile_id=profile["profile_id"],
            profile_kind=profile["kind"],
            seat_prices_verified_on=default["seat_prices_verified_on"],
            evidence_version=self._values.reference.default["evidence_version"],
            usage_profiles={"reference": profile["profile_id"], "vendor_figure": vendor_figure["profile_id"]},
        )

    async def meta(self) -> EstimateMeta:
        return self._meta

    async def estimate(self, body: dict) -> dict:
        return self._estimates.answer(body)

    async def value(self, body: dict) -> dict:
        return self._values.answer(body)
