# Hands-on: one paid call on Base Sepolia

The project's first step: run the x402 reference example on testnet. Most of the time goes on wallets and the faucet.

Run every command below from the `handson/` folder. It needs Python 3.11 or later and a recent uv; run `uv sync` there once first.

## What's ready (2026-10-22)

- **[handson/](handson/)** is an EVM-only copy of the reference FastAPI server and httpx client, pinned to `x402==2.25.0` from PyPI. The upstream originals are `examples/python/servers/fastapi` and `examples/python/clients/httpx` in [x402-foundation/x402](https://github.com/x402-foundation/x402), at commit `c2a8924`. The copy drops Solana, because upstream's server won't start without a Solana address.
- **Smoke test passed without real wallets:**
  - An unpaid `GET /weather` returned 402. Decoded, the payment request names `eip155:84532`, USDC `0x036C…CF7e`, `amount: "10000"` ($0.01) and `maxTimeoutSeconds: 300`.
  - A throwaway empty wallet signed a payment, and the server refused it with `invalid_exact_evm_insufficient_balance`. So the whole path works up to the money.
  - `https://x402.org/facilitator/supported` lists `exact` on `eip155:84532`. No key or account is needed.

## Result (2026-10-29)

One paid call settled on Base Sepolia. The client got `Response status: 200` and the weather JSON, and its payment response reads `"success": true` on `"network": "eip155:84532"`.

- **Transaction:** [`0x0c180a072bc67d881107cf87eee584431f83aa9f5cb9e6664fe3e6bb56ce6c41`](https://sepolia.basescan.org/tx/0x0c180a072bc67d881107cf87eee584431f83aa9f5cb9e6664fe3e6bb56ce6c41), in block 51784142, receipt status 1.
- **What it moved:** one USDC `Transfer` of 0.01 from the payer `0xbE65EC9a198aAA8D48d32ABb60cf384bF0BD1fdA` to the receiver `0x66094aC9639222B1229BDdEa849AcBe74c9a40D2`. Balances afterwards: payer 19.99 USDC, receiver 0.01 USDC.
- **Who paid gas:** the x402.org facilitator, which sent the transaction from `0xd407e409e34e0b9afb99ecceb609bdbcd5e7f1bf`. The payer holds no ETH.
- **The key:** the payer key came from Keychain at run time (step 5). `client.env` holds no key.
- **Screenshot:** [client output](handson/evidence/client-output.png).

The receipt and balances above were read over JSON-RPC from `https://sepolia.base.org`.

## Steps

**1. Create two testnet wallets: a payer and a receiver.** Run the line below twice and keep both outputs:

```bash
uv run python -c "from eth_account import Account; a = Account.create(); print('address', a.address); print('key     0x' + a.key.hex())"
```

A browser wallet (MetaMask or Coinbase Wallet, on Base Sepolia) works too. Keep both keys in a password manager or your OS keychain. The receiver's key is only needed if you ever want to move the test USDC it collects.

**2. Fund the payer with test USDC.** On faucet.circle.com, pick Base Sepolia and paste the **payer** address. Neither wallet needs test ETH, because the facilitator pays gas.

**3. Fill in the env files:**

```bash
cp server.env.example server.env && cp client.env.example client.env && chmod 600 client.env
```

- `server.env`: set `EVM_ADDRESS` to the **receiver** address. The server never gets a key.
- `client.env`: set `EVM_PRIVATE_KEY` to the **payer** key. To keep the key off disk, leave it empty and pass it from Keychain at run time instead (step 5).

Both files are gitignored.

**4. Start the server** in a terminal:

```bash
uv run python server.py
```

**5. Pay for one call** from a second terminal:

```bash
uv run python client.py
```

On macOS, with the key in Keychain (store it once with `security add-generic-password -a "$USER" -s x402-payer-testnet -w`):

```bash
EVM_PRIVATE_KEY="$(security find-generic-password -s x402-payer-testnet -w)" uv run python client.py
```

Expect `Response status: 200`, the weather JSON, and a payment response with `"success": true`, a `transaction` hash and `"network": "eip155:84532"`.

**6. Check the payment** at `https://sepolia.basescan.org/tx/<hash>`. It should show a $0.01 USDC transfer from the payer to the receiver.

## If it fails

| Symptom | Likely cause | Fix |
|---|---|---|
| 402 with `invalid_exact_evm_insufficient_balance` | The payer has no test USDC yet, or the faucet transfer isn't confirmed | Check the payer's balance on sepolia.basescan.org, or use the faucet again |
| `ValueError: Missing EVM_ADDRESS` when the server starts | `server.env` is missing or empty | Step 3 |
| `Error: Missing required environment variables` from the client | `client.env` is missing, or the Keychain lookup returned nothing | Step 3 or step 5 |
| 502 from the server | The facilitator returned something invalid or couldn't be reached | Check `curl https://x402.org/facilitator/supported`, then retry |
| `address already in use` on port 4021 | A server is already running | Stop the other one |
