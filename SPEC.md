# x402 API spec: AI SDLC cost data, pay per call

| | |
|---|---|
| Version | 0.4 draft, 2026-11-18: the value form on `/buy`, with an hourly cost that starts at a public benchmark (§1, §4.1). 0.4 draft, 2026-11-17: `POST /v1/value` (§1, §2, §4.4, §5–§8). 0.3 draft, 2026-10-29: one agent client, `client/pay.py`, and no MCP bridge (§2, §6, §7, §8). 0.2 was 2026-10-27 (the estimate contract, §4.3 and §6), 0.1 was 2026-10-22 |
| Contract | [openapi.yaml](openapi.yaml) (OpenAPI 3.1). If the two disagree, fix the OpenAPI file and this text together |
| Decisions | [DECISIONS.md](DECISIONS.md). This spec assumes all of them |
| Stages | Yellow, Green and Value are the stages the API was built in; each has its own acceptance checks (§8). Yellow: `GET /v1/token-prices`. Green: `POST /v1/estimate`. Value: `POST /v1/value`, added 2026-11-17 |
| Hosting | The public instance is hosted separately and is not part of this repository. To run your own, see the README |

## 1. What it is

An HTTP API that AI agents pay per call in USDC using x402 v2. It sells three things:

- **Token prices** (Yellow). A dated snapshot of LLM list prices in USD per 1M tokens, built from public aggregators.
- **Cost estimates** (Green). What AI-assisted development costs for a team of a given size over a given time, at list price and under each Claude billing model.
- **Value results** (section 4.4). What a team costs without AI and with AI-assisted development, from the caller's own developer cost, at public and custom productivity multipliers, and the multiplier at which AI pays for itself.

All three are derived data. None is vendor-confirmed live pricing, and every response says which price book, snapshot or evidence it came from.

People can buy all three by hand, on the API's own page `/buy` (section 4.1), paying from a browser wallet. It pays through the same paid routes, in the same way as an agent.

**Out of scope for v0.1:** accounts or API keys for buyers, subscriptions, browser clients on other origins and CORS, mainnet, Solana, refunds, rate limiting (the payment is the throttle), and v1 x402 clients.

## 2. Parties and settings

| Party | What it is | Holds a private key? |
|---|---|---|
| Agent client | The Python script `client/pay.py` (section 7) | Yes: the payer wallet key, plus a spend cap |
| Resource server | This API: FastAPI with `PaymentMiddlewareASGI` | **No.** It only knows the `payTo` address |
| Facilitator | x402.org in Yellow; CDP from Green | Its own gas wallet, which isn't ours |
| Chain | Base Sepolia, `eip155:84532` | — |

The same payment settings apply to every paid route:

| Field | Value |
|---|---|
| `x402Version` | `2` |
| `scheme` | `exact` (EIP-3009) |
| `network` | `eip155:84532` |
| `asset` | USDC `0x036CbD53842c5426634e7929541eC2318f3dCF7e`, 6 decimals, `extra: {"name": "USDC", "version": "2"}` |
| `payTo` | `PAY_TO` from the environment |
| `maxTimeoutSeconds` | `300` (the SDK default, seen in the hands-on smoke test) |
| `resource.serviceName` | `Espeo AI SDLC Cost API` |
| `resource.tags` | `ai-pricing`, `llm`, `finops`, `cost-estimate` |

Prices per route:

| Route | Price | `amount` (atomic USDC) | Stage |
|---|---|---|---|
| `GET /v1/token-prices` | $0.01 | `"10000"` | Yellow |
| `POST /v1/estimate` | $0.05 | `"50000"` | Green |
| `POST /v1/value` | $0.06 | `"60000"` | 2026-11-17, $0.06 since 2026-11-27 (review F2) |

Prices are flat. Query parameters and request bodies never change the price, because the Python FastAPI adapter can't read a POST body when it sets the price.

**Each paid route has its own price** (review F2). A signed EIP-3009 authorization names only `from`, `to`, `value`, `validAfter`, `validBefore` and `nonce`, never a route, and the SDK matches a payment to a route on scheme, network, asset, amount and `pay_to` alone. Two routes with the same terms would each accept and settle a payment signed for the other. So the server refuses to start when two paid routes share all five, and names both routes; `/v1/value` is $0.06 for that reason.

## 3. Payment flow

This is the standard v2 `authorization` flow (verify → handler → settle). All protocol data travels in headers as base64-encoded JSON.

```
Agent                         API (FastAPI + x402)              Facilitator          Base Sepolia
  │ GET /v1/token-prices          │                                  │                     │
  │──────────────────────────────▶│ no PAYMENT-SIGNATURE             │                     │
  │ 402 + PAYMENT-REQUIRED        │                                  │                     │
  │◀──────────────────────────────│                                  │                     │
  │ sign EIP-3009 authorization (local, offline)                     │                     │
  │ GET … + PAYMENT-SIGNATURE     │                                  │                     │
  │──────────────────────────────▶│ POST /verify ───────────────────▶│                     │
  │                               │◀──────────────── isValid: true   │                     │
  │                               │ run handler                      │                     │
  │                               │ status < 400? POST /settle ─────▶│ transferWithAuth ──▶│
  │                               │◀──────────── success, tx hash    │◀────── receipt ─────│
  │ 200 + body + PAYMENT-RESPONSE │                                  │                     │
  │◀──────────────────────────────│                                  │                     │
```

