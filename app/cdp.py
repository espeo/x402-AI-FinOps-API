"""Auth for the CDP facilitator (DECISIONS.md row 4, SPEC §6, Green check 8).

The CDP facilitator, https://api.cdp.coinbase.com/platform/v2/x402, wants a Bearer JWT on each
call, signed with a CDP API key and scoped to that call's method and path. The key id and secret
come from CDP_API_KEY_ID and CDP_API_KEY_SECRET at run time; neither is ever logged or stored.
"""

from urllib.parse import urlsplit

from cdp.auth.utils.jwt import JwtOptions, generate_jwt

from x402.http.facilitator_client_base import AuthHeaders

CDP_HOST = "api.cdp.coinbase.com"
CDP_FACILITATOR_URL = f"https://{CDP_HOST}/platform/v2/x402"


def is_cdp(facilitator_url: str) -> bool:
    """Whether the facilitator is CDP's, which needs the key (any other facilitator never sees it)."""
    return urlsplit(facilitator_url).hostname == CDP_HOST


class CdpAuth:
    """An x402 SDK AuthProvider: a fresh JWT for /verify, /settle and /supported on every call."""

    def __init__(self, facilitator_url: str, key_id: str, key_secret: str) -> None:
        parts = urlsplit(facilitator_url)
        if parts.scheme != "https" or parts.hostname != CDP_HOST:
            raise ValueError(f"the CDP key is only sent to https://{CDP_HOST}")
        self._host = parts.hostname
        self._base = parts.path.rstrip("/")
        self._key_id = key_id
        self._key_secret = key_secret
        # Fail at startup, not on the first payment, if the secret can't sign.
        self._bearer("GET", "/supported")

    def __repr__(self) -> str:
        return f"CdpAuth({self._host}{self._base})"

    def _bearer(self, method: str, path: str) -> dict[str, str]:
        try:
            token = generate_jwt(
                JwtOptions(
                    api_key_id=self._key_id,
                    api_key_secret=self._key_secret,
                    request_method=method,
                    request_host=self._host,
                    request_path=f"{self._base}{path}",
                )
            )
        except ValueError:
            # The SDK's message can quote the key's parse error; never pass it on.
            raise ValueError(
                "CDP_API_KEY_SECRET can't sign a JWT: it must be the key's secret as CDP shows it, "
                "base64 (Ed25519) or PEM (ECDSA)"
            ) from None
        return {"Authorization": f"Bearer {token}"}

    def get_auth_headers(self) -> AuthHeaders:
        return AuthHeaders(
            verify=self._bearer("POST", "/verify"),
            settle=self._bearer("POST", "/settle"),
            supported=self._bearer("GET", "/supported"),
        )
