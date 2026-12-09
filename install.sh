#!/usr/bin/env sh
# Install the oss-contributor skill for Claude Code and/or Codex by linking
# this folder into each tool's user skills directory.
#
#   ./install.sh            # both
#   ./install.sh claude     # Claude Code only (~/.claude/skills)
#   ./install.sh codex      # Codex only (~/.agents/skills)
#   ./install.sh --copy ... # copy instead of symlinking
set -eu

SRC="$(cd "$(dirname "$0")" && pwd)"
NAME="oss-contributor"
MODE="link"
TARGETS=""

for arg in "$@"; do
  case "$arg" in
    --copy) MODE="copy" ;;
    claude|codex) TARGETS="$TARGETS $arg" ;;
    -h|--help) sed -n '2,8p' "$0"; exit 0 ;;
    *) echo "unknown argument: $arg" >&2; exit 2 ;;
  esac
done
[ -n "$TARGETS" ] || TARGETS="claude codex"

install_to() {
  dir="$1"
  dest="$dir/$NAME"
  mkdir -p "$dir"
  if [ -e "$dest" ] || [ -L "$dest" ]; then
    if [ -L "$dest" ] && [ "$(readlink "$dest")" = "$SRC" ]; then
      echo "already linked: $dest"
      return
    fi
    echo "skipping $dest: it already exists (remove it first to reinstall)" >&2
    return
  fi
  if [ "$MODE" = "copy" ]; then
    cp -R "$SRC" "$dest"
    rm -rf "$dest/.git"
    echo "copied to $dest"
  else
    ln -s "$SRC" "$dest"
    echo "linked $dest -> $SRC"
  fi
}

for t in $TARGETS; do
  case "$t" in
    claude) install_to "$HOME/.claude/skills" ;;
    codex) install_to "$HOME/.agents/skills" ;;
  esac
done

mkdir -p "$HOME/.oss-contributor"
if [ ! -f "$HOME/.oss-contributor/config.yaml" ]; then
  cp "$SRC/config.example.yaml" "$HOME/.oss-contributor/config.yaml"
  echo "created ~/.oss-contributor/config.yaml (edit it to set languages, limits...)"
fi

command -v gh >/dev/null 2>&1 || echo "note: install the GitHub CLI: https://cli.github.com" >&2
command -v python3 >/dev/null 2>&1 || echo "note: python3 (3.9+) is required" >&2
gh auth status >/dev/null 2>&1 || echo "note: run 'gh auth login' before using the skill" >&2
