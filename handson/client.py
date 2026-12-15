"""x402 reference httpx client, EVM only - async HTTP with automatic payment handling.

Adapted from x402-foundation/x402 examples/python/clients/httpx/main.py at commit c2a8924eb5dfe53806352d73c46a87d2a9e34038 (Apache-2.0).
Changes: Solana removed, config read from client.env.
"""

import asyncio
import os
import sys

from dotenv import load_dotenv
from eth_account import Account

from x402 import x402Client
from x402.http import x402HTTPClient
from x402.http.clients import x402HttpxClient
from x402.mechanisms.evm import EthAccountSigner
from x402.mechanisms.evm.exact.register import register_exact_evm_client

load_dotenv("client.env")


def validate_environment() -> tuple[str, str, str]:
    """Validate required environment variables.

    Returns:
        Tuple of (evm_private_key, base_url, endpoint_path).

    Raises:
        SystemExit: If required environment variables are missing.
    """
    evm_private_key = os.getenv("EVM_PRIVATE_KEY")
    base_url = os.getenv("RESOURCE_SERVER_URL")
    endpoint_path = os.getenv("ENDPOINT_PATH")

    missing = [
        name
        for name, value in [
            ("EVM_PRIVATE_KEY", evm_private_key),
            ("RESOURCE_SERVER_URL", base_url),
            ("ENDPOINT_PATH", endpoint_path),
        ]
        if not value
    ]
    if missing:
        print(f"Error: Missing required environment variables: {', '.join(missing)}")
        print("Please copy client.env.example to client.env and fill in the values.")
        sys.exit(1)

    return evm_private_key, base_url, endpoint_path


async def main() -> None:
    """Main entry point demonstrating httpx with x402 payments."""
    evm_private_key, base_url, endpoint_path = validate_environment()

    # Create x402 client with a per-payment spend cap
    client = x402Client().set_spend_controls({"max_amount_per_payment": "$1"})

    account = Account.from_key(evm_private_key)
    register_exact_evm_client(client, EthAccountSigner(account))
    print(f"Initialized EVM account: {account.address}")

    # Create HTTP client helper for payment response extraction
    http_client = x402HTTPClient(client)

    url = f"{base_url}{endpoint_path}"
    print(f"Making request to: {url}\n")

    async with x402HttpxClient(client) as http:
        response = await http.get(url)
        await response.aread()

        print(f"Response status: {response.status_code}")
        print(f"Response body: {response.text}")

        # Extract and print payment response if present
        try:
            settle_response = http_client.get_payment_settle_response(
                lambda name: response.headers.get(name)
            )
            print(f"\nPayment response: {settle_response.model_dump_json(indent=2)}")
        except ValueError:
            print("\nNo payment response header found")


if __name__ == "__main__":
    asyncio.run(main())
