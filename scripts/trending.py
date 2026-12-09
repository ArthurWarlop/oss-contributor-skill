#!/usr/bin/env python3
"""Repos on GitHub's Trending page today, overall and per language.

Usage:
  trending.py [--language python] [--json]

GitHub has no API for Trending, so this reads https://github.com/trending
(and /trending/<language>). Only the default "today" view is read: GitHub's
robots.txt asks automated tools not to request the ?since=weekly and
?since=monthly views. Week- and month-scale momentum is measured instead from
each candidate's recent forks through the API (see discover.py).

The page layout can change without notice. If parsing finds nothing, this
warns and returns an empty list, and discovery carries on without it.
"""

from __future__ import annotations

import argparse
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import print_json, warn  # noqa: E402

BASE = "https://github.com/trending"
USER_AGENT = "oss-contributor-skill (+https://github.com/ArthurWarlop/oss-contributor-skill)"

ARTICLE_SPLIT = re.compile(r'<article\b[^>]*class="[^"]*\bBox-row\b')
NAME_RE = re.compile(r'<h2[^>]*>.*?href="/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)"', re.S)
GAINED_RE = re.compile(r"([\d,]+)\s+stars?\s+(today|this week|this month)")
LANG_RE = re.compile(r'itemprop="programmingLanguage">\s*([^<]+?)\s*<')


def language_slug(language: str) -> str:
    """GitHub's URL form of a language name: 'C++' -> 'c++', 'Jupyter Notebook' -> 'jupyter-notebook'."""
    return urllib.parse.quote(language.strip().lower().replace(" ", "-"), safe="+")


def parse_trending(html: str) -> list[dict]:
    """Repos listed on a Trending page, in page order."""
    repos = []
    for chunk in ARTICLE_SPLIT.split(html)[1:]:
        name = NAME_RE.search(chunk)
        if not name:
            continue
        gained = GAINED_RE.search(chunk)
        lang = LANG_RE.search(chunk)
        repos.append({
            "repo": name.group(1),
            "rank": len(repos) + 1,
            "stars_today": int(gained.group(1).replace(",", "")) if gained else None,
            "language": lang.group(1) if lang else None,
        })
    return repos


def fetch_page(url: str, timeout: int = 20) -> str | None:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "text/html"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310 - fixed https URL
            return resp.read().decode("utf-8", errors="replace")
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        warn(f"could not read {url}: {e}")
        return None


def fetch_trending(languages: list[str] | None = None) -> dict[str, dict]:
    """Trending repos keyed by lowercase owner/name.

    Reads the overall page plus one page per language. Each entry keeps its
    best (lowest) rank and the pages it appeared on.
    """
    pages = [(None, BASE)] + [(lang, f"{BASE}/{language_slug(lang)}") for lang in (languages or [])]
    found: dict[str, dict] = {}
    for lang, url in pages:
        html = fetch_page(url)
        if html is None:
            continue
        entries = parse_trending(html)
        if not entries:
            warn(f"no repos parsed from {url}; GitHub may have changed the page layout")
        for e in entries:
            key = e["repo"].lower()
            page = lang or "all"
            if key in found:
                cur = found[key]
                cur["rank"] = min(cur["rank"], e["rank"])
                cur["pages"].append(page)
            else:
                found[key] = {**e, "pages": [page]}
    return found


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--language", action="append", help="also read this language's page (repeatable)")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args()
    found = fetch_trending(args.language)
    if args.json:
        print_json(list(found.values()))
        return
    for e in sorted(found.values(), key=lambda e: e["rank"]):
        today = "-" if e["stars_today"] is None else f"+{e['stars_today']}"
        print(f"{e['rank']:>3}  {e['repo']:<45} {(e['language'] or '-')[:12]:<12} {today:>7}  {','.join(e['pages'])}")
    print(f"\n{len(found)} repos on GitHub Trending today.")


if __name__ == "__main__":
    main()
