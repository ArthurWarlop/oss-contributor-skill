"""Offline tests for the helpers (no network, no gh). Run: python3 -m unittest discover tests"""

import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import ai_policy  # noqa: E402
import attribution  # noqa: E402
import log as runlog  # noqa: E402
import revisit  # noqa: E402
from check_duplicates import CLAIM_RE, NOT_READY_LABEL_RE  # noqa: E402
from common import parse_simple_yaml  # noqa: E402
from discover import (  # noqa: E402
    HELP_LABEL_RE, classify_license_text, exclusion_reasons, harmful_matches, score, growth_momentum,
)
from trending import language_slug, parse_trending  # noqa: E402


class YamlTests(unittest.TestCase):
    def test_example_config_parses(self):
        text = (Path(__file__).resolve().parent.parent / "config.example.yaml").read_text()
        cfg = parse_simple_yaml(text)
        self.assertEqual(cfg["min_stars"], 500)
        self.assertEqual(cfg["languages"], [])
        self.assertIsNone(cfg["max_stars"])
        self.assertFalse(cfg["allow_disclosure_only_ai_policies"])
        self.assertEqual(cfg["workdir"], "~/oss-contributor/repos")

    def test_lists_and_comments(self):
        cfg = parse_simple_yaml(
            "languages: [python, 'type script']  # inline\n"
            "topics:\n  - cli\n  - \"web # framework\"\n"
            "max_prs_per_day: 2\n"
        )
        self.assertEqual(cfg["languages"], ["python", "type script"])
        self.assertEqual(cfg["topics"], ["cli", "web # framework"])
        self.assertEqual(cfg["max_prs_per_day"], 2)


class AiPolicyTests(unittest.TestCase):
    def verdict(self, text, path="CONTRIBUTING.md", allow=False):
        return ai_policy.scan_texts({path: text}, allow)["verdict"]

    def test_forbids(self):
        for text in [
            "We do not accept AI-generated contributions.",
            "Pull requests written with ChatGPT or Copilot will be closed without review.",
            "AI generated code is not allowed in this project.",
            "Please don't submit PRs created by LLMs.",
            "- [ ] I did not use AI tools to write this patch",
        ]:
            self.assertEqual(self.verdict(text), "forbids", text)

    def test_restricts(self):
        self.assertEqual(self.verdict("AI-assisted contributions are only accepted with prior approval "
                                      "from a maintainer."), "restricts")
        self.assertEqual(self.verdict("Use of AI tools is strongly discouraged for contributions."), "restricts")

    def test_disclosure(self):
        text = "If you used AI tools for your contribution, you must disclose it in the PR description."
        self.assertEqual(self.verdict(text), "restricts")
        self.assertEqual(self.verdict(text, allow=True), "mentions")

    def test_disclosure_form_in_pr_template(self):
        text = ("##### Was generative AI tooling used to co-author this PR?\n\n"
                "- [ ] Yes (please specify the tool below)\n\nGenerated-by: [Tool Name]\n")
        self.assertEqual(self.verdict(text, path=".github/PULL_REQUEST_TEMPLATE.md"), "restricts")
        self.assertEqual(self.verdict(text, path=".github/PULL_REQUEST_TEMPLATE.md", allow=True), "mentions")

    def test_ai_project_readme_is_not_a_policy(self):
        text = ("# FastAI helper\n\nA library for building AI models and training LLMs quickly. "
                "It supports GPT-2 and Gemini embeddings.\n\n## Fast inference for LLMs\n\n"
                "Grown into one of the most active open-source AI projects, maintained by many contributors.\n")
        self.assertEqual(self.verdict(text, path="README.md"), "none")
        # A friendly mention is surfaced for the agent to read, never treated as a ban.
        friendly = "Active contributors are eligible for coding agent sponsorship, including Claude Code."
        self.assertEqual(self.verdict(friendly, path="README.md"), "mentions")

    def test_nothing(self):
        self.assertEqual(self.verdict("Run the tests with pytest before opening a pull request."), "none")

    def test_local_scan(self):
        with tempfile.TemporaryDirectory() as d:
            Path(d, ".github").mkdir()
            Path(d, ".github", "CONTRIBUTING.md").write_text("AI-generated pull requests will be rejected.")
            Path(d, "src").mkdir()
            Path(d, "src", "README.md").write_text("We reject AI-generated code.")  # package README: ignored
            texts = ai_policy.local_texts(Path(d))
            self.assertEqual(list(texts), [os.path.join(".github", "CONTRIBUTING.md")])
            self.assertEqual(ai_policy.scan_texts(texts)["verdict"], "forbids")


