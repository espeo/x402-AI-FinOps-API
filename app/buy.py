"""The buyer's page: a person buys a report in the browser, paying with a wallet extension.

`GET /buy` serves the page and `GET /buy.js` its script. The page pays exactly as an agent does
(SPEC §3): it sends the request, reads the 402's PAYMENT-REQUIRED, has the wallet sign the EIP-3009
transfer, and sends the request again with PAYMENT-SIGNATURE. The server changes nothing for it:
the same routes, prices, middleware and sales ledger. The page and the API share an origin, so
there is no CORS. Before the wallet signs, the script checks what agents' client checks (SPEC §7):
Base Sepolia only, the USDC and receiving address `/v1/meta` names, the route's listed price, and
at most $1.

`GET /buy/models.json` feeds the price form's suggestions: the vendor names and model ids of the
snapshot the paid route serves, filtered by the same query and `select()`, and never a price.
"""

from dataclasses import dataclass
from datetime import date
from pathlib import Path

from pydantic import BaseModel

from app.token_prices import TokenPriceSnapshot, TokenPricesQuery, select

HERE = Path(__file__).resolve().parent

# Inline styles, and one script from this origin that talks only to this origin. Wallet
# extensions inject their providers themselves, so the page loads no script from them.
# Coinbase Wallet's provider, though, runs in the page and sends its chain reads (the page's USDC
# balance read, an eth_call) to Coinbase's servers, so connect-src allows those two hosts too
# (review F7). MetaMask and Rabby make their reads inside the extension.
COINBASE_WALLET_HOSTS = ("https://chain-proxy.wallet.coinbase.com", "wss://www.walletlink.org")
CONTENT_SECURITY_POLICY = (
    "default-src 'none'; script-src 'self'; style-src 'unsafe-inline'; "
    f"connect-src 'self' {' '.join(COINBASE_WALLET_HOSTS)}; "
    "base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
)


@dataclass(frozen=True)
class BuyPage:
    html: str
    script: str

    @classmethod
    def load(cls) -> "BuyPage":
        return cls(
            html=(HERE / "buy.html").read_text(encoding="utf-8"),
            script=(HERE / "buy.js").read_text(encoding="utf-8"),
        )


class ModelHints(BaseModel):
    """What the price form suggests, field by field. Names only, never prices."""

    snapshot_date: date
    vendors: list[str]  # every vendor with a row the stale setting lets through
    models: list[str]  # model ids of the picked vendors (all vendors when none is picked), the model text not applied
    count: int  # the rows the paid call with this query returns; 0 means the report would be empty


def model_hints(snapshot: TokenPriceSnapshot, query: TokenPricesQuery) -> ModelHints:
    vendors = select(snapshot, query.model_copy(update={"vendor": None, "model": None}))
    models = select(snapshot, query.model_copy(update={"model": None}))
    return ModelHints(
        snapshot_date=snapshot.snapshot_date,
        vendors=sorted({item.vendor for item in vendors.items}),
        models=list(dict.fromkeys(item.model_id for item in models.items)),
        count=select(snapshot, query).count,
    )
