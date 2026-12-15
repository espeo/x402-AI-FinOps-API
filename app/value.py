"""POST /v1/value: request and response models (SPEC.md §4.4).

Is AI-assisted development worth it for a team? The caller sends the team, the period and their
own developer cost; the answer is the team's cost without AI, and its developers, AI cost, total
cost and saving or extra output with AI, at the public low, mid and high multipliers (plus a custom
one if asked for), with the break-even multiplier.

As on /v1/estimate, the calculation never runs here: the route validates the body, forwards it
unchanged to the estimate service (`EstimateService.value`), and adds `api_version` and
`generated_at` to what comes back.
"""

from datetime import date, datetime
from decimal import Decimal
from fractions import Fraction
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator
from pydantic.json_schema import SkipJsonSchema

from app.estimate import EstimateInputs, EstimateRequest, StatedBillingModel, UsageProfile

Mode = Literal["same_output", "same_team", "same_budget"]
Level = Literal["low", "mid", "high"]
Tier = Literal["public", "custom"]
MAX_MULTIPLIER = 5

# A clearer message than "Field required" where a missing field has no default (SPEC §4.4).
MISSING_MESSAGES = {
    ("body", "developer_cost_usd_per_month"): (
        "Field required: what one developer costs you per month, fully loaded, in USD. "
        "It is your own figure, and there is no default"
    ),
}


# ---------- request ----------
#
# Strict, like EstimateRequest: JSON types only, no unknown fields, and an explicit null is a 422.


class Multiplier(BaseModel):
    """How much more each developer delivers with AI: a public level, or the caller's own figure."""

    model_config = ConfigDict(extra="forbid", strict=True)

    source: Tier = "public"
    level: Level = None
    value: float = Field(default=None, ge=1, le=MAX_MULTIPLIER)
    share: float = Field(default=None, gt=0, le=1)
    speedup: float = Field(default=None, ge=1, le=100)

    @model_validator(mode="after")
    def _one_way_to_give_it(self) -> "Multiplier":
        """Public takes a level (default mid). Custom takes value, or share and speedup, never both."""
        given = self.model_fields_set
        parts = given & {"share", "speedup"}
        if self.source == "public":
            if custom := sorted(given & {"value", "share", "speedup"}):
                raise ValueError(f"a public multiplier takes a level, not {' or '.join(custom)}")
            return self
        if "level" in given:
            raise ValueError("a custom multiplier takes value, or share and speedup, not a level")
        if "value" in given and parts:
            raise ValueError("give value, or share and speedup, not both")
        if "value" not in given and parts != {"share", "speedup"}:
            raise ValueError("a custom multiplier needs value, or both share and speedup")
        if parts:
            # Exact, as the service computes it, so a body at the ceiling isn't refused by a rounding error.
            share, speedup = (Fraction(Decimal(repr(x))) for x in (self.share, self.speedup))
            implied = 1 / ((1 - share) + share / speedup)
            if implied > MAX_MULTIPLIER:
                raise ValueError(
                    f"share and speedup give a multiplier of {float(implied):.4f}; it should be at most {MAX_MULTIPLIER}"
                )
        return self


class ValueRequest(EstimateRequest):
    """The /v1/estimate body, with `duration_weeks` optional (12 by default), plus the value fields."""

    duration_weeks: int = Field(default=None, ge=1, le=104)
    developer_cost_usd_per_month: float = Field(gt=0, le=1_000_000)
    mode: Mode = "same_output"
    multiplier: Multiplier = None
    usage_intensity: float = Field(default=None, ge=0.5, le=5)
    ramp_up_weeks: int = Field(default=None, ge=0, le=26)


# ---------- response (openapi.yaml ValueResponse) ----------


class MultiplierParts(BaseModel):
    share: float
    speedup: float


class MultiplierInputs(BaseModel):
    """The multiplier as asked for, with its default filled in. Only the fields that apply appear."""

    source: Tier
    level: Level | SkipJsonSchema[None] = None
    value: float | SkipJsonSchema[None] = None
    share: float | SkipJsonSchema[None] = None
    speedup: float | SkipJsonSchema[None] = None


