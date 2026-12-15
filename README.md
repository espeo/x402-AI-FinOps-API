# x402 AI FinOps API

A pay-per-call HTTP API built on [x402](https://www.x402.org) v2. Agents pay in USDC for LLM token prices, cost estimates for AI-assisted development, and value results. There are no accounts or API keys. Each call is paid from the caller's own wallet, and the payment is sent in HTTP headers.

In the code and in API responses, the service still uses its earlier name, Espeo AI SDLC Cost API.

## Status

This is a snapshot of the project as Espeo built it. We don't maintain it, and it comes as is, without warranty or support (see [LICENSE](LICENSE)).

- It runs on testnet only. Payments use test USDC on Base Sepolia (`eip155:84532`), which has no real value.
- This repository does not deploy or include a live API instance. The steps below run everything on your own machine.
- The estimate calculation lives in a separate, private service. Without it, the estimate and value routes return fixed sample answers (see [The estimate service and the stub](#the-estimate-service-and-the-stub)).

## Review

The code was reviewed in November 2026, covering payment integrity, keys and the testnet lock, the buyer's path, and maintainability. The findings, their fixes, the remaining risks and what wasn't covered are in [review/](review/).

## What it does

| Route | Returns | Price |
|---|---|---|
| `GET /v1/token-prices` | A dated snapshot of LLM list prices, in USD per 1M tokens | $0.01 |
| `POST /v1/estimate` | The cost of AI-assisted development for a team of a given size over a given period | $0.05 |
| `POST /v1/value` | A team's cost with and without AI-assisted development, based on your own developer cost | $0.06 |
| `GET /v1/meta`, `/health`, `/docs`, `/openapi.json`, `/guide`, `/guide.md` | Prices and versions, health check, API reference and agent guide | Free |

[API.md](API.md) is the agent guide. It walks through everything from creating a wallet to making a paid call, and the API serves it at `/guide` and `/guide.md`.

## Run the API locally

Requirements: Python 3.12, [uv](https://docs.astral.sh/uv/) 0.11 or later, and git.

```bash
cp .env.example .env     # then set PAY_TO to the testnet address that receives payments
uv sync
uv run python -m app.main
```

The server listens on `http://127.0.0.1:4021`. `/v1/meta` shows prices and the snapshot date, `/docs` has the OpenAPI UI and `/guide` has the agent guide. Paid calls are written to a sales ledger in `data/sales.sqlite`, which is gitignored. Payments settle through the public x402.org facilitator unless you set `FACILITATOR_URL`.

The server only needs the receiving address. It will refuse to start if any variable with `PRIVATE_KEY` in its name is set in its environment, so pass the payer key to the client command only.

If you need testnet wallets, [HANDSON.md](HANDSON.md) shows how to create them with uv and fund the payer from a faucet.

## Run it in a container

```bash
docker build -t x402-api .
docker run --env-file .env -v "$PWD/data:/app/data" -p 127.0.0.1:4021:4021 x402-api
```

The same `.env` file works here. Mount `data/` as shown, otherwise the sales ledger is lost when the container is removed. The image runs as a non-root user, has a healthcheck on `/health` and reads all settings from the environment. `.dockerignore` keeps `*.env` files out of the image.

The container does not include the stub. Unless `ESTIMATE_URL` and `ESTIMATE_TOKEN` point to an estimate service, the estimate and value routes return `503` and nothing is charged. The stub only runs when you start the API with `python -m app.main`.

If you plan to put the container behind a proxy, read [Known limitations](#known-limitations) first.

## Pay for a call

With the API running, [client/pay.py](client/pay.py) can pay for a call with test USDC. It only pays on Base Sepolia, never more than $1 per payment, and checks the payment terms before it signs anything.

Pass the payer key in when you run the command rather than keeping it in a file in the repo. For example, type it in without echo and hand it to a single command:

```bash
read -rs EVM_PRIVATE_KEY
EVM_PRIVATE_KEY="$EVM_PRIVATE_KEY" uv run python -m client.pay token-prices --vendor anthropic > report.json
```

On macOS you can read it from Keychain instead: `EVM_PRIVATE_KEY="$(security find-generic-password -s x402-payer-testnet -w)" uv run python -m client.pay ...`

Other calls work the same way:

```bash
uv run python -m client.pay token-prices --model opus --include-stale
uv run python -m client.pay estimate fixtures/estimate/samples.json --sample default
uv run python -m client.pay value fixtures/value/samples.json --sample default
```

For `estimate`, use `-` to read the JSON body from stdin. The result is printed to stdout as JSON, and the payment details, transaction hash and Basescan link go to stderr. Use `--url` to point the client at another host. The exit code is 0 only when the call returned 200 and the payment settled.

## Buy in a browser

Open `http://127.0.0.1:4021/buy` and connect MetaMask, Coinbase Wallet or Rabby with some test USDC on Base Sepolia. Pick a report and approve the payment in your wallet. The page uses the same paid routes as the client.

The value form is pre-filled with EU averages for labour cost and hours worked in information and communication, from Eurostat and the ECB. The sources are listed in [fixtures/benchmark/public-labour-cost.json](fixtures/benchmark/public-labour-cost.json). You can overwrite both numbers with your own.

## Check it offline

```bash
uv run pytest
uv run ruff check
uv run ruff format --check
uv run openapi-spec-validator openapi.yaml
```

The tests use a fake facilitator and a fake estimate service, so you don't need a wallet, a key or a network connection. CI ([.github/workflows/ci.yml](.github/workflows/ci.yml)) runs the same steps.

A few tests recalculate [template/cost-estimate.xlsx](template/cost-estimate.xlsx) with LibreOffice and are skipped if `soffice` isn't installed. On Debian and Ubuntu you need `libreoffice-calc`, not only `libreoffice-core`.

Seven tests are always skipped in this repo. They compare the template with the code of the private estimate service and only run when `ESTIMATE_ENGINE_PATH` points to a checkout of it.

## Acceptance checks

Yellow, Green and Value are the stages the API was built in; each has its own acceptance checks ([SPEC.md](SPEC.md) §8).

To run them against a running server:

```bash
make accept BASE_URL=http://127.0.0.1:4021
```

At the end you get a report with pass, fail or skip for each check, plus every transaction hash with its Basescan link. A full run spends $0.50 in test USDC. The tests live in [acceptance/](acceptance/) and are left out of `uv run pytest` and CI.

Settings are read from the environment first, then `accept.env` (copy it from [accept.env.example](accept.env.example)), then `.env`. They are `EVM_PRIVATE_KEY`, `PAY_TO`, `LEDGER_PATH` and `LEAK_DENYLIST_PATH`. Don't put the payer key in `.env`, because the server reads that file and won't start with a private key in it.

Some notes:

- Against a remote host the run can't read that server's sales ledger, so the ledger check is skipped.
- `LEAK_DENYLIST_PATH` can point to a local file with one entry per line. The run fails if any entry shows up in a response, and reports the line number rather than the entry itself.
- Use `PYTEST_ARGS` to pass options to pytest, for example `PYTEST_ARGS="-k value"`.

## The estimate service and the stub

The estimate calculation, price book and usage profiles belong to a separate service that isn't published. The API calls it over HTTP at `ESTIMATE_URL` with a shared token ([SPEC.md](SPEC.md) §6) and doesn't contain the calculation.

If `ESTIMATE_URL` and `ESTIMATE_TOKEN` aren't set, `python -m app.main` answers from a stub. It returns the fixed answers in [fixtures/estimate/](fixtures/estimate/) and [fixtures/value/](fixtures/value/), and the default sample's answer for any other request. The spreadsheet in [template/cost-estimate.xlsx](template/cost-estimate.xlsx) reproduces the figures in these sample answers with formulas. The sample answers run on an invented usage profile (`illustrative-sample-v1`) and a vendor-figure profile derived from it, so none of them reflect anyone's real usage.

## Security notes

This snapshot gets no security support. See [SECURITY.md](SECURITY.md).

- Testnet only. The API server holds the receiving address (`PAY_TO`), not a private key.
- Keep private keys out of the repo and out of `.env`. `*.env` files are gitignored.
- Both included clients, `client/pay.py` and the `/buy` page, cap each payment at $1 and sign for at most 600 seconds.

## Known limitations

- The container trusts `X-Forwarded-For` and `X-Forwarded-Proto` from any address (`FORWARDED_ALLOW_IPS=*` with `--proxy-headers`). Anyone who can reach the container port directly can supply forwarded headers and influence the client address and scheme the API sees. Only expose the port to your own proxy and set `FORWARDED_ALLOW_IPS` to its address, for example `docker run -e FORWARDED_ALLOW_IPS=10.0.0.5 ...`.
- Routes are told apart by price only. A signed payment doesn't name a route, so any route with the same price, asset, network and receiver would accept it. The server won't start if two paid routes share all of these ([SPEC.md](SPEC.md) §2).
- There's no rate limiting in the API. If other people can reach it, put it behind a proxy that limits requests.
- Without the private estimate service, `/v1/estimate` and `/v1/value` return fixed sample answers rather than calculating anything.
- With the stub, the `/buy` value report shows your own hourly rate and hours next to the sample answer's team size, developer cost and options, so "What you asked for" won't match what you entered.
- The `/buy` value report doesn't show which usage profile its AI cost is based on. The JSON response has it under `assumptions.usage_profile.label`.

## Documents

| File | Contents |
|---|---|
| [API.md](API.md) | Agent guide: quick-start, routes, errors and payment terms |
| [SPEC.md](SPEC.md) | API spec: payment flow, endpoints, calculation, errors, config and acceptance checks |
| [openapi.yaml](openapi.yaml) | OpenAPI 3.1 contract |
| [DECISIONS.md](DECISIONS.md) | Architecture decisions and the reasons for them |
| [SECURITY.md](SECURITY.md) | Security status of this snapshot |
| [review/](review/) | Code review: findings, fixes and what wasn't covered |
| [HANDSON.md](HANDSON.md) | First testnet run: wallets, commands and results |
| [handson/](handson/) | x402 reference server and client, EVM only, adapted from x402-foundation/x402 |
| [app/](app/) | API service |
| [client/](client/) | Agent client |
| [acceptance/](acceptance/) | Live acceptance run |
| [template/](template/) | Calculation template with its build and check scripts |

## Licence

[MIT](LICENSE), copyright Espeo Software sp. z o.o.

The code in [handson/](handson/) is adapted from [x402-foundation/x402](https://github.com/x402-foundation/x402) and remains under the Apache License 2.0. See [handson/LICENSE](handson/LICENSE) and [handson/NOTICE](handson/NOTICE).
