"""A pull request held by a review reaches the lander's fixer, and still cannot land.

Acceptance:
  RX-1 With the fixer taking findings, the pull requests the queue holds for a review go to the
       lander with those findings; everything else the queue kept out stays out.
  RX-2 Off, not acting, repair not allowed, or a package too old to know findings: nothing changes.
  RX-3 The queue refuses to land one whose findings are open, whatever its checks say.
"""

from __future__ import annotations

import builtins
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import rivet_remind  # noqa: E402
from test_rivet_findings import review, world  # noqa: E402
from test_rivet_queue import make_queue  # noqa: E402

from axiom.extensions.builtins.release.lander.config import parse_config  # noqa: E402
from axiom.extensions.builtins.release.lander.model import OpenPull  # noqa: E402

TOML = """
fix_provider = "llm"
[raci]
approvers = ["@ada:github"]
auto_allowed = ["merge", "repair"]
[fixer]
enabled = true
review_findings = true
"""


def lander(tmp_path, toml=TOML):
    path = tmp_path / "lander.toml"
    path.write_text(toml, encoding="utf-8")
    return parse_config(toml, source=str(path))


def pull(number, **over):
    return OpenPull(**{"number": number, "title": "t", "head_sha": f"sha{number}", "head_ref": "f",
                       "checks": "passing", **over})


def choose(gh, cfg, *, act=True):
    queue = SimpleNamespace(excluded={1, 2}, findings={1})
    client = lambda args: gh(args)  # noqa: E731
    return rivet_remind._for_lander(client, "octo/widgets", [pull(1), pull(2), pull(3)], queue, cfg, act=act)


def test_rx1_only_the_ones_held_by_a_review_go_with_their_findings(tmp_path):
    chosen = choose(world([review(commit="sha1")]), lander(tmp_path))
    assert [p.number for p in chosen] == [1, 3]
    assert [f.by for f in chosen[0].review_findings] == ["lee"]
    assert chosen[0].changes_requested_by == ("lee",)
    assert chosen[1].review_findings == ()


@pytest.mark.parametrize(
    ("toml", "act"),
    [
        (TOML.replace("review_findings = true", ""), True),
        (TOML.replace(', "repair"', ""), True),
        (TOML, False),
    ],
)
def test_rx2_otherwise_nothing_changes(tmp_path, toml, act):
    gh = world([review(commit="sha1")])
    assert [p.number for p in choose(gh, lander(tmp_path, toml), act=act)] == [3]
    assert gh.calls == []


def test_rx2_an_older_package_changes_nothing(tmp_path, monkeypatch):
    real = builtins.__import__

    def older(name, globals=None, locals=None, fromlist=(), level=0):
        if name.endswith(".lander") and "review_findings" in (fromlist or ()):
            raise ImportError(name)
        return real(name, globals, locals, fromlist, level)

    monkeypatch.setattr(builtins, "__import__", older)
    assert [p.number for p in choose(world([review(commit="sha1")]), lander(tmp_path))] == [3]


def test_rx3_the_queue_refuses_to_land_open_findings():
    gh = world([review()])
    queue = make_queue(gh)
    queue.prepare(None)
    assert queue.findings == {1}
    queue.reasons.clear()
    assert "review" in queue.may_land(1, "")


def test_rx1_the_landing_pass_uses_it():
    source = Path(rivet_remind.__file__).read_text(encoding="utf-8")
    assert "_for_lander(" in source.split("def run_land(")[1]
