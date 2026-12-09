"""Offline tests for the helpers (no network, no gh). Run: python3 -m unittest discover tests"""

import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import ai_policy  # noqa: E402
from check_duplicates import CLAIM_RE, NOT_READY_LABEL_RE  # noqa: E402
from common import parse_simple_yaml  # noqa: E402
from discover import HELP_LABEL_RE, exclusion_reasons, harmful_matches, score  # noqa: E402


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
    }
    r.update(over)
    return r


class ScoringTests(unittest.TestCase):
    cfg = {"require_code_of_conduct": True, "require_contributing": True, "min_commits_30d": 5}

    def test_good_repo_passes(self):
        self.assertEqual(exclusion_reasons(sample_repo(), self.cfg, 500), [])

    def test_exclusions(self):
        bad = sample_repo(osi_license=False, license="NOASSERTION", code_of_conduct=False,
                          ai_policy={"verdict": "forbids"}, commits_30d=1,
                          response={"samples": 10, "responded_ratio": 0.1, "median_response_hours": 500})
        reasons = " | ".join(exclusion_reasons(bad, self.cfg, 500))
        for part in ["license", "code of conduct", "AI policy", "commits", "rarely respond"]:
            self.assertIn(part, reasons)

    def test_score_orders_sensibly(self):
        good = score(sample_repo(), 500)
        quiet = score(sample_repo(commits_30d=6, outside_authors_90d=1, help_issues_open=1,
                                  response={"samples": 10, "responded_ratio": 0.4, "median_response_hours": 300}), 500)
        self.assertGreater(good, quiet)
        self.assertLessEqual(good, 100)


if __name__ == "__main__":
    unittest.main()
