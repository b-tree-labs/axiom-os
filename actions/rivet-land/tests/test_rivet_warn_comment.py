"""Contract for the Rivet lander config and comment."""

from __future__ import annotations

import re
import sys
import tomllib
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

from rivet_warn_comment import (  # noqa: E402
    fleet_lines,
    redact,
    sticky_comment_jq,
)

ACTION = Path(__file__).resolve().parents[1]


class RivetWarnCommentTest(unittest.TestCase):
    def test_redacts_webhook_material(self) -> None:
        raw = "handoff url https://hooks.example/fix key super-secret-value"
        cleaned = redact(raw, ["super-secret-value", "https://hooks.example/fix"])
        self.assertNotIn("super-secret-value", cleaned)
        self.assertNotIn("https://hooks.example/fix", cleaned)
        self.assertIn("[redacted]", cleaned)

    def test_sticky_comment_is_updated_in_place(self) -> None:
        expr = sticky_comment_jq()
        self.assertIn("contains", expr)
        self.assertIn("rivet-lander-warn", expr)
        source = (ACTION / "scripts" / "rivet_warn_comment.py").read_text(encoding="utf-8")
        self.assertIn('"-X"', source)
        self.assertIn('"PATCH"', source)
        self.assertIn("sticky_comment_jq()", source)

    def test_example_config_is_the_safe_default(self) -> None:
        text = (ACTION / "release-lander.example.toml").read_text()
        cfg = tomllib.loads(text)
        self.assertEqual(cfg["mode"], "warn")
        self.assertEqual(cfg["fix_provider"], "llm")
        self.assertEqual(cfg["fixer"]["max_attempts"], 2)
        self.assertEqual(set(cfg["fixer"]["commands"]), {"lint", "test"})
        self.assertEqual(cfg["claims"]["label"], "rivet:claimed")
        self.assertIn("do-not-merge", cfg["claims"]["foreign_labels"])
        # Tier 0 and the tier-1 fixer act unattended; protected paths still route to a person.
        self.assertEqual(cfg["raci"]["auto_allowed"], ["merge", "rerun", "update_branch", "repair"])
        self.assertNotIn("auto_approver", cfg["raci"])
        self.assertTrue(cfg["reminders"]["rerun_cancelled"])
        self.assertEqual(set(cfg["human_paths"]), {"pricing", "security", "data", "deploy"})
        self.assertNotIn("sk_", text)
        self.assertNotIn("ghp_", text)
        self.assertNotRegex(text, r"(?i)soilmetrix|benjaminbooth|janna")

    def test_action_is_least_privilege_and_names_no_one(self) -> None:
        text = (ACTION / "action.yml").read_text()
        for script in (
            "rivet_remind.py",
            "rivet_hold_check.py",
            "rivet_warn_comment.py",
            "verify_config.py",
        ):
            self.assertIn(script, text)
        for name in ("axiom-version", "config", "github-token", "owner", "act"):
            self.assertRegex(text, rf"(?m)^  {name}:")
        self.assertIn("axiom-os-lm==", text)
        self.assertIn("AXIOM_LANDER_KILL", text)
        self.assertIn("--stdout-only", text)
        self.assertNotIn("| tee ", text)
        self.assertNotIn("gh pr merge", text)
        self.assertNotIn("git push", text)
        self.assertNotRegex(text, r"(?i)soilmetrix|octo-owner")
        # Every action ref is pinned to a commit.
        for ref in re.findall(r"uses: (\S+)", text):
            self.assertRegex(ref, r"@[0-9a-f]{40}$")
        caller = (ACTION / "caller-example.yml").read_text()
        for event in (
            "pull_request:",
            "schedule:",
            "workflow_dispatch:",
            "issue_comment:",
            "pull_request_review:",
        ):
            self.assertIn(event, caller)
        self.assertIn("@rivet-land-v1", caller)
        self.assertIn("owner:", caller)

    def test_example_human_paths_hold_money_credentials_data_and_deploys(self) -> None:
        human_paths = tomllib.loads((ACTION / "release-lander.example.toml").read_text())[
            "human_paths"
        ]
        compiled = tuple(
            re.compile(pattern, re.IGNORECASE)
            for patterns in human_paths.values()
            for pattern in patterns
        )
        held = (
            "api/routes/billing.py",
            "api/routes/stripe_webhook.py",
            "api/routes/auth.py",
            "api/security/tokens.py",
            "credentials.json",
            "deployment/migrations/20260101_foo.py",
            "schema/users.sql",
            ".github/workflows/promote-prod.yml",
        )
        open_paths = (
            "docs/billing/notes.md",
            "docs/security/overview.md",
            "frontend/src/App.jsx",
            "README.md",
            "package.json",
            "Dockerfile",
            "tests/conftest.py",
            ".github/workflows/lint.yml",
        )
        for path in held:
            self.assertTrue(any(p.search(path) for p in compiled), path)
        for path in open_paths:
            self.assertFalse(any(p.search(path) for p in compiled), path)

    def test_fleet_lines_lists_every_actionable_pr_and_folds_drafts(self) -> None:
        """Drafts once filled an 8-row cap and hid a green, held PR ."""
        outcomes = [{"number": 3000 + i, "status": "held", "reason": "draft"} for i in range(9)]
        outcomes += [
            {"number": 2900 + i, "status": "held", "reason": "human_route"} for i in range(9)
        ]
        outcomes.append({"number": 2929, "status": "waiting", "reason": "protected:deploy"})
        _lead, bullets, _next = fleet_lines({"outcomes": outcomes})
        text = "\n".join(bullets)
        self.assertIn("#2929: protected:deploy.", text)
        for i in range(9):
            self.assertIn(f"#{2900 + i}: human route.", text)
        draft_lines = [line for line in bullets if "draft" in line.lower()]
        self.assertEqual(len(draft_lines), 1)
        self.assertTrue(draft_lines[0].startswith("- Drafts (9): "))
        self.assertIn("#3008", draft_lines[0])
        self.assertEqual(bullets[-1], draft_lines[0])


