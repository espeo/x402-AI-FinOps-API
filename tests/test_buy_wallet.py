"""The buyer's page (app/buy.js): when a wallet doesn't know Base Sepolia, the page offers to add it (review F5).

wallet_switchEthereumChain fails with 4902 when the wallet doesn't know the chain (EIP-3326). MetaMask
puts the 4902 in `code`. Rabby wraps it: `code` is -32603 and the 4902 is in `data.originalError.code`,
so the page used to show Rabby's raw error and never call wallet_addEthereumChain. `tests/buy_view.mjs`
runs the page's `unknownChain` in Node.
"""

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
BUY_JS = HERE.parent / "app" / "buy.js"
HARNESS = HERE / "buy_view.mjs"

UNRECOGNIZED = 'Unrecognized chain ID "0x14a34". Try adding the chain using wallet_switchEthereumChain first.'


def unknown_chain(*errors: object) -> list[bool]:
    """Whether app/buy.js offers to add the chain after each error from wallet_switchEthereumChain."""
    node = shutil.which("node")
    if not node:
        if os.environ.get("REQUIRE_NODE"):
            pytest.fail("REQUIRE_NODE is set, but node is not on PATH")
        pytest.skip("node is not on PATH: it runs the page's chain check")
    done = subprocess.run(
        [node, str(HARNESS), str(BUY_JS)],
        input=json.dumps({"switchErrors": list(errors)}),
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)["unknownChain"]


def test_rabby_wrapped_unknown_chain_offers_to_add_it():
    rabby = {
        "code": -32603,
        "message": UNRECOGNIZED,
        "data": {"originalError": {"message": UNRECOGNIZED, "code": 4902}},
    }

    assert unknown_chain(rabby) == [True]


def test_plain_unknown_chain_offers_to_add_it():
    assert unknown_chain({"code": 4902, "message": "Unrecognized chain ID"}) == [True]


def test_other_switch_errors_are_shown_as_they_are():
    declined = {"code": 4001, "message": "User rejected the request."}
    wrapped_decline = {"code": -32603, "message": "Internal error", "data": {"originalError": {"code": 4001}}}
    internal = {"code": -32603, "message": "Internal error"}
    pending = {"code": -32002, "message": "Request already pending"}

    assert unknown_chain(declined, wrapped_decline, internal, pending, None, "boom") == [False] * 6
