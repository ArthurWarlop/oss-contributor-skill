#!/usr/bin/env python3
"""Check that nobody is already working on an improvement before building it.

Usage:
  check_duplicates.py --repo owner/name --query "keywords" [--query "other words"]
                      [--issue 123] [--files src/a.py --files src/b.py]
                      [--claim-days 30]

Looks for:
  - open PRs and issues matching each --query (GitHub search)
  - for --issue: assignees, linked or cross-referenced open PRs, recent
    comments claiming the issue ("I'd like to work on this"), and labels that
    say the issue is not ready (needs discussion, blocked, wontfix...)
  - open PRs that mention the issue number or touch the same --files

Prints JSON with a verdict:
  conflict  someone already covers or has claimed this -> pick something else
  review    possible overlap; read the listed items and decide
  clear     nothing found
Exit code: 0 for clear/review, 6 for conflict.
Read-only: it never comments, assigns or reacts.
"""

from __future__ import annotations

import argparse
import re
import sys
from datetime import timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import GhError, gh_json, graphql, now_utc, parse_iso, print_json, require_gh, split_repo  # noqa: E402

CLAIM_RE = re.compile(
    r"\b(?:(?:i'?d|i would|i'?m going to|i am going to|i want to|i'?ll|i will|let me|can i|could i|may i)"
    r"\s+(?:like to\s+|love to\s+|try to\s+)?(?:work|take|tackle|pick|handle|fix|grab|look into|give it a)\b|"
    r"assign\s+(?:this|it)?\s*(?:to\s+)?me\b|working on (?:this|it)\b|i'?m on it\b|i(?:'ve| have) started\b|"
    r"taking this\b|i(?:'ve| have) (?:opened|submitted|created) a (?:pr|pull request)\b)",
    re.IGNORECASE,
)
NOT_READY_LABEL_RE = re.compile(
    r"needs?[\s:_-]*(?:discussion|design|decision|triage|investigation|repro|reproduction|info|feedback|rfc)|"
    r"\bdiscussion\b|breaking|"
    r"blocked|on[\s_-]*hold|wont[\s_-]*fix|won't fix|not[\s_-]*planned|duplicate|invalid|stale|"
    r"question|proposal|rfc|maintainers? only|internal|core[\s_-]*team",
    re.IGNORECASE,
)

ISSUE_QUERY = """
query($owner: String!, $name: String!, $number: Int!) {
  repository(owner: $owner, name: $name) {
    issue(number: $number) {
      number title url state createdAt
      author { login }
      assignees(first: 10) { nodes { login } }
      labels(first: 30) { nodes { name } }
      comments(last: 40) { nodes { createdAt authorAssociation author { login } body } }
      closedByPullRequestsReferences(first: 10, includeClosedPrs: false) {
        nodes { number title url state isDraft author { login } }
      }
      timelineItems(last: 100, itemTypes: [CROSS_REFERENCED_EVENT, CONNECTED_EVENT]) {
        nodes {
          __typename
          ... on CrossReferencedEvent { createdAt source { __typename
            ... on PullRequest { number title url state isDraft author { login } } } }
          ... on ConnectedEvent { createdAt subject { __typename
            ... on PullRequest { number title url state isDraft author { login } } } }
        }
      }
    }
  }
}
"""

OPEN_PRS_QUERY = """
query($owner: String!, $name: String!) {
  repository(owner: $owner, name: $name) {
    pullRequests(states: OPEN, first: 60, orderBy: {field: UPDATED_AT, direction: DESC}) {
      nodes { number title url isDraft updatedAt author { login } body
        files(first: 100) { nodes { path } } }
    }
  }
}
"""


def search(kind: str, repo: str, query: str) -> list[dict]:
    try:
        return gh_json(["search", kind, query, "--repo", repo, "--state", "open", "--limit", "15",
                        "--json", "number,title,url,updatedAt,author"]) or []
    except GhError as e:
        print(f"warning: search {kind} failed: {e}", file=sys.stderr)
        return []


