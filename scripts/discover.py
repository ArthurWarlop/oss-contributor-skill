#!/usr/bin/env python3
"""Build a ranked shortlist of open-source repos that welcome contributions.

Usage:
  discover.py [--language python] [--topic cli] [--size small|medium|large]
              [--min-stars 500] [--count 10] [--pool 50] [--json] [--verbose]
              [--no-save]

Searches GitHub through `gh`, then checks each candidate for:
  - activity        commits on the default branch in the last 30 days,
                    maintainer response to recent outside PRs and issues
  - popularity      stars and forks (min_stars from config, default 500)
  - openness        CONTRIBUTING file, open "good first issue" / "help wanted"
                    issues, PRs from outside contributors merged in 90 days
  - ethics          OSI-approved license, code of conduct, no harmful purpose
  - AI policy       repos whose docs forbid or restrict AI contributions are
                    dropped (see ai_policy.py)
Repos touched within revisit_cooldown_days (see log.py) are skipped.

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
    isArchived isFork isDisabled isPrivate isMirror hasIssuesEnabled pushedAt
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

def build_queries(cfg: dict, args) -> list[str]:
    since = (now_utc() - timedelta(days=30)).strftime("%Y-%m-%d")
    stars = f"stars:>={args.min_stars}" if not cfg.get("max_stars") else f"stars:{args.min_stars}..{cfg['max_stars']}"
    base = f"{stars} pushed:>={since} archived:false is:public fork:false mirror:false"
    lo, hi = SIZE_KB.get(args.size, (None, None))
    if lo or hi:
        base += f" size:{lo or 0}..{hi}" if hi else f" size:>={lo}"
    languages = args.language or cfg["languages"] or [None]
    topics = args.topic or cfg["topics"] or [None]
    queries = []
    for lang in languages:
        for topic in topics:
            for label_q in ("good-first-issues:>=1", "help-wanted-issues:>=1"):
                q = f"{base} {label_q}"
                if lang:
                    q += f' language:"{lang}"'
                if topic:
                    q += f" topic:{topic}"
                queries.append(q)
    return queries


def search_candidates(queries: list[str], pool: int) -> list[dict]:
    found: dict[str, dict] = {}
    per_query = max(10, math.ceil(pool / len(queries)))
    for q in queries:
        page = 1
        taken = 0
        while taken < per_query and page <= 3:
            try:
                res = gh_json(["api", "-X", "GET", "search/repositories", "-f", f"q={q}",
                               "-f", "sort=updated", "-f", "order=desc", "-f", "per_page=50",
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
        "osi_license": lic in OSI_LICENSES,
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

def exclusion_reasons(r: dict, cfg: dict, min_stars: int) -> list[str]:
    reasons = []
    if r["archived"]:
        reasons.append("archived")
    if not r["issues_enabled"]:
        reasons.append("issues disabled")
    if r["stars"] < min_stars:
        reasons.append(f"fewer than {min_stars} stars")
    if not r["osi_license"]:
        reasons.append(f"license not OSI-approved ({r['license'] or 'none'})")
    if cfg["require_code_of_conduct"] and not r["code_of_conduct"]:
        reasons.append("no code of conduct")
    if cfg["require_contributing"] and not r["contributing"]:
        reasons.append("no CONTRIBUTING file")
    if r["commits_30d"] < int(cfg["min_commits_30d"]):
        reasons.append(f"only {r['commits_30d']} commits in 30 days")
    if r["help_issues_open"] == 0:
        reasons.append("no open good-first-issue/help-wanted issues")
    if r["ai_policy"]["verdict"] in ("forbids", "restricts"):
        reasons.append(f"AI policy {r['ai_policy']['verdict']} AI contributions")
    if r["harmful_keywords"]:
        reasons.append(f"possibly harmful purpose ({', '.join(r['harmful_keywords'])})")
    resp = r["response"]
    if resp["samples"] >= 5 and (resp["responded_ratio"] or 0) < 0.3:
        reasons.append("maintainers rarely respond to outside PRs/issues")
    if r["outside_prs_merged_90d"] == 0:
        reasons.append("no outside PRs merged in 90 days")
    return reasons


def score(r: dict, min_stars: int) -> float:
    activity = min(1.0, math.log10(r["commits_30d"] + 1) / 2)  # 100 commits -> 1.0
    resp = r["response"]
    if resp["responded_ratio"] is None:
        responsive = 0.5
    else:
        median = resp["median_response_hours"] or 999
        responsive = resp["responded_ratio"] * min(1.0, 48 / max(48.0, median)) ** 0.5
    popularity = (0.7 * min(1.0, max(0.0, math.log10(max(r["stars"], 1) / max(min_stars, 1))) / 2)
                  + 0.3 * min(1.0, math.log10(r["forks"] + 1) / 4))
    openness = (0.2 * r["contributing"]
                + 0.35 * min(1.0, math.log10(r["help_issues_open"] + 1) / 1.5)
                + 0.45 * min(1.0, r["outside_authors_90d"] / 8))
    total = 0.25 * activity + 0.25 * responsive + 0.15 * popularity + 0.35 * openness
    return round(100 * total, 1)


# --------------------------------------------------------------------------- #
# Main
# --------------------------------------------------------------------------- #

def print_table(shortlist: list[dict]) -> None:
    print(f"{'#':>2}  {'score':>5}  {'repo':<40} {'lang':<11} {'stars':>7} {'c30d':>5} "
          f"{'help':>5} {'ext':>4} {'resp':>5}  ai")
    for i, r in enumerate(shortlist, 1):
        resp = r["response"]["responded_ratio"]
        print(f"{i:>2}  {r['score']:>5}  {r['repo'][:40]:<40} {(r['language'] or '-')[:11]:<11} "
              f"{r['stars']:>7} {r['commits_30d']:>5} {r['help_issues_open']:>5} "
              f"{r['outside_authors_90d']:>4} {('-' if resp is None else f'{resp:.0%}'):>5}  "
              f"{r['ai_policy']['verdict']}")
    print("\ncolumns: c30d = commits in 30 days, help = open good-first-issue/help-wanted issues,\n"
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

    queries = build_queries(cfg, args)
    print(f"Searching GitHub ({len(queries)} queries)...", file=sys.stderr)
    raw = search_candidates(queries, pool * 2)

    pre_excluded = {}
    candidates = []
    for it in raw:
        fn = it["full_name"]
        if fn.lower() in excluded_repos or it["owner"]["login"].lower() in excluded_owners:
            pre_excluded[fn] = ["excluded by config or your own repo"]
        elif fn.lower() in cooldown:
            pre_excluded[fn] = [f"visited recently ({cooldown[fn.lower()][:10]})"]
        else:
            candidates.append(fn)
    candidates = candidates[:pool]
    print(f"Inspecting {len(candidates)} candidates...", file=sys.stderr)

    enriched, errors = [], {}
    with ThreadPoolExecutor(max_workers=8) as pool_ex:
        futures = {pool_ex.submit(enrich, fn, cfg): fn for fn in candidates}
        for fut, fn in futures.items():
            try:
                enriched.append(fut.result())
            except Exception as e:  # noqa: BLE001 - report and keep going
                errors[fn] = str(e)[:200]

    kept, excluded = [], dict(pre_excluded)
    for r in enriched:
        reasons = exclusion_reasons(r, cfg, args.min_stars)
        if reasons:
            excluded[r["repo"]] = reasons
        else:
            r["score"] = score(r, args.min_stars)
            kept.append(r)
    kept.sort(key=lambda r: r["score"], reverse=True)
    shortlist = kept[:count]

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
    print(f"\nFound {len(raw)} repos, inspected {len(candidates)}, excluded {len(excluded)}"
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
