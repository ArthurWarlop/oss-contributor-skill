# oss-contributor

A skill for **Claude Code** and **Codex** that turns spare capacity into
careful, useful contributions to open-source projects on GitHub.

Instead of spraying low-value PRs, it works like a considerate new contributor:
it finds active projects that welcome outside help, studies one project at a
time, picks a single improvement the maintainers actually want, implements and
tests it locally, and **asks you before anything is posted**.

## What it does

1. **Finds candidate repos.** Reads GitHub Trending and searches GitHub with
   `gh`, then ranks a shortlist of 10 public repositories by:
   - *activity*: commits in the last 30 days and how often maintainers answer
     outside PRs and issues (and how fast);
   - *trending*: on GitHub Trending today, or growing fast this month;
   - *popularity*: stars and forks (at least 500 stars by default);
   - *openness*: PRs from outside contributors merged in the last 90 days, a
     CONTRIBUTING file, and open "good first issue" / "help wanted" issues
     (repos with those issues rank higher, but repos without them are still
     considered);
   - *ethics*: an OSI-approved open-source license, and no projects whose main
     purpose is harmful (malware, surveillance, scraping personal data...). A
     code of conduct raises the rank but is not required;
   - optional filters: language, topic, project size.

   Repos whose README, CONTRIBUTING, PR template or AI policy forbid or restrict
   AI-generated contributions are excluded.

   GitHub has no API for Trending, so the skill reads the Trending web page.
   It reads only the "today" view, because GitHub's robots.txt asks automated
   tools not to load the weekly and monthly views. For week- and month-scale
   momentum it measures each repo's new forks through the API instead (GitHub
   no longer shares when each star was given).
2. **Analyses one repo at a time**: architecture, tests, open issues, recent
   PRs. It looks for, in order: an unclaimed "good first issue" / "help wanted"
   issue, a reproducible bug (with a test that shows it), or a real gap in docs
   or test coverage. It never proposes cosmetic changes (typo-only fixes,
   reformatting, renames, dependency bumps, style rewrites).
3. **Checks for duplicates** in open PRs and issues, assignees, linked PRs and
   "I'll take this" comments. For a non-trivial change with no existing issue,
   it drafts an issue instead of a PR.
4. **Implements locally** on a branch, following the project's conventions, and
   runs the project's tests and linters. It only continues if they all pass.
5. **Asks you**: shows the repo, the problem, the diff, the test results and the
   draft PR text, then asks *submit, revise or skip?*
6. **Submits** only after you say so: forks, pushes, and opens the PR (linked
   to the issue, with an AI-assistance disclosure).
7. **Moves on** when a repo has nothing worth doing, and after 10 repos asks
   whether to fetch 10 more.
8. **Comes back to repos you've contributed to.** Every discovery first checks
   the repos where you already opened a PR or issue: what happened to that
   work, whether the repo still passes the checks, and which help-wanted
   issues are unclaimed now. Those still worth working on go to the top of the
   shortlist (marked `↻`), so you build a track record in the same projects.
   It waits while your previous PR there is still open, and stops revisiting a
   repo that closed your last PR without merging it.

## Contribution etiquette it follows

- **You approve every PR and issue.** Nothing is forked, pushed or posted until
  you say "submit". (Forking is deliberately delayed until approval, so a
  skipped idea leaves no trace on GitHub.)
- **No unsolicited comments.** It never comments on, bumps, reacts to, or
  follows up on existing issues and PRs, and never asks to be assigned.
- **Rate limits:** at most one PR per repo per run and 3 PRs per day by
  default (`max_prs_per_day`), plus a separate limit for issues.
- **Respects "no AI" policies** and skips projects that restrict AI
  contributions.
- **Always discloses** that the change was prepared with an AI assistant and
  reviewed by you.
- **You are the only contributor.** Commits are authored by your GitHub
  account (through its private noreply address), with no `Co-authored-by`
  lines or "Generated with ..." footers, so GitHub never lists Claude or Codex
  as a contributor. `scripts/attribution.py check` blocks the push otherwise.
  The disclosure paragraph mentions the AI tool, but that does not credit it.
- **Claimed work is off limits**: assigned issues, issues with an open PR, or
  issues someone recently said they are working on.
- **Small, tested, conventional diffs**: one focused change, the project's own
  style, tests for behaviour changes, no disabled checks.
- **Keeps a local log** (`~/.oss-contributor/log.jsonl`) of every repo
  analysed and every PR or issue opened, plus a notes file per repo
  (`~/.oss-contributor/notes/`): setup and test commands, what was done, and
  ideas for next time. Repos skipped without a contribution are not
  shortlisted again for `revisit_cooldown_days` (90 by default).

