#!/usr/bin/env python3
"""Detect whether a project forbids or restricts AI-generated contributions.

Usage:
  ai_policy.py --path ./clone          # scan a local clone (most thorough)
  ai_policy.py --repo owner/name       # scan the contribution docs on GitHub

Prints JSON: {"verdict": ..., "findings": [...], "files_scanned": [...]}

verdict is one of:
  forbids     the project does not accept AI-generated contributions -> skip it
  restricts   AI use is limited (prior approval, disclosure rules...) -> skip it
  mentions    AI tools are mentioned near contribution wording, but no clear
              rule was recognised -> the agent must read each finding and decide
  none        nothing found

This is a heuristic. A "none" verdict does not prove the project welcomes AI
contributions, so the agent still reads CONTRIBUTING.md itself.
Exit code: 0 for none/mentions, 3 for forbids/restricts.
"""

from __future__ import annotations

import argparse
import base64
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import GhError, gh_json, print_json, split_repo  # noqa: E402

# Files whose names suggest contribution rules. Matched case-insensitively
# against the file name, searched up to MAX_DEPTH directories deep.
POLICY_NAME_RE = re.compile(
    r"^(contributing|readme|ai[_-]?(policy|usage|use|contributions?)|"
    r"llm[_-]?policy|generative[_-]?ai.*|pull_request_template|governance|"
    r"code_of_conduct|developer[_-]?guide|hacking|agents|claude|copilot-instructions)"
    r"(\.[a-z]+)?$",
    re.IGNORECASE,
)
MAX_DEPTH = 3
SKIP_DIRS = {".git", "node_modules", "vendor", "third_party", "dist", "build", ".venv", "venv", "target"}

# Remote paths checked with --repo (and by discover.py).
REMOTE_PATHS = [
    "README.md", "README.rst", "README",
    "CONTRIBUTING.md", "CONTRIBUTING.rst", ".github/CONTRIBUTING.md", "docs/CONTRIBUTING.md",
    "AI_POLICY.md", ".github/AI_POLICY.md", "AI_USAGE.md",
    ".github/PULL_REQUEST_TEMPLATE.md", ".github/pull_request_template.md",
    "PULL_REQUEST_TEMPLATE.md",
]

# Phrases about producing contributions with AI. Enough on their own in policy files.
AI_STRONG = (
    r"(?:generative AI|\bgen-?AI\b|ChatGPT|\bCopilot\b|machine[- ]generated|"
    r"\b(?:AI|LLM)s?\b[- ]?(?:generated|assisted|authored|written|created|produced|tools?|agents?|"
    r"assistants?|slop|code|contributions?|pull requests?|PRs?|usage|use|policy)\b|"
    r"(?:generated|written|created|produced|assisted|authored)\s+(?:\w+\s+){0,3}?(?:by|with|using)\s+"
    r"(?:an?\s+)?(?:AI|LLMs?|language models?|chatbots?|generative)\b|"
    r"\busing AI\b|\buse of AI\b|\bno AI\b|\bcoding agents?\b|\bautonomous agents?\b)"
)
# Names that often appear for unrelated reasons (an AI project's README).
AI_WEAK = r"(?:\bLLMs?\b|large language models?|\bClaude\b|\bCodex\b|\bGPT-?\d|\bGemini\b|\bCursor\b|\bAI\b)"
CONTRIB_TERM = (
    r"(?:contribut\w*|pull requests?|\bPRs?\b|patch(?:es)?|submi\w+|merge\w*|commits?|"
    r"issues?|code|changes?|reports?|review\w*|policy|accept\w*)"
)
README_CONTRIB_TERM = r"(?:contribut\w*|pull requests?|\bPRs?\b|patch(?:es)?|submissions?)"
DISCLOSURE_FORM_RE = re.compile(
    r"(?:\b(?:generated|assisted)-by\b|co-authored-by:?\s+(?:an?\s+)?AI|"
    r"\bwas\s+(?:\w+\s+){0,3}?(?:AI|LLM|tool(?:ing)?)\b[^?]*\bused\b|"
    r"\bif\s+(?:you\s+)?(?:have\s+)?used\s+(?:any\s+)?(?:generative\s+)?(?:AI|LLM)|"
    r"name\s+of\s+the\s+(?:AI\s+)?tool)",
    re.IGNORECASE,
)

FORBID_RE = re.compile(
    r"(?:\bnot\s+(?:be\s+)?accept\w*|will\s+(?:be\s+)?(?:rejected|closed|declined)|"
    r"\breject\w*|prohibit\w*|forbid\w*|\bban(?:ned|s)?\b|not\s+(?:allowed|permitted|welcome)|"
    r"\bdo\s+not\s+(?:use|submit|open|send)|\bdon'?t\s+(?:use|submit|open|send)|"
    r"must\s+not|may\s+not|\bnever\b|refuse\w*|close\w*\s+without|zero[- ]tolerance|"
    r"\bno\s+AI\b|\bno\s+LLM|did\s+not\s+use|have\s+not\s+used|without\s+(?:the\s+)?(?:use|help)\s+of)",
    re.IGNORECASE,
)
RESTRICT_RE = re.compile(
    r"(?:\bmust\s+(?:be\s+)?(?:disclose|declare|state|mention|label|mark|note|indicate|flag)\w*|"
    r"\bdisclos\w+|\bonly\s+(?:if|when|with|after)\b|prior\s+(?:approval|discussion|agreement)|"
    r"\brequir\w+|\blimited\b|case[- ]by[- ]case|discourag\w+|should\s+not|\bavoid\b|"
    r"at\s+(?:your|the)\s+(?:own\s+)?discretion|maintainers?\s+(?:may|reserve))",
    re.IGNORECASE,
)
DISCLOSURE_ONLY_RE = re.compile(r"\b(?:disclos\w+|declare|indicate|mention|label|note)\b", re.IGNORECASE)

