#!/usr/bin/env python3
"""List open "good first issue" / "help wanted" issues nobody has claimed yet.

Usage:
  find_issues.py --repo owner/name [--limit 15] [--claim-days 30] [--all]

An issue is listed as available when it is open, unassigned, has no open PR
linked or cross-referencing it, carries no "not ready" label (needs discussion,
blocked, wontfix...), and has no comment claiming it in the last claim-days.
--all also prints the unavailable ones, with the reason.

Read-only. Prints JSON sorted with the most promising issues first: recent
maintainer activity, a maintainer comment that gives direction, few comments.
"""

from __future__ import annotations

import argparse
import sys
from datetime import timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from check_duplicates import CLAIM_RE, NOT_READY_LABEL_RE  # noqa: E402
from common import graphql, now_utc, parse_iso, print_json, require_gh, split_repo  # noqa: E402
from discover import HELP_LABEL_RE  # noqa: E402

LABELS_QUERY = """
query($owner: String!, $name: String!) {
  repository(owner: $owner, name: $name) {
    labels(first: 100) { nodes { name issues(states: OPEN) { totalCount } } }
  }
}
"""

ISSUES_QUERY = """
query($owner: String!, $name: String!, $labels: [String!]) {
  repository(owner: $owner, name: $name) {
    issues(states: OPEN, labels: $labels, first: 60, orderBy: {field: UPDATED_AT, direction: DESC}) {
      nodes {
        number title url createdAt updatedAt
        author { login }
        assignees(first: 5) { nodes { login } }
        labels(first: 20) { nodes { name } }
        comments(last: 25) { totalCount nodes { createdAt authorAssociation author { login } body } }
        timelineItems(last: 50, itemTypes: [CROSS_REFERENCED_EVENT, CONNECTED_EVENT]) {
          nodes {
            ... on CrossReferencedEvent { source { ... on PullRequest { number state } } }
            ... on ConnectedEvent { subject { ... on PullRequest { number state } } }
          }
        }
      }
    }
  }
}
"""


def scan_issues(repo: str, claim_days: int = 30) -> dict:
    """Labels, available and unavailable help issues for owner/name."""
    owner, name = split_repo(repo)
    labels = [l["name"] for l in graphql(LABELS_QUERY, owner=owner, name=name)["repository"]["labels"]["nodes"]
              if HELP_LABEL_RE.search(l["name"]) and l["issues"]["totalCount"]]
    if not labels:
        return {"repo": repo, "labels": [], "available": [], "unavailable": []}

    issues: dict[int, dict] = {}
    # The labels filter is an OR within one query; query each label so a big label doesn't hide others.
    for label in labels:
        nodes = graphql(ISSUES_QUERY, owner=owner, name=name, labels=label)["repository"]["issues"]["nodes"]
        for n in nodes:
            issues[n["number"]] = n

    now = now_utc()
    cutoff = now - timedelta(days=claim_days)
    available, unavailable = [], []
    for it in issues.values():
        reasons = []
        assignees = [a["login"] for a in it["assignees"]["nodes"]]
        if assignees:
            reasons.append(f"assigned to {', '.join(assignees)}")
        open_prs = set()
        for ev in it["timelineItems"]["nodes"]:
            src = ev.get("source") or ev.get("subject") or {}
            if src.get("state") == "OPEN":
                open_prs.add(src["number"])
        if open_prs:
            reasons.append("open PR " + ", ".join(f"#{n}" for n in sorted(open_prs)))
        bad = [l["name"] for l in it["labels"]["nodes"] if NOT_READY_LABEL_RE.search(l["name"])]
        if bad:
            reasons.append(f"label {', '.join(bad)}")
        comments = it["comments"]["nodes"]
        claimers = {(c.get("author") or {}).get("login") for c in comments
                    if parse_iso(c["createdAt"]) >= cutoff and CLAIM_RE.search(c.get("body") or "")}
        if claimers:
            reasons.append(f"claimed by {', '.join(sorted(filter(None, claimers)) or ['?'])}")

        maint = [c for c in comments if c.get("authorAssociation") in ("OWNER", "MEMBER", "COLLABORATOR")]
        age_days = (now - parse_iso(it["createdAt"])).days
        updated_days = (now - parse_iso(it["updatedAt"])).days
        entry = {
            "number": it["number"], "title": it["title"], "url": it["url"],
            "labels": [l["name"] for l in it["labels"]["nodes"]],
            "age_days": age_days, "updated_days_ago": updated_days,
            "comments": it["comments"]["totalCount"],
            "maintainer_comment": (maint[-1]["body"][:300].replace("\r", "") if maint else None),
        }
        if reasons:
            entry["unavailable_because"] = reasons
            unavailable.append(entry)
        else:
            # Prefer issues with maintainer guidance, recent activity, and little back-and-forth.
            entry["rank"] = round((2 if maint else 0) + max(0, 2 - updated_days / 90)
                                  - min(2, entry["comments"] / 10) - (1 if age_days > 730 else 0), 2)
            available.append(entry)
    available.sort(key=lambda e: e["rank"], reverse=True)
    return {"repo": repo, "labels": labels, "available": available, "unavailable": unavailable}


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--repo", required=True)
    ap.add_argument("--limit", type=int, default=15)
    ap.add_argument("--claim-days", type=int, default=30)
    ap.add_argument("--all", action="store_true")
    args = ap.parse_args()
    require_gh()
    res = scan_issues(args.repo, args.claim_days)
    out = {"repo": args.repo, "labels": res["labels"], "available": res["available"][:args.limit],
           "available_total": len(res["available"]), "unavailable_total": len(res["unavailable"])}
    if args.all:
        out["unavailable"] = res["unavailable"]
    print_json(out)


if __name__ == "__main__":
    main()
