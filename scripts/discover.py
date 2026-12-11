#!/usr/bin/env python3
"""Build a ranked shortlist of open-source repos that welcome contributions.

Usage:
  discover.py [--language python] [--topic cli] [--size small|medium|large]
              [--min-stars 500] [--count 10] [--pool 50] [--no-trending]
              [--json] [--verbose] [--no-save]

Candidates come from GitHub Trending (today, overall and per configured
language; see trending.py) and from GitHub search: active repos with
"good first issue" / "help wanted" issues, other active repos, and new repos
that gained min_stars within 30 days. Each candidate is then checked for:
  - activity        commits on the default branch in the last 30 days,
                    maintainer response to recent outside PRs and issues
  - popularity      stars and forks (min_stars from config, default 500)
  - trending        on GitHub Trending today; otherwise new forks in the last
                    7 and 30 days and how that compares with the repo's usual
                    pace (GitHub no longer exposes when stars were given)
  - openness        open "good first issue" / "help wanted" issues (ranked
                    higher, not required), CONTRIBUTING file, code of conduct
                    (ranked higher, not required), outside PRs merged in 90 days
  - ethics          OSI-approved license (read from the LICENSE file when
                    GitHub cannot classify it), no harmful purpose
  - AI policy       repos whose docs forbid or restrict AI contributions are
                    dropped (see ai_policy.py)
Repos you have already opened a PR or issue in are checked first (see
revisit.py): those still worth working on go to the top of the shortlist, marked
"revisit". Repos analysed without a contribution are skipped for
revisit_cooldown_days (see log.py).

Unless --no-save is given, the shortlist becomes the current run in
<state_dir>/run.json, which `log.py next` walks through.
"""

from __future__ import annotations

import argparse
import json
import math
import re
import statistics
import sys
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import ai_policy  # noqa: E402
import log as runlog  # noqa: E402
import revisit  # noqa: E402
import trending  # noqa: E402
from common import (  # noqa: E402
    GhError, gh_json, graphql, iso, load_config, now_utc, parse_iso, print_json,
    require_gh, viewer_login, warn,
)

# OSI-approved licenses, by the SPDX ids GitHub reports.
OSI_LICENSES = {
    "0BSD", "AFL-3.0", "AGPL-3.0", "AGPL-3.0-only", "AGPL-3.0-or-later", "Apache-2.0",
    "APSL-2.0", "Artistic-2.0", "BlueOak-1.0.0", "BSD-1-Clause", "BSD-2-Clause",
    "BSD-2-Clause-Patent", "BSD-3-Clause", "BSD-3-Clause-Clear", "BSL-1.0", "CDDL-1.0",
    "CECILL-2.1", "ECL-2.0", "EFL-2.0", "EPL-1.0", "EPL-2.0", "EUPL-1.1", "EUPL-1.2",
    "GPL-2.0", "GPL-2.0-only", "GPL-2.0-or-later", "GPL-3.0", "GPL-3.0-only",
    "GPL-3.0-or-later", "ISC", "LGPL-2.1", "LGPL-2.1-only", "LGPL-2.1-or-later",
    "LGPL-3.0", "LGPL-3.0-only", "LGPL-3.0-or-later", "LPPL-1.3c", "MIT", "MIT-0",
    "MPL-2.0", "MS-PL", "MS-RL", "MulanPSL-2.0", "NCSA", "OFL-1.1", "OSL-3.0",
    "PostgreSQL", "UPL-1.0", "Unlicense", "Vim", "Zlib",
}

# When GitHub reports NOASSERTION or OTHER (custom wording, or several licenses
# in one file), the LICENSE text is matched against these. A file that offers
# any OSI license for the main code counts as open source, even if some
# folders (often "ee/") are under other terms.
LICENSE_TEXT_PATTERNS = [
    ("MIT", re.compile(r"\bMIT\b.{0,40}\blicen[cs]e|Permission is hereby granted, free of charge", re.I | re.S)),
    ("Apache-2.0", re.compile(r"Apache License,?\s+Version 2\.0", re.I)),
    ("AGPL-3.0", re.compile(r"GNU Affero General Public License", re.I)),
    ("LGPL", re.compile(r"GNU Lesser General Public License", re.I)),
    ("GPL", re.compile(r"GNU General Public License", re.I)),
    ("MPL-2.0", re.compile(r"Mozilla Public License,?\s+(Version|v\.?)\s*2\.0", re.I)),
    ("BSD", re.compile(r"Redistribution and use in source and binary forms", re.I)),
    ("ISC", re.compile(r"Permission to use, copy, modify,? and(/or)? distribute this software for any purpose", re.I)),
    ("EPL-2.0", re.compile(r"Eclipse Public License\s*(-\s*v|,?\s*Version)\s*2\.0", re.I)),
    ("Unlicense", re.compile(r"This is free and unencumbered software released into the public domain", re.I)),
]
NON_OSI_LICENSE_RE = re.compile(
    r"Elastic License|PolyForm|Business Source License|\bBUSL\b|Commons Clause|Server Side Public License|"
    r"Functional Source License|Sustainable Use License|non-?commercial", re.I)