class RegexTests(unittest.TestCase):
    def test_claims(self):
        for text in ["Hi, I'd like to work on this!", "Can I take this one?", "Please assign this to me",
                     "I'm working on this", "I've opened a PR"]:
            self.assertTrue(CLAIM_RE.search(text), text)
        for text in ["This still happens on 2.0", "Thanks for the report", "I think the fix is in parser.py"]:
            self.assertFalse(CLAIM_RE.search(text), text)

    def test_labels(self):
        for name in ["good first issue", "Good First Issue", "help wanted", "status: help-wanted",
                     "good-first-issue", "first-timers-only"]:
            self.assertTrue(HELP_LABEL_RE.search(name), name)
        self.assertFalse(HELP_LABEL_RE.search("bug"))
        for name in ["needs discussion", "status: blocked", "wontfix", "needs-triage"]:
            self.assertTrue(NOT_READY_LABEL_RE.search(name), name)
        self.assertFalse(NOT_READY_LABEL_RE.search("good first issue"))

    def test_harmful(self):
        self.assertIn("keylogger", harmful_matches("A python keylogger for windows", []))
        self.assertIn("instagram scraper", harmful_matches("fast instagram-scraper for profiles", []))
        self.assertEqual(harmful_matches("cheat sheets for developers; ratatui widgets; migrate", []), [])
        self.assertEqual(harmful_matches("Strategy pattern and spyglass", []), [])


def sample_repo(**over):
    r = {
        "repo": "o/n", "archived": False, "issues_enabled": True, "stars": 3000, "forks": 300,
        "license": "MIT", "osi_license": True, "code_of_conduct": True, "contributing": True,
        "commits_30d": 40, "help_issues_open": 12, "outside_prs_merged_90d": 9, "outside_authors_90d": 6,
        "response": {"samples": 10, "responded_ratio": 0.8, "median_response_hours": 20},
        "ai_policy": {"verdict": "none"}, "harmful_keywords": [],
        "language": "Python", "topics": ["cli"], "size_kb": 5000,
        "momentum": {"forks_7d": 2, "forks_30d": 6, "growth_30d": 0.02},
        "trending_today": None,
    }
    r.update(over)
    return r


class ScoringTests(unittest.TestCase):
    cfg = {"require_contributing": True, "min_commits_30d": 5}

    def test_good_repo_passes(self):
        self.assertEqual(exclusion_reasons(sample_repo(), self.cfg, 500), [])

    def test_exclusions(self):
        bad = sample_repo(osi_license=False, license="NOASSERTION",
                          ai_policy={"verdict": "forbids"}, commits_30d=1,
                          response={"samples": 10, "responded_ratio": 0.1, "median_response_hours": 500})
        reasons = " | ".join(exclusion_reasons(bad, self.cfg, 500))
        for part in ["license", "AI policy", "commits", "rarely respond"]:
            self.assertIn(part, reasons)

    def test_no_beginner_issues_or_coc_is_not_an_exclusion(self):
        r = sample_repo(help_issues_open=0, code_of_conduct=False)
        self.assertEqual(exclusion_reasons(r, self.cfg, 500), [])
        self.assertIn("code of conduct",
                      " ".join(exclusion_reasons(r, {**self.cfg, "require_code_of_conduct": True}, 500)))

    def test_beginner_issues_and_trending_raise_score(self):
        base = score(sample_repo(help_issues_open=0), 500)
        self.assertGreater(score(sample_repo(help_issues_open=5), 500), base)
        self.assertGreater(score(sample_repo(help_issues_open=0, trending_today={"rank": 3}), 500), base)
        hot = {"forks_7d": 120, "forks_30d": 300, "growth_30d": 0.5}
        self.assertGreater(score(sample_repo(help_issues_open=0, momentum=hot), 500), base)

    def test_filters_apply_to_trending_repos(self):
        r = sample_repo(language="Rust", topics=["web"], size_kb=500_000)
        reasons = " | ".join(exclusion_reasons(
            r, self.cfg, 500, {"languages": ["python"], "topics": ["cli"], "size": "small"}))
        for part in ["language", "topics", "size"]:
            self.assertIn(part, reasons)

    def test_score_orders_sensibly(self):
        good = score(sample_repo(), 500)
        quiet = score(sample_repo(commits_30d=6, outside_authors_90d=1, help_issues_open=1,
                                  response={"samples": 10, "responded_ratio": 0.4, "median_response_hours": 300}), 500)
        self.assertGreater(good, quiet)
        self.assertLessEqual(score(sample_repo(trending_today={"rank": 1}, help_issues_open=50,
                                               outside_authors_90d=20, commits_30d=500), 500), 100)


