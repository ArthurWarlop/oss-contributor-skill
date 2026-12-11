"""Shared helpers for the oss-contributor skill: config, state paths, gh wrapper.

Standard library only (Python 3.9+). PyYAML is used for the config if it is
installed; otherwise a small built-in parser reads the simple YAML subset that
config.example.yaml uses.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

SKILL_DIR = Path(__file__).resolve().parent.parent

DEFAULTS: dict[str, Any] = {
    "languages": [],
    "topics": [],
    "project_size": "any",
    "min_stars": 500,
    "max_stars": None,
    "shortlist_size": 10,
    "candidate_pool": 50,
    "min_commits_30d": 5,
    "include_trending": True,
    "max_prs_per_day": 3,
    "max_issues_per_day": 3,
    "revisit_cooldown_days": 90,
    "revisit_first": True,
    "max_open_prs_per_repo": 1,
    "require_code_of_conduct": False,
    "require_contributing": True,
    "allow_disclosure_only_ai_policies": False,
    "exclude_repos": [],
    "exclude_owners": [],
    "extra_blocklist_keywords": [],
    "workdir": "~/oss-contributor/repos",
    "state_dir": "~/.oss-contributor",
}


# --------------------------------------------------------------------------- #
# Minimal YAML reader (flat mapping of scalars and lists)
# --------------------------------------------------------------------------- #

def _scalar(text: str) -> Any:
    text = text.strip()
    if text == "" or text in ("~", "null", "Null", "NULL"):
        return None
    if text in ("true", "True", "TRUE", "yes", "on"):
        return True
    if text in ("false", "False", "FALSE", "no", "off"):
        return False
    if len(text) >= 2 and text[0] == text[-1] and text[0] in "'\"":
        return text[1:-1]
    if re.fullmatch(r"-?\d+", text):
        return int(text)
    if re.fullmatch(r"-?\d+\.\d*", text):
        return float(text)
    return text


def _strip_comment(line: str) -> str:
    out, quote = [], None
    for i, ch in enumerate(line):
        if quote:
            if ch == quote:
                quote = None
        elif ch in "'\"":
            quote = ch
        elif ch == "#" and (i == 0 or line[i - 1] in " \t"):
            break
        out.append(ch)
    return "".join(out).rstrip()


def _split_inline_list(body: str) -> list[Any]:
    items, buf, quote = [], [], None
    for ch in body:
        if quote:
            buf.append(ch)
            if ch == quote:
                quote = None
        elif ch in "'\"":
            quote = ch
            buf.append(ch)
        elif ch == ",":
            items.append("".join(buf))
            buf = []
        else:
            buf.append(ch)
    if "".join(buf).strip():
        items.append("".join(buf))
    return [_scalar(i) for i in items if i.strip()]


def parse_simple_yaml(text: str) -> dict[str, Any]:
    """Parse a flat YAML mapping whose values are scalars or lists of scalars."""
    data: dict[str, Any] = {}
    current_list_key: str | None = None
    for raw in text.splitlines():
        line = _strip_comment(raw)
        if not line.strip():
            continue
        stripped = line.strip()
        if stripped.startswith("- ") or stripped == "-":
            if current_list_key is None:
                raise ValueError(f"list item outside a key: {raw!r}")
            data[current_list_key].append(_scalar(stripped[1:]))
            continue
        m = re.match(r"^([A-Za-z0-9_.-]+)\s*:\s*(.*)$", stripped)
        if not m or line[0] in " \t":
            raise ValueError(f"unsupported YAML line (only flat keys are supported): {raw!r}")
        key, value = m.group(1), m.group(2).strip()
        if value == "":
            data[key] = []
            current_list_key = key
        elif value.startswith("[") and value.endswith("]"):
            data[key] = _split_inline_list(value[1:-1])
            current_list_key = None
        else:
            data[key] = _scalar(value)
            current_list_key = None
    # A key with nothing under it is null, not an empty list, unless it is a list default.
    for key, value in list(data.items()):
        if value == [] and not isinstance(DEFAULTS.get(key), list):
            data[key] = None
    return data


def config_path() -> Path | None:
    candidates = []
    if os.environ.get("OSS_CONTRIB_CONFIG"):
        candidates.append(Path(os.environ["OSS_CONTRIB_CONFIG"]).expanduser())
    candidates += [
        Path("~/.oss-contributor/config.yaml").expanduser(),
        SKILL_DIR / "config.yaml",
    ]
    for p in candidates:
        if p.is_file():
            return p
    return None


def load_config() -> dict[str, Any]:
    cfg = dict(DEFAULTS)
    path = config_path()
    if path:
        text = path.read_text(encoding="utf-8")
        try:
            import yaml  # type: ignore

            loaded = yaml.safe_load(text) or {}
        except ImportError:
            loaded = parse_simple_yaml(text)
        unknown = set(loaded) - set(DEFAULTS)
        if unknown:
            warn(f"ignoring unknown config keys in {path}: {', '.join(sorted(unknown))}")
        cfg.update({k: v for k, v in loaded.items() if k in DEFAULTS})
    for key in ("languages", "topics", "exclude_repos", "exclude_owners", "extra_blocklist_keywords"):
        if cfg[key] is None:
            cfg[key] = []
        elif isinstance(cfg[key], str):
            cfg[key] = [cfg[key]]
    cfg["_config_path"] = str(path) if path else None
    return cfg


def state_dir(cfg: dict[str, Any] | None = None) -> Path:
    cfg = cfg or load_config()
    d = Path(os.environ.get("OSS_CONTRIB_STATE_DIR") or cfg["state_dir"]).expanduser()
    d.mkdir(parents=True, exist_ok=True)
    return d


# --------------------------------------------------------------------------- #
# Output helpers
# --------------------------------------------------------------------------- #

def warn(msg: str) -> None:
    print(f"warning: {msg}", file=sys.stderr)


def die(msg: str, code: int = 1) -> None:
    print(f"error: {msg}", file=sys.stderr)
    sys.exit(code)


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


def iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_iso(text: str) -> datetime:
    return datetime.fromisoformat(text.replace("Z", "+00:00"))


def print_json(obj: Any) -> None:
    json.dump(obj, sys.stdout, indent=2, ensure_ascii=False, default=str)
    sys.stdout.write("\n")


# --------------------------------------------------------------------------- #
# gh wrapper
# --------------------------------------------------------------------------- #

class GhError(RuntimeError):
    pass


def require_gh() -> None:
    if not shutil.which("gh"):
        die("the GitHub CLI (gh) is not installed: https://cli.github.com")
    r = subprocess.run(["gh", "auth", "status"], capture_output=True, text=True)
    if r.returncode != 0:
        die("gh is not authenticated. Run: gh auth login")


_TRANSIENT = ("HTTP 502", "HTTP 503", "HTTP 504", "timeout", "Timeout", "something went wrong",
              "secondary rate limit")


def gh(args: list[str], check: bool = True, retries: int = 2) -> str:
    for attempt in range(retries + 1):
        r = subprocess.run(["gh", *args], capture_output=True, text=True)
        if r.returncode == 0 or not any(t in r.stderr for t in _TRANSIENT) or attempt == retries:
            break
        time.sleep(3 * (attempt + 1))
    if check and r.returncode != 0:
        raise GhError(f"gh {' '.join(args[:3])}... failed: {r.stderr.strip()[:500]}")
    return r.stdout


def gh_json(args: list[str]) -> Any:
    out = gh(args)
    return json.loads(out) if out.strip() else None


def graphql(query: str, **variables: Any) -> dict[str, Any]:
    args = ["api", "graphql", "-f", f"query={query}"]
    for k, v in variables.items():
        if isinstance(v, int) and not isinstance(v, bool):
            args += ["-F", f"{k}={v}"]
        else:
            args += ["-f", f"{k}={v}"]
    result = gh_json(args)
    if result.get("errors") and not result.get("data"):
        raise GhError(json.dumps(result["errors"])[:500])
    return result.get("data") or {}


def viewer_login() -> str:
    return gh(["api", "user", "--jq", ".login"]).strip()


def split_repo(full_name: str) -> tuple[str, str]:
    if "/" not in full_name:
        die(f"expected owner/name, got {full_name!r}")
    owner, name = full_name.split("/", 1)
    return owner, name