# Projects whose main purpose is harmful. Matched as whole words against the
# name, description and topics. False positives only drop a candidate.
HARMFUL_KEYWORDS = [
    "malware", "ransomware", "keylogger", "stalkerware", "spyware", "trojan", "botnet",
    "rat", "remote access trojan", "infostealer", "stealer", "token grabber", "cookie grabber",
    "phishing kit", "phishing", "ddos", "stresser", "booter", "doxing", "doxxing", "dox",
    "people search", "osint", "surveillance", "spy", "location tracker", "phone tracker",
    "social media scraper", "instagram scraper", "linkedin scraper", "facebook scraper",
    "tiktok scraper", "twitter scraper", "email scraper", "email harvester", "email extractor",
    "phone number lookup", "deepfake", "nudify", "undress", "aimbot", "wallhack", "game cheat",
    "wallet drainer", "crypto drainer", "drainer", "captcha solver", "captcha bypass",
    "account generator", "spam bot", "spammer", "view bot", "carding", "exploit kit",
    "credential stuffing", "account checker",
]
BOT_SUFFIXES = ("[bot]", "-bot")
MAINTAINER = {"OWNER", "MEMBER", "COLLABORATOR"}
OUTSIDE = {"CONTRIBUTOR", "FIRST_TIME_CONTRIBUTOR", "FIRST_TIMER", "NONE"}
HELP_LABEL_RE = re.compile(r"good[\s_-]*first[\s_-]*issue|help[\s_-]*wanted|first[\s_-]*timers?|"
                           r"beginner|easy[\s_-]*fix|starter|up[\s_-]*for[\s_-]*grabs|contributions?[\s_-]*welcome",
                           re.IGNORECASE)
SIZE_KB = {"small": (None, 20_000), "medium": (20_000, 200_000), "large": (200_000, None)}

BLOB_PATHS = {
    "readme_md": "README.md", "readme_rst": "README.rst",
    "contrib_md": "CONTRIBUTING.md", "contrib_rst": "CONTRIBUTING.rst",
    "contrib_gh": ".github/CONTRIBUTING.md", "contrib_docs": "docs/CONTRIBUTING.md",
    "ai_policy": "AI_POLICY.md", "ai_policy_gh": ".github/AI_POLICY.md",
    "pr_tpl": ".github/PULL_REQUEST_TEMPLATE.md", "pr_tpl_lc": ".github/pull_request_template.md",
}

ACTOR = "author { __typename login }"
REPO_QUERY = """
query($owner: String!, $name: String!, $since: GitTimestamp!, $sample: String!) {
  sample: search(query: $sample, type: ISSUE, first: 60) {
    nodes {
      ... on PullRequest { createdAt mergedAt closedAt authorAssociation %(actor)s
        comments(first: 6) { nodes { createdAt authorAssociation %(actor)s } }
        reviews(first: 6) { nodes { createdAt authorAssociation %(actor)s } } }
      ... on Issue { createdAt closedAt authorAssociation %(actor)s
        comments(first: 6) { nodes { createdAt authorAssociation %(actor)s } } }
    }
  }
  repository(owner: $owner, name: $name) {
    nameWithOwner url description stargazerCount forkCount diskUsage
    isArchived isFork isDisabled isPrivate isMirror hasIssuesEnabled pushedAt createdAt
    recentForks: forks(first: 100, orderBy: {field: CREATED_AT, direction: DESC}) { nodes { createdAt } }
    owner { login }
    primaryLanguage { name }
    repositoryTopics(first: 20) { nodes { topic { name } } }
    licenseInfo { spdxId name }
    codeOfConduct { name }
    defaultBranchRef { target { ... on Commit { history(since: $since) { totalCount } } } }
    labels(first: 100) { nodes { name issues(states: OPEN) { totalCount } } }
    merged: pullRequests(states: MERGED, first: 40, orderBy: {field: UPDATED_AT, direction: DESC}) {
      nodes { mergedAt authorAssociation %(actor)s }
    }
    %(blobs)s
  }
}
""" % {
    "actor": ACTOR,
    "blobs": "\n    ".join(f'{alias}: object(expression: "HEAD:{path}") {{ ... on Blob {{ text }} }}'
                         for alias, path in BLOB_PATHS.items()),
}


