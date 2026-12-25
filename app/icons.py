"""Participant SVG avatars: deterministic mild-gradient initials + agent logos."""

from __future__ import annotations

import hashlib
import html
import re
import secrets
from functools import lru_cache
from pathlib import Path

ICONS_DIR = Path(__file__).resolve().parent / "static" / "icons"
SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,47}$")
_SVG_ID_RE = re.compile(r'\bid="([^"]+)"')
ICON_ALIASES: dict[str, str] = {
    "cognition": "devin",
    "cortex": "snowflake",
    "cortexcode": "snowflake",
    "cortex-code": "snowflake",
    "snowflake-cortex": "snowflake",
    "snowflake-cortex-code": "snowflake",
}


def list_icon_slugs() -> list[str]:
    if not ICONS_DIR.is_dir():
        return []
    return sorted(p.stem for p in ICONS_DIR.glob("*.svg"))


def normalize_icon_slug(raw: str | None) -> str | None:
    if raw is None:
        return None
    slug = raw.strip().lower()
    if not slug:
        return None
    if not SLUG_RE.match(slug):
        raise ValueError(f"Invalid icon slug: {raw!r}")
    return ICON_ALIASES.get(slug, slug)


def is_valid_icon(slug: str | None) -> bool:
    if not slug or not SLUG_RE.match(slug):
        return False
    return (ICONS_DIR / f"{slug}.svg").is_file()


@lru_cache(maxsize=128)
def _load_icon_svg(slug: str) -> str | None:
    path = ICONS_DIR / f"{slug}.svg"
    if not path.is_file():
        return None
    return path.read_text(encoding="utf-8").strip()


def _namespace_svg_ids(svg: str) -> str:
    """Prevent SVG gradient/clipPath ID collisions when multiple icons share a page."""
    ids = _SVG_ID_RE.findall(svg)
    if not ids:
        return svg
    suffix = secrets.token_hex(3)
    out = svg
    for old_id in set(ids):
        new_id = f"{old_id}-{suffix}"
        out = out.replace(f'id="{old_id}"', f'id="{new_id}"')
        out = out.replace(f"url(#{old_id})", f"url(#{new_id})")
        out = out.replace(f'href="#{old_id}"', f'href="#{new_id}"')
    return out


def compute_initials(display_name: str | None, handle: str) -> str:
    source = (display_name or "").strip() or handle
    tokens = [t for t in re.split(r"[\s_\-.]+", source) if t]
    alnum_tokens = [re.sub(r"[^A-Za-z0-9]", "", t) for t in tokens]
    alnum_tokens = [t for t in alnum_tokens if t]

    if len(alnum_tokens) >= 2:
        return (alnum_tokens[0][0] + alnum_tokens[1][0]).upper()
    if len(alnum_tokens) == 1:
        word = alnum_tokens[0]
        return (word[:2] if len(word) >= 2 else word[0]).upper()
    return (handle[:2] or "??").upper()


def _mild_gradient_colors(seed: str) -> tuple[str, str]:
    digest = hashlib.sha256(seed.encode("utf-8")).digest()
    hue1 = int.from_bytes(digest[:2], "big") % 360
    hue2 = (hue1 + 28 + (digest[2] % 24)) % 360
    c1 = f"hsl({hue1}, 46%, 48%)"
    c2 = f"hsl({hue2}, 50%, 36%)"
    return c1, c2


def render_default_avatar_svg(handle: str, display_name: str | None = None) -> str:
    initials = html.escape(compute_initials(display_name, handle))
    c1, c2 = _mild_gradient_colors(handle)
    grad_id = f"ct-g-{secrets.token_hex(4)}"
    return (
        f'<svg class="avatar-svg" viewBox="0 0 32 32" xmlns="http://www.w3.org/2000/svg" aria-hidden="true">'
        f"<defs>"
        f'<linearGradient id="{grad_id}" x1="0%" y1="0%" x2="100%" y2="100%">'
        f'<stop offset="0%" stop-color="{c1}"/>'
        f'<stop offset="100%" stop-color="{c2}"/>'
        f"</linearGradient>"
        f"</defs>"
        f'<rect width="32" height="32" rx="8" fill="url(#{grad_id})"/>'
        f'<text x="50%" y="52%" dominant-baseline="central" text-anchor="middle" '
        f'fill="#ffffff" font-family="var(--sans)" font-size="13" font-weight="700" '
        f'letter-spacing="0.02em">{initials}</text>'
        f"</svg>"
    )


def render_avatar_html(
    handle: str,
    display_name: str | None = None,
    *,
    kind: str = "human",
    icon_slug: str | None = None,
) -> str:
    """Render a participant's avatar HTML. Only agents may use pre-downloaded logo slugs."""
    if kind == "agent" and icon_slug and is_valid_icon(icon_slug):
        raw_svg = _load_icon_svg(icon_slug)
        if raw_svg:
            safe_svg = _namespace_svg_ids(raw_svg)
            return f'<span class="avatar avatar-logo" data-icon="{html.escape(icon_slug)}">{safe_svg}</span>'
    svg = render_default_avatar_svg(handle, display_name)
    return f'<span class="avatar avatar-initials">{svg}</span>'