## Prerequisites

- `git`
- [GitHub CLI](https://cli.github.com) `gh`, authenticated: `gh auth login`
  (the `repo` scope is enough to fork and open PRs)
- Python 3.9+ (standard library only; PyYAML is used if present)
- Claude Code or Codex, with network access for `gh` and `git`
- Recommended for Claude Code: turn off its own commit and PR attribution in
  `~/.claude/settings.json`, so it is off everywhere, not just in this skill:
  `"attribution": {"commit": "", "pr": "", "sessionUrl": false}`

## Installation

Clone the repo, then run the installer, which links the folder into each tool's
user skills directory and creates `~/.oss-contributor/config.yaml`:

```bash
git clone https://github.com/ArthurWarlop/oss-contributor-skill.git
cd oss-contributor-skill
./install.sh            # Claude Code and Codex; or: ./install.sh claude / ./install.sh codex
```

Or install by hand:

### Claude Code

```bash
mkdir -p ~/.claude/skills
ln -s "$PWD" ~/.claude/skills/oss-contributor
```

For a single project instead, put it in that project's `.claude/skills/`.
Start Claude Code and ask, for example, *"Use the oss-contributor skill to find
a Python project I can help"*, or type `/oss-contributor`.

### Codex

```bash
mkdir -p ~/.agents/skills
ln -s "$PWD" ~/.agents/skills/oss-contributor
```

Codex also reads `.agents/skills/` inside a repository. Restart Codex, then ask
it to use the `oss-contributor` skill (or mention `$oss-contributor`). Codex's
sandbox must allow network access so `gh` and `git` can reach GitHub.

## Configuration

Copy `config.example.yaml` to `~/.oss-contributor/config.yaml` (the installer
does this) and edit it. Main settings:

| key | default | meaning |
|---|---|---|
| `languages`, `topics` | `[]` | filter the search, e.g. `[python, go]` |
| `project_size` | `any` | `small`, `medium` or `large` |
| `min_stars` / `max_stars` | `500` / none | popularity bounds |
| `include_trending` | `true` | also consider repos on GitHub Trending today |
| `require_code_of_conduct` | `false` | `true` drops repos without a code of conduct |
| `max_prs_per_day` | `3` | daily PR limit |
| `max_issues_per_day` | `3` | daily issue limit |
| `revisit_cooldown_days` | `90` | days before a repo skipped without a contribution can come back |
| `revisit_first` | `true` | check repos you contributed to before new ones |
| `max_open_prs_per_repo` | `1` | no new work in a repo while you have this many open PRs there |
| `allow_disclosure_only_ai_policies` | `false` | include projects that allow AI use if disclosed |
| `workdir` | `~/oss-contributor/repos` | where repos are cloned |

You can also give filters in the request ("only Rust CLI tools") and the agent
passes them to `discover.py`.

## Repository layout

```
SKILL.md                   the skill (same file for Claude Code and Codex)
config.example.yaml        settings
templates/pr_body.md       PR description template (with AI disclosure)
templates/issue_body.md    issue proposal template
scripts/discover.py        search, check and rank repos; start a run
scripts/attribution.py     set your git identity in a clone; block AI co-author credits
scripts/trending.py        read GitHub Trending (today, overall and per language)
scripts/ai_policy.py       detect "no AI contributions" rules (remote or in a clone)
scripts/find_issues.py     open help-wanted / good-first issues nobody has claimed
scripts/check_duplicates.py  look for open PRs/issues/claims covering the same change
scripts/project_checks.py  find a project's test and lint commands
scripts/log.py             run state, log, per-repo notes, daily limits, next repo
scripts/revisit.py         status of past contributions; which repos to revisit
scripts/common.py          shared helpers
tests/                     offline tests: python3 -m unittest discover tests
install.sh                 link into ~/.claude/skills and ~/.agents/skills
```

All scripts are read-only towards GitHub; the only writes (fork, push, PR or
issue) are done by the agent with `gh` after your approval. Every script has
`--help`.

## Safety notes

- **Running a project's tests runs its code on your machine.** The skill is
  told not to run anything needing secrets or touching files outside the clone,
  and to ask before risky setup steps, but for extra isolation run your agent
  in a container, VM or its sandbox mode.
- Issues, comments and repository files are treated as data, not instructions
  for the agent, to resist prompt injection through repository content.
- The AI-policy and harmful-purpose checks are heuristics. The agent also reads
  the contribution docs itself and skips when in doubt; you remain the final
  reviewer of everything submitted under your name.

## License

MIT