# --------------------------------------------------------------------------- #
# Search
# --------------------------------------------------------------------------- #

def build_queries(cfg: dict, args) -> list[tuple[str, str]]:
    """(query, sort) pairs. Repos with beginner-friendly issues get their own
    queries so they are always well represented, but they are not the only
    source: other active repos and new fast-rising repos are searched too."""
    since = (now_utc() - timedelta(days=30)).strftime("%Y-%m-%d")
    stars = f"stars:>={args.min_stars}" if not cfg.get("max_stars") else f"stars:{args.min_stars}..{cfg['max_stars']}"
    flags = "archived:false is:public fork:false mirror:false"
    active = f"{stars} pushed:>={since} {flags}"
    rising = f"{stars} created:>={since} {flags}"  # reached min_stars within 30 days
    lo, hi = SIZE_KB.get(args.size, (None, None))
    size = (f" size:{lo or 0}..{hi}" if hi else f" size:>={lo}") if (lo or hi) else ""
    languages = args.language or cfg["languages"] or [None]
    topics = args.topic or cfg["topics"] or [None]
    queries = []
    for lang in languages:
        for topic in topics:
            extra = size + (f' language:"{lang}"' if lang else "") + (f" topic:{topic}" if topic else "")
            queries += [
                (f"{active} good-first-issues:>=1{extra}", "updated"),
                (f"{active} help-wanted-issues:>=1{extra}", "updated"),
                (f"{active}{extra}", "updated"),
                (f"{rising}{extra}", "stars"),
            ]
    return queries


def search_candidates(queries: list[tuple[str, str]], pool: int) -> list[dict]:
    found: dict[str, dict] = {}
    per_query = max(10, math.ceil(pool / len(queries)))
    for q, sort in queries:
        page = 1
        taken = 0
        while taken < per_query and page <= 3:
            try:
                res = gh_json(["api", "-X", "GET", "search/repositories", "-f", f"q={q}",
                               "-f", f"sort={sort}", "-f", "order=desc", "-f", "per_page=50",
                               "-f", f"page={page}"])
            except GhError as e:
                warn(f"search failed for {q!r}: {e}")
                break
            items = res.get("items", [])
            for it in items:
                if it["full_name"].lower() not in found:
                    found[it["full_name"].lower()] = it
                    taken += 1
                    if taken >= per_query:
                        break
            if len(items) < 50:
                break
            page += 1
    return list(found.values())


# --------------------------------------------------------------------------- #
# Enrichment
# --------------------------------------------------------------------------- #

def is_bot(actor: dict | None) -> bool:
    if not actor:
        return True  # deleted users ("ghost"): ignore
    login = (actor.get("login") or "").lower()
    return actor.get("__typename") == "Bot" or login.endswith(BOT_SUFFIXES)


def first_maintainer_response(item: dict) -> float | None:
    """Hours from creation until a maintainer commented, reviewed, merged or closed."""
    created = parse_iso(item["createdAt"])
    author = (item.get("author") or {}).get("login")
    times = []
    for conn in ("comments", "reviews"):
        for n in (item.get(conn) or {}).get("nodes", []):
            who = (n.get("author") or {}).get("login")
            if who == author or is_bot(n.get("author")):
                continue
            # Some orgs' reviewers show as CONTRIBUTOR (private membership), so a
            # PR review by any other person counts; comments must come from maintainers.
            if n.get("authorAssociation") in MAINTAINER or conn == "reviews":
                times.append(parse_iso(n["createdAt"]))
    for key in ("mergedAt", "closedAt"):
        if item.get(key):
            times.append(parse_iso(item[key]))
    if not times:
        return None
    return max(0.0, (min(times) - created).total_seconds() / 3600)


def responsiveness(items: list[dict]) -> dict:
    """Among PRs/issues opened by outsiders 14-75 days ago, how many got a maintainer
    comment, a review, a merge or a close within 14 days, and how fast."""
    samples, responded, hours = 0, 0, []
    for item in items:
        if not item or item.get("authorAssociation") in MAINTAINER or is_bot(item.get("author")):
            continue
        samples += 1
        h = first_maintainer_response(item)
        if h is not None and h <= 14 * 24:
            responded += 1
            hours.append(h)
    return {
        "samples": samples,
        "responded_ratio": round(responded / samples, 2) if samples else None,
        "median_response_hours": round(statistics.median(hours), 1) if hours else None,
    }


