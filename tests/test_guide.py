"""SPEC §4.1: the agent guide, API.md, served by the API at /guide (HTML) and /guide.md (Markdown)."""

import re

from app.guide import render, slug
from fakes import ROOT

GUIDE = (ROOT / "API.md").read_text(encoding="utf-8")


def test_guide_md_is_api_md_as_it_is(client, facilitator):
    response = client.get("/guide.md")

    assert response.status_code == 200
    assert response.headers["content-type"] == "text/markdown; charset=utf-8"
    assert response.text == GUIDE
    assert "payment-required" not in response.headers
    assert not facilitator.verify.called


def test_guide_page_renders_the_guide(client, facilitator):
    response = client.get("/guide")

    assert response.status_code == 200
    assert response.headers["content-type"] == "text/html; charset=utf-8"
    assert "script-src" not in response.headers["content-security-policy"]
    assert response.headers["content-security-policy"].startswith("default-src 'none';")
    page = response.text
    assert "<title>Espeo AI SDLC Cost API: agent guide</title>" in page
    assert '<h2 id="quick-start-your-first-paid-call">Quick-start: your first paid call</h2>' in page
    assert "<table>" in page
    for link in ("/guide.md", "/docs", "/openapi.json"):
        assert f'href="{link}"' in page
    assert "payment-required" not in response.headers
    assert not facilitator.verify.called


def test_every_link_inside_the_guide_finds_its_heading(client):
    """The guide's own links (#routes, #post-v1estimate-005, …) use GitHub's anchors, so they must resolve here too."""
    page = client.get("/guide").text
    ids = set(re.findall(r' id="([^"]+)"', page))
    links = set(re.findall(r'href="#([^"]+)"', page))

    assert links, "the guide links to its own sections"
    assert links <= ids, f"links with no heading: {sorted(links - ids)}"


def test_home_redirects_to_the_guide(client, facilitator):
    response = client.get("/", follow_redirects=False)

    assert response.status_code == 307
    assert response.headers["location"] == "/guide"
    assert "payment-required" not in response.headers
    assert not facilitator.verify.called


def test_slugs_follow_github():
    assert slug("`POST /v1/estimate` ($0.05)") == "post-v1estimate-005"
    assert slug("8. Pay for an estimate") == "8-pay-for-an-estimate"
    assert slug("Errors, and when you are charged") == "errors-and-when-you-are-charged"
    assert slug("Read `PAYMENT-RESPONSE` and check_it") == "read-payment-response-and-check_it"


def test_repeated_headings_get_numbered_anchors():
    page = render("# Title\n\n## Notes\n\n## Notes\n\n## Notes\n")

    assert re.findall(r'<h2 id="([^"]+)">', page) == ["notes", "notes-1", "notes-2"]


def test_raw_html_in_the_markdown_is_escaped():
    page = render("# Title\n\n<script>alert(1)</script>\n")

    assert "<script>" not in page
    assert "&lt;script&gt;" in page