class LicenseTests(unittest.TestCase):
    MIT_BODY = "Permission is hereby granted, free of charge, to any person obtaining a copy"

    def test_plain_osi(self):
        self.assertEqual(classify_license_text("MIT License\n\n" + self.MIT_BODY), ("MIT", True))

    def test_mit_with_enterprise_folder(self):
        text = ('Portions of this software are licensed as follows:\n- All content under any "ee/" directory '
                'is licensed under the Enterprise license.\n- Everything else is under the "MIT Expat" '
                "license.\n\n" + self.MIT_BODY)
        self.assertTrue(classify_license_text(text)[1])

    def test_choice_including_agpl(self):
        text = ('Source code in this repository is covered by (i) a triple license under the "GNU Affero General '
                'Public License v3.0 only", the "Server Side Public License, v 1", and the "Elastic License 2.0", '
                'or (ii) an "Apache License 2.0" compatible license')
        lic, osi = classify_license_text(text)
        self.assertTrue(osi, lic)

    def test_source_available_rejected(self):
        self.assertFalse(classify_license_text("Elastic License 2.0 (ELv2)\n\n## Acceptance ...")[1])
        self.assertFalse(classify_license_text("# PolyForm Noncommercial License 1.0.0\n...")[1])
        self.assertFalse(classify_license_text(
            '"Commons Clause" License Condition v1.0\n\nApache License, Version 2.0 ...')[1])
        self.assertEqual(classify_license_text("All rights reserved."), (None, False))


class TrendingTests(unittest.TestCase):
    HTML = """
    <article class="Box-row">
      <h2 class="h3 lh-condensed"><a href="/acme/rocket" class="Link">acme / rocket</a></h2>
      <span itemprop="programmingLanguage">Rust</span>
      <span class="d-inline-block float-sm-right">1,234 stars today</span>
    </article>
    <article class="Box-row">
      <h2 class="h3 lh-condensed"><a href="/foo/bar.js" class="Link">foo / bar.js</a></h2>
      <span class="d-inline-block float-sm-right">56 stars today</span>
    </article>"""

    def test_parse(self):
        repos = parse_trending(self.HTML)
        self.assertEqual([r["repo"] for r in repos], ["acme/rocket", "foo/bar.js"])
        self.assertEqual(repos[0]["stars_today"], 1234)
        self.assertEqual(repos[0]["language"], "Rust")
        self.assertIsNone(repos[1]["language"])
        self.assertEqual(parse_trending("<html>layout changed</html>"), [])

    def test_language_slug(self):
        self.assertEqual(language_slug("C++"), "c++")
        self.assertEqual(language_slug("C#"), "c%23")
        self.assertEqual(language_slug("Jupyter Notebook"), "jupyter-notebook")

    def test_momentum(self):
        from datetime import timedelta
        from common import iso, now_utc
        now = now_utc()
        # 100 forks in the last 2 days: the 7-day count is extrapolated.
        burst = [iso(now - timedelta(hours=h * 0.48)) for h in range(100)]
        m = growth_momentum(burst, 1000, iso(now - timedelta(days=700)))
        self.assertTrue(m["estimated"])
        self.assertGreater(m["forks_7d"], 300)
        self.assertGreater(m["growth_30d"], 0.5)
        # 30 forks spread over 60 days: exact counts, slower than usual.
        slow = [iso(now - timedelta(days=d * 2)) for d in range(30)]
        m = growth_momentum(slow, 30, iso(now - timedelta(days=60)))
        self.assertFalse(m["estimated"])
        self.assertEqual(m["forks_7d"], 4)