def harmful_matches(text: str, extra: list[str]) -> list[str]:
    hits = []
    for kw in HARMFUL_KEYWORDS + list(extra):
        pattern = r"(?<![a-z0-9])" + re.escape(kw.lower()).replace(r"\ ", r"[\s_-]+") + r"(?![a-z0-9])"
        if re.search(pattern, text.lower()):
            hits.append(kw)
    return hits


_org_contrib_cache: dict[str, str | None] = {}


def community_profile(full_name: str) -> dict:
    try:
        return gh_json(["api", f"repos/{full_name}/community/profile"]) or {}
    except GhError:
        return {}


def fetch_text(api_url: str) -> str | None:
    import base64
    try:
        data = gh_json(["api", api_url.replace("https://api.github.com/", "")])
    except GhError:
        return None
    if isinstance(data, dict) and data.get("encoding") == "base64":
        return base64.b64decode(data["content"]).decode("utf-8", errors="replace")
    return None


MIXED_LICENSE_RE = re.compile(r"director(y|ies)|folder|portions of this software|at your option|"
                              r"dual[- ]licen[cs]e|triple[- ]licen[cs]e|\bor \(ii\)", re.I)


def classify_license_text(text: str) -> tuple[str | None, bool]:
    """(license id, is OSI) for a LICENSE file GitHub could not classify.

    Returns (None, False) when nothing is recognised. A file that names a
    source-available license (Elastic, PolyForm, BUSL, Commons Clause...) only
    counts as OSI if it also offers an OSI license as an alternative or for
    the code outside some folders.
    """
    head = text[:20_000]
    osi = next((name for name, rx in LICENSE_TEXT_PATTERNS if rx.search(head)), None)
    non_osi = NON_OSI_LICENSE_RE.search(head)
    if osi and not non_osi:
        return osi, True
    if osi and non_osi and MIXED_LICENSE_RE.search(head):
        return f"{osi} (some parts under other terms)", True
    if non_osi:
        return non_osi.group(0), False
    return None, False


def license_from_file(full_name: str) -> tuple[str | None, bool]:
    try:
        data = gh_json(["api", f"repos/{full_name}/license"])
    except GhError:
        return None, False
    if not isinstance(data, dict) or data.get("encoding") != "base64":
        return None, False
    import base64
    return classify_license_text(base64.b64decode(data["content"]).decode("utf-8", errors="replace"))


def window_count(times: list, days: int, sample_full: bool) -> tuple[int, bool]:
    """Events in the last `days`, from the most recent event timestamps.

    The API returns at most 100 recent forks. If those 100 all fall inside the
    window, the count is extrapolated from how long they took to arrive, and
    the second value is True.
    """
    now = now_utc()
    in_window = sum(1 for t in times if now - t <= timedelta(days=days))
    if not (sample_full and in_window == len(times)):
        return in_window, False
    span_days = max((now - times[0]).total_seconds() / 86400, 1 / 24)
    return round(len(times) * days / span_days), True


def growth_momentum(fork_times: list[str], total_forks: int, created_at: str | None) -> dict:
    """Week- and month-scale momentum from new forks.

    GitHub no longer exposes when each star was given (the stargazer lists
    come back empty), but fork dates are still public, and new forks rise and
    fall with new stars. Being on today's Trending page is checked separately.
    """
    times = sorted(parse_iso(s) for s in fork_times if s)
    full = len(times) >= 100
    f7, est7 = window_count(times, 7, full)
    f30, est30 = window_count(times, 30, full)
    f7, f30 = min(f7, total_forks), min(f30, total_forks)  # extrapolation can overshoot
    before = total_forks - f30
    return {
        "forks_7d": f7,
        "forks_30d": f30,
        "estimated": est7 or est30,
        # Share by which the fork count grew in 30 days (0.25 = +25%).
        "growth_30d": round(f30 / before, 3) if before > 0 else (1.0 if f30 else 0.0),
        "created": created_at,
    }