Rules that follow from the SDK's behaviour:

- **No payment, no work.** Without a valid `PAYMENT-SIGNATURE` the handler doesn't run, and the response is `402` with `PAYMENT-REQUIRED`.
- **The agent pays only for a success.** If the handler returns 400 or above (for example 422 on a bad estimate request), the middleware doesn't settle and the agent is not charged. The agent still has to sign before it learns the body was invalid. Signing alone moves no funds, but with `exact` (EIP-3009 `transferWithAuthorization`) whoever holds the signed payment can submit it until its `validBefore`: the API, the facilitator, and any proxy that terminates TLS in front of the API. It can only pay `pay_to`, the signed amount, once. So the guide says "normally not charged" for errors after signing, and tells buyers how to check a payment on chain (API.md, "When a 402 has no transaction hash").
- **The body waits for settlement.** The response is buffered until `/settle` returns. If settlement fails, the agent gets `402` with a `PAYMENT-RESPONSE` whose `success` is `false`, and no body.
- **`settlement_pending`** (the transaction was broadcast but its receipt wasn't confirmed): the SDK retries settlement once. If it is still unresolved, it is treated as a failure, and the sales ledger keeps the transaction hash so it can be checked on chain. If the retry fails differently, the client sees only the retry's result, and the ledger keeps the pending hash as `pending` beside it.
- **Unconfirmed settlement** (`settlement_unconfirmed`, review F1): the `/settle` call timed out (the SDK's facilitator timeout is 90 s), lost its connection, got a server error (5xx) that holds no settlement result, or got a success status with a body that isn't a valid settlement result (bad JSON or bad data). The facilitator may have broadcast the transfer before that, so it is not a refusal. The agent gets `402` with a `PAYMENT-RESPONSE` whose `success` is `false`, `transaction` is empty and `errorReason` is `settlement_unconfirmed`, with a fixed `errorMessage` (never the exception's text), and a body naming the payment to check: `payer`, `nonce`, `valid_before` and `expires_at`, `network`, `asset` and `pay_to`. The sales ledger keeps it as `unknown` (§6). It is not retried: a second `/settle` can't charge twice, because the nonce is single-use, but its answer can't prove the first one landed either (DECISIONS.md row 10). The buyer's page and the agent client say the buyer may have been charged and how to check, and the client exits 3.
- **Free routes** (section 4.1) never go through the middleware's payment path.

## 4. Endpoints

### 4.1 Free routes

| Route | Returns |
|---|---|
| `GET /health` | `{"status": "ok"}` |
| `GET /v1/meta` | Service version, network, asset, `payTo`, facilitator URL, each paid route with its price, the current `snapshot_date` and `price_book_version`, the model ids `/v1/estimate` and `/v1/value` accept, the id of the usage profile they run on by default, the profile id behind each `usage_profile` a request may name (`usage_profiles`), and the `evidence_version` `/v1/value` runs on |
| `GET /openapi.json`, `GET /docs` | [openapi.yaml](openapi.yaml) itself, minus the routes not available yet, and its UI. The routes the code declares must match it (`tests/test_contract.py`) |
| `GET /guide`, `GET /guide.md`, `GET /` | The agent guide, [API.md](API.md): a web page, the Markdown as it is, and a redirect to the page. Not in the contract, like `/docs` |
| `GET /buy`, `GET /buy.js` | The buyer's page and its script ([app/buy.py](app/buy.py)): a person connects a browser wallet extension (MetaMask, Coinbase Wallet, Rabby) and buys any of the three reports. The value form asks for the cost of one developer per hour and the hours worked per month, and sends their product to the route as `developer_cost_usd_per_month`. Both boxes start with a public benchmark, never an Espeo rate: the EU27 average total labour cost per hour worked in information and communication, 2025 (Eurostat `lc_lci_lev`) at the ECB's 2025 average rate, and the average hours worked per month by employees in that sector (Eurostat `nama_10_a10_e`); the figures and their sources are recorded in [fixtures/benchmark/public-labour-cost.json](fixtures/benchmark/public-labour-cost.json), and the page marks each as a benchmark or as the buyer's own. The result shows the baseline next to the cost with AI, low, mid and high, the break-even multiplier and its sentence, the AI cost per developer in hours at the hourly rate, the evidence tier and both versions, and, on Team, extra usage as not estimated; the buyer's own multiplier, or share of work and speed-up, is marked as theirs. The script pays as in section 3: the unpaid request, the 402's `PAYMENT-REQUIRED`, an EIP-3009 signature from the wallet, then the request again with `PAYMENT-SIGNATURE`. Before the wallet signs, it refuses what the agent client refuses (section 7): another network, asset or `payTo` than `/v1/meta` lists, a price other than the listed one, more than $1, or a `maxTimeoutSeconds` that is missing, not a positive whole number or above 600. Same origin, so no CORS. Not in the contract, like `/docs` |

`/v1/meta` lets an agent see what it is buying before it pays.

### 4.2 `GET /v1/token-prices` (Yellow, $0.01)

**Query parameters** (all optional; none affects the price):

| Name | Type | Meaning |
|---|---|---|
| `vendor` | string, comma-separated | Filter by vendor, e.g. `anthropic,openai` |
| `model` | string | Case-insensitive substring match on `model_id` |
| `include_stale` | boolean, default `false` | Include rows whose last observation is 14 or more days older than the snapshot |

An unknown or invalid query parameter returns `422` and costs nothing (section 3), so a typo never buys the unfiltered list. Filters that match no row return `404` and cost nothing (review F3): `{"error": "No prices match these filters", "filters": {"vendor", "model", "include_stale"}, "snapshot_date"}`, with the `Snapshot-Date` header, so an empty report is never sold. The same holds if a snapshot ever loads with no current rows.

**Response 200** (`application/json`, plus a `Snapshot-Date` header with the `snapshot_date` served, which the sales ledger records):

| Field | Type | Meaning |
|---|---|---|
| `api_version` | string | `"v1"` |
| `kind` | string | Always `"derived"`: built from aggregators, not live vendor data |
| `snapshot_date` | date | The snapshot being served |
| `generated_at` | date-time | When the snapshot job ran |
| `unit` | string | `"USD per 1M tokens"` |
| `normalisation` | string | `"token-prices-v1"`: the rules in 4.2.1 |
| `sources` | array | One entry per source: `id`, `url`, `retrieved_at` |
| `count` | integer | Number of `items` after filtering |
| `items` | array of `TokenPrice` | See below |

`TokenPrice` follows the catalog's `v_current_prices` view, one row per price key:

| Field | Type | Meaning |
|---|---|---|
| `vendor` | string | Selling vendor, e.g. `anthropic`, `aws_bedrock` |
| `provider_id` | string | Vendor × geography price list, e.g. `anthropic_global` |
| `model_id` | string | Canonical, versioned model id (never "latest") |
| `publisher` | string | Who made the model; differs from `vendor` on resale |
| `serving_mode` | string | `on_demand_global`, `batch`, … (the catalog's `dim_serving_mode`) |
| `context_tier` | string | `default`, `le_threshold` or `gt_threshold` |
| `context_threshold_tokens` | integer or null | The threshold for tiered rows (e.g. 100000 for Haiku 5.5) |
| `usd_per_1m` | object | `input`, `output`, `cache_read`, `cache_write_5m`, `cache_write_1h`, `reasoning`. Each is a number or `null` (not priced). `0` means free, which is different from `null` |
| `confidence` | string | `verified` or `single_source` (4.2.1) |
| `sources_agree` | boolean or null | `true`/`false` when the LiteLLM cross-check also lists the key; `null` when it doesn't |
| `source_urls` | array of strings | Where each value came from |
| `first_seen` | date | The first snapshot that showed this price. Not the vendor's effective date, which isn't observable |
| `is_stale` | boolean | Last observed 14 or more days before `snapshot_date` |

#### 4.2.1 Snapshot rules

A weekly job on the operator's machine builds the snapshot (`snapshot` command) and writes `token-prices-YYYY-MM-DD.json`. The job runs outside this repo; this repo receives the file. Yellow covers Anthropic only. It follows the loader contract of an internal price catalog, using JSON files instead of Postgres.

**How the file reaches the API.** After building it, the job checks that the file is valid JSON with that day's `snapshot_date` and at least one item, then copies it into the snapshot folder on the server (`SNAPSHOT_DIR`, mounted read-only into the API). The copy goes to a temporary name and is then renamed, so the API never reads a half-written file. The API serves the newest dated file in that folder and picks up a new one on the next request, with no restart. The image's `fixtures/snapshots` is for tests only.

**A missed week.** If a run fails or the machine is off, nothing changes on the server. The API keeps serving the newest file it has, so `snapshot_date` (in the response, `Snapshot-Date` and `/v1/meta`) stays at the old date, and rows keep ageing towards `is_stale`. The response doesn't error, and a buyer judges freshness from `snapshot_date`. An empty folder is the exception: the API answers 503, so nothing settles.

The snapshot rules:

1. **Sources:** `models.dev/api.json` is the only published source. LiteLLM's `model_prices_and_context_window.json` is an internal cross-check, never published or sold (decided 2026-10-26).
2. **Units are converted at ingest:** models.dev is already USD per 1M; the LiteLLM cross-check is USD per token (× 1e6). Only token-unit prices are published. Per-hour, per-request and per-image prices are dropped.
3. **Drop** any entry whose deprecation date has passed, and LiteLLM's `sample_spec` entry in the cross-check.
4. **A missing price is `null`, never `0`.**
5. **USD only.** Non-USD-only quotes are left out in v0.1, so no FX conversion is needed.
6. **Agreement:** a value differing by more than 1% between models.dev and the LiteLLM cross-check sets `sources_agree: false`, and the models.dev value is published.
7. **Confidence:** `verified` only for Anthropic rows that match the internal price book exactly (it is checked against Anthropic's pricing page). Everything else is `single_source`. A mismatch against the internal price book fails the job.
8. **Field mapping** from each source's JSON to the token types is fixed against the live files and recorded in the job's code, with a test fixture per source.

LiteLLM's data is only used to cross-check, so its licence doesn't gate the sale (DECISIONS.md, "Data licence").

**Example item** (Anthropic list price, from the internal price book):

```json
{
  "vendor": "anthropic",
  "provider_id": "anthropic_global",
  "model_id": "claude-opus-5-5",
  "publisher": "anthropic",
  "serving_mode": "on_demand_global",
  "context_tier": "default",
  "context_threshold_tokens": null,
  "usd_per_1m": {"input": 4, "output": 20, "cache_read": 0.2, "cache_write_5m": 5, "cache_write_1h": 8, "reasoning": null},
  "confidence": "verified",
  "sources_agree": true,
  "source_urls": ["https://platform.claude.com/docs/en/about-claude/pricing"],
  "first_seen": "2026-11-09",
  "is_stale": false
}
```

### 4.3 `POST /v1/estimate` (Green, $0.05)

**Request body** (`application/json`):

| Field | Type | Rules | Default |
|---|---|---|---|
| `team_size` | integer | 1–1000 developers | required |
| `duration_weeks` | integer | 1–104 | required |
| `billing_model` | string | `api`, `team` or `enterprise`. Selects the `headline` figure; all three are always returned | `team` |
| `team_plan.seat_type` | string | `standard` or `premium` | `premium` |
| `team_plan.billing_cycle` | string | `annual` or `monthly` | `monthly` |
| `model_mix` | object | Model id → share of token volume. 1–10 entries, each share > 0 and ≤ 1, sum 1 ± 0.001. Any Claude model in the price-book version in use, by the undated id `/v1/meta` lists | the profile's measured mix, rolled forward (below) |
| `cache.hit_rate` | number | 0–1: the share of prompt tokens read from cache | the profile's `cache_hit_rate` |
| `cache.write_1h_share` | number | 0–1: the share of cache writes that use the 1-hour TTL | the profile's `write_1h_share` |
| `usage_profile` | string | `reference` (the service's default profile; in this repository, an illustrative profile with invented numbers) or `vendor_figure` ("generally accepted usage": a profile derived from Anthropic's published average cost, below) | `reference` |

Unknown fields are rejected. An invalid body returns `422`, listing every problem at once, and costs nothing (section 3).

**Where the calculation runs.** In the internal estimate service, not in this API (section 6). This API verifies the payment, forwards the body unchanged to the service, and adds `api_version` and `generated_at` to what comes back. It never holds the calculation, the price book or the profile.

**Usage profile** (whichever profile is used is returned as `assumptions.usage_profile`; in this repository the default is `illustrative-sample-v1`, invented numbers, and the vendor-figure profile is derived from it):

| Field | Meaning |
|---|---|
| `profile_id`, `kind`, `label` | e.g. `illustrative-sample-v1`. `kind` is `reference` (one real developer's measured usage at list price, labelled as such), `illustrative` (invented numbers, for stubs and tests) or `vendor_figure` (derived from a vendor's published average cost, not measured; below). The API serves the default profile unless a request names `vendor_figure` |
| `window` | `{start, end, days, active_days}`: the dates the profile was measured over. `null` for `illustrative` and `vendor_figure` |
| `tokens_per_active_day` | Mean tokens per active developer-day, by class: `input`, `output`, `cache_write_5m`, `cache_write_1h`, `cache_read` |
| `web_search_per_active_day` | Mean web-search requests per active developer-day |
| `active_days_per_week` | Mean active days per developer-week |
| `cache_hit_rate`, `write_1h_share` | The measured cache behaviour, which `cache` defaults to |
| `long_prompt_over_tokens`, `long_prompt_share` | The share of tokens in calls whose prompt exceeds that many tokens. Used only for models with prompt-length tiers |
| `measured_mix` | Share of token volume by model, as measured. `null` for `illustrative` and `vendor_figure` |
| `roll_forward` | Each measured model → the current model of its family in the price book, e.g. `claude-fable-5` → `claude-fable-5-2` |
| `model_mix` | The measured mix rolled forward: the default `model_mix` |
| `source` | `vendor_figure` only: `publisher`, `title`, `url`, `quote`, `page_date` (`null` when the page has no date), `retrieved_on` and `basis` (what the page says, and doesn't say, about the figure) |
| `conversion` | `vendor_figure` only: how the published cost became tokens. `from_profile`, `price_book_version`, `target_cost_per_active_day_usd`, `from_cost_per_active_day_usd`, `scale_factor`, `cost_per_active_day_usd`, `target_cost_per_month_usd`, `cost_per_month_usd`, and `method` and `assumptions` as sentences |

**Vendor-figure profile ("generally accepted usage").** For a buyer who hasn't measured their team's usage. No published source gives tokens per developer, so it starts from a cost: Anthropic's "Manage costs effectively" page (https://code.claude.com/docs/en/costs) gives an average of about $13 per developer per active day and $150–250 per developer per month. The page has no date; the figure was retrieved on 2026-11-18. It is a vendor figure, with no stated method, sample, models or price basis. The profile is derived, never measured:

```
day_cost(p)        = one active developer-day of profile p at list price, with its own mix and cache
scale_factor       = 13 ÷ day_cost(default profile)               (on the default profile's price-book version)
tokens[c]          = round(default tokens[c] × scale_factor)      for each class c; web search scaled the same
active_days/week   = ((150 + 250) ÷ 2) ÷ 13 ÷ (52 ÷ 12)            = 3.5503
everything else    = the default profile's: cache behaviour, long-prompt share, rolled-forward model mix
```

In this repository's sample data, on `anthropic-2026-11-16`, that is × 1.5162 from `illustrative-sample-v1`, $13.00 per active day and $200.00 a month. A request that sets its own `model_mix` or `cache` keeps these tokens and prices them its way, so its cost per day differs from $13. The result always carries `source` and `conversion`, and its first note names the page, says it has no date and gives the retrieval date.

**Calculation.** Deterministic: the same inputs and the same `price_book_version` give the same output. Cache behaviour first, per active developer-day:

```
prompt          = input + cache_write_5m + cache_write_1h + cache_read     (the profile's tokens per active day)
cache_read      = hit_rate × prompt
input, writes   = the rest of the prompt, in the profile's ratio of input to cache_write_5m + cache_write_1h
cache_write_1h  = writes × write_1h_share;   cache_write_5m = writes − cache_write_1h
output          = the profile's output, unchanged
```

With the default `cache` this gives back the profile's own tokens. Then:

```
dev_days        = team_size × duration_weeks × active_days_per_week
tokens[c]       = dev_days × day_tokens[c]                           for each class c, from the block above
tokens[m][c]    = model_mix[m] × tokens[c]                           for each model m
token_cost[m]   = Σc tokens[m][c] × rate(m, c) / 1e6
                  (tiered models: split tokens[m][c] by long_prompt_share and price each part at its tier)
web_cost        = dev_days × web_search_per_active_day × 10 / 1000
list_cost       = Σm token_cost[m] + web_cost

seat_months     = team_size × ceil(duration_weeks × 12 / 52)
api             = list_cost
team            = seat_months × seat_price(seat_type, billing_cycle)       (extra usage: not estimated)
enterprise      = seat_months × enterprise_seat_price + list_cost
```

Arithmetic is decimal. Token counts are rounded half up to integers, and money to cents, only at the end, each figure from unrounded parts; a total can therefore differ by a cent from the sum of its rounded components. Rates come from the price-book version in force on the request date (the internal price book, v2). Seat prices come from a public seat price list (claude.com/pricing), kept apart from the price book: Team Standard and Premium, annual and monthly, and the Enterprise seat. Internal prices never reach the calculation.

**Response 200** (plus a `Price-Book-Version` header with the `price_book_version` used, which the sales ledger records):

| Field | Meaning |
|---|---|
| `api_version` | `"v1"` |
| `inputs` | The request with every default filled in, `cache` and `usage_profile` included |
| `tokens_by_class` | Total tokens per class |
| `by_model` | Per model: `model_id`, `share`, `tokens_by_class`, `list_cost_by_class` (the five token classes) and `list_cost_usd` |
| `list_cost_usd` | API-equivalent list cost, including web search |
| `list_cost_by_class` | What each component costs at list price: `input`, `output`, `cache_write_5m`, `cache_write_1h`, `cache_read` and `web` |
| `cost_by_billing_model` | `api`, `team`, `enterprise`. Each has `total_usd` and a one-line `basis`; `team` and `enterprise` add `seat_months` and `seat_price_usd`; `team` adds `extra_usage: "not_estimated"` |
| `headline` | `{billing_model, total_usd}` for the requested billing model |
| `leverage_ratio` | `list_cost_usd ÷ cost_by_billing_model.team.total_usd`: how much API-priced usage one Team dollar buys |
| `assumptions` | `usage_profile` (the fields above), plus fixed notes (below) |
| `price_book_version`, `seat_prices_verified_on` | Provenance of every rate used |
| `generated_at` | Timestamp |

Fixed assumption notes returned with every estimate:

1. `reference`: "Usage is one developer's measured habit, scaled up to the team. It is not a forecast." `illustrative`: "Usage comes from an illustrative profile with invented numbers, not from anyone's ledger. It is not a forecast." `vendor_figure`: "Usage is derived from a vendor's published average cost, not measured: Anthropic gives about $13 per developer per active day (Manage costs effectively (Claude Code docs), https://code.claude.com/docs/en/costs; the page has no date; retrieved 2026-11-18). The conversion to tokens and its assumptions are in usage_profile.conversion. It is not a forecast."
2. Token volume is assumed not to depend on the model. Real tokenisers and output lengths differ.
3. On Team, usage beyond plan limits is billed at API rates as extra usage. Plan limits aren't published as token quotas, so extra usage isn't estimated.
4. Seats are billed for whole months, and the annual price assumes an annual commitment.
5. All figures are list prices, excluding tax and any negotiated discount.
6. Fast mode and US-only inference are not modelled.
7. Seat limits aren't applied. Claude sells Team for 2 to 150 seats and Enterprise for at least 20 seats; every billing model here is priced for the team's own size. (The limits come from the seat price list.)

**What the response must never contain:** internal rate cards, costs or margins; project, client or developer names or aliases; per-person data. The internal estimate service carries a leak check: its image and the three fixed samples' outputs are checked against every private name. This API adds only `api_version` and `generated_at` to the body.

### 4.4 `POST /v1/value` ($0.06)

Is AI-assisted development worth it for a team? The caller sends the team, the period and their own developer cost. The answer is the team's cost without AI (the baseline) and, with AI, the developers needed, the AI cost under each billing model, the total cost and the saving or extra output, at the public low, mid and high productivity multipliers and at the caller's own multiplier if one is sent, plus the break-even multiplier. It is an illustration under an assumed multiplier, labelled "Not a forecast".

**Request body** (`application/json`): the `/v1/estimate` body (section 4.3) with `duration_weeks` optional, `usage_profile` included, plus:

| Field | Type | Rules | Default |
|---|---|---|---|
| `developer_cost_usd_per_month` | number | > 0 and ≤ 1,000,000: one developer per month, fully loaded, USD. The caller's own figure | required, no default. Missing, the 422 says what to send and that there is no default |
| `duration_weeks` | integer | 1–104 | `12` |
| `mode` | string | `same_output`, `same_team` or `same_budget` | `same_output` |
| `multiplier.source` | string | `public` or `custom` | `public` |
| `multiplier.level` | string | `low`, `mid` or `high`; `public` only | `mid` |
| `multiplier.value` | number | 1–5; `custom` only | — |
| `multiplier.share`, `multiplier.speedup` | number | share > 0 and ≤ 1, speedup 1–100, both together and instead of `value`; `custom` only. m = 1 ÷ ((1 − share) + share ÷ speedup) must be ≤ 5 | — |
| `usage_intensity` | number | 0.5–5: tokens per developer relative to the usage profile | tied to the multiplier, k = m |
| `ramp_up_weeks` | integer | 0–26 | `0` |

Unknown fields are rejected, an explicit `null` is a 422, and a 422 lists every problem at once and costs nothing. The service also refuses a public multiplier with `value`, `share` or `speedup`, and a custom one with a `level`.

**Where the calculation runs.** In the internal estimate service, as for `/v1/estimate` (section 6): this API forwards the body unchanged to `POST {ESTIMATE_URL}/value` and adds `api_version` and `generated_at` to the reply.

**Multipliers.** The public levels are 1.0, 1.15 and 1.3 in evidence version `public-2026-11-12`: a judgment from published studies, each level with what anchors it and the studies it cites. A custom multiplier is the caller's own figure, and every result that uses it is labelled `custom`. There is no other tier: no figure here comes from anyone's own projects.

**Calculation.** Deterministic: the same body, `price_book_version` and `evidence_version` give the same output. Arithmetic is exact, and money is rounded half up to cents at the end.

```
months          = duration_weeks × 12 / 52
c               = developer_cost_usd_per_month × months                      (one developer over the period)
seats, usage    = one developer's seat cost and usage cost over the period, by billing model, from the
                  estimate's calculation (section 4.3) with team_size 1: api (0, list cost), team (seats, 0),
                  enterprise (seats, list cost)
k               = usage_intensity, or m when it is left out
a               = seats + k × usage                                           (AI cost per developer)
baseline        = N × c,   output N × months developer-months
same_output     D = ceil(N / m)
same_team       D = N
same_budget     D = floor(N × c / (c + a))
total           = D × (c + a);   saving = baseline − total
output          = D × m̄ × months, where m̄ is m averaged over the period after a linear ramp-up from 1
break-even m*   = 1 + a / c; with k tied to m, m* = (c + seats) / (c − usage), and none when usage ≥ c
```

**Response 200** (plus `Price-Book-Version`, which the sales ledger records): `api_version`; `inputs` (the request with every default filled in); `label`; `period`; `baseline` (O1); `per_developer`; `scenarios` (`low`, `mid`, `high`, plus `custom` when asked for), each with its `multiplier`, `usage_intensity`, `average_multiplier` and, by billing model, `developers`, `developers_unrounded`, `developer_cost_usd`, `seats_usd`, `usage_usd`, `ai_cost_usd`, `total_usd`, `saving_usd`, `output_developer_months` and `extra_output_developer_months`, with `extra_usage: "not_estimated"` on Team; `break_even` by billing model, with its sentence "AI pays for itself if each developer delivers at least X% more."; `selected` and `headline`; `evidence_tier` (`public` or `custom`), `evidence_version`, `price_book_version`, `seat_prices_verified_on`; `assumptions` (`evidence` with its citations, `usage_profile`, `notes`, and the estimate's notes as `cost_notes`); `generated_at`. [openapi.yaml](openapi.yaml) `ValueResponse` has every field.

Fixed notes returned with every value result:

1. The multiplier is an assumption, not a measurement of your team.
2. The public range is a judgment from published studies, not a published consensus. The evidence on agentic tools comes from companies and developers that chose when to adopt, not from randomized trials.
3. Output means delivered work per developer (issues, epics, releases), not task speed. Pull requests and commits rise much more than delivered work.
4. The range assumes heavy, near-daily use. Lighter use gives less.
5. Code review is the usual bottleneck. Without more review capacity, extra code may not become extra delivered work.
6. Quality and stability costs (warnings, complexity, incidents) are common in the studies and aren't netted out.
7. No study shows that fewer developers with agents match a larger team without them. Same-output mode assumes the work can be split among fewer people; coordination, absence cover and knowledge concentration aren't modelled.
8. Fewer developers doing more each use more tokens. On Team, usage beyond plan limits is billed as extra usage, which isn't estimated.
9. All AI figures are list prices, excluding tax and negotiated discounts. Developer cost is the client's own figure.

A ramp-up adds a tenth note saying that output uses the average multiplier.

**What the response must never contain:** as for `/v1/estimate`, plus any developer cost but the caller's own. Example developer costs in this repo are round illustrative figures, and say so.

## 5. Errors

| Status | When | Body | Charged? |
|---|---|---|---|
| 200 | Success | Resource JSON + `PAYMENT-RESPONSE` | Yes |
| 402 | Payment missing, invalid, failed to settle, or settlement unconfirmed | `{}` or `{"error": "…"}`, + `PAYMENT-REQUIRED` (missing or invalid) or `PAYMENT-RESPONSE` with `success: false` (settlement failed). Unconfirmed: `errorReason: settlement_unconfirmed` and the `SettlementUnconfirmed` body (§3) | Normally no. With a `transaction`, or when unconfirmed, possibly: check on chain |
| 404 | `GET /v1/token-prices`: the filters match no row (§4.2) | `{"error": "No prices match these filters", "filters": {…}, "snapshot_date": "…"}` | No |
| 422 | Request validation failed | FastAPI's default `{"detail": [{"loc", "msg", "type"}]}` | No |
| 500 | Unexpected server error | `{"error": "Internal Server Error"}` | No |
| 502 | The facilitator's `/verify` or `/supported`, or the internal estimate service, returned something invalid. An invalid `/settle` reply is an unconfirmed settlement instead (402, §3) | `{"error": "…"}` | No |
| 503 | No snapshot could be loaded, or the internal estimate service is unreachable or timed out | `{"error": "…"}` | No |

On `/v1/estimate` and `/v1/value`, a `422` from the internal estimate service is passed on unchanged.

The 402 reason (the `error` field of `PAYMENT-REQUIRED`, or `errorReason` in `PAYMENT-RESPONSE`) comes from the SDK and facilitator, and the API adds none of its own. The codes depend on the facilitator. For an empty payer wallet, the x402.org facilitator returned `invalid_exact_evm_insufficient_balance` in the 2026-10-22 smoke test, and the CDP facilitator returned `insufficient_funds` on 2026-11-09.

The CDP facilitator sends a refused payment or a failed settlement with status 400, where the SDK expects 200. The API reads a refusal (`isValid: false`) or a failed settlement (`success: false`) as it reads a 200 one, whatever the status, so the 402 carries the facilitator's reason and, for a settlement that reverted, its transaction hash, which the sales ledger keeps (§6). Any other non-200 reply stays an error, such as an auth error, a body that isn't a reply, or `isValid: true`/`success: true`: its 402 reason is the SDK's `Facilitator verify failed (<status>): <reply>` (or `settle`), and it is never read as a valid payment or a settled one. The exceptions are on `/settle`: a 5xx reply that isn't a settlement result, and a 200 whose body isn't a valid one. The facilitator had taken the settle call and may have broadcast, so both are `settlement_unconfirmed` (§3), never a 502.

## 6. Configuration and records

Environment (from `.env`, which is gitignored):

| Variable | Yellow | Green |
|---|---|---|
| `NETWORK` | `eip155:84532` | same |
| `PAY_TO` | testnet receiving address | same, until mainnet |
| `FACILITATOR_URL` | `https://x402.org/facilitator` | `https://api.cdp.coinbase.com/platform/v2/x402` |
| `CDP_API_KEY_ID`, `CDP_API_KEY_SECRET` | — (the server refuses to start with them and another facilitator) | required with CDP: the CDP API key's id and secret (Ed25519 base64 or ECDSA PEM). Each facilitator call carries a JWT signed with it, scoped to that call's method and path |
| `PRICE_TOKEN_PRICES_USD`, `PRICE_ESTIMATE_USD`, `PRICE_VALUE_USD` | `0.01`, `0.05`, `0.06` | same |
| `SNAPSHOT_DIR` | the snapshot folder | same |
| `ESTIMATE_URL`, `ESTIMATE_TOKEN` | — | the internal estimate service and its shared secret (below) |

The payer key (`EVM_PRIVATE_KEY`) belongs only to the client's environment, never the server's: the server refuses to start with any variable whose name contains `PRIVATE_KEY`, and with the zero address as `PAY_TO`.

**Internal estimate service** (Green). It runs from a separate, private repository; this API is its only client.

- `POST {ESTIMATE_URL}/estimate`, with `Authorization: Bearer {ESTIMATE_TOKEN}` and the `/v1/estimate` body exactly as it came in. It returns `200` with the response body minus `api_version` and `generated_at`, `422` with FastAPI's body for an invalid request, and `401` when the token is missing or wrong.
- `POST {ESTIMATE_URL}/value`, with the same header and the `/v1/value` body exactly as it came in, answers the same way: `200` with the value result minus `api_version` and `generated_at`, `422` with FastAPI's body for an invalid request.
- `GET {ESTIMATE_URL}/meta`, with the same header, returns `price_book_version`, `models` (the ids `model_mix` accepts), `profile_id`, `profile_kind`, `usage_profiles` (the profile id behind each `usage_profile` value), `seat_prices_verified_on` and `evidence_version`. `/v1/meta` repeats them; `evidence_version` is null from a service without `/value`, and `usage_profiles` from a service with one profile.
- `GET {ESTIMATE_URL}/health`, with the same header, returns `{"status": "ok"}`.
- It is never public: it runs on a private network or the same Docker network as this API, on a network only this API can reach. The token never goes in this repo.
- Call it with a short timeout of a few seconds; an estimate takes milliseconds. A failed or timed-out call returns `502` or `503` (section 5), so nothing settles.
- The three fixed samples (small, default, maximum mix) and their expected outputs on the illustrative profile come with it, for tests and the stub. So do the four fixed value samples ([fixtures/value/](fixtures/value/)): the defaults, a custom ratio, a multiplier from share and speed-up, and same-budget mode at the public high. Each folder also has `expected_vendor_figure.json`: the answers to the same samples with `usage_profile: "vendor_figure"`.

**Sales ledger.** An `on_after_settle` hook appends one row per settled call to `data/sales.sqlite`: `ts, route, amount, network, payer, tx_hash, snapshot_date or price_book_version`. Settlement failures with a transaction hash go to the same table with `status = 'pending' | 'failed'`. An unconfirmed settlement (§3) has no hash: it goes in as `status = 'unknown'` with the `payer`, the EIP-3009 `nonce` and `valid_before`, so `authorizationState(payer, nonce)` on the USDC contract can show whether it settled, and after `valid_before` an unused nonce shows it never will. A payment that already has a `pending` hash gets no `unknown` row. Payer addresses are pseudonymous personal data, so keep only what reconciliation needs; how long they are kept is decided with finance and legal at the mainnet sign-off (DECISIONS.md row 2). The schema has a version (`PRAGMA user_version`, now 1): on start the server upgrades an older ledger in one transaction, keeping every row ([app/ledger.py](app/ledger.py)).

**Layout** (as first proposed; the README lists the files as built):

```
./
  DECISIONS.md  SPEC.md  openapi.yaml
  pyproject.toml            # x402[fastapi,evm]==2.29.0, fastapi, uvicorn, httpx
  app/main.py               # FastAPI app, routes dict, middleware, hooks
  app/token_prices.py       # snapshot loader (Yellow); the snapshot job runs outside this repo
  app/estimate.py           # client of the internal estimate service (Green), not the calculation
  client/pay.py             # httpx payer script with spend cap (Yellow and Green)
  data/                     # snapshots, sales.sqlite (gitignored)
  tests/
```

## 7. Agent client

`client/pay.py` pays for every paid route: `x402Client().set_spend_controls({"max_amount_per_payment": "$1"})`, `register_exact_evm_client` with `EthAccountSigner`, and `x402HttpxClient`. It prints the response and the decoded `PAYMENT-RESPONSE` (transaction hash). It exits 0 when paid and served, 1 when nothing was paid or the payment was refused or failed, 2 when nothing was sent, and 3 when a signed payment's settlement is unconfirmed (`settlement_unconfirmed`, a 5xx, or no answer after signing); then it prints the payer, nonce and `validBefore` to check on chain. Yellow calls `GET /v1/token-prices`; from Green it also sends a `/v1/estimate` body, and a `/v1/value` body with its `value` command. There is no MCP bridge (dropped 2026-10-29, DECISIONS.md row 8).

## 8. Acceptance checks

Yellow, Green and Value are the stages the API was built in; each has its own acceptance checks.

**Yellow**

1. An unpaid `GET /v1/token-prices` returns 402. Decoded, `PAYMENT-REQUIRED` shows `amount: "10000"`, `network: "eip155:84532"`, the USDC address and `payTo = PAY_TO`.
2. `client/pay.py` pays with test USDC and gets a 200 response. `PAYMENT-RESPONSE` shows `success: true` and a transaction hash that resolves on sepolia.basescan.org.
3. The sales ledger has exactly one row for that call.
4. A tampered payment (wrong amount or recipient) returns 402 and adds no ledger row.
5. The snapshot job passes its own checks: units are USD per 1M, there are no `0`-for-`null` substitutions, and Anthropic rows match the internal price book.
6. Evidence: the transaction hash, plus a screenshot of the run ([client/evidence/](client/evidence/)).

**Green**

1. `POST /v1/estimate` charges `amount: "50000"`, and only on a 200 response.
2. An invalid body returns 422 with no settlement and no ledger row.
3. The same body sent twice gives the same output, apart from `generated_at`.
4. The calculation template gives the API's numbers to the cent for three fixed inputs (small, default, maximum mix).
5. The leak test passes on those three outputs.
6. The served `/openapi.json` matches `openapi.yaml`; a README has an agent quick-start.
7. `client/pay.py` pays for an estimate and gets a 200 response. A payment above its spend cap is refused before signing.
8. The CDP facilitator works on Base Sepolia with Espeo's CDP key.

**Value (`POST /v1/value`, added 2026-11-17)**

1. `POST /v1/value` charges `amount: "60000"`, and only on a 200 response; the sales ledger has one row per paid call, with the price-book version.
2. A body without `developer_cost_usd_per_month` returns 422, with a message that says there is no default, and no settlement and no ledger row.
3. On the profile, price book and evidence the expected answers were made on, the four fixed value samples give those answers ([fixtures/value/](fixtures/value/)), with the evidence tier and versions, and Team extra usage flagged as not estimated.

Green check 5's leak hook and check 6's contract and guide checks cover `/v1/value` too.

## 9. Depends on

| Need | From |
|---|---|
| Testnet payer and receiving wallets, test USDC | Created for the project; test USDC from faucet.circle.com |
| Price book v2 (effective dates, Haiku 5.5 tiers, Sonnet 5.5 cache-read update) | The internal price book |
| Internal estimate service: its URL, token and fixed samples | The estimate service (section 6) |
| Licence check on LiteLLM's price file | Closed 2026-10-26: LiteLLM is an internal cross-check only |
| CDP account and API key | Espeo |
| Public HTTPS hosting, decided 2026-11-04 (DECISIONS.md row 9) | Hosted separately, not part of this repository |

## 10. Open questions

1. ~~**Profile for Green:** the real one-developer `reference` profile, or `synthetic`?~~ Closed 2026-10-26: Green serves `reference`, labelled as one developer's data. The profile kinds are `reference` and `illustrative`. Since 2026-11-18 a request may also name `vendor_figure` (section 4.3).
2. **Team extra usage:** should `/v1/estimate` take an optional `extra_usage_usd_per_dev_month` input once the Team admin's real numbers arrive, or keep it "not estimated"?
3. **Coverage of `/v1/token-prices`:** decided 2026-10-26 for Yellow: Anthropic only. More vendors may follow after Yellow.
