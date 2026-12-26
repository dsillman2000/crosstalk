"""Safe server-side Markdown + @mention HTML rendering with LaTeX preservation."""

from __future__ import annotations

import html
import re
import secrets

import nh3
from markdown_it import MarkdownIt

_MD = MarkdownIt("gfm-like", {"breaks": True, "linkify": False, "html": False})

# Match fenced code blocks or inline code spans so we don't parse math/mentions inside code
_CODE_SPAN_RE = re.compile(r"(```[\s\S]*?```|`[^`\n]+`)")

# Match display math ($$...$$ or \[...\]) and inline math ($...$ or \(...\))
_MATH_RE = re.compile(
    r"(\$\$[\s\S]+?\$\$|\\\[[\s\S]+?\\\]|\\\([^\n]+?\\\)|(?<!\\)\$(?!\s)([^$\n]+?)(?<!\s)\$)"
)

_MENTION_TEXT_RE = re.compile(r"(?<![\w/])@([a-zA-Z0-9][a-zA-Z0-9_-]{0,31})")
_HTML_TAG_OR_CODE_RE = re.compile(r"(<a\b[\s\S]*?</a>|<pre\b[\s\S]*?</pre>|<code\b[\s\S]*?</code>|<[^>]+>)")
_BARE_URL_RE = re.compile(r"(?P<url>(?:https?://|(?<![\w/.-])www\.)[^\s<>]+)")
_TRAILING_URL_PUNCT = ".,;:!?'\"`]"

ALLOWED_TAGS = {
    "a",
    "blockquote",
    "br",
    "code",
    "del",
    "em",
    "h1",
    "h2",
    "h3",
    "h4",
    "h5",
    "h6",
    "hr",
    "li",
    "ol",
    "p",
    "pre",
    "s",
    "span",
    "strong",
    "table",
    "tbody",
    "td",
    "th",
    "thead",
    "tr",
    "ul",
}

ALLOWED_ATTRIBUTES = {
    "a": {"href", "title", "target"},
    "code": {"class"},
    "span": {"class", "data-mention"},
    "th": {"align"},
    "td": {"align"},
}


def _strip_url_trailing_punct(url_text: str) -> tuple[str, str]:
    """Separate trailing sentence punctuation from a bare URL while keeping balanced parens/brackets."""
    raw = html.unescape(url_text)
    trimmed = raw
    while trimmed:
        last = trimmed[-1]
        if last in _TRAILING_URL_PUNCT:
            if last == "]" and trimmed.count("[") >= trimmed.count("]"):
                break
            trimmed = trimmed[:-1]
        elif last == ")" and trimmed.count(")") > trimmed.count("("):
            trimmed = trimmed[:-1]
        elif last == "}" and trimmed.count("}") > trimmed.count("{"):
            trimmed = trimmed[:-1]
        else:
            break
    suffix = raw[len(trimmed) :]
    return trimmed, suffix


def _autolink_urls_in_html(rendered_html: str) -> str:
    """Auto-link bare http(s):// and www. URLs outside <a>, <pre>, <code>, and HTML tags."""
    parts = _HTML_TAG_OR_CODE_RE.split(rendered_html)

    def repl(match: re.Match[str]) -> str:
        url, suffix = _strip_url_trailing_punct(match.group("url"))
        if not url or url in {"http://", "https://", "www."}:
            return match.group(0)
        href = f"https://{url}" if url.lower().startswith("www.") else url
        href_attr = html.escape(href, quote=True)
        label = html.escape(url)
        suffix_html = html.escape(suffix)
        return f'<a href="{href_attr}" target="_blank">{label}</a>{suffix_html}'

    for i in range(0, len(parts), 2):
        parts[i] = _BARE_URL_RE.sub(repl, parts[i])
    return "".join(parts)


def _add_target_blank_to_links(rendered_html: str) -> str:
    """Ensure every sanitized <a> tag with an href opens in a new tab."""
    return re.sub(r"<a\b(?=[^>]*\bhref=)(?![^>]*\btarget=)", '<a target="_blank"', rendered_html)


def extract_mentions(text: str) -> list[str]:
    """Return unique lowercase @handles mentioned outside of code (fenced, indented, or inline)."""
    seen: list[str] = []
    for token in _MD.parse(text):
        if token.type != "inline":
            continue
        for child in token.children or []:
            if child.type != "text":
                continue
            for match in _MENTION_TEXT_RE.finditer(child.content):
                handle = match.group(1).lower()
                if handle not in seen:
                    seen.append(handle)
    return seen


def _protect_math(text: str) -> tuple[str, list[str], str]:
    """Replace LaTeX math spans outside code blocks with safe per-render placeholders."""
    tokens: list[str] = []
    parts = _CODE_SPAN_RE.split(text)
    out: list[str] = []
    nonce = secrets.token_hex(8)

    def repl(match: re.Match[str]) -> str:
        idx = len(tokens)
        tokens.append(match.group(0))
        return f"CROSSTALKMATH{nonce}TOKEN{idx}END"

    for i, part in enumerate(parts):
        if i % 2 == 1:
            out.append(part)
        else:
            out.append(_MATH_RE.sub(repl, part))
    return "".join(out), tokens, nonce


def _restore_math(rendered_html: str, tokens: list[str], nonce: str) -> str:
    for idx, raw_math in enumerate(tokens):
        placeholder = f"CROSSTALKMATH{nonce}TOKEN{idx}END"
        escaped = html.escape(raw_math)
        rendered_html = rendered_html.replace(placeholder, escaped)
    return rendered_html


def _highlight_mentions_in_html(rendered_html: str) -> str:
    """Wrap @handle text outside HTML tags, <pre>, and <code> in mention spans."""
    parts = _HTML_TAG_OR_CODE_RE.split(rendered_html)
    for i in range(0, len(parts), 2):
        parts[i] = _MENTION_TEXT_RE.sub(
            lambda m: f'<span class="mention" data-mention="{m.group(1).lower()}">@{m.group(1)}</span>',
            parts[i],
        )
    return "".join(parts)


def render_markdown(text: str) -> str:
    """Render Markdown to sanitized HTML while preserving KaTeX math, hyperlinks, and @mentions."""
    protected, math_tokens, nonce = _protect_math(text)
    raw_html = _MD.render(protected)
    autolinked_html = _autolink_urls_in_html(raw_html)
    clean_html = nh3.clean(
        autolinked_html,
        tags=ALLOWED_TAGS,
        attributes=ALLOWED_ATTRIBUTES,
        link_rel="noopener noreferrer",
        url_schemes={"http", "https", "mailto"},
    )
    clean_html = _add_target_blank_to_links(clean_html)
    with_mentions = _highlight_mentions_in_html(clean_html)
    return _restore_math(with_mentions, math_tokens, nonce)