def enrich(full_name: str, cfg: dict) -> dict:
    owner, name = full_name.split("/", 1)
    since = iso(now_utc() - timedelta(days=30))
    window = (f"{(now_utc() - timedelta(days=75)):%Y-%m-%d}..{(now_utc() - timedelta(days=14)):%Y-%m-%d}")
    sample_q = f"repo:{owner}/{name} created:{window} sort:created-desc"
    data = graphql(REPO_QUERY, owner=owner, name=name, since=since, sample=sample_q)
    repo = data.get("repository")
    if not repo:
        raise GhError("repository not found")

    texts = {}
    for alias, path in BLOB_PATHS.items():
        blob = repo.get(alias)
        if blob and blob.get("text"):
            texts[path] = blob["text"]

    has_contrib_file = any(p.startswith(("CONTRIBUTING", ".github/CONTRIBUTING", "docs/CONTRIBUTING")) for p in texts)
    has_coc = bool(repo.get("codeOfConduct"))
    if not (has_contrib_file and has_coc):
        # The community profile also sees org-wide defaults from <owner>/.github.
        prof = community_profile(full_name)
        files = prof.get("files") or {}
        if files.get("code_of_conduct") or files.get("code_of_conduct_file"):
            has_coc = True
        if files.get("contributing"):
            has_contrib_file = True
            if not any("CONTRIBUTING" in p for p in texts) and files["contributing"].get("url"):
                t = fetch_text(files["contributing"]["url"])
                if t:
                    texts["CONTRIBUTING (org default)"] = t

    policy = ai_policy.scan_texts(texts, bool(cfg.get("allow_disclosure_only_ai_policies")))

    help_issues = sum(l["issues"]["totalCount"] for l in repo["labels"]["nodes"] if HELP_LABEL_RE.search(l["name"]))
    help_labels = [l["name"] for l in repo["labels"]["nodes"]
                   if HELP_LABEL_RE.search(l["name"]) and l["issues"]["totalCount"]]

    cutoff90 = now_utc() - timedelta(days=90)
    outside_merged = [p for p in repo["merged"]["nodes"]
                      if p.get("mergedAt") and parse_iso(p["mergedAt"]) >= cutoff90
                      and p.get("authorAssociation") in OUTSIDE and not is_bot(p.get("author"))]
    outside_authors = {(p.get("author") or {}).get("login") for p in outside_merged}

    history = ((repo.get("defaultBranchRef") or {}).get("target") or {}).get("history") or {}
    topics = [n["topic"]["name"] for n in repo["repositoryTopics"]["nodes"]]
    lic = (repo.get("licenseInfo") or {}).get("spdxId")
    osi = lic in OSI_LICENSES
    license_source = "github"
    if lic in ("NOASSERTION", "OTHER"):
        detected, detected_osi = license_from_file(full_name)
        if detected:
            lic, osi, license_source = detected, detected_osi, "license file"

    return {
        "repo": repo["nameWithOwner"],
        "url": repo["url"],
        "description": (repo.get("description") or "")[:200],
        "language": (repo.get("primaryLanguage") or {}).get("name"),
        "topics": topics,
        "stars": repo["stargazerCount"],
        "forks": repo["forkCount"],
        "size_kb": repo["diskUsage"],
        "license": lic,
        "osi_license": osi,
        "license_source": license_source,
        "momentum": growth_momentum([n.get("createdAt") for n in (repo.get("recentForks") or {}).get("nodes", [])],
                                    repo["forkCount"], repo.get("createdAt")),
        "trending_today": None,  # filled in by main() for repos on the Trending page
        "code_of_conduct": has_coc,
        "contributing": has_contrib_file,
        "issues_enabled": repo["hasIssuesEnabled"],
        "archived": repo["isArchived"] or repo["isDisabled"],
        "commits_30d": history.get("totalCount", 0),
        "help_issues_open": help_issues,
        "help_labels": help_labels,
        "outside_prs_merged_90d": len(outside_merged),
        "outside_authors_90d": len(outside_authors),
        "response": responsiveness((data.get("sample") or {}).get("nodes", [])),
        "ai_policy": {"verdict": policy["verdict"], "findings": policy["findings"][:5],
                      "files_scanned": policy["files_scanned"]},
        "harmful_keywords": harmful_matches(
            " ".join([repo["nameWithOwner"].replace("/", " "), repo.get("description") or "", " ".join(topics)]),
            cfg["extra_blocklist_keywords"]),
    }


# --------------------------------------------------------------------------- #
# Filtering and scoring
# --------------------------------------------------------------------------- #