if __name__ == "__main__":
    unittest.main()


class CompositeContextTest(unittest.TestCase):
    """GitHub rejects a composite action that reads a context it cannot see. v0.70.40 read
    vars.AXIOM_LANDER_KILL and failed to load in every repo, so the caller passes them in."""

    def test_the_action_reads_no_context_a_composite_action_cannot_see(self) -> None:
        text = (ACTION / "action.yml").read_text()
        self.assertNotRegex(text, r"\$\{\{[^}]*\b(vars|secrets|matrix|needs|jobs)\.")

    def test_the_kill_switch_and_release_lock_are_inputs(self) -> None:
        text = (ACTION / "action.yml").read_text()
        for name in ("kill-switch", "release-lock"):
            self.assertRegex(text, rf"(?m)^  {name}:")
        caller = (ACTION / "caller-example.yml").read_text()
        self.assertIn("kill-switch: ${{ vars.AXIOM_LANDER_KILL }}", caller)
        self.assertIn("release-lock: ${{ vars.AXIOM_RELEASE_LOCK }}", caller)


class AppTokenTest(unittest.TestCase):
    """2026-11-20: merges made with the Actions token start no other workflow, so main's
    test gates never ran on what RIVET landed. With app-id and app-private-key the
    action lands as the RIVET GitHub App; without them it keeps the Actions token."""

    def test_the_app_token_is_minted_only_when_both_inputs_are_set(self) -> None:
        text = (ACTION / "action.yml").read_text()
        for name in ("app-id", "app-private-key"):
            self.assertRegex(text, rf"(?m)^  {name}:")
        self.assertIn("actions/create-github-app-token@", text)
        self.assertIn("inputs.app-id != '' && inputs.app-private-key != ''", text)

    def test_every_gh_token_uses_the_resolved_token(self) -> None:
        text = (ACTION / "action.yml").read_text()
        self.assertNotIn("GH_TOKEN: ${{ inputs.github-token }}", text)
        self.assertGreaterEqual(text.count("GH_TOKEN: ${{ steps.token.outputs.value }}"), 4)

    def test_the_caller_example_passes_the_app_credentials(self) -> None:
        caller = (ACTION / "caller-example.yml").read_text()
        self.assertIn("app-id: ${{ vars.RIVET_APP_ID }}", caller)
        self.assertIn("app-private-key: ${{ secrets.RIVET_APP_PRIVATE_KEY }}", caller)
