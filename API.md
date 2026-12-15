# Espeo AI SDLC Cost API: agent guide

An HTTP API that AI agents pay per call, in USDC, with [x402](https://www.x402.org) v2. There is no account and no API key: your agent pays for each call from its own wallet, and the payment travels in HTTP headers.

**Testnet only.** The API runs on Base Sepolia (`eip155:84532`) and takes test USDC, which has no real value.

| Route | What you get | Price |
|---|---|---|
| `GET /v1/token-prices` | A dated snapshot of LLM list prices, in USD per 1M tokens | $0.01 |
| `POST /v1/estimate` | What AI-assisted development costs a team of a given size over a given time, at list price and under each Claude billing model | $0.05 |
| `POST /v1/value` | What a team costs without AI and with AI-assisted development, from your own developer cost: developers, AI cost, total, saving or extra output, and the break-even multiplier | $0.06 |
| `GET /v1/meta` | What each paid route costs, the address it is paid to, the snapshot date, and the price book, usage profile and evidence that estimates and value results use | Free |
| `GET /health`, `GET /docs`, `GET /openapi.json` | Liveness, and the API reference (OpenAPI 3.1) | Free |
| `GET /guide`, `GET /guide.md` | This guide, as a web page and as Markdown | Free |

**Contents:** [How paying works](#how-paying-works) · [Quick-start: your first paid call](#quick-start-your-first-paid-call) · [Pay for an estimate](#8-pay-for-an-estimate) · [Routes](#routes) · [Value results](#post-v1value-006) · [Errors, and when you are charged](#errors-and-when-you-are-charged) · [Payment reference](#payment-reference)

**Base URL.** Run your own instance first (the repository's README, "Run the API locally"); it listens on `http://127.0.0.1:4021`. The examples read its address from `BASE_URL` and default to that; to call another instance, set `BASE_URL` first, for example `export BASE_URL=https://api.example.com`.

**This guide** is served by the API itself: `/guide` as a web page, and `/guide.md` as Markdown, which suits an agent best.

## How paying works

Each paid call takes three steps. All payment data travels in headers, as base64-encoded JSON.

1. Your agent calls the route without payment. The API answers `402 Payment Required` with a `PAYMENT-REQUIRED` header: the amount, the asset, the network and the address to pay (`payTo`).
2. Your agent's wallet signs a USDC transfer authorization (EIP-3009) for that amount. Signing happens locally and moves no funds. The agent repeats the call with the signature in a `PAYMENT-SIGNATURE` header.
3. The API checks the signature, runs the request, and settles the payment on chain through a facilitator. You get `200`, the response body, and a `PAYMENT-RESPONSE` header with the transaction hash.

You are charged only when the response status is below 400. Prices are flat per route: query parameters and request bodies never change them. Your wallet needs test USDC only, not ETH, because the facilitator pays the gas.

An x402 client library runs these steps for you. The quick-start uses the Python SDK ([`x402` on PyPI](https://pypi.org/project/x402/)); the TypeScript `@x402/fetch` works the same way.

## Quick-start: your first paid call

You go from nothing to one paid `GET /v1/token-prices` call, which costs $0.01 of test USDC. You need [uv](https://docs.astral.sh/uv/), which installs Python 3.12 if you don't have it, and `curl`. Run every command from the project folder that step 1 creates.

### 1. Create a project

```bash
mkdir x402-agent && cd x402-agent
uv init --bare --python 3.12
uv add "x402[evm,httpx]==2.29.0"
```

The `evm` extra brings the wallet signer (`eth-account`), and `httpx` the HTTP client the SDK wraps.

### 2. Create a payer wallet

This writes a new key to `payer.env`, readable only by you, and prints the wallet's address:

```bash
uv run python - <<'EOF'
import os

from eth_account import Account

account = Account.create()
file = os.open("payer.env", os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
os.write(file, f"EVM_PRIVATE_KEY={account.key.to_0x_hex()}\n".encode())
os.close(file)
print("Payer address:", account.address)
EOF
```

Keep `payer.env` out of version control (`echo payer.env >> .gitignore`), and never paste the key into a chat, an issue or a log. Use a wallet that holds test funds only.

The commands below that need the key read it from `payer.env` with `uv run --env-file payer.env …`. If you keep keys in a secret store instead, move the key there, check it, delete `payer.env`, and give the key to each such command only: replace `uv run --env-file payer.env` with `EVM_PRIVATE_KEY="$(your-secret-store-command)" uv run`.

With the macOS Keychain, for example, this stores the key. `printf` is a shell builtin and `security -i` reads its command from stdin, so the key never appears in the process list:

```bash
printf 'add-generic-password -U -a %s -s x402-payer -w %s\n' "$USER" "$(sed -n 's/^EVM_PRIVATE_KEY=//p' payer.env)" | security -i
```

Then check that the stored key is your payer's. This prints only its address:

```bash
EVM_PRIVATE_KEY="$(security find-generic-password -s x402-payer -w)" uv run python -c 'import os; from eth_account import Account; print("Stored key:", Account.from_key(os.environ["EVM_PRIVATE_KEY"]).address)'
```

If it matches the payer address above, `rm payer.env`. Your secret-store command is then `security find-generic-password -s x402-payer -w`.

### 3. Fund it with test USDC

Open the Circle faucet at [faucet.circle.com](https://faucet.circle.com), choose **USDC** and **Base Sepolia**, and paste the payer address. The quick-start pays for two calls, $0.06 in all: $0.01 in step 6 and $0.05 for the estimate in step 8. A single faucet drip covers many more. You don't need test ETH.

To check the balance (free, read-only; with a secret store, change the first line as step 2 says):

```bash
uv run --env-file payer.env python - <<'EOF'
import os

import httpx
from eth_account import Account

USDC = "0x036CbD53842c5426634e7929541eC2318f3dCF7e"
address = Account.from_key(os.environ["EVM_PRIVATE_KEY"]).address
call = {"to": USDC, "data": "0x70a08231" + address[2:].lower().rjust(64, "0")}  # balanceOf(address)
reply = httpx.post("https://sepolia.base.org", json={"jsonrpc": "2.0", "id": 1, "method": "eth_call", "params": [call, "latest"]})
print(address, int(reply.json()["result"], 16) / 10**6, "USDC")
EOF
```

It prints the payer address and its balance, e.g. `0x… 20.0 USDC`. You need at least 0.06 USDC to finish the quick-start.

### 4. Read `GET /v1/meta`

`/v1/meta` is free. It tells your agent what it is about to buy (output abridged):

```bash
export BASE_URL="${BASE_URL:-http://127.0.0.1:4021}"
curl -s "$BASE_URL/v1/meta" | uv run python -m json.tool
```

```json
{
  "service": "Espeo AI SDLC Cost API",
  "api_version": "v1",
  "network": "eip155:84532",
  "asset": "0x036CbD53842c5426634e7929541eC2318f3dCF7e",
  "pay_to": "0x…",
  "facilitator_url": "https://api.cdp.coinbase.com/platform/v2/x402",
  "routes": [
    {"method": "GET", "path": "/v1/token-prices", "price_usd": "0.01", "amount": "10000", "available": true, "description": "…"},
    {"method": "POST", "path": "/v1/estimate", "price_usd": "0.05", "amount": "50000", "available": true, "description": "…"},
    {"method": "POST", "path": "/v1/value", "price_usd": "0.06", "amount": "60000", "available": true, "description": "…"}
  ],
  "snapshot_date": "2026-11-19",
  "price_book_version": "anthropic-2026-11-16",
  "estimate_models": ["claude-fable-5", "claude-fable-5-1", "claude-fable-5-2", "claude-haiku-5-5", "claude-opus-5-5", "claude-sonnet-5-5", "…"],
  "profile_id": "illustrative-sample-v1",
  "usage_profiles": {"reference": "illustrative-sample-v1", "vendor_figure": "vendor-figure-sample-v1"},
  "evidence_version": "public-2026-11-12"
}
```

Check four things before paying: `network` is `eip155:84532`, `asset` is the USDC address above, the route you want has `available: true` and a `price_usd` you accept, and `snapshot_date` is recent enough for you. `pay_to` is the address your payment goes to; the client in step 5 refuses to pay any other. For an estimate, `price_book_version` is the set of list prices it uses, `estimate_models` the model ids a `model_mix` may name, and `profile_id` the usage profile it scales up to your team by default. `usage_profiles` names the profile behind each `usage_profile` you may send. A value result uses the same, plus `evidence_version`, the public evidence behind its multipliers.

An unpaid call shows the same terms in the 402 (free, nothing is signed):

```bash
curl -s -o /dev/null -D - "$BASE_URL/v1/token-prices" | tr -d '\r' \
  | sed -n 's/^payment-required: //Ip' | uv run python -c 'import base64, json, sys; print(json.dumps(json.loads(base64.b64decode(sys.stdin.read())), indent=2))'
```

Its `accepts` list holds one entry: `scheme` `exact`, `network` `eip155:84532`, the USDC `asset`, `amount` `"10000"` (atomic units, 6 decimals: $0.01), `payTo`, `maxTimeoutSeconds` `300`, and `extra` `{"name": "USDC", "version": "2"}` (the token's signing domain).

### 5. Write the client: spend cap and payment policy

Save this as `pay_token_prices.py`. Two settings decide what it will ever sign:

- **The spend cap**, `SPEND_CAP`: the most the client signs for in one payment. A payment request above it is refused before anything is signed, with a `PaymentError`. The price here is $0.01; the cap of $0.10 also covers the $0.05 estimate in step 8. Set it to what you are willing to pay per call.
- **The policy**, `only_usdc_on_base_sepolia_to_pay_to`: the client signs only for test USDC on Base Sepolia, paid to the `pay_to` that `/v1/meta` names, and valid for at most `MAX_SIGNING_WINDOW` (600 s). The API asks for 300 s. The window matters because a signed payment is like cash to `pay_to` until it expires: a server that asks for a year would let whoever holds the signature settle it any time that year, and if an offer names no window the SDK signs for 3600 s, so the policy refuses that too. Anything else is refused before signing. The SDK calls a policy with the x402 protocol version (`2` here) and the payment options the 402 offered, and signs only for an option the policy returns.

```python
"""Pay for one GET /v1/token-prices call with test USDC on Base Sepolia."""

import asyncio
import base64
import json
import os
import sys

import httpx
from eth_account import Account
from x402 import x402Client
from x402.http.clients import PaymentError, x402HttpxClient
from x402.mechanisms.evm import EthAccountSigner
from x402.mechanisms.evm.exact.register import register_exact_evm_client

BASE_URL = os.environ.get("BASE_URL", "http://127.0.0.1:4021")
NETWORK = "eip155:84532"  # Base Sepolia
USDC = "0x036CbD53842c5426634e7929541eC2318f3dCF7e"  # USDC on Base Sepolia
SPEND_CAP = "$0.10"  # the most this client signs for in a single payment
MAX_SIGNING_WINDOW = 600  # seconds a signed payment may stay valid; the SDK signs 3600 if the offer names none


async def main() -> int:
    # Free: what the API charges, and the address it is paid to.
    meta = httpx.get(f"{BASE_URL}/v1/meta").raise_for_status().json()
    pay_to = meta["pay_to"].lower()

    def only_usdc_on_base_sepolia_to_pay_to(version, requirements):
        """Sign only for test USDC on Base Sepolia, paid to the address /v1/meta names, valid for 10 minutes at most."""
        return [
            r
            for r in requirements
            if r.network == NETWORK
            and r.asset.lower() == USDC.lower()
            and r.pay_to.lower() == pay_to
            and r.max_timeout_seconds is not None
            and 0 < r.max_timeout_seconds <= MAX_SIGNING_WINDOW
        ]

    client = x402Client().set_spend_controls({"max_amount_per_payment": SPEND_CAP})
    signer = EthAccountSigner(Account.from_key(os.environ["EVM_PRIVATE_KEY"]))
    register_exact_evm_client(client, signer, networks=NETWORK, policies=[only_usdc_on_base_sepolia_to_pay_to])
    signed = []  # the authorization the client signs: payer, nonce and validBefore, to check on chain
    client.on_after_payment_creation(lambda ctx: signed.append(ctx.payment_payload.payload["authorization"]))

    try:
        async with x402HttpxClient(client, base_url=BASE_URL, timeout=60) as http:
            response = await http.get("/v1/token-prices", params={"vendor": "anthropic"})
    except (PaymentError, httpx.TransportError) as error:
        if signed:  # sent, then no answer: it may have settled
            print(
                f"Payment sent, no answer ({error}). Check it on chain before paying again: {signed[-1]}",
                file=sys.stderr,
            )
            return 3
        print(f"No payment made: {error}", file=sys.stderr)
        return 1

    print(f"HTTP {response.status_code}", file=sys.stderr)
    header = response.headers.get("PAYMENT-RESPONSE")
    if header:
        settlement = json.loads(base64.b64decode(header))
        print("PAYMENT-RESPONSE " + json.dumps(settlement, indent=2), file=sys.stderr)
    print(json.dumps(response.json(), indent=2))
    return 0 if response.status_code == 200 else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
```

The client calls without payment, reads the 402, signs, and calls again, all inside `http.get`. The timeout is 60 seconds because the API answers only once the payment has settled on chain, which usually takes a few seconds. If no answer comes after the client signed, the payment may still have settled, so the script keeps the signed authorization and exits 3: check it as [When a 402 has no transaction hash](#when-a-402-has-no-transaction-hash) says before you pay again.

### 6. Make the first paid call

```bash
uv run --env-file payer.env python pay_token_prices.py > token-prices.json
```

With a secret store, that is `EVM_PRIVATE_KEY="$(your-secret-store-command)" uv run python pay_token_prices.py > token-prices.json`.

The report goes to `token-prices.json`; the status and the decoded payment go to your terminal:

```text
HTTP 200
PAYMENT-RESPONSE {
  "success": true,
  "payer": "0x…",
  "transaction": "0x…",
  "network": "eip155:84532"
}
```

The script exits 0 only on a 200. You have paid $0.01 of test USDC.

### 7. Read `PAYMENT-RESPONSE` and check the transaction

`PAYMENT-RESPONSE` is base64-encoded JSON; the script in step 5 already decodes it, with `json.loads(base64.b64decode(header))`. Its fields:

| Field | Meaning |
|---|---|
| `success` | `true`: the transfer settled on chain |
| `transaction` | The transaction hash. Empty when nothing was broadcast |
| `network` | `eip155:84532` |
| `payer` | Your wallet's address |
| `amount` | Atomic USDC settled. Some facilitators leave it out, as in the output above; the amount you signed for is the `amount` in the 402's `accepts` entry |
| `errorReason` | Only when `success` is `false`: why settlement failed |

The SDK's `x402.http.utils.decode_payment_response_header(header)` decodes the same header into a typed `SettleResponse`, with the same fields in snake_case (`error_reason`).

To check the transaction on chain, open `https://sepolia.basescan.org/tx/<transaction>`, or ask a Base Sepolia RPC node for its receipt and USDC transfers. Paste the hash from step 6:

```bash
TX=0x…  # "transaction" from step 6
uv run python - "$TX" <<'EOF'
import sys

import httpx

TRANSFER = "0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef"  # Transfer(address,address,uint256)
reply = httpx.post("https://sepolia.base.org", json={"jsonrpc": "2.0", "id": 1, "method": "eth_getTransactionReceipt", "params": [sys.argv[1]]})
receipt = reply.json()["result"]
print("status", receipt["status"], "block", int(receipt["blockNumber"], 16))
for log in receipt["logs"]:
    if log["topics"][0] == TRANSFER:
        print("transfer", int(log["data"], 16), "of", log["address"], "from 0x" + log["topics"][1][-40:], "to 0x" + log["topics"][2][-40:])
EOF
```

```text
status 0x1 block …
transfer 10000 of 0x036cbd53842c5426634e7929541ec2318f3dcf7e from 0x<your payer> to 0x<pay_to>
```

`status 0x1` means the transaction succeeded, and the transfer line is your $0.01: 10000 atomic units of USDC from your payer to `pay_to`. Addresses in logs are lowercase.

### 8. Pay for an estimate

`POST /v1/estimate` costs $0.05 and takes a JSON body. Write the smallest one, a team of 8 for 13 weeks, with every other field at its default:

```bash
echo '{"team_size": 8, "duration_weeks": 13}' > body.json
```

Save this as `pay_estimate.py`. It is the client from step 5 with one change: it sends `POST /v1/estimate` with the body from a file. The spend cap and the policy are the same.

```python
"""Pay for one POST /v1/estimate call with test USDC on Base Sepolia."""

import asyncio
import base64
import json
import os
import sys

import httpx
from eth_account import Account
from x402 import x402Client
from x402.http.clients import PaymentError, x402HttpxClient
from x402.mechanisms.evm import EthAccountSigner
from x402.mechanisms.evm.exact.register import register_exact_evm_client

BASE_URL = os.environ.get("BASE_URL", "http://127.0.0.1:4021")
NETWORK = "eip155:84532"  # Base Sepolia
USDC = "0x036CbD53842c5426634e7929541eC2318f3dCF7e"  # USDC on Base Sepolia
SPEND_CAP = "$0.10"  # the most this client signs for in a single payment
MAX_SIGNING_WINDOW = 600  # seconds a signed payment may stay valid; the SDK signs 3600 if the offer names none


async def main(body_file: str) -> int:
    with open(body_file) as file:
        body = json.load(file)

    # Free: what the API charges, and the address it is paid to.
    meta = httpx.get(f"{BASE_URL}/v1/meta").raise_for_status().json()
    pay_to = meta["pay_to"].lower()

    def only_usdc_on_base_sepolia_to_pay_to(version, requirements):
        """Sign only for test USDC on Base Sepolia, paid to the address /v1/meta names, valid for 10 minutes at most."""
        return [
            r
            for r in requirements
            if r.network == NETWORK
            and r.asset.lower() == USDC.lower()
            and r.pay_to.lower() == pay_to
            and r.max_timeout_seconds is not None
            and 0 < r.max_timeout_seconds <= MAX_SIGNING_WINDOW
        ]

    client = x402Client().set_spend_controls({"max_amount_per_payment": SPEND_CAP})
    signer = EthAccountSigner(Account.from_key(os.environ["EVM_PRIVATE_KEY"]))
    register_exact_evm_client(client, signer, networks=NETWORK, policies=[only_usdc_on_base_sepolia_to_pay_to])
    signed = []  # the authorization the client signs: payer, nonce and validBefore, to check on chain
    client.on_after_payment_creation(lambda ctx: signed.append(ctx.payment_payload.payload["authorization"]))

    try:
        async with x402HttpxClient(client, base_url=BASE_URL, timeout=60) as http:
            response = await http.post("/v1/estimate", json=body)
    except (PaymentError, httpx.TransportError) as error:
        if signed:  # sent, then no answer: it may have settled
            print(
                f"Payment sent, no answer ({error}). Check it on chain before paying again: {signed[-1]}",
                file=sys.stderr,
            )
            return 3
        print(f"No payment made: {error}", file=sys.stderr)
        return 1

    print(f"HTTP {response.status_code}", file=sys.stderr)
    header = response.headers.get("PAYMENT-RESPONSE")
    if header:
        settlement = json.loads(base64.b64decode(header))
        print("PAYMENT-RESPONSE " + json.dumps(settlement, indent=2), file=sys.stderr)
    print(json.dumps(response.json(), indent=2))
    return 0 if response.status_code == 200 else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main(sys.argv[1])))
```

As in step 5, exit 3 means the payment was signed but no answer came: check it before you pay again.

Run it as in step 6:

```bash
uv run --env-file payer.env python pay_estimate.py body.json > estimate.json
```

Your terminal shows `HTTP 200` and the decoded `PAYMENT-RESPONSE`, as in step 6; check the transaction as in step 7, where the transfer is now 50000 atomic units ($0.05). The estimate goes to `estimate.json`. Its headline is the first thing to read:

```bash
uv run python -c 'import json; e = json.load(open("estimate.json")); print(e["headline"], e["list_cost_usd"], e["leverage_ratio"])'
```

`headline` is the total under the billing model you asked for (`team` by default), `list_cost_usd` the same usage at API list prices, and `leverage_ratio` how much API-priced usage one Team dollar buys. [`POST /v1/estimate`](#post-v1estimate-005) below lists every field.

A body the API can't use returns 422 with every problem listed, and nothing settles: your client signs, but no funds move. Try it, with the output in its own file so `estimate.json` keeps your paid estimate:

```bash
echo '{"team_size": 0, "duration_weeks": 13}' > bad.json
uv run --env-file payer.env python pay_estimate.py bad.json > bad-estimate.json
```

Your terminal shows `HTTP 422`, `bad-estimate.json` lists the problems, and the script exits 1. Step 3's balance check shows the same balance as before.

**Next:** change `params` to filter the price report, or the body to model your own team (see [Routes](#routes)), ask whether AI pays off for your team with [`POST /v1/value`](#post-v1value-006), and read [Errors, and when you are charged](#errors-and-when-you-are-charged) before you let an agent pay unattended.

## Routes

The full schemas, with descriptions and examples, are at `GET /docs` (interactive) and `GET /openapi.json`.

### Free routes

| Route | Returns |
|---|---|
| `GET /health` | `{"status": "ok"}` |
| `GET /v1/meta` | The service, network, asset and `pay_to`; the facilitator; each paid route with its price and whether it is available; the current `snapshot_date`; for estimates and value results, the `price_book_version`, the `estimate_models` a `model_mix` may name, the default `profile_id` and the `usage_profiles` you may pick; for value results, the `evidence_version` |
| `GET /docs`, `GET /openapi.json` | The API reference |
| `GET /guide`, `GET /guide.md` | This guide, as a web page and as Markdown. `GET /` redirects to `/guide` |

### `GET /v1/token-prices` ($0.01)

A dated snapshot of LLM list prices in USD per 1M tokens. It is derived from public price data (models.dev, checked against vendor pricing pages), not live vendor data, and every response says which snapshot it is. The snapshot covers Anthropic models today.

**Query parameters,** all optional. None changes the price.

| Name | Type | Meaning |
|---|---|---|
| `vendor` | string, comma-separated | Filter by vendor, e.g. `anthropic` |
| `model` | string | Case-insensitive part of `model_id`, e.g. `opus` |
| `include_stale` | boolean, default `false` | Also return rows last observed 14 or more days before the snapshot |

An unknown or invalid parameter returns 422 and costs nothing, so a typo never buys the unfiltered list.

Filters that match no row return 404 and cost nothing, so an empty report is never sold. The body says which filters matched nothing, in the snapshot of the `Snapshot-Date` header:

```json
{"error": "No prices match these filters", "filters": {"vendor": "nosuchvendor", "model": null, "include_stale": false}, "snapshot_date": "2026-11-19"}
```

Check the spelling of the vendor or model, or try `include_stale=true` for older rows.

**Response 200,** plus a `Snapshot-Date` header with the snapshot's date:

| Field | Meaning |
|---|---|
| `api_version` | `"v1"` |
| `kind` | `"derived"`: built from public sources, not vendor-confirmed |
| `snapshot_date`, `generated_at` | The snapshot served, and when it was built |
| `unit` | `"USD per 1M tokens"` |
| `normalisation` | The name of the normalisation rules the snapshot follows |
| `sources` | Each source: `id`, `url`, `retrieved_at` |
| `count`, `items` | The number of rows after filtering, and the rows |

Each item is one price list entry:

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
  "source_urls": ["https://models.dev/api.json", "https://platform.claude.com/docs/en/about-claude/pricing"],
  "first_seen": "2026-11-19",
  "is_stale": false
}
```

- In `usd_per_1m`, `null` means not priced and `0` means free.
- `context_tier` is `default`, or `le_threshold` / `gt_threshold` for models priced by prompt length, with the threshold in `context_threshold_tokens`.
- `confidence` is `verified` when the price matches the vendor's own pricing page, else `single_source`. `sources_agree` is `false` when two sources differ by more than 1%, and `null` when only one lists the price.
- `first_seen` is the first snapshot that showed this price, not the vendor's effective date.

### `POST /v1/estimate` ($0.05)

What AI-assisted development costs a team of a given size over a given time: the tokens it uses, their list cost, and the cost under each Claude billing model (API, Team, Enterprise). The API takes a usage profile, a developer's tokens per active day, scales it to your team and duration, and prices it at list price. By default that is the estimate service's reference profile; this repository's stub uses an illustrative profile with invented numbers; if you haven't measured your own team, `usage_profile: "vendor_figure"` uses "generally accepted usage" instead, derived from Anthropic's published average cost ([below](#generally-accepted-usage)). The result is a model, not a forecast, and every response says which profile and prices it used.

**Request body** (`application/json`). Only `team_size` and `duration_weeks` are required.

| Field | Type | Rules | Default |
|---|---|---|---|
| `team_size` | integer | 1–1000 developers | required |
| `duration_weeks` | integer | 1–104 | required |
| `billing_model` | string | `api`, `team` or `enterprise`. Picks the `headline`; all three are always returned | `team` |
| `team_plan.seat_type` | string | `standard` or `premium` | `premium` |
| `team_plan.billing_cycle` | string | `annual` or `monthly` | `monthly` |
| `model_mix` | object | Model id → share of token volume. 1–10 entries, each share above 0 and at most 1, summing to 1 (± 0.001). Ids from `estimate_models` in `/v1/meta` | The profile's measured mix, with each model moved to the newest of its family |
| `cache.hit_rate` | number | 0–1: the share of prompt tokens read from cache | The profile's |
| `cache.write_1h_share` | number | 0–1: the share of cache writes with the 1-hour TTL | The profile's |
| `usage_profile` | string | `reference`: the service's default profile (in this repository, an illustrative profile with invented numbers). `vendor_figure`: generally accepted usage, derived from Anthropic's published average cost | `reference` |

A fuller body:

```json
{
  "team_size": 20,
  "duration_weeks": 26,
  "billing_model": "enterprise",
  "team_plan": {"seat_type": "standard", "billing_cycle": "annual"},
  "model_mix": {"claude-opus-5-5": 0.5, "claude-sonnet-5-5": 0.4, "claude-haiku-5-5": 0.1},
  "cache": {"hit_rate": 0.85, "write_1h_share": 0.5}
}
```

Unknown fields are rejected. An invalid body returns 422, listing every problem at once, and costs nothing. The same body and the same `price_book_version` always give the same numbers.

**Response 200,** plus a `Price-Book-Version` header:

| Field | Meaning |
|---|---|
| `api_version` | `"v1"` |
| `inputs` | Your body with every default filled in |
| `tokens_by_class` | Total tokens by class: `input`, `output`, `cache_write_5m`, `cache_write_1h`, `cache_read` |
| `by_model` | Per model: `model_id`, `share`, `tokens_by_class`, `list_cost_by_class` and `list_cost_usd` |
| `list_cost_usd` | All usage at API list prices, web search included |
| `list_cost_by_class` | The list cost of each token class, plus `web` |
| `cost_by_billing_model` | `api`, `team` and `enterprise`, each with `total_usd` and a one-line `basis`. `team` and `enterprise` add `seat_months` and `seat_price_usd`; `team` adds `extra_usage: "not_estimated"` |
| `headline` | `{billing_model, total_usd}` for the billing model you asked for |
| `leverage_ratio` | `list_cost_usd` divided by the Team total: how much API-priced usage one Team dollar buys |
| `assumptions` | `usage_profile` (below) and `notes`, the fixed caveats every estimate carries |
| `price_book_version`, `seat_prices_verified_on` | Where the rates come from |
| `generated_at` | When the estimate was made |

An example, abridged: the stub's answer to `{"team_size": 5, "duration_weeks": 12}` on this repository's invented default profile. A real estimate service may run on another profile, which `/v1/meta` names, so its numbers differ:

```json
{
  "api_version": "v1",
  "inputs": {
    "team_size": 5, "duration_weeks": 12, "billing_model": "team",
    "team_plan": {"seat_type": "premium", "billing_cycle": "monthly"},
    "model_mix": {"claude-sonnet-5-5": 0.6, "claude-opus-5-5": 0.3, "claude-haiku-5-5": 0.1},
    "cache": {"hit_rate": 0.85, "write_1h_share": 0.6},
    "usage_profile": "reference"
  },
  "tokens_by_class": {"input": 72000000, "output": 36000000, "cache_write_5m": 115200000, "cache_write_1h": 172800000, "cache_read": 2040000000},
  "by_model": [{"model_id": "claude-sonnet-5-5", "share": 0.6, "list_cost_usd": 1012.32, "…": "…"}, "…"],
  "list_cost_usd": 2057.81,
  "list_cost_by_class": {"input": 174.96, "output": 437.4, "cache_write_5m": 349.92, "cache_write_1h": 839.81, "cache_read": 250.92, "web": 4.8},
  "cost_by_billing_model": {
    "api": {"total_usd": 2057.81, "basis": "Every token at API list price, plus web search"},
    "team": {"total_usd": 1875.0, "basis": "15 seat-months × $125 (premium, billed monthly); usage beyond plan limits not estimated", "seat_months": 15, "seat_price_usd": 125.0, "extra_usage": "not_estimated"},
    "enterprise": {"total_usd": 2357.81, "basis": "15 seat-months × $20 (billed annually), plus usage at API list price", "seat_months": 15, "seat_price_usd": 20.0}
  },
  "headline": {"billing_model": "team", "total_usd": 1875.0},
  "leverage_ratio": 1.1,
  "assumptions": {"usage_profile": {"profile_id": "illustrative-sample-v1", "kind": "illustrative", "…": "…"}, "notes": ["…"]},
  "price_book_version": "anthropic-2026-11-16",
  "seat_prices_verified_on": "2026-10-27",
  "generated_at": "2026-11-09T09:00:00Z"
}
```

**The usage profile** (`assumptions.usage_profile`) is what the estimate scales up:

| Field | Meaning |
|---|---|
| `profile_id`, `kind`, `label` | Which profile. `kind` is `reference`, measured usage at list price; `vendor_figure`, generally accepted usage derived from a vendor's published cost; or `illustrative`, invented numbers. This repository's stub runs on an illustrative profile |
| `window` | `{start, end, days, active_days}`: the dates a `reference` profile was measured over; null otherwise |
| `tokens_per_active_day` | Mean tokens per active developer-day, by class |
| `web_search_per_active_day`, `active_days_per_week` | Mean web searches per active day, and active days per week |
| `cache_hit_rate`, `write_1h_share` | The measured cache behaviour, which `cache` defaults to |
| `long_prompt_over_tokens`, `long_prompt_share` | The share of tokens in calls with prompts above that size. Used only for models priced by prompt length |
| `measured_mix`, `roll_forward`, `model_mix` | The measured model mix, how each model maps to the newest of its family, and the result: the default `model_mix`. A `vendor_figure` profile has no measured mix of its own; its `model_mix` is the default profile's |
| `source`, `conversion` | `vendor_figure` only: where its figure comes from, and how that cost became tokens (below) |

#### Generally accepted usage

Send `"usage_profile": "vendor_figure"` if you haven't measured your own team. No published source gives tokens per developer, so this profile starts from a cost: Anthropic's [Manage costs effectively](https://code.claude.com/docs/en/costs) page gives an average of about $13 per developer per active day, and $150–250 per developer per month. The page has no date; the figure was retrieved on 2026-11-18. It is a vendor figure: the page doesn't state its method, sample size, models or price basis.

The profile is derived from that cost, never measured:

1. Take the default profile's tokens per active day, its cache behaviour and its model mix, and price one day at list price.
2. Scale every token class by one factor so that the day costs $13. On price book `anthropic-2026-11-16`, with this repository's illustrative profile, the factor is 1.5162.
3. Active days per week are 3.5503: the middle of $150–250 a month is $200, and $200 ÷ $13 ÷ 52/12 weeks a month = 3.5503. So a developer costs $200 a month.

Every result on it carries the figure and the arithmetic in `assumptions.usage_profile`, and its first note names the page, says it has no date and gives the retrieval date:

```json
"usage_profile": {
  "profile_id": "vendor-figure-sample-v1", "kind": "vendor_figure",
  "label": "Anthropic-published typical cost (vendor figure): tokens derived from about $13 per developer per active day, not measured usage",
  "window": null, "measured_mix": null, "active_days_per_week": 3.5503, "…": "…",
  "source": {"publisher": "Anthropic", "url": "https://code.claude.com/docs/en/costs", "page_date": null, "retrieved_on": "2026-11-18", "…": "…"},
  "conversion": {"from_profile": "illustrative-sample-v1", "price_book_version": "anthropic-2026-11-16", "target_cost_per_active_day_usd": 13, "scale_factor": 1.5162, "cost_per_active_day_usd": 13.0, "cost_per_month_usd": 200.0, "method": ["…"], "assumptions": ["…"]}
}
```

The $13 holds at the profile's own model mix and cache behaviour. If you also send `model_mix` or `cache`, the tokens stay as derived and are priced your way, so the cost per day differs. Treat the result as tokens consistent with a published average under stated assumptions, not as anyone's measured usage.

**How it is calculated.** Developer-days are `team_size × duration_weeks × active_days_per_week`. Each day uses the profile's tokens, with prompt tokens split between cache reads and the rest by `cache.hit_rate`. Tokens are shared out by `model_mix` and priced at each model's list rate per token class; web search is $10 per 1,000 searches. Team bills whole seat-months at the published seat price. Enterprise adds the seat price to usage at list price. Figures are rounded only at the end, so a total can differ by a cent from the sum of its rounded parts.

**What an estimate leaves out,** as its `notes` say:

- Usage beyond Team plan limits, billed as extra usage, isn't estimated, because plan limits aren't published as token quotas.
- Token volume is assumed not to depend on the model.
- Tax, negotiated discounts, fast mode and US-only inference aren't included.
- Seat limits aren't applied: each billing model is priced for your team's own size.

### `POST /v1/value` ($0.06)

Is AI-assisted development worth it for your team? You send the team, the period and what one developer costs you. You get what the team costs without AI (the baseline) and, with AI, the developers you need, the AI cost under each Claude billing model, the total cost, and the saving or the extra output. Each is given at the public low, mid and high multipliers, and at your own multiplier if you send one, with the break-even multiplier. The result is an illustration under an assumed multiplier, not a forecast, and every response says which evidence and prices it used.

The **productivity multiplier** is how much more each developer delivers with AI: 1.15 means 15% more delivered work (issues, epics, releases), not 15% faster typing. The public levels come from published studies: low 1.0, mid 1.15 and high 1.3 in evidence version `public-2026-11-12`. Each response carries the studies behind each level in `assumptions.evidence`. A higher figure, such as your own team ratio, is a custom multiplier, and results that use it are labelled custom.

**Request body** (`application/json`). Only `team_size` and `developer_cost_usd_per_month` are required. The other fields of the [`/v1/estimate`](#post-v1estimate-005) body work the same way here, and they set how the AI cost is priced.

| Field | Type | Rules | Default |
|---|---|---|---|
| `team_size` | integer | 1–1000: developers on the team today, without AI | required |
| `developer_cost_usd_per_month` | number | Above 0, at most 1,000,000. What one developer costs you per month, fully loaded, in USD. It is your own figure | required, with no default |
| `duration_weeks` | integer | 1–104 | 12 |
| `mode` | string | `same_output`: how many developers with AI deliver today's output. `same_team`: how much more today's team delivers. `same_budget`: what team today's budget buys with AI, and what it delivers | `same_output` |
| `multiplier.source` | string | `public` or `custom` | `public` |
| `multiplier.level` | string | `low`, `mid` or `high`. `public` only | `mid` |
| `multiplier.value` | number | 1–5: your own multiplier, e.g. 3 for 12 developers against 4. `custom` only | — |
| `multiplier.share`, `multiplier.speedup` | number | Instead of `value`: the share of a developer's time AI affects (above 0, at most 1) and how many times faster that share gets (1–100). `custom` only, both together. They give m = 1 ÷ ((1 − share) + share ÷ speedup), at most 5 | — |
| `usage_intensity` | number | 0.5–5: tokens per developer relative to the usage profile | Tied to the multiplier (k = m), so tokens per unit of output stay the same |
| `ramp_up_weeks` | integer | 0–26: weeks over which the multiplier is reached, linearly from 1 | 0 |
| `billing_model`, `team_plan`, `model_mix`, `cache`, `usage_profile` | | As on `/v1/estimate` | As on `/v1/estimate` |

The smallest body: a team of 6, at a developer cost of $10,000 a month. That figure is illustrative, not anyone's rate; send your own.

```json
{"team_size": 6, "developer_cost_usd_per_month": 10000}
```

Your own multiplier: 12 developers today, and you think 4 with AI would deliver the same (3×). Or a multiplier from parts: AI affects 35% of the work and makes it twice as fast.

```json
{"team_size": 12, "duration_weeks": 26, "developer_cost_usd_per_month": 8000, "multiplier": {"source": "custom", "value": 3}}
{"team_size": 8, "developer_cost_usd_per_month": 6000, "mode": "same_team", "multiplier": {"source": "custom", "share": 0.35, "speedup": 2}}
```

A body without `developer_cost_usd_per_month` returns 422 and costs nothing; its message says what to send. As on `/v1/estimate`, unknown fields are rejected, and an invalid body returns 422 listing every problem at once. A public multiplier with a `value`, or a custom one with a `level`, is invalid too. The same body, `price_book_version` and `evidence_version` always give the same numbers.

The script from [step 8](#8-pay-for-an-estimate) buys a value result once you change `/v1/estimate` to `/v1/value` in it and give it a value body.

**Response 200,** plus a `Price-Book-Version` header. Amounts are in USD and cover the whole period.

| Field | Meaning |
|---|---|
| `api_version` | `"v1"` |
| `inputs` | Your body with every default filled in. `usage_intensity` null means tied to the multiplier |
| `label` | "Not a forecast", with what the result is |
| `period` | `weeks`, `months` (weeks × 12 ÷ 52) and the `basis` of the pro-rata |
| `baseline` | The team without AI: `developers`, `developer_cost_usd` (team size × developer cost × months) and `output_developer_months` |
| `per_developer` | Your developer cost over the period, and one developer's AI cost at the profile's usage under each billing model: `seats_usd`, `usage_usd`, `basis`; Team adds `extra_usage: "not_estimated"` |
| `scenarios` | `low`, `mid` and `high`, plus `custom` when you sent your own multiplier. Each has its `multiplier` (`tier`, `level`, `value`; a custom one adds `label`, and `from_parts` when given as share and speedup), the `usage_intensity` and `average_multiplier` used, and `by_billing_model` |
| `scenarios.*.by_billing_model` | `api`, `team` and `enterprise`, each with `developers` (and `developers_unrounded`), `developer_cost_usd`, `seats_usd`, `usage_usd`, `ai_cost_usd`, `total_usd`, `saving_usd` (negative when AI costs more), `output_developer_months` and `extra_output_developer_months`. Team adds `extra_usage: "not_estimated"` |
| `break_even` | By billing model: the break-even `multiplier`, `percent_more`, the `ai_cost_per_developer_usd` it assumes, and the `sentence`, e.g. "AI pays for itself if each developer delivers at least 1.4% more." The numbers are null when no multiplier pays |
| `selected`, `headline` | The scenario you asked for (`mid` by default, `custom` with your own multiplier), and its developers, total, saving and extra output under your billing model, with the break-even and its sentence |
| `evidence_tier` | `public` or `custom`: where the selected multiplier comes from |
| `evidence_version`, `price_book_version`, `seat_prices_verified_on` | Which evidence and which rates were used |
| `assumptions` | `evidence` (each public level with what anchors it and the studies it cites), `usage_profile` (as on `/v1/estimate`), `notes` (below) and `cost_notes` (the estimate's notes) |
| `generated_at` | When the result was made |

An example, abridged, for the smallest body above. Its AI cost comes from the illustrative profile with invented usage, and the developer cost is the illustrative $10,000; a live answer uses the profile `/v1/meta` names:

```json
{
  "api_version": "v1",
  "inputs": {"team_size": 6, "duration_weeks": 12, "billing_model": "team", "developer_cost_usd_per_month": 10000, "mode": "same_output", "multiplier": {"source": "public", "level": "mid"}, "usage_intensity": null, "ramp_up_weeks": 0, "…": "…"},
  "label": "Not a forecast. An illustration of the cost and output of AI-assisted development under an assumed productivity multiplier.",
  "period": {"weeks": 12, "months": 2.77, "basis": "…"},
  "baseline": {"developers": 6, "developer_cost_usd": 166153.85, "output_developer_months": 16.62},
  "scenarios": {
    "mid": {
      "multiplier": {"tier": "public", "level": "mid", "value": 1.15},
      "usage_intensity": 1.15, "average_multiplier": 1.15,
      "by_billing_model": {
        "team": {"developers": 6, "developers_unrounded": 5.22, "developer_cost_usd": 166153.85, "seats_usd": 2250.0, "usage_usd": 0.0, "ai_cost_usd": 2250.0, "total_usd": 168403.85, "saving_usd": -2250.0, "output_developer_months": 19.11, "extra_output_developer_months": 2.49, "extra_usage": "not_estimated"},
        "…": "…"
      }
    },
    "high": {"…": "…", "by_billing_model": {"team": {"developers": 5, "total_usd": 140336.54, "saving_usd": 25817.31, "extra_output_developer_months": 1.38, "…": "…"}, "…": "…"}},
    "…": "…"
  },
  "break_even": {"team": {"multiplier": 1.0135, "percent_more": 1.4, "ai_cost_per_developer_usd": 375.0, "sentence": "AI pays for itself if each developer delivers at least 1.4% more."}, "…": "…"},
  "selected": "mid",
  "headline": {"billing_model": "team", "mode": "same_output", "scenario": "mid", "multiplier": 1.15, "break_even_multiplier": 1.0135, "sentence": "AI pays for itself if each developer delivers at least 1.4% more.", "developers": 6, "total_usd": 168403.85, "saving_usd": -2250.0, "extra_output_developer_months": 2.49},
  "evidence_tier": "public",
  "evidence_version": "public-2026-11-12",
  "price_book_version": "anthropic-2026-11-16",
  "assumptions": {"evidence": {"…": "…"}, "usage_profile": {"…": "…"}, "notes": ["…"], "cost_notes": ["…"]},
  "generated_at": "2026-11-17T09:00:00Z"
}
```

Read it this way: at the mid multiplier, 6 developers × 1.15 still round up to 6, so the team saves no headcount and the gain shows as 2.49 developer-months of extra output; the cost is the Team seats. At the high multiplier, 5 developers deliver today's output.

**How it is calculated.** Months are weeks × 12 ÷ 52. With c your developer cost over the period, the baseline is `team_size × c`. One developer's AI cost is a = seats + k × usage: the seats and usage come from the same calculation as `/v1/estimate` for one developer, and k is `usage_intensity`. Then, for a multiplier m and N developers today:

| Mode | Developers with AI | Output in developer-months |
|---|---|---|
| `same_output` | ⌈N ÷ m⌉ | developers × m × months |
| `same_team` | N | N × m × months |
| `same_budget` | ⌊N × c ÷ (c + a)⌋ | developers × m × months |

The total is developers × (c + a), and the saving is the baseline minus the total. With a ramp-up, output uses the multiplier averaged over the period; developers, cost and the break-even are at full speed. The break-even is m\* = 1 + a ÷ c. With k tied to m, a grows with m, so m\* is where that holds at its own usage: (c + seats) ÷ (c − usage). When one developer's tokens cost as much as the developer, no multiplier pays, and the sentence says so. On Team, tokens are inside the seat, so k doesn't change Team's cost. Arithmetic is exact, and money is rounded to cents at the end.

**What a value result leaves out,** as its `notes` say:

- The multiplier is an assumption, not a measurement of your team. The public range is a judgment from published studies, not a published consensus, and the evidence on agentic tools doesn't come from randomized trials.
- Output means delivered work, not task speed. Code review is the usual bottleneck, and quality and stability costs aren't netted out.
- Same-output mode assumes the work can be split among fewer people. Coordination, absence cover and knowledge concentration aren't modelled.
- On Team, usage beyond plan limits is billed as extra usage, which isn't estimated.
- AI figures are list prices, without tax or negotiated discounts. The developer cost is your own figure.

## Errors, and when you are charged

| Status | When | Body | Charged? |
|---|---|---|---|
| 200 | Success | The resource JSON, plus `PAYMENT-RESPONSE` | Yes |
| 402 | Payment missing or invalid, or it failed to settle, or its settlement wasn't confirmed | `{}` or `{"error": "…"}`, plus `PAYMENT-REQUIRED` (missing or invalid payment) or `PAYMENT-RESPONSE` with `success: false` (settlement failed or unconfirmed). Unconfirmed: the body says what to check, below | Normally no. Check on chain when `PAYMENT-RESPONSE` has a `transaction`, or its `errorReason` is `settlement_unconfirmed` (below) |
| 404 | `GET /v1/token-prices`: the filters match no row | `{"error": "No prices match these filters", "filters": {…}, "snapshot_date": "…"}` | No |
| 422 | Invalid query parameters or request body | `{"detail": [{"loc", "msg", "type", …}]}`, listing every problem. An entry can also carry `input`, the rejected value, and `ctx`, the limit it broke | No |
| 500 | Unexpected server error | `{"error": "Internal Server Error"}` | No |
| 502 | The payment facilitator or another upstream service returned an invalid reply | `{"error": "…"}` | No |
| 503 | The data behind the route can't be loaded right now | `{"error": "…"}` | No |

What this means for an agent:

- **Signing is not paying, but a signed payment is like cash to `pay_to` until it expires.** Your client signs before the API has checked your query. If the request then fails with any status of 400 or above, the API doesn't settle the payment, and normally no funds move. Fix the request and call again; the client signs a fresh payment. But with the `exact` scheme anyone who holds your `PAYMENT-SIGNATURE` can submit it on chain until its `validBefore` (at most `maxTimeoutSeconds`, 300 s, after you signed): the API, the facilitator, and Cloudflare's edge, which terminates TLS in front of the API. It can only ever pay `pay_to`, only the amount you signed, and only once, because its nonce is single-use. So a 402 or another error after you signed means "normally not charged", not "certainly not charged".
- **Read the 402 reason.** It is the `error` field of the decoded `PAYMENT-REQUIRED`, or `errorReason` in `PAYMENT-RESPONSE`, and it comes from the x402 SDK and the facilitator. `Payment required` means no payment was sent. `insufficient_funds` means the payer's test USDC doesn't cover the price: fund it (step 3).
- **A failed settlement with a transaction hash:** if a 402's `PAYMENT-RESPONSE` has `success: false` but a non-empty `transaction`, the transfer was broadcast but didn't settle: it wasn't confirmed in time, or it reverted. Check its receipt (step 7) before you pay again. `status 0x1` with a transfer to `pay_to` means you paid; `status 0x0` means that transaction moved no funds. For example, if you send the same signed payment twice at once, one copy settles and the other reverts, with `settle_exact_failed_onchain`.
- **An unconfirmed settlement:** a 402 whose `PAYMENT-RESPONSE` has `success: false`, an empty `transaction` and `errorReason: "settlement_unconfirmed"`. The API asked the facilitator to settle, but the facilitator didn't answer in time, the connection was lost, it answered with a server error, or its answer wasn't a valid settlement result. It may have broadcast the transfer first, so this is not a refusal: you may have been charged, and you got no report. The API doesn't retry it. The body says which payment to check:

  ```json
  {
    "error": "Settlement unconfirmed: the payment may have settled. Check it on chain before paying again.",
    "reason": "settlement_unconfirmed",
    "payer": "0x…",
    "nonce": "0x…",
    "valid_before": 1795781100,
    "expires_at": "2026-11-27T12:05:00Z",
    "network": "eip155:84532",
    "asset": "0x036CbD53842c5426634e7929541eC2318f3dCF7e",
    "pay_to": "0x…"
  }
  ```

  Check it as the next section says. The API keeps the payer and the nonce of each unconfirmed settlement so it can check them too.
- **No answer at all** after your client signed (a timeout, a lost connection, or a 5xx from the API or the tunnel in front of it) is the same case: the payment may have settled. Check it before you pay again.
- **`PaymentError` in your client** before it signed means nothing was signed: the price is above your spend cap, or the 402 offered a network, asset, `payTo` or signing window (`maxTimeoutSeconds`) your policy refuses. Compare the 402 with `/v1/meta`. The SDK also raises `PaymentError` ("Failed to handle payment: …") when the paid request itself fails, after signing, such as on a timeout. Then the payment may have settled: the client in step 5 tells the two apart by whether it signed.

### When a 402 has no transaction hash

Your signed payment names a `payer` (`from`), a `nonce` and a `validBefore`: they are in the authorization your client signed, and in the 402's body when the settlement is unconfirmed. Ask the USDC contract whether that nonce has been used, with any Ethereum library or Foundry's `cast`:

```bash
cast call 0x036CbD53842c5426634e7929541eC2318f3dCF7e "authorizationState(address,bytes32)(bool)" <payer> <nonce> --rpc-url https://sepolia.base.org
```

- `true`: the payment settled, and you paid (or, rarely, you cancelled that authorization yourself). Look for its transfer to `pay_to` among your address's USDC transfers: `https://sepolia.basescan.org/address/<payer>#tokentxns`.
- `false` before `validBefore`: it hasn't settled yet, but still can. Wait, and don't sign a new payment for the same call yet.
- `false` after `validBefore`: it can never settle. Nothing was charged; call again.

Without `cast`, watch your USDC balance (step 3) or your address's USDC transfers on Basescan until `validBefore` has passed.

## Payment reference

Every paid route asks for the same payment terms, except the amount: each route has its own price, so a payment signed for one route can't buy another.

| Field | Value |
|---|---|
| `x402Version` | `2` |
| `scheme` | `exact` (EIP-3009 `transferWithAuthorization`) |
| `network` | `eip155:84532` (Base Sepolia) |
| `asset` | USDC `0x036CbD53842c5426634e7929541eC2318f3dCF7e`, 6 decimals, `extra: {"name": "USDC", "version": "2"}` |
| `amount` | Atomic units: `"10000"` is $0.01 |
| `payTo` | The `pay_to` in `/v1/meta` |
| `maxTimeoutSeconds` | `300` |
| Facilitator | The `facilitator_url` in `/v1/meta`; it settles the transfer and pays the gas |

| Header | Direction | Content |
|---|---|---|
| `PAYMENT-REQUIRED` | API → agent, on a 402 | Base64 JSON `PaymentRequired`: `x402Version`, `error`, `resource`, `accepts` |
| `PAYMENT-SIGNATURE` | Agent → API | Base64 JSON `PaymentPayload`, signed for one `accepts` entry. Let an x402 client build it |
| `PAYMENT-RESPONSE` | API → agent, after settlement | Base64 JSON `SettlementResponse` (step 7) |

The decoded shapes are in `/docs`, under `PaymentRequired` and `SettlementResponse`. The Python SDK calls the last one `SettleResponse` and uses snake_case field names.