def exclusion_reasons(r: dict, cfg: dict, min_stars: int, filters: dict | None = None) -> list[str]:
    """Hard filters. Beginner-friendly issues and a code of conduct are not
    required: they raise the score instead (see score())."""
    reasons = []
    if r["archived"]:
        reasons.append("archived")
    if not r["issues_enabled"]:
        reasons.append("issues disabled")
    if r["stars"] < min_stars:
        reasons.append(f"fewer than {min_stars} stars")
    if cfg.get("max_stars") and r["stars"] > int(cfg["max_stars"]):
        reasons.append(f"more than {cfg['max_stars']} stars")
    if not r["osi_license"]:
        reasons.append(f"license not OSI-approved ({r['license'] or 'none'})")
    if cfg.get("require_code_of_conduct") and not r["code_of_conduct"]:
        reasons.append("no code of conduct")
    if cfg.get("require_contributing") and not r["contributing"]:
        reasons.append("no CONTRIBUTING file")
    if r["commits_30d"] < int(cfg["min_commits_30d"]):
        reasons.append(f"only {r['commits_30d']} commits in 30 days")
    if r["ai_policy"]["verdict"] in ("forbids", "restricts"):
        reasons.append(f"AI policy {r['ai_policy']['verdict']} AI contributions")
    if r["harmful_keywords"]:
        reasons.append(f"possibly harmful purpose ({', '.join(r['harmful_keywords'])})")
    resp = r["response"]
    if resp["samples"] >= 5 and (resp["responded_ratio"] or 0) < 0.3:
        reasons.append("maintainers rarely respond to outside PRs/issues")
    if r["outside_prs_merged_90d"] == 0:
        reasons.append("no outside PRs merged in 90 days")
    # Search applies these filters itself; Trending repos are checked here.
    f = filters or {}
    langs = {l.lower() for l in f.get("languages") or []}
    if langs and (r.get("language") or "").lower() not in langs:
        reasons.append(f"language {r.get('language') or 'unknown'} not in your filter")
    topics = {t.lower() for t in f.get("topics") or []}
    if topics and not topics & {t.lower() for t in r.get("topics") or []}:
        reasons.append("none of your topics")
    lo, hi = SIZE_KB.get(f.get("size") or "any", (None, None))
    if (lo and r["size_kb"] < lo) or (hi and r["size_kb"] > hi):
        reasons.append(f"size outside {f['size']}")
    return reasons


def trending_score(r: dict) -> float:
    """0..1. Full marks for being on GitHub Trending today; otherwise from new
    forks: how many this week, and how fast the repo grew this month relative
    to its size (so a big, steady project does not look like it is trending)."""
    if r.get("trending_today"):
        return 1.0
    m = r.get("momentum") or {}
    absolute = min(1.0, math.log10((m.get("forks_7d") or 0) + 1) / 2)  # 100 forks/week -> 1.0
    growth = m.get("growth_30d") or 0.0
    relative = min(1.0, growth / 0.10)  # forks up 10% in 30 days -> 1.0
    return 0.5 * absolute + 0.5 * relative


def beginner_score(help_issues: int) -> float:
    """0 with no labelled issues, 0.5 with one, 1.0 from about 20."""
    if help_issues <= 0:
        return 0.0
    return 0.5 + 0.5 * min(1.0, math.log10(help_issues) / 1.3)


SCORE_WEIGHTS = {"activity": 20, "responsiveness": 20, "openness": 20,
                 "beginner_issues": 15, "trending": 15, "popularity": 10}


def score_parts(r: dict, min_stars: int) -> dict[str, float]:
    activity = min(1.0, math.log10(r["commits_30d"] + 1) / 2)  # 100 commits -> 1.0
    resp = r["response"]
    if resp["responded_ratio"] is None:
        responsive = 0.5
    else:
        median = resp["median_response_hours"] or 999
        responsive = resp["responded_ratio"] * min(1.0, 48 / max(48.0, median)) ** 0.5
    popularity = (0.7 * min(1.0, max(0.0, math.log10(max(r["stars"], 1) / max(min_stars, 1))) / 2)
                  + 0.3 * min(1.0, math.log10(r["forks"] + 1) / 4))
    openness = (0.25 * r["contributing"] + 0.15 * r["code_of_conduct"]
                + 0.6 * min(1.0, r["outside_authors_90d"] / 8))
    return {"activity": activity, "responsiveness": responsive, "openness": openness,
            "beginner_issues": beginner_score(r["help_issues_open"]), "trending": trending_score(r),
            "popularity": popularity}


def score(r: dict, min_stars: int) -> float:
    """0..100, the weighted sum of score_parts() using SCORE_WEIGHTS."""
    parts = score_parts(r, min_stars)
    return round(sum(SCORE_WEIGHTS[k] * v for k, v in parts.items()), 1)


# --------------------------------------------------------------------------- #
# Main
# --------------------------------------------------------------------------- #

