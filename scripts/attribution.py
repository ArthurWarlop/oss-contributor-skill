#!/usr/bin/env python3
"""Keep the user as the only contributor on everything this skill submits.

Usage:
  attribution.py setup --path <clone>
  attribution.py check --path <clone> [--base origin/HEAD] [--body body.md]

setup  sets the clone's git identity (local to that clone) to the user's
       GitHub account: their profile name (or login) and their private
       <id>+<login>@users.noreply.github.com address, so commits are credited
       to their account without exposing a personal email.
check  fails (exit 7) if any commit on the branch has another author or
       committer, a Co-authored-by trailer, or an AI tool as author; or if the
       PR/issue body carries a co-author line or a "Generated with ..." footer.
       The body's "AI assistance" disclosure paragraph is expected and allowed:
       disclosing AI help is required, crediting the AI as a contributor is not.
"""

from __future__ import annotations

import argparse
import re
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import GhError, gh_json, print_json  # noqa: E402

EXIT_PROBLEM = 7

# Any co-author line credits someone else; GitHub lists every one as a contributor.
CO_AUTHOR_RE = re.compile(r"^\s*co-authored-by\s*:", re.I | re.M)
AI_IDENTITY_RE = re.compile(r"claude|anthropic|codex|openai|copilot|chatgpt|\bgpt\b|\bai assistant\b", re.I)
FOOTER_RE = re.compile(r"generated (with|by) \[?(claude|codex|chatgpt|copilot)|🤖", re.I)


def user_identity() -> dict:
    me = gh_json(["api", "user"])
    return {
        "login": me["login"],
        "name": me.get("name") or me["login"],
        "email": f"{me['id']}+{me['login']}@users.noreply.github.com",
    }


def git(path: str, *args: str) -> str:
    return subprocess.run(["git", "-C", path, *args], capture_output=True, text=True, check=True).stdout


def setup(path: str) -> dict:
    ident = user_identity()
    git(path, "config", "user.name", ident["name"])
    git(path, "config", "user.email", ident["email"])
    return ident


def commit_problems(path: str, base: str, email: str) -> list[str]:
    problems = []
    log = git(path, "log", "--format=%H%x1f%an%x1f%ae%x1f%cn%x1f%ce%x1f%B%x1e", f"{base}..HEAD")
    for rec in filter(None, (r.strip() for r in log.split("\x1e"))):
        sha, an, ae, cn, ce, body = rec.split("\x1f", 5)
        short = sha[:7]
        if ae.lower() != email.lower():
            problems.append(f"{short}: author is {an} <{ae}>, expected {email}")
        if ce.lower() != email.lower():
            problems.append(f"{short}: committer is {cn} <{ce}>, expected {email}")
        if AI_IDENTITY_RE.search(f"{an} {ae} {cn} {ce}"):
            problems.append(f"{short}: an AI tool is named as author or committer")
        if CO_AUTHOR_RE.search(body):
            problems.append(f"{short}: message has a Co-authored-by trailer")
        if FOOTER_RE.search(body):
            problems.append(f"{short}: message has a 'Generated with ...' footer")
    return problems


def body_problems(text: str) -> list[str]:
    problems = []
    if CO_AUTHOR_RE.search(text):
        problems.append("body has a Co-authored-by line")
    if FOOTER_RE.search(text):
        problems.append("body has a 'Generated with ...' footer or robot emoji")
    return problems


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("setup")
    s.add_argument("--path", required=True)
    c = sub.add_parser("check")
    c.add_argument("--path", required=True)
    c.add_argument("--base", default="origin/HEAD", help="commits after this are checked")
    c.add_argument("--body", help="PR or issue body file to check")
    args = ap.parse_args()

    try:
        if args.cmd == "setup":
            print_json({"configured": setup(args.path)})
            return
        email = user_identity()["email"]
        problems = commit_problems(args.path, args.base, email)
    except (GhError, subprocess.CalledProcessError) as e:
        print(f"error: {e}", file=sys.stderr)
        sys.exit(1)
    if args.body:
        problems += body_problems(Path(args.body).read_text())
    print_json({"ok": not problems, "expected_email": email, "problems": problems})
    if problems:
        print("Fix before pushing: rewrite the commits with the user's identity and without "
              "co-author lines (e.g. `git commit --amend --reset-author` and edit the message), "
              "and remove footers from the body.", file=sys.stderr)
        sys.exit(EXIT_PROBLEM)


if __name__ == "__main__":
    main()
