"""The acceptance run's leak hook (acceptance/leak.py), offline, with invented denylist entries.

It must pass when no entry appears, fail when one does, and name the entry's line, never the entry.
"""

from acceptance.leak import find_leaks, load_denylist
from fakes import payment_header

SAMPLE = "# invented entries only\n\nACME-SECRET-123\n  EXAMPLE-CLIENT-456  \n"


def test_the_denylist_skips_blank_lines_and_comments(tmp_path):
    path = tmp_path / "denylist.txt"
    path.write_text(SAMPLE)

    assert load_denylist(path) == [(3, "ACME-SECRET-123"), (4, "EXAMPLE-CLIENT-456")]


def test_the_app_responses_pass(client):
    """The free routes, an unpaid 402 and paid 200s contain no sample entry."""
    responses = [
        (f"GET {route}", client.get(route).text)
        for route in ("/health", "/v1/meta", "/openapi.json", "/guide.md", "/buy/models.json")
    ]
    responses.append(("GET /v1/token-prices 402", client.get("/v1/token-prices").text))
    paid = client.get("/v1/token-prices", headers=payment_header(client))
    assert paid.status_code == 200
    responses.append(("GET /v1/token-prices 200", paid.text))
    body = {"team_size": 6, "developer_cost_usd_per_month": 10000}
    value = client.post("/v1/value", json=body, headers=payment_header(client, "POST /v1/value"))
    assert value.status_code == 200
    responses.append(("POST /v1/value 200", value.text))

    assert find_leaks([(3, "ACME-SECRET-123"), (4, "EXAMPLE-CLIENT-456")], responses) == []


def test_an_entry_in_a_response_fails_by_line_number_only():
    responses = [("GET /v1/meta 200 body", '{"service": "acme-secret-123 inside"}'), ("GET /health 200 body", "{}")]

    findings = find_leaks([(3, "ACME-SECRET-123"), (4, "EXAMPLE-CLIENT-456")], responses)

    assert findings == ["denylist line 3 in GET /v1/meta 200 body"]
    assert "acme" not in " ".join(findings).casefold()