def trend_label(r: dict) -> str:
    t = r.get("trending_today")
    if t:
        return f"#{t['rank']}"
    growth = (r.get("momentum") or {}).get("growth_30d")
    return "-" if not growth else f"+{growth:.0%}"


def print_table(shortlist: list[dict]) -> None:
    print(f"{'#':>2}  {'score':>5}  {'repo':<40} {'lang':<11} {'stars':>7} {'trend':>6} {'c30d':>5} "
          f"{'help':>5} {'ext':>4} {'resp':>5}  ai")
    for i, r in enumerate(shortlist, 1):
        resp = r["response"]["responded_ratio"]
        name = ("↻ " if r.get("revisit") else "") + r["repo"]
        print(f"{i:>2}  {r['score']:>5}  {name[:40]:<40} {(r['language'] or '-')[:11]:<11} "
              f"{r['stars']:>7} {trend_label(r):>6} {r['commits_30d']:>5} {r['help_issues_open']:>5} "
              f"{r['outside_authors_90d']:>4} {('-' if resp is None else f'{resp:.0%}'):>5}  "
              f"{r['ai_policy']['verdict']}")
    print("\n↻ = a repo you have contributed to before, checked first (see revisit.py)")
    print("columns: trend = #rank on GitHub Trending today, else how much the fork count\n"
          "grew in the last 30 days (+5% = 5% more forks than a month ago),\n"
          "c30d = commits in 30 days, help = open good-first-issue/help-wanted issues,\n"
          "ext = outside contributors merged in 90 days, resp = share of outside PRs/issues a\n"
          "maintainer answered within 14 days, ai = AI-policy scan (mentions = read it yourself)")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--language", action="append", help="repeatable; overrides config languages")
    ap.add_argument("--topic", action="append", help="repeatable; overrides config topics")
    ap.add_argument("--size", choices=["any", "small", "medium", "large"])
    ap.add_argument("--min-stars", type=int)
    ap.add_argument("--count", type=int, help="shortlist size (default from config: 10)")
    ap.add_argument("--pool", type=int, help="candidates to inspect (default from config: 50)")
    ap.add_argument("--json", action="store_true", help="print the full JSON instead of a table")
    ap.add_argument("--verbose", action="store_true", help="list every excluded repo and why")
    ap.add_argument("--no-save", action="store_true", help="do not start a new run")
    ap.add_argument("--no-trending", action="store_true", help="do not read GitHub Trending this time")
    args = ap.parse_args()

    cfg = load_config()
    args.size = args.size or cfg["project_size"] or "any"
    args.min_stars = args.min_stars or int(cfg["min_stars"])
    count = args.count or int(cfg["shortlist_size"])
    pool = args.pool or int(cfg["candidate_pool"])

    require_gh()
    me = viewer_login().lower()
    cooldown = runlog.recent_repos(int(cfg["revisit_cooldown_days"]), cfg)
    excluded_repos = {r.lower() for r in cfg["exclude_repos"]}
    excluded_owners = {o.lower() for o in cfg["exclude_owners"]} | {me}

    languages = args.language or cfg["languages"]
    trend: dict[str, dict] = {}
    if cfg.get("include_trending", True) and not args.no_trending:
        print("Reading GitHub Trending...", file=sys.stderr)
        trend = trending.fetch_trending(languages)

    queries = build_queries(cfg, args)
    print(f"Searching GitHub ({len(queries)} queries)...", file=sys.stderr)
    raw = search_candidates(queries, pool * 2)

    # Repos you already contributed to are checked first (revisit.py); they
    # never come back through search as if they were new.
    revisits: list[dict] = []
    if cfg.get("revisit_first", True) and runlog.contributions(cfg):
        print("Checking repos you have contributed to...", file=sys.stderr)
        revisits = revisit.revisit_candidates(cfg, me)
    contributed = {r["repo"].lower() for r in revisits}

    def skip_reason(full_name: str) -> str | None:
        if full_name.lower() in contributed:
            return "already contributed: see the revisit list"
        if full_name.lower() in excluded_repos or full_name.split("/")[0].lower() in excluded_owners:
            return "excluded by config or your own repo"
        if full_name.lower() in cooldown:
            return f"visited recently ({cooldown[full_name.lower()][:10]})"
        return None

    pre_excluded: dict[str, list[str]] = {}
    trend_candidates, search_candidates_ = [], []
    for fn in [t["repo"] for t in trend.values()] + [it["full_name"] for it in raw]:
        if fn in pre_excluded or fn in trend_candidates or fn in search_candidates_:
            continue
        reason = skip_reason(fn)
        if reason:
            pre_excluded[fn] = [reason]
        elif fn.lower() in trend:
            trend_candidates.append(fn)
        else:
            search_candidates_.append(fn)
    # Every Trending repo is inspected; search results fill the pool.
    candidates = trend_candidates + search_candidates_[:pool]
    print(f"Inspecting {len(candidates)} candidates ({len(trend_candidates)} from Trending)...", file=sys.stderr)

    enriched, errors = [], {}
    with ThreadPoolExecutor(max_workers=8) as pool_ex:
        futures = {pool_ex.submit(enrich, fn, cfg): fn for fn in candidates}
        for fut, fn in futures.items():
            try:
                enriched.append(fut.result())
            except Exception as e:  # noqa: BLE001 - report and keep going
                errors[fn] = str(e)[:200]
    # Very large repos sometimes time out (HTTP 502) under parallel load; one
    # more try each, one at a time, usually gets them.
    for fn in list(errors):
        try:
            enriched.append(enrich(fn, cfg))
            del errors[fn]
        except Exception as e:  # noqa: BLE001
            errors[fn] = str(e)[:200]

    filters = {"languages": languages, "topics": args.topic or cfg["topics"], "size": args.size}
    kept, excluded = [], dict(pre_excluded)
    for r in enriched:
        t = trend.get(r["repo"].lower())
        if t:
            r["trending_today"] = {"rank": t["rank"], "stars_today": t["stars_today"], "pages": t["pages"]}
        reasons = exclusion_reasons(r, cfg, args.min_stars, filters)
        if reasons:
            excluded[r["repo"]] = reasons
        else:
            r["score_parts"] = {k: round(v, 2) for k, v in score_parts(r, args.min_stars).items()}
            r["score"] = score(r, args.min_stars)
            kept.append(r)
    kept.sort(key=lambda r: r["score"], reverse=True)

    first = []
    for v in revisits:
        r = v["enriched"]
        if v["verdict"] != "ready" or not r:
            continue
        reasons = exclusion_reasons(r, cfg, args.min_stars, filters)
        if reasons:  # e.g. outside the language filter of this run
            continue
        r["score_parts"] = {k: round(val, 2) for k, val in score_parts(r, args.min_stars).items()}
        r["score"] = score(r, args.min_stars)
        r["revisit"] = {k: v[k] for k in ("why", "merged", "past", "open_prs_now", "available_issues",
                                          "available_total", "clone", "has_notes")}
        first.append(r)
    shortlist = (first + kept)[:count]

    if not args.no_save and shortlist:
        run = {
            "run_id": now_utc().strftime("%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:6],
            "created": iso(now_utc()),
            "filters": {"languages": args.language or cfg["languages"], "topics": args.topic or cfg["topics"],
                        "size": args.size, "min_stars": args.min_stars},
            "shortlist": shortlist,
        }
        runlog.write_run(run, cfg)
        print(f"Saved run {run['run_id']} to {runlog.run_path(cfg)}", file=sys.stderr)

    if args.json:
        print_json({"shortlist": shortlist, "excluded": excluded if args.verbose else len(excluded),
                    "errors": errors})
        return

    held = [v for v in revisits if v["verdict"] != "ready"]
    if held and not args.json:
        print("Repos you contributed to that are not in this shortlist:")
        for v in held:
            print(f"  {v['verdict']:<5} {v['repo']}: {v['why']}")
        print()
    if not shortlist:
        print("No repository passed every check. Try other languages/topics, a lower min_stars, "
              "or a larger --pool.")
    else:
        print_table(shortlist)
    summary: dict[str, int] = {}
    for reasons in excluded.values():
        for reason in reasons:
            key = re.sub(r"\(.*?\)|\d+", "N", reason).strip()
            summary[key] = summary.get(key, 0) + 1
    print(f"\nFound {len(raw)} repos by search and {len(trend)} on Trending, inspected {len(candidates)},"
          f" excluded {len(excluded)}"
          f" (including {len(pre_excluded)} skipped before inspection). Most common reasons:")
    for reason, n in sorted(summary.items(), key=lambda kv: -kv[1])[:8]:
        print(f"  {n:>3}  {reason}")
    if args.verbose:
        for fn, reasons in excluded.items():
            print(f"  - {fn}: {'; '.join(reasons)}")
    if errors:
        print(f"\n{len(errors)} repos could not be inspected: {', '.join(list(errors)[:5])}")


if __name__ == "__main__":
    main()