class AttributionTests(unittest.TestCase):
    ME = "123+me@users.noreply.github.com"

    def git(self, *args, env=None):
        import subprocess
        subprocess.run(["git", "-C", self.dir, *args], check=True, capture_output=True,
                       env={**os.environ, **(env or {})})

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = self.tmp.name
        self.git("init", "-q")
        self.git("config", "user.name", "Me")
        self.git("config", "user.email", self.ME)
        self.git("commit", "-q", "--allow-empty", "-m", "base")
        self.git("tag", "base")

    def tearDown(self):
        self.tmp.cleanup()

    def test_clean_commits_pass(self):
        self.git("commit", "-q", "--allow-empty", "-m", "Fix parser\n\nSigned-off-by: Me <%s>" % self.ME)
        self.assertEqual(attribution.commit_problems(self.dir, "base", self.ME), [])

    def test_co_author_and_footer_fail(self):
        self.git("commit", "-q", "--allow-empty", "-m",
                 "Fix\n\n🤖 Generated with [Claude Code](https://claude.com/claude-code)\n\n"
                 "Co-Authored-By: Claude <noreply@anthropic.com>")
        problems = " | ".join(attribution.commit_problems(self.dir, "base", self.ME))
        self.assertIn("Co-authored-by", problems)
        self.assertIn("Generated with", problems)

    def test_other_author_fails(self):
        self.git("commit", "-q", "--allow-empty", "-m", "x",
                 env={"GIT_AUTHOR_NAME": "Claude", "GIT_AUTHOR_EMAIL": "noreply@anthropic.com"})
        problems = " | ".join(attribution.commit_problems(self.dir, "base", self.ME))
        self.assertIn("author is Claude", problems)
        self.assertIn("AI tool", problems)

    def test_body(self):
        disclosure = ("## AI assistance\n\nThis change was prepared with an AI coding assistant (Claude Code).\n"
                      "I reviewed the diff and the test results before opening this PR.")
        self.assertEqual(attribution.body_problems(disclosure), [])
        self.assertTrue(attribution.body_problems(disclosure + "\n\n🤖 Generated with [Claude Code](https://x)"))
        self.assertTrue(attribution.body_problems(disclosure + "\n\nCo-authored-by: Codex <x@openai.com>"))


class RevisitTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.cfg = {"state_dir": self.tmp.name}
        os.environ["OSS_CONTRIB_STATE_DIR"] = self.tmp.name

    def tearDown(self):
        os.environ.pop("OSS_CONTRIB_STATE_DIR", None)
        self.tmp.cleanup()

    def test_contributed_repos_skip_cooldown(self):
        runlog.append_event("a/skipped", "skipped", "nothing to do", cfg=self.cfg)
        runlog.append_event("b/contrib", "started", cfg=self.cfg)
        runlog.append_event("b/contrib", "pr_opened", "fix", "https://github.com/b/contrib/pull/1", cfg=self.cfg)
        recent = runlog.recent_repos(90, self.cfg)
        self.assertIn("a/skipped", recent)
        self.assertNotIn("b/contrib", recent)
        self.assertEqual(list(runlog.contributions(self.cfg)), ["b/contrib"])

    def test_notes(self):
        self.assertEqual(runlog.read_notes("o/n", self.cfg), "")
        p = runlog.notes_path("O/N", self.cfg)
        p.write_text("# o/n\n\nsetup: make test\n")
        self.assertIn("make test", runlog.read_notes("o/n", self.cfg))
        self.assertTrue(str(p).endswith("o__n.md"))

    def test_decide(self):
        merged = {"state": "merged", "url": "u1"}
        closed = {"state": "closed", "url": "u2"}
        self.assertEqual(revisit.decide([], [merged], 0, 1, 3)[0], "ready")
        self.assertEqual(revisit.decide([], [merged], 1, 1, 3)[0], "wait")
        self.assertEqual(revisit.decide([], [merged], 1, 0, 3)[0], "ready")  # 0 = no limit
        self.assertEqual(revisit.decide([], [merged, closed], 0, 1, 3)[0], "stop")
        self.assertEqual(revisit.decide(["AI policy forbids AI contributions"], [merged], 0, 1, 3)[0], "stop")
        self.assertEqual(revisit.decide([], [], 0, 1, 0)[0], "ready")  # only an issue was opened


if __name__ == "__main__":
    unittest.main()