AI_STRONG_RE = re.compile(AI_STRONG, re.IGNORECASE)
AI_WEAK_RE = re.compile(AI_WEAK, re.IGNORECASE)
CONTRIB_RE = re.compile(CONTRIB_TERM, re.IGNORECASE)
README_CONTRIB_RE = re.compile(README_CONTRIB_TERM, re.IGNORECASE)


def _sentences(text: str) -> list[str]:
    # Split on sentence ends, blank lines and list bullets, keep reasonable size.
    text = re.sub(r"<!--.*?-->", lambda m: m.group(0)[4:-3], text, flags=re.DOTALL)
    parts = re.split(r"(?<=[.!?])\s+|\n\s*\n|\n\s*[-*+]\s+|\n\s*\d+\.\s+|\n\s*-\s*\[[ xX]\]\s*", text)
    return [re.sub(r"\s+", " ", p).strip() for p in parts if p and p.strip()]


def _is_readme(path: str) -> bool:
    return Path(path).name.lower().startswith("readme")


def _is_ai_sentence(path: str, sent: str) -> bool:
    if _is_readme(path):
        # READMEs of AI projects talk about AI all the time: need a contribution rule.
        return bool(AI_STRONG_RE.search(sent) and README_CONTRIB_RE.search(sent))
    if AI_STRONG_RE.search(sent):
        return True
    return bool(AI_WEAK_RE.search(sent) and CONTRIB_RE.search(sent))


def _ai_section_titles(path: str, text: str) -> list[str]:
    if _is_readme(path):
        return []
    titles = []
    for line in text.splitlines():
        s = line.strip()
        if s.startswith("#") and AI_STRONG_RE.search(s.lstrip("# ")):
            titles.append(s.lstrip("# ").strip())
    return titles


def classify_text(path: str, text: str) -> list[dict]:
    findings = []
    for sent in _sentences(text):
        if len(sent) > 1200 or not _is_ai_sentence(path, sent):
            continue
        if FORBID_RE.search(sent):
            kind = "forbids"
        elif RESTRICT_RE.search(sent):
            kind = "disclosure" if DISCLOSURE_ONLY_RE.search(sent) and not re.search(
                r"only\s+(?:if|when|with|after)|prior\s+approval|discourag|should\s+not|avoid|limited",
                sent, re.I) else "restricts"
        elif DISCLOSURE_FORM_RE.search(sent):
            kind = "disclosure"
        else:
            kind = "mentions"
        findings.append({"file": path, "kind": kind, "text": sent[:400]})
    for title in _ai_section_titles(path, text):
        findings.append({"file": path, "kind": "mentions", "text": f"Section heading: {title}"})
    return findings


def verdict_for(findings: list[dict], allow_disclosure_only: bool = False) -> str:
    kinds = {f["kind"] for f in findings}
    if "forbids" in kinds:
        return "forbids"
    if "restricts" in kinds:
        return "restricts"
    if "disclosure" in kinds:
        return "mentions" if allow_disclosure_only else "restricts"
    if "mentions" in kinds:
        return "mentions"
    return "none"


def scan_texts(texts: dict[str, str], allow_disclosure_only: bool = False) -> dict:
    findings: list[dict] = []
    for path, text in texts.items():
        findings += classify_text(path, text)
    # De-duplicate identical sentences across files.
    seen, unique = set(), []
    for f in findings:
        key = (f["kind"], f["text"])
        if key not in seen:
            seen.add(key)
            unique.append(f)
    return {
        "verdict": verdict_for(unique, allow_disclosure_only),
        "findings": unique[:25],
        "files_scanned": sorted(texts),
    }


def local_texts(root: Path) -> dict[str, str]:
    texts: dict[str, str] = {}
    root = root.resolve()
    for path in root.rglob("*"):
        rel = path.relative_to(root)
        if any(part in SKIP_DIRS for part in rel.parts) or len(rel.parts) > MAX_DEPTH + 1:
            continue
        if not path.is_file() or not POLICY_NAME_RE.match(path.name):
            continue
        # README files deep in the tree are usually package docs, not policy.
        if path.name.lower().startswith("readme") and len(rel.parts) > 1 and rel.parts[0] not in (".github", "docs"):
            continue
        try:
            if path.stat().st_size > 400_000:
                continue
            texts[str(rel)] = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
    return texts


def remote_texts(full_name: str, paths: list[str] | None = None) -> dict[str, str]:
    owner, name = split_repo(full_name)
    texts: dict[str, str] = {}
    for p in paths or REMOTE_PATHS:
        try:
            data = gh_json(["api", f"repos/{owner}/{name}/contents/{p}"])
        except GhError:
            continue
        if isinstance(data, dict) and data.get("encoding") == "base64":
            texts[p] = base64.b64decode(data["content"]).decode("utf-8", errors="replace")
    return texts


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    src = ap.add_mutually_exclusive_group(required=True)
    src.add_argument("--path", help="local clone to scan")
    src.add_argument("--repo", help="owner/name on GitHub")
    ap.add_argument("--allow-disclosure-only", action="store_true",
                    help="treat 'you must disclose AI use' rules as acceptable (we always disclose)")
    args = ap.parse_args()

    if args.path:
        texts = local_texts(Path(args.path))
    else:
        texts = remote_texts(args.repo)
    if not args.allow_disclosure_only:
        from common import load_config
        args.allow_disclosure_only = bool(load_config().get("allow_disclosure_only_ai_policies"))
    result = scan_texts(texts, args.allow_disclosure_only)
    print_json(result)
    sys.exit(3 if result["verdict"] in ("forbids", "restricts") else 0)


if __name__ == "__main__":
    main()
