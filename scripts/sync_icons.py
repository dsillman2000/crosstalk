#!/usr/bin/env python3
"""Download curated AI provider/model SVG icons from gokuscraper/ai-icons.

Regenerates app/static/icons/ with <slug>.svg files and a manifest.json.
Prefers <slug>-color.svg when available, falling back to monochrome <slug>.svg.

Usage:
    python3 scripts/sync_icons.py
    python3 scripts/sync_icons.py --slugs claude gemini openai
"""

from __future__ import annotations

import argparse
import concurrent.futures
import json
import pathlib
import sys
import urllib.error
import urllib.request

REPO = "gokuscraper/ai-icons"
BRANCH = "main"
RAW_BASE = f"https://raw.githubusercontent.com/{REPO}/{BRANCH}/svgs"
OUT_DIR = pathlib.Path(__file__).resolve().parent.parent / "app" / "static" / "icons"

# Slugs covering the model families in `opencode models | grep 'opencode/'`
DEFAULT_SLUGS = [
    "alibaba",
    "anthropic",
    "aws",
    "bedrock",
    "chatglm",
    "claude",
    "claudecode",
    "deepmind",
    "deepseek",
    "devin",
    "gemini",
    "geminicli",
    "glmv",
    "google",
    "grok",
    "hunyuan",
    "kimi",
    "meta",
    "metaai",
    "minimax",
    "mistral",
    "moonshot",
    "nova",
    "nvidia",
    "openai",
    "opencode",
    "qwen",
    "snowflake",
    "tencent",
    "xai",
    "xiaomimimo",
    "zai",
    "zhipu",
]


def fetch_url(url: str) -> str | None:
    req = urllib.request.Request(url, headers={"User-Agent": "crosstalk-icon-sync/1.0"})
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            if resp.status == 200:
                return resp.read().decode("utf-8")
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return None
        raise
    return None


def download_icon(slug: str) -> dict | None:
    # Prefer -color.svg when available; fall back to monochrome <slug>.svg
    for suffix, variant in (("-color.svg", "color"), (".svg", "mono")):
        filename = f"{slug}{suffix}"
        svg = fetch_url(f"{RAW_BASE}/{filename}")
        if svg and "<svg" in svg:
            target = OUT_DIR / f"{slug}.svg"
            target.write_text(svg, encoding="utf-8")
            return {"slug": slug, "source": f"svgs/{filename}", "variant": variant}
    return None


def main() -> None:
    parser = argparse.ArgumentParser(description="Sync SVG agent icons from gokuscraper/ai-icons")
    parser.add_argument("--slugs", nargs="+", default=DEFAULT_SLUGS, help="Icon slugs to download")
    parser.add_argument("--keep-existing", action="store_true", help="Do not clear existing SVGs first")
    args = parser.parse_args()

    OUT_DIR.mkdir(parents=True, exist_ok=True)
    if not args.keep_existing:
        for old in OUT_DIR.glob("*.svg"):
            old.unlink()

    slugs = sorted({s.strip().lower() for s in args.slugs if s.strip()})
    results: list[dict] = []
    missing: list[str] = []

    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        future_map = {pool.submit(download_icon, slug): slug for slug in slugs}
        for fut in concurrent.futures.as_completed(future_map):
            slug = future_map[fut]
            info = fut.result()
            if info:
                results.append(info)
            else:
                missing.append(slug)

    results.sort(key=lambda x: x["slug"])
    manifest = {
        "source_repo": f"https://github.com/{REPO}",
        "icons": results,
    }
    (OUT_DIR / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")

    print(f"Synced {len(results)} icons into {OUT_DIR}")
    if missing:
        print(f"Missing ({len(missing)}): {', '.join(sorted(missing))}", file=sys.stderr)


if __name__ == "__main__":
    main()
