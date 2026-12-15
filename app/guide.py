"""The agent guide, API.md, served by the API itself (SPEC §4.1), so the public URL is all an outsider needs.

`GET /guide` renders it as a web page, `GET /guide.md` returns the Markdown as it is, and `GET /`
redirects to the page. Headings get GitHub's anchor ids, so the guide's in-page links work as they
do on GitHub.
"""

import html
import re
from dataclasses import dataclass
from itertools import pairwise
from pathlib import Path
from string import Template

from markdown_it import MarkdownIt
from markdown_it.token import Token

# The page has inline styles and nothing else: no scripts, images, fonts, frames or forms.
CONTENT_SECURITY_POLICY = (
    "default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
)

PAGE = Template("""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>$title</title>
<style>
:root { color-scheme: light dark; --fg: #1f2328; --bg: #ffffff; --muted: #59636e; --line: #d1d9e0;
  --code: #f6f8fa; --link: #0969da; }
@media (prefers-color-scheme: dark) {
  :root { --fg: #e6edf3; --bg: #0d1117; --muted: #9198a1; --line: #3d444d; --code: #151b23; --link: #4493f8; }
}
body { margin: 0; background: var(--bg); color: var(--fg);
  font: 16px/1.6 system-ui, -apple-system, "Segoe UI", Roboto, sans-serif; }
main { max-width: 52rem; margin: 0 auto; padding: 2rem 16px 4rem; }
.formats { color: var(--muted); font-size: 0.9rem; margin: 0 0 1.5rem; }
h1, h2, h3 { line-height: 1.25; margin: 2em 0 0.6em; }
h1 { margin-top: 0; font-size: 1.9rem; }
h2 { padding-bottom: 0.3em; border-bottom: 1px solid var(--line); }
a { color: var(--link); }
code { font: 0.875em/1.5 ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; background: var(--code);
  padding: 0.15em 0.35em; border-radius: 4px; overflow-wrap: anywhere; }
pre { background: var(--code); border: 1px solid var(--line); border-radius: 6px; padding: 1em; overflow-x: auto; }
pre code { background: none; padding: 0; font-size: 0.85em; overflow-wrap: normal; }
table { display: block; overflow-x: auto; border-collapse: collapse; margin: 1em 0; }
th, td { border: 1px solid var(--line); padding: 0.4em 0.75em; text-align: left; vertical-align: top; }
th { background: var(--code); }
</style>
</head>
<body>
<main>
<p class="formats">This guide as Markdown, for agents: <a href="/guide.md">/guide.md</a>.
The API reference: <a href="/docs">/docs</a> and <a href="/openapi.json">/openapi.json</a>.
To buy a report yourself, with a browser wallet: <a href="/buy">/buy</a>.</p>
$body</main>
</body>
</html>
""")


@dataclass(frozen=True)
class Guide:
    markdown: str
    html: str

    @classmethod
    def load(cls, path: Path) -> "Guide":
        markdown = path.read_text(encoding="utf-8")
        return cls(markdown=markdown, html=render(markdown))


def slug(text: str) -> str:
    """GitHub's anchor for a heading: lower case, punctuation dropped, each space a hyphen."""
    return re.sub(r"[^\w\- ]", "", text.lower()).replace(" ", "-")


def render(markdown: str) -> str:
    """The guide as one HTML page. Raw HTML in the Markdown is escaped, not passed through."""
    md = MarkdownIt("commonmark", {"html": False}).enable(["table", "strikethrough"])
    tokens = md.parse(markdown)
    title, seen = "", {}
    for heading, inline in pairwise(tokens):
        if heading.type != "heading_open":
            continue
        text = _plain_text(inline)
        title = title or (text if heading.tag == "h1" else "")
        # A repeated heading gets -1, -2, … as on GitHub.
        base = slug(text)
        count = seen.get(base, 0)
        seen[base] = count + 1
        heading.attrSet("id", f"{base}-{count}" if count else base)
    body = md.renderer.render(tokens, md.options, {})
    return PAGE.substitute(title=html.escape(title or "Agent guide"), body=body)


def _plain_text(inline: Token) -> str:
    return "".join(child.content for child in inline.children or [] if child.type in ("text", "code_inline"))
