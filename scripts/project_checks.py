#!/usr/bin/env python3
"""Find how a project runs its tests and linters.

Usage:
  project_checks.py --path ./clone

Reads CI workflows, package.json, Makefile, justfile, tox/nox, pyproject,
pre-commit, Cargo, Go modules and code blocks in CONTRIBUTING files, and prints
JSON with:
  ci_commands      `run:` steps from .github/workflows that look like setup, test or lint
  suggested        likely commands, grouped as setup / test / lint
  docs_commands    shell lines from CONTRIBUTING / docs that mention tests or linting
It only reads files; it runs nothing. The CI commands are the ground truth:
prefer them, and run the narrowest test target that covers your change first.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import print_json  # noqa: E402

KEYWORDS = {
    "test": re.compile(r"\b(test|tests|pytest|jest|vitest|mocha|ava|rspec|phpunit|ctest|tox|nox|"
                       r"go test|cargo test|gradle\w* test|mvn\w* (?:-\S+ )*(?:test|verify)|bazel test|"
                       r"unittest|spec)\b", re.I),
    "lint": re.compile(r"\b(lint|eslint|ruff|flake8|pylint|mypy|pyright|black --check|prettier --check|"
                       r"clippy|cargo fmt|gofmt|go vet|golangci-lint|rubocop|shellcheck|typecheck|tsc|"
                       r"pre-commit|stylelint|biome|check|fmt)\b", re.I),
    "setup": re.compile(r"\b(install|setup|bootstrap|npm ci|pnpm i|yarn( install)?$|uv sync|poetry install|"
                        r"pip install|bundle install|go mod download|cargo fetch|make deps)\b", re.I),
}


def categorize(cmd: str) -> str | None:
    for cat in ("test", "lint", "setup"):
        if KEYWORDS[cat].search(cmd):
            return cat
    return None


def workflow_runs(root: Path) -> list[dict]:
    out = []
    wf_dir = root / ".github" / "workflows"
    if not wf_dir.is_dir():
        return out
    for wf in sorted(list(wf_dir.glob("*.yml")) + list(wf_dir.glob("*.yaml"))):
        lines = wf.read_text(encoding="utf-8", errors="replace").splitlines()
        i = 0
        while i < len(lines):
            m = re.match(r"^(\s*)(?:-\s+)?run:\s*(.*)$", lines[i])
            if not m:
                i += 1
                continue
            indent, rest = len(m.group(1)), m.group(2).strip()
            cmds = []
            if rest in ("|", ">", "|-", ">-", "|+"):
                i += 1
                while i < len(lines) and (not lines[i].strip() or len(lines[i]) - len(lines[i].lstrip()) > indent):
                    if lines[i].strip():
                        cmds.append(lines[i].strip())
                    i += 1
            else:
                cmds.append(rest.strip("'\""))
                i += 1
            joined: list[str] = []
            for c in cmds:  # join shell line continuations
                if joined and joined[-1].endswith("\\"):
                    joined[-1] = joined[-1][:-1].rstrip() + " " + c
                else:
                    joined.append(c)
            for c in joined:
                if c.startswith("#") or c.startswith("echo "):
                    continue
                cat = categorize(c)
                if cat:
                    out.append({"workflow": wf.name, "category": cat, "command": c})
    return out


def suggestions(root: Path) -> dict[str, list[str]]:
    s: dict[str, list[str]] = {"setup": [], "test": [], "lint": []}

    def add(cat: str, cmd: str) -> None:
        if cmd not in s[cat]:
            s[cat].append(cmd)

    pkg = root / "package.json"
    if pkg.is_file():
        try:
            scripts = json.loads(pkg.read_text(encoding="utf-8")).get("scripts", {})
        except (json.JSONDecodeError, OSError):
            scripts = {}
        runner = "pnpm" if (root / "pnpm-lock.yaml").exists() else "yarn" if (root / "yarn.lock").exists() \
            else "bun" if (root / "bun.lockb").exists() or (root / "bun.lock").exists() else "npm"
        add("setup", {"npm": "npm ci", "pnpm": "pnpm install --frozen-lockfile",
                      "yarn": "yarn install --frozen-lockfile", "bun": "bun install"}[runner])
        for name in scripts:
            cat = "test" if re.search(r"^test|:test|^e2e", name) else \
                "lint" if re.search(r"lint|typecheck|type-check|tsc|format:check|fmt:check|^check", name) else None
            if cat:
                add(cat, f"{runner} run {name}" if name != "test" else f"{runner} test")

    for mk in ("Makefile", "makefile", "GNUmakefile"):
        f = root / mk
        if f.is_file():
            targets = re.findall(r"^([A-Za-z0-9_.-]+):(?!=)", f.read_text(encoding="utf-8", errors="replace"), re.M)
            for t in targets:
                cat = categorize(t)
                if cat in ("test", "lint") or t in ("check", "ci"):
                    add(cat or "test", f"make {t}")
    jf = root / "justfile"
    if jf.is_file():
        for t in re.findall(r"^([A-Za-z0-9_-]+)(?:\s[^:\n]*)?:", jf.read_text(encoding="utf-8", errors="replace"), re.M):
            cat = categorize(t)
            if cat in ("test", "lint"):
                add(cat, f"just {t}")

    py = root / "pyproject.toml"
    pytext = py.read_text(encoding="utf-8", errors="replace") if py.is_file() else ""
    if (root / "uv.lock").exists():
        add("setup", "uv sync")
    elif (root / "poetry.lock").exists():
        add("setup", "poetry install")
    elif py.is_file() or (root / "setup.py").exists():
        add("setup", "python -m pip install -e '.[dev,test]'  # check extras names in pyproject/setup")
    if (root / "tox.ini").exists() or "[tool.tox" in pytext:
        add("test", "tox -e py")
    if (root / "noxfile.py").exists():
        add("test", "nox -l  # then run the relevant session")
    if "pytest" in pytext or (root / "pytest.ini").exists() or (root / "conftest.py").exists() \
            or (root / "tests" / "conftest.py").exists():
        add("test", "python -m pytest")
    if "[tool.ruff" in pytext or (root / "ruff.toml").exists() or (root / ".ruff.toml").exists():
        add("lint", "ruff check . && ruff format --check .")
    if "[tool.mypy" in pytext or (root / "mypy.ini").exists():
        add("lint", "mypy")
    if (root / ".pre-commit-config.yaml").exists():
        add("lint", "pre-commit run --files <changed files>")

    if (root / "Cargo.toml").exists():
        add("test", "cargo test")
        add("lint", "cargo fmt --check")
        add("lint", "cargo clippy --all-targets -- -D warnings")
    if (root / "go.mod").exists():
        add("test", "go test ./...")
        add("lint", "go vet ./...")
        if any((root / n).exists() for n in (".golangci.yml", ".golangci.yaml", ".golangci.toml")):
            add("lint", "golangci-lint run")
    if (root / "Gemfile").exists():
        add("setup", "bundle install")
        if (root / ".rubocop.yml").exists():
            add("lint", "bundle exec rubocop")
        if (root / "spec").is_dir():
            add("test", "bundle exec rspec")
    if (root / "gradlew").exists():
        add("test", "./gradlew test")
    if (root / "pom.xml").exists():
        add("test", "mvn -q test" if not (root / "mvnw").exists() else "./mvnw -q test")
    if (root / "CMakeLists.txt").exists():
        add("test", "cmake -B build && cmake --build build && ctest --test-dir build")
    if (root / "composer.json").exists():
        add("test", "composer test  # or vendor/bin/phpunit")
    return s


def docs_commands(root: Path) -> list[dict]:
    out = []
    candidates = [p for p in [root / "CONTRIBUTING.md", root / ".github" / "CONTRIBUTING.md",
                              root / "docs" / "CONTRIBUTING.md", root / "DEVELOPMENT.md",
                              root / "docs" / "development.md", root / "HACKING.md"] if p.is_file()]
    for p in candidates:
        text = p.read_text(encoding="utf-8", errors="replace")
        for block in re.findall(r"```(?:sh|bash|shell|console|zsh)?\n(.*?)```", text, re.S):
            for line in block.splitlines():
                line = line.strip().lstrip("$ ").strip()
                cat = categorize(line)
                if line and cat:
                    out.append({"file": str(p.relative_to(root)), "category": cat, "command": line})
    return out[:40]


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--path", default=".")
    args = ap.parse_args()
    root = Path(args.path).resolve()
    if not root.is_dir():
        sys.exit(f"error: {root} is not a directory")
    print_json({
        "path": str(root),
        "ci_commands": workflow_runs(root)[:60],
        "suggested": suggestions(root),
        "docs_commands": docs_commands(root),
    })


if __name__ == "__main__":
    main()
