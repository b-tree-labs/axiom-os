"""The RIVET Apps of each organization keep the same permissions and events."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

from rivet_app_parity import (  # noqa: E402
    REQUIRED,
    App,
    compare,
    gather,
    issue_action,
    parse_slugs,
    report_markdown,
)


def _app(slug: str, perms: dict[str, str] | None = None, events: tuple[str, ...] = ()) -> App:
    return App(slug=slug, permissions=dict(REQUIRED if perms is None else perms), events=events)


class RivetAppParityTest(unittest.TestCase):
    def test_slugs_are_split_trimmed_and_deduplicated(self) -> None:
        self.assertEqual(parse_slugs(" rivet-a, rivet-b ,,rivet-a "), ["rivet-a", "rivet-b"])
        self.assertEqual(parse_slugs(""), [])

    def test_identical_apps_have_no_findings(self) -> None:
        self.assertEqual(compare([_app("rivet-a"), _app("rivet-b")]), [])

    def test_a_permission_one_app_lacks_is_reported_with_both_values(self) -> None:
        lacking = dict(REQUIRED)
        del lacking["statuses"]
        findings = compare([_app("rivet-a"), _app("rivet-b", lacking)])
        self.assertIn("statuses: rivet-a=read, rivet-b=none", findings)

    def test_a_weaker_level_is_reported(self) -> None:
        weaker = dict(REQUIRED, checks="read")
        findings = compare([_app("rivet-a"), _app("rivet-b", weaker)])
        self.assertIn("checks: rivet-a=write, rivet-b=read", findings)

    def test_a_permission_both_apps_lack_is_reported_against_what_the_lander_needs(self) -> None:
        lacking = dict(REQUIRED)
        del lacking["workflows"]
        findings = compare([_app("rivet-a", lacking), _app("rivet-b", lacking)])
        self.assertIn("rivet-a lacks workflows: write, which the lander needs", findings)
        self.assertIn("rivet-b lacks workflows: write, which the lander needs", findings)

    def test_extra_permission_on_one_app_is_drift_too(self) -> None:
        extra = dict(REQUIRED, administration="write")
        findings = compare([_app("rivet-a"), _app("rivet-b", extra)])
        self.assertIn("administration: rivet-a=none, rivet-b=write", findings)

    def test_differing_events_are_reported(self) -> None:
        findings = compare([_app("rivet-a", events=("push",)), _app("rivet-b")])
        self.assertIn("events: rivet-a=push, rivet-b=(none)", findings)

    def test_a_single_app_is_still_checked_against_what_the_lander_needs(self) -> None:
        lacking = dict(REQUIRED)
        del lacking["checks"]
        self.assertEqual(
            compare([_app("rivet-a", lacking)]),
            ["rivet-a lacks checks: write, which the lander needs"],
        )

    def test_issue_is_opened_on_drift_and_closed_when_it_clears(self) -> None:
        self.assertEqual(issue_action(open_issue=None, findings=["x"]), "open")
        self.assertEqual(issue_action(open_issue=12, findings=["x"]), "update")
        self.assertEqual(issue_action(open_issue=12, findings=[]), "close")
        self.assertIsNone(issue_action(open_issue=None, findings=[]))

    def test_report_names_every_app_and_says_where_to_fix_it(self) -> None:
        text = report_markdown(
            [_app("rivet-a"), _app("rivet-b")], ["checks: rivet-a=write, rivet-b=read"]
        )
        self.assertIn("rivet-a", text)
        self.assertIn("rivet-b", text)
        self.assertIn("- checks: rivet-a=write, rivet-b=read", text)
        self.assertIn("Developer settings", text)
        clean = report_markdown([_app("rivet-a"), _app("rivet-b")], [])
        self.assertIn("match", clean)


class UnreadableAppTest(unittest.TestCase):
    def test_an_app_whose_record_cannot_be_read_is_a_finding_not_a_crash(self) -> None:
        def fetch(slug: str) -> App:
            if slug == "rivet-b":
                raise LookupError("HTTP 404")
            return _app(slug)

        apps, findings = gather(["rivet-a", "rivet-b"], fetch)
        self.assertEqual([a.slug for a in apps], ["rivet-a"])
        self.assertEqual(len(findings), 1)
        self.assertIn("cannot read rivet-b", findings[0])
        self.assertIn("Any account", findings[0])

    def test_readable_apps_are_compared_as_before(self) -> None:
        apps, findings = gather(["rivet-a", "rivet-b"], _app)
        self.assertEqual(len(apps), 2)
        self.assertEqual(findings, [])


if __name__ == "__main__":
    unittest.main()