class ValueInputs(EstimateInputs):
    """The request with every default filled in. `usage_intensity` null means tied to the multiplier."""

    developer_cost_usd_per_month: float
    mode: Mode
    multiplier: MultiplierInputs
    usage_intensity: float | None
    ramp_up_weeks: int


class Period(BaseModel):
    weeks: int
    months: float
    basis: str


class Baseline(BaseModel):
    """The team without AI over the period (O1)."""

    developers: int
    developer_cost_usd: float
    output_developer_months: float


class DeveloperAiCost(BaseModel):
    seats_usd: float
    usage_usd: float
    basis: str
    extra_usage: Literal["not_estimated"] | SkipJsonSchema[None] = None


class DeveloperAiCostByBillingModel(BaseModel):
    api: DeveloperAiCost
    team: DeveloperAiCost
    enterprise: DeveloperAiCost


class PerDeveloper(BaseModel):
    developer_cost_usd: float
    ai_cost_at_measured_usage: DeveloperAiCostByBillingModel


class BreakEven(BaseModel):
    """m* and its sentence (O5). The three numbers are null when no multiplier pays."""

    multiplier: float | None
    percent_more: float | None
    ai_cost_per_developer_usd: float | None
    sentence: str


class BreakEvenByBillingModel(BaseModel):
    api: BreakEven
    team: BreakEven
    enterprise: BreakEven


class ScenarioMultiplier(BaseModel):
    tier: Tier
    level: Level | None
    value: float
    label: str | SkipJsonSchema[None] = None
    from_parts: MultiplierParts | SkipJsonSchema[None] = None


class ScenarioCost(BaseModel):
    """Developers, cost and output with AI under one billing model (O2–O4)."""

    developers: int
    developers_unrounded: float
    developer_cost_usd: float
    seats_usd: float
    usage_usd: float
    ai_cost_usd: float
    total_usd: float
    saving_usd: float
    output_developer_months: float
    extra_output_developer_months: float
    extra_usage: Literal["not_estimated"] | SkipJsonSchema[None] = None


class ScenarioCostByBillingModel(BaseModel):
    api: ScenarioCost
    team: ScenarioCost
    enterprise: ScenarioCost


class Scenario(BaseModel):
    multiplier: ScenarioMultiplier
    usage_intensity: float
    average_multiplier: float
    by_billing_model: ScenarioCostByBillingModel


class Scenarios(BaseModel):
    """The public levels always (O6); `custom` only when the request asked for a custom multiplier."""

    low: Scenario
    mid: Scenario
    high: Scenario
    custom: Scenario | SkipJsonSchema[None] = None


class ValueHeadline(BaseModel):
    billing_model: StatedBillingModel
    mode: Mode
    scenario: Literal["low", "mid", "high", "custom"]
    multiplier: float
    break_even_multiplier: float | None
    sentence: str
    developers: int
    total_usd: float
    saving_usd: float
    extra_output_developer_months: float


class Citation(BaseModel):
    id: int
    source: str
    url: str


class EvidenceLevel(BaseModel):
    multiplier: float
    anchors: str
    citations: list[Citation]


class EvidenceLevels(BaseModel):
    low: EvidenceLevel
    mid: EvidenceLevel
    high: EvidenceLevel


class Evidence(BaseModel):
    tier: Literal["public"]
    version: str
    researched_on: date
    basis: str
    above_high: str
    levels: EvidenceLevels


class ValueAssumptions(BaseModel):
    evidence: Evidence
    usage_profile: UsageProfile
    notes: list[str]
    cost_notes: list[str]


class ValueResponse(BaseModel):
    api_version: Literal["v1"]
    inputs: ValueInputs
    label: str
    period: Period
    baseline: Baseline
    per_developer: PerDeveloper
    break_even: BreakEvenByBillingModel
    scenarios: Scenarios
    selected: Literal["low", "mid", "high", "custom"]
    headline: ValueHeadline
    evidence_tier: Tier
    evidence_version: str
    price_book_version: str
    seat_prices_verified_on: date
    assumptions: ValueAssumptions
    generated_at: datetime
