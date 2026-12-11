#!/usr/bin/env python3
"""Check the repos you have already contributed to, before looking for new ones.

Usage:
  revisit.py [--json]

Reads the log for repos where a PR or issue was opened and, for each one:
  - the state of every past PR and issue there (open, merged, closed)
  - how many of your PRs are open there right now (any PR of yours, not only
    this skill's)
  - whether it still passes discovery's hard checks (AI policy, license,
    activity, responsiveness...), since a project's rules can change
  - the unclaimed "good first issue" / "help wanted" issues available now
  - whether a clone and notes from earlier visits exist

Verdict per repo:
  ready  worth analysing again: start from its notes and history (SKILL.md step 2)
  wait   you already have max_open_prs_per_repo open PRs there; let maintainers
         review those first
  stop   your last PR there was closed without being merged, or the repo no
         longer passes the checks

discover.py runs this automatically and puts the "ready" repos at the top of
each new shortlist. Read-only.
"""

from __future__ import annotations

import argparse
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import log as runlog  # noqa: E402
from common import GhError, gh_json, graphql, load_config, print_json, require_gh, viewer_login  # noqa: E402

STATE_QUERY = """
query($url: URI!) {
  resource(url: $url) {
    __typename
    ... on PullRequest { number title state merged mergedAt closedAt }
    ... on Issue { number title state stateReason closedAt }
  }
}
"""


def item_state(url: str) -> dict:
    try:
        res = graphql(STATE_QUERY, url=url).get("resource") or {}
    except GhError as e:
        return {"url": url, "state": "unknown", "error": str(e)[:120]}
    kind = "pr" if res.get("__typename") == "PullRequest" else "issue"
    state = (res.get("state") or "unknown").lower()
    if kind == "pr" and res.get("merged"):
        state = "merged"
    return {"url": url, "kind": kind, "number": res.get("number"), "title": res.get("title"), "state": state,
            "closed_at": res.get("closedAt"), "state_reason": (res.get("stateReason") or "").lower() or None}


def open_prs_by(login: str, repo: str) -> int:
    try:
        res = gh_json(["api", "-X", "GET", "search/issues", "-f",
                       f"q=repo:{repo} is:pr is:open author:{login}", "-f", "per_page=1"])
        return int(res.get("total_count", 0))
    except GhError:
        return 0


def decide(reasons: list[str], prs: list[dict], open_now: int, limit: int, available: int) -> tuple[str, str]:
    """(verdict, why) for a repo you contributed to. prs: your past PRs there, oldest first."""
    last_pr = prs[-1] if prs else None
    if reasons:
        return "stop", "; ".join(reasons)
    if last_pr and last_pr["state"] == "closed":
        return "stop", f"your last PR ({last_pr['url']}) was closed without being merged"
    if limit and open_now >= limit:
        return "wait", f"you have {open_now} open PR(s) there awaiting review"
    return "ready", (f"{available} unclaimed help issue(s) available" if available
                     else "no labelled issue open; look for a bug or a docs/test gap")


def check_repo(repo: str, events: list[dict], cfg: dict, login: str) -> dict:
    import discover  # imported here: discover imports this module
    import find_issues

    past = [item_state(e["url"]) for e in events if e.get("url")]
    for p, e in zip(past, [e for e in events if e.get("url")]):
        p["opened"] = e["ts"][:10]
        p["summary"] = e.get("summary", "")
    open_now = open_prs_by(login, repo)

    reasons, enriched = [], None
    try:
        enriched = discover.enrich(repo, cfg)
        reasons = discover.exclusion_reasons(enriched, cfg, int(cfg["min_stars"]))
    except Exception as e:  # noqa: BLE001 - report and keep going
        reasons = [f"could not inspect: {str(e)[:120]}"]

    try:
        issues = find_issues.scan_issues(repo)
        available = issues["available"]
    except Exception:  # noqa: BLE001
        available = []

    prs = [p for p in past if p.get("kind") == "pr"]
    verdict, why = decide(reasons, prs, open_now, int(cfg.get("max_open_prs_per_repo", 1)), len(available))

    clone = Path(cfg["workdir"]).expanduser() / repo.replace("/", "__")
    return {
        "repo": repo,
        "verdict": verdict,
        "why": why,
        "merged": sum(1 for p in prs if p["state"] == "merged"),
        "past": past,
        "open_prs_now": open_now,
        "available_issues": [{k: i[k] for k in ("number", "title", "url")} for i in available[:5]],
        "available_total": len(available),
        "clone": str(clone) if clone.exists() else None,
        "has_notes": bool(runlog.read_notes(repo, cfg)),
        "enriched": enriched,
    }


def revisit_candidates(cfg: dict, login: str | None = None) -> list[dict]:
    """Every contributed repo with its verdict; "ready" first, best first."""
    contribs = runlog.contributions(cfg)
    if not contribs:
        return []
    login = login or viewer_login()
    with ThreadPoolExecutor(max_workers=4) as ex:
        results = list(ex.map(lambda kv: check_repo(kv[0], kv[1], cfg, login), contribs.items()))
    order = {"ready": 0, "wait": 1, "stop": 2}
    results.sort(key=lambda r: (order[r["verdict"]], -r["merged"], -r["available_total"]))
    return results


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args()
    cfg = load_config()
    require_gh()
    results = revisit_candidates(cfg)
    if args.json:
        print_json([{k: v for k, v in r.items() if k != "enriched"} for r in results])
        return
    if not results:
        print("No past contributions in the log yet.")
        return
    for r in results:
        print(f"{r['verdict']:<6} {r['repo']}  ({r['why']})")
        for p in r["past"]:
            print(f"         {p['opened']}  {p.get('kind', '?'):<5} {p['state']:<7} {p['url']}")
        for i in r["available_issues"]:
            print(f"         available: #{i['number']} {i['title'][:70]}")


if __name__ == "__main__":
    main()
