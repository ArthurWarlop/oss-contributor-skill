#!/usr/bin/env python3
"""Local log of runs, repos analysed, findings and submissions.

State lives in the state_dir from the config (default ~/.oss-contributor):
  log.jsonl   one JSON event per line, append-only
  run.json    the current run: its id and the shortlist from discover.py

Commands:
  log.py add --repo o/n --event EVENT --summary "..." [--url URL]
  log.py next                       next shortlisted repo not yet finished in this run
  log.py can-submit --repo o/n --kind pr|issue
                                    exit 0 if allowed, 4 if a limit is reached
  log.py recent [--days N]          repos in the revisit cooldown (see below)
  log.py status                     today's submissions and the current run's progress
  log.py history [--repo o/n] [--limit N]
  log.py contributions              repos you have opened PRs or issues in, with links
  log.py note --repo o/n --text "..."
                                    append to the repo's notes file (setup, what was
                                    done, ideas for next time)
  log.py notes --repo o/n           print the repo's notes

Notes live in <state_dir>/notes/<owner>__<name>.md, one file per repo, so a
later visit can pick up where the last one stopped.

Cooldown: a repo analysed without a contribution (skipped or declined) is not
shortlisted again for revisit_cooldown_days. A repo you have contributed to is
never in cooldown: revisit.py checks it at the start of every discovery.

Events:
  started       analysis of a repo began
  finding       a candidate improvement was identified (summary says what)
  skipped       nothing worth doing, or the repo was ruled out (summary says why)
  drafted       change ready and shown to the user for approval
  revised       the user asked for changes and they were made
  declined      the user chose to skip it
  pr_opened     a pull request was opened (url required)
  issue_opened  an issue was opened (url required)
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import die, iso, load_config, now_utc, parse_iso, print_json, state_dir  # noqa: E402

EVENTS = ["started", "finding", "skipped", "drafted", "revised", "declined", "pr_opened", "issue_opened"]
TERMINAL = {"skipped", "declined", "pr_opened", "issue_opened"}
CONTRIBUTED = {"pr_opened", "issue_opened"}


def log_path(cfg=None) -> Path:
    return state_dir(cfg) / "log.jsonl"


def run_path(cfg=None) -> Path:
    return state_dir(cfg) / "run.json"


def read_events(cfg=None) -> list[dict]:
    p = log_path(cfg)
    if not p.exists():
        return []
    events = []
    for line in p.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line:
            try:
                events.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    return events


def read_run(cfg=None) -> dict | None:
    p = run_path(cfg)
    if not p.exists():
        return None
    return json.loads(p.read_text(encoding="utf-8"))


def write_run(run: dict, cfg=None) -> None:
    run_path(cfg).write_text(json.dumps(run, indent=2, ensure_ascii=False), encoding="utf-8")


def append_event(repo: str, event: str, summary: str = "", url: str | None = None, cfg=None) -> dict:
    run = read_run(cfg)
    entry = {
        "ts": iso(now_utc()),
        "run_id": run["run_id"] if run else None,
        "repo": repo.lower(),
        "event": event,
        "summary": summary,
    }
    if url:
        entry["url"] = url
    with log_path(cfg).open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
    return entry


def recent_repos(days: int, cfg=None) -> dict[str, str]:
    """repo -> last event timestamp, for repos in cooldown: touched within
    `days` and never contributed to (those are handled by revisit.py)."""
    cutoff = now_utc() - timedelta(days=days)
    events = read_events(cfg)
    contributed = {e["repo"] for e in events if e["event"] in CONTRIBUTED}
    seen: dict[str, str] = {}
    for e in events:
        if e["repo"] not in contributed and parse_iso(e["ts"]) >= cutoff:
            seen[e["repo"]] = e["ts"]
    return seen


def contributions(cfg=None) -> dict[str, list[dict]]:
    """repo -> its pr_opened / issue_opened events, oldest first."""
    out: dict[str, list[dict]] = {}
    for e in read_events(cfg):
        if e["event"] in CONTRIBUTED:
            out.setdefault(e["repo"], []).append(e)
    return out


def notes_path(repo: str, cfg=None) -> Path:
    d = state_dir(cfg) / "notes"
    d.mkdir(parents=True, exist_ok=True)
    return d / (repo.lower().replace("/", "__") + ".md")


def read_notes(repo: str, cfg=None) -> str:
    p = notes_path(repo, cfg)
    return p.read_text(encoding="utf-8") if p.exists() else ""


def _is_today(ts: str) -> bool:
    return parse_iso(ts).astimezone().date() == datetime.now().astimezone().date()


def submissions_today(kind: str, cfg=None) -> int:
    event = "pr_opened" if kind == "pr" else "issue_opened"
    return sum(1 for e in read_events(cfg) if e["event"] == event and _is_today(e["ts"]))


def finished_in_run(run_id: str, cfg=None) -> set[str]:
    return {e["repo"] for e in read_events(cfg) if e.get("run_id") == run_id and e["event"] in TERMINAL}


def cmd_add(args, cfg):
    if args.event in ("pr_opened", "issue_opened") and not args.url:
        die(f"--url is required for {args.event}")
    print_json(append_event(args.repo, args.event, args.summary or "", args.url, cfg))


def cmd_next(args, cfg):
    run = read_run(cfg)
    if not run:
        die("no current run: run discover.py first", 2)
    done = finished_in_run(run["run_id"], cfg)
    remaining = [r for r in run["shortlist"] if r["repo"].lower() not in done]
    if not remaining:
        print_json({"run_id": run["run_id"], "next": None, "remaining": 0,
                    "message": "All shortlisted repos are done. Ask the user whether to fetch new ones."})
        sys.exit(5)
    print_json({"run_id": run["run_id"], "next": remaining[0], "remaining": len(remaining)})


def cmd_can_submit(args, cfg):
    kind = args.kind
    limit = cfg["max_prs_per_day"] if kind == "pr" else cfg["max_issues_per_day"]
    count = submissions_today(kind, cfg)
    reasons = []
    if count >= int(limit):
        reasons.append(f"daily limit reached: {count}/{limit} {kind}s opened today")
    run = read_run(cfg)
    if run:
        for e in read_events(cfg):
            if (e.get("run_id") == run["run_id"] and e["repo"] == args.repo.lower()
                    and e["event"] in ("pr_opened", "issue_opened")):
                reasons.append(f"already submitted to {args.repo} in this run ({e.get('url')})")
                break
    result = {"allowed": not reasons, "kind": kind, "today": count, "limit": limit, "reasons": reasons}
    print_json(result)
    sys.exit(0 if not reasons else 4)


def cmd_recent(args, cfg):
    days = args.days if args.days is not None else int(cfg["revisit_cooldown_days"])
    print_json(recent_repos(days, cfg))


def cmd_status(args, cfg):
    run = read_run(cfg)
    out = {
        "config": cfg.get("_config_path") or "defaults (no config file found)",
        "state_dir": str(state_dir(cfg)),
        "workdir": str(Path(cfg["workdir"]).expanduser()),
        "today": {
            "prs": f"{submissions_today('pr', cfg)}/{cfg['max_prs_per_day']}",
            "issues": f"{submissions_today('issue', cfg)}/{cfg['max_issues_per_day']}",
        },
    }
    if run:
        done = finished_in_run(run["run_id"], cfg)
        last = {}
        for e in read_events(cfg):
            if e.get("run_id") == run["run_id"]:
                last[e["repo"]] = e
        out["run"] = {
            "run_id": run["run_id"],
            "created": run.get("created"),
            "progress": f"{len(done)}/{len(run['shortlist'])} repos finished",
            "repos": [
                {"repo": r["repo"],
                 "last_event": last.get(r["repo"].lower(), {}).get("event", "pending"),
                 "summary": last.get(r["repo"].lower(), {}).get("summary", "")}
                for r in run["shortlist"]
            ],
        }
    else:
        out["run"] = None
    print_json(out)


def cmd_contributions(args, cfg):
    print_json({repo: [{k: e.get(k) for k in ("ts", "event", "url", "summary")} for e in evs]
                for repo, evs in contributions(cfg).items()})


def cmd_note(args, cfg):
    p = notes_path(args.repo, cfg)
    header = "" if p.exists() else f"# {args.repo.lower()}\n"
    with p.open("a", encoding="utf-8") as fh:
        fh.write(f"{header}\n## {now_utc():%Y-%m-%d %H:%M} UTC\n\n{args.text.strip()}\n")
    print_json({"repo": args.repo.lower(), "notes": str(p)})


def cmd_notes(args, cfg):
    text = read_notes(args.repo, cfg)
    print(text if text else f"No notes yet for {args.repo}.")


def cmd_history(args, cfg):
    events = read_events(cfg)
    if args.repo:
        events = [e for e in events if e["repo"] == args.repo.lower()]
    print_json(events[-args.limit:])


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    a = sub.add_parser("add")
    a.add_argument("--repo", required=True)
    a.add_argument("--event", required=True, choices=EVENTS)
    a.add_argument("--summary", default="")
    a.add_argument("--url")
    sub.add_parser("next")
    c = sub.add_parser("can-submit")
    c.add_argument("--repo", required=True)
    c.add_argument("--kind", choices=["pr", "issue"], default="pr")
    r = sub.add_parser("recent")
    r.add_argument("--days", type=int)
    sub.add_parser("status")
    h = sub.add_parser("history")
    h.add_argument("--repo")
    h.add_argument("--limit", type=int, default=50)
    sub.add_parser("contributions")
    n = sub.add_parser("note")
    n.add_argument("--repo", required=True)
    n.add_argument("--text", required=True)
    ns = sub.add_parser("notes")
    ns.add_argument("--repo", required=True)
    args = ap.parse_args()
    cfg = load_config()
    {"add": cmd_add, "next": cmd_next, "can-submit": cmd_can_submit, "recent": cmd_recent,
     "status": cmd_status, "history": cmd_history, "contributions": cmd_contributions,
     "note": cmd_note, "notes": cmd_notes}[args.cmd](args, cfg)


if __name__ == "__main__":
    main()