def check_issue(owner: str, name: str, number: int, claim_days: int) -> tuple[dict, list[str], list[str]]:
    data = graphql(ISSUE_QUERY, owner=owner, name=name, number=number)
    issue = (data.get("repository") or {}).get("issue")
    if not issue:
        return {"number": number, "found": False}, [f"issue #{number} not found (it may be a PR)"], []
    conflicts, warnings = [], []
    if issue["state"] != "OPEN":
        conflicts.append(f"issue #{number} is {issue['state'].lower()}")
    assignees = [a["login"] for a in issue["assignees"]["nodes"]]
    if assignees:
        conflicts.append(f"assigned to {', '.join(assignees)}")
    labels = [l["name"] for l in issue["labels"]["nodes"]]
    bad = [l for l in labels if NOT_READY_LABEL_RE.search(l)]
    if bad:
        warnings.append(f"labels suggest it is not ready for outside work: {', '.join(bad)}")

    linked = {}
    for pr in issue["closedByPullRequestsReferences"]["nodes"]:
        linked[pr["number"]] = pr
    for ev in issue["timelineItems"]["nodes"]:
        src = ev.get("source") or ev.get("subject") or {}
        if src.get("__typename") == "PullRequest" and src.get("state") == "OPEN":
            linked[src["number"]] = src
    if linked:
        conflicts.append("open PR(s) already linked: " + ", ".join(f"#{n}" for n in sorted(linked)))

    cutoff = now_utc() - timedelta(days=claim_days)
    claims = []
    for c in issue["comments"]["nodes"]:
        if parse_iso(c["createdAt"]) < cutoff:
            continue
        m = CLAIM_RE.search(c.get("body") or "")
        if m:
            claims.append({"by": (c.get("author") or {}).get("login"), "at": c["createdAt"][:10],
                           "text": (c["body"] or "")[max(0, m.start() - 60): m.end() + 80].replace("\n", " ")})
    if claims:
        conflicts.append(f"claimed in comments within {claim_days} days by "
                         + ", ".join(sorted({c['by'] or '?' for c in claims})))
    old_claims = [c for c in issue["comments"]["nodes"]
                  if parse_iso(c["createdAt"]) < cutoff and CLAIM_RE.search(c.get("body") or "")]
    if old_claims:
        warnings.append(f"{len(old_claims)} older claim comment(s); the claimant may still be working on it")

    maintainer_comments = [c for c in issue["comments"]["nodes"]
                           if c.get("authorAssociation") in ("OWNER", "MEMBER", "COLLABORATOR")]
    info = {
        "number": number, "found": True, "title": issue["title"], "url": issue["url"],
        "state": issue["state"], "created": issue["createdAt"][:10], "assignees": assignees,
        "labels": labels, "linked_open_prs": list(linked.values()), "recent_claims": claims,
        "comment_count": len(issue["comments"]["nodes"]),
        "latest_maintainer_comment": (maintainer_comments[-1]["body"][:600] if maintainer_comments else None),
    }
    return info, conflicts, warnings


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--repo", required=True)
    ap.add_argument("--query", action="append", default=[], help="keywords; repeatable")
    ap.add_argument("--issue", type=int)
    ap.add_argument("--files", action="append", default=[], help="paths you plan to change; repeatable")
    ap.add_argument("--claim-days", type=int, default=30)
    args = ap.parse_args()
    if not (args.query or args.issue or args.files):
        ap.error("give at least one of --query, --issue or --files")

    require_gh()
    owner, name = split_repo(args.repo)
    conflicts: list[str] = []
    warnings: list[str] = []
    out: dict = {"repo": args.repo}

    matches_prs, matches_issues = {}, {}
    for q in args.query:
        for pr in search("prs", args.repo, q):
            matches_prs[pr["number"]] = pr
        for iss in search("issues", args.repo, q):
            if iss["number"] != args.issue:
                matches_issues[iss["number"]] = iss
    if matches_prs:
        warnings.append(f"{len(matches_prs)} open PR(s) match the keywords: read their titles")
    if matches_issues:
        warnings.append(f"{len(matches_issues)} other open issue(s) match the keywords: read their titles")
    out["keyword_matches"] = {"prs": list(matches_prs.values()), "issues": list(matches_issues.values())}

    if args.issue:
        info, c, w = check_issue(owner, name, args.issue, args.claim_days)
        out["issue"] = info
        conflicts += c
        warnings += w

    # Open PRs that reference the issue or touch the same files.
    if args.issue or args.files:
        prs = (graphql(OPEN_PRS_QUERY, owner=owner, name=name).get("repository") or {}) \
            .get("pullRequests", {}).get("nodes", [])
        ref_re = re.compile(rf"(?:#|/issues/){args.issue}\b") if args.issue else None
        referencing, overlapping = [], []
        wanted = {f.strip("./") for f in args.files}
        for pr in prs:
            brief = {"number": pr["number"], "title": pr["title"], "url": pr["url"],
                     "author": (pr.get("author") or {}).get("login"), "draft": pr["isDraft"],
                     "updated": pr["updatedAt"][:10]}
            if ref_re and (ref_re.search(pr.get("body") or "") or ref_re.search(pr["title"])):
                referencing.append(brief)
            paths = {n["path"] for n in pr["files"]["nodes"]}
            shared = sorted(paths & wanted)
            if shared:
                overlapping.append({**brief, "shared_files": shared})
        if referencing:
            conflicts.append("open PR(s) mention the issue: " + ", ".join(f"#{p['number']}" for p in referencing))
        if overlapping:
            warnings.append("open PR(s) touch the same files: " + ", ".join(f"#{p['number']}" for p in overlapping))
        out["referencing_prs"] = referencing
        out["overlapping_prs"] = overlapping

    out["verdict"] = "conflict" if conflicts else ("review" if warnings else "clear")
    out["conflicts"] = conflicts
    out["warnings"] = warnings
    print_json(out)
    sys.exit(6 if conflicts else 0)


if __name__ == "__main__":
    main()
