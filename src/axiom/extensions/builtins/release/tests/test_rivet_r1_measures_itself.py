# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""RIVET measures itself (R1, #2390): the four numbers, why a ready pull request waited, the fleet.

The ledger recorded the lander's decisions about pull requests, but not the passes that
stopped before deciding anything, nor the landings people made by hand; so a ready, green
pull request that waited fifteen minutes and was merged by hand left no record at all.

Acceptance rows:

- R1-C1  a pass that stops (kill switch, release lock, red main, batching) is a ``stop``
         record, a pass that runs is a ``go``; each is written only when it changes
- R1-C2  hold reasons the lander wrote as one vague code are told apart
- R1-C3  ingest records a merge a person made, once, with its ready time; never a bot's,
         never one RIVET already recorded landing
- R1-C4  the report: ready to main (p50, p90; by RIVET, by hand), holds by reason with time
         held and how many green, fixer success and spend against the cap, revert rate, stops
- R1-C5  each slow landing lists the holds and stops that explain its wait, or says none did
- R1-C6  "no data" wherever a number has nothing under it, never zero
- R1-C7  ``release.ledger_report`` reads gold, is a read on CLI and MCP, and covers the fleet
- R1-C8  the gold view ``gold.rivet_decisions`` projects the ledger table (real Postgres)
- R1-C9  ingest covers a fleet: named repositories, every repository of named owners
- R1-C10 the schedule is hosted, hourly, and inert until ``release ledger-arm`` names a fleet
- R1-C11 the action records the pull requests it keeps from the pass
"""

from __future__ import annotations

import contextlib
import logging
import sys
import tomllib
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from axiom.extensions.builtins.release import cli
from axiom.extensions.builtins.release import skills as release_skills
from axiom.extensions.builtins.release.lander import decision_db as DB
from axiom.extensions.builtins.release.lander import decision_ingest as I
from axiom.extensions.builtins.release.lander import decisions as D
from axiom.extensions.builtins.release.lander import ledger_report as R
from axiom.extensions.builtins.release.lander.actor import ActorOutcome, ActorResult
from axiom.extensions.builtins.release.lander.model import OpenPull
from axiom.infra.skills import SkillContext, SkillRegistry

REPO = "example/repo"
OTHER = "example/other"
NOW = datetime(2026, 1, 10, 12, 0, tzinfo=UTC)
HEAD = "a" * 40
RELEASE = Path(D.__file__).resolve().parents[1]
ROOT = RELEASE.parents[4]


@pytest.fixture(autouse=True)
def _no_ambient_database(monkeypatch):
    monkeypatch.delenv("AXIOM_DB_URL", raising=False)


@pytest.fixture()
def db_store():
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from sqlalchemy.pool import StaticPool

    from axiom.extensions.builtins.release.db_models import Base

    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False)

    @contextlib.contextmanager
    def provider():
        session = factory()
        try:
            yield session
        finally:
            session.close()

    DB.set_provider(provider)
    yield DB.DbDecisionLedger()
    DB.reset_provider()


@pytest.fixture()
def registry():
    reg = SkillRegistry()
    release_skills.bind(reg)
    return reg


def _ctx(registry, tmp_path) -> SkillContext:
    return SkillContext(registry=registry, state_dir=tmp_path, logger=logging.getLogger("t"), user_prompt=None)


def _at(minutes: float) -> datetime:
    return NOW + timedelta(minutes=minutes)


def _r(decision: str, pr: int, minutes: float, *, repo: str = REPO, **fields) -> D.DecisionRecord:
    base = {
        "repo": repo,
        "pr": pr,
        "head_sha": HEAD,
        "decision": decision,
        "reason_code": "",
        "decided_at": _at(minutes).isoformat(),
        "id": f"{repo}-{decision}-{pr}-{minutes}",
    }
    base.update(fields)
    return D.DecisionRecord(**base)


def _land(pr: int, minutes: float, ready: float, **fields) -> D.DecisionRecord:
    return _r("land", pr, minutes, ready_at=_at(ready).isoformat(), **fields)


def _pull(number: int = 7) -> OpenPull:
    return OpenPull(
        number=number, title="x", head_sha=HEAD, head_ref=f"f/{number}", author="a",
        created_at=NOW - timedelta(hours=1), checks="passing",
    )  # fmt: skip


# --- R1-C1 ----------------------------------------------------------------


def test_r1_c1_a_stopped_pass_is_one_stop_record(tmp_path):
    # No pull-request decision was made (the count says so); the pass's stop is the record.
    assert D.record_pass(tmp_path, REPO, [], ActorResult(stopped="kill-switch"), now=NOW) == 0
    (row,) = D.JsonlDecisionLedger(tmp_path).records()
    assert (row.pr, row.decision, row.reason_code) == (D.PASS, "stop", "kill-switch")


def test_r1_c1_a_pass_that_runs_is_a_go_and_both_are_written_only_on_a_change(tmp_path):
    ran = ActorResult(outcomes=[ActorOutcome(7, "landed", "", "", HEAD, ("land",))])
    D.record_pass(tmp_path, REPO, [_pull()], ran, now=_at(0))
    D.record_pass(tmp_path, REPO, [], ActorResult(), now=_at(5))  # another go: repeats
    D.record_stop(tmp_path, REPO, "main-red", "main is red", head_sha="b" * 40, now=_at(10))
    D.record_stop(tmp_path, REPO, "main-red", "main is red", head_sha="b" * 40, now=_at(15))  # repeats
    D.record_stop(tmp_path, REPO, "main-red", "main is red", head_sha="c" * 40, now=_at(20))  # another red head
    D.record_pass(tmp_path, REPO, [], ActorResult(), now=_at(25))
    passes = [(r.decision, r.reason_code, r.head_sha[:1]) for r in D.JsonlDecisionLedger(tmp_path).records() if r.pr == D.PASS]
    assert passes == [("go", "", ""), ("stop", "main-red", "b"), ("stop", "main-red", "c"), ("go", "", "")]


def test_r1_c1_land_act_records_the_stops_it_makes_before_the_actor():
    source = (RELEASE / "lander" / "skill.py").read_text(encoding="utf-8")
    for code in ("release-lock", "main-red", "batching"):
        assert f'record_stop(state_dir, repo or "local", "{code}"' in source


def test_r1_c1_a_stop_that_cannot_be_written_never_raises(tmp_path):
    class Broken:
        def records(self, repo=None):
            raise OSError("disk gone")

    assert D.record_stop(tmp_path, REPO, "main-red", writer=Broken(), now=NOW) == 0


def test_r1_c1_ingest_keeps_only_the_changes_of_stops_from_runs_that_remember_nothing(db_store):
    source = _Forge()
    go1 = D.pass_record(REPO, "go", decided_at=_at(0))
    stop1 = D.pass_record(REPO, "stop", code="main-red", head_sha="b", decided_at=_at(5))
    stop2 = D.pass_record(REPO, "stop", code="main-red", head_sha="b", decided_at=_at(10))
    go2 = D.pass_record(REPO, "go", decided_at=_at(20))
    for number, record in enumerate((go1, stop1, stop2, go2), start=1):
        source.add(number, [record])
    I.ingest(REPO, source, db_store, now=_at(30))
    assert [r.decision for r in db_store.records(REPO)] == ["go", "stop", "go"]


# --- R1-C2 ----------------------------------------------------------------


@pytest.mark.parametrize(
    ("status", "reason", "decision", "code"),
    [
        ("escalated", "fixer unavailable: model call failed: No usable LLM provider", "hold", "fixer-unavailable"),
        ("escalated", "unknown", "hold", "diagnosis-unknown"),
        ("escalated", "human_route", "hold", "human-route"),
        ("waiting", "auto-merge was turned off by someone", "hold", "auto-merge-off"),
        ("reran", "re-ran a stale or cancelled check", "rerun", "stale-red"),
    ],
)
def test_r1_c2_vague_holds_are_told_apart(status, reason, decision, code):
    assert D.decision_for(status, reason, ("diagnose", "escalate")) == (decision, code)


def test_r1_c2_the_closed_set_names_the_pass_records():
    assert {"stop", "go"} <= set(D.DECISIONS) and D.REPEATING == {"hold", "stop", "go"}


# --- R1-C3 ----------------------------------------------------------------


class _Forge:
    """Artifacts, merged pull requests and owners' repositories, in memory."""

    def __init__(self) -> None:
        self.rows: list[dict] = []
        self.blobs: dict[int, bytes] = {}
        self.merged: dict[str, list[dict]] = {}
        self.owned: dict[str, list[str]] = {}

    def add(self, artifact_id: int, records) -> None:
        import io
        import json
        import zipfile

        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w") as archive:
            archive.writestr("decisions.jsonl", "".join(json.dumps(r.to_dict()) + "\n" for r in records))
        self.rows.append({"id": artifact_id, "run_id": artifact_id, "expired": False})
        self.blobs[artifact_id] = buffer.getvalue()

    def list_artifacts(self, repo, name, *, newer_than=0):
        return list(reversed(self.rows)) if repo == REPO else []

    def download(self, repo, artifact_id):
        return self.blobs[artifact_id]

    def merged_pulls(self, repo):
        return list(self.merged.get(repo, []))

    def repos_of(self, owner):
        if owner not in self.owned:
            raise I.ArtifactUnavailable(f"{owner}: not found")
        return list(self.owned[owner])


def _merge(number: int, minutes: float, *, by: str = "a-person", bot: bool = False, created: float = -60, ready: float | None = None) -> dict:
    return {
        "number": number,
        "merged_at": _at(minutes).isoformat().replace("+00:00", "Z"),
        "created_at": _at(created).isoformat(),
        "ready_at": _at(ready).isoformat() if ready is not None else None,
        "head_sha": HEAD,
        "base_ref": "main",
        "author": "someone",
        "merged_by": by,
        "merged_by_bot": bot,
    }


def test_r1_c3_a_merge_a_person_made_is_a_landing_by_hand(db_store):
    forge = _Forge()
    forge.merged[REPO] = [_merge(5, 30, created=-60, ready=-20)]
    result = I.ingest(REPO, forge, db_store, now=_at(40))
    (row,) = db_store.records(REPO)
    assert result["by_person"] == 1
    assert (row.pr, row.decision, row.reason_code, row.actor) == (5, "land", D.BY_PERSON, "a-person")
    assert row.ready_at == _at(-20).isoformat() and row.decided_at == _at(30).isoformat()
    assert R.lander_of(row) == "person"


def test_r1_c3_the_ready_time_comes_from_the_landers_records_when_it_has_one(db_store):
    db_store.append([_r("hold", 5, 0, reason_code="batch-wait", ready_at=_at(-5).isoformat(), checks="passing")])
    forge = _Forge()
    forge.merged[REPO] = [_merge(5, 30)]
    I.ingest(REPO, forge, db_store, now=_at(40))
    landing = [r for r in db_store.records(REPO) if r.decision == "land"][0]
    assert landing.ready_at == _at(-5).isoformat() and "lander's records" in landing.reason


def test_r1_c3_a_bot_merge_or_one_rivet_recorded_or_an_old_one_is_not_recorded(db_store):
    db_store.append([_land(6, 10, 0)])
    forge = _Forge()
    forge.merged[REPO] = [_merge(5, 30, by="some-app", bot=True), _merge(6, 12), _merge(8, -60 * 24 * 30)]
    assert I.ingest(REPO, forge, db_store, now=_at(40))["by_person"] == 0


def test_r1_c3_reading_the_same_merge_again_adds_nothing(db_store):
    forge = _Forge()
    forge.merged[REPO] = [_merge(5, 30)]
    I.ingest(REPO, forge, db_store, now=_at(40))
    assert I.ingest(REPO, forge, db_store, now=_at(41))["by_person"] == 0
    assert len(db_store.records(REPO)) == 1


def test_r1_c3_the_forge_read_of_merges_names_who_merged():
    calls = []

    def runner(args):
        calls.append(args)
        return (
            b'{"data":{"repository":{"pullRequests":{"nodes":[{"number":3,"mergedAt":"2026-01-10T12:00:00Z",'
            b'"createdAt":"2026-01-10T11:00:00Z","isDraft":false,"headRefOid":"abc","baseRefName":"main",'
            b'"author":{"login":"x"},"mergedBy":{"__typename":"Bot","login":"rivet"},'
            b'"timelineItems":{"nodes":[{"createdAt":"2026-01-10T11:30:00Z"}]}}]}}}}'
        )

    (row,) = I.GhArtifacts(runner).merged_pulls(REPO)
    assert calls[0][0] == "graphql" and "owner=example" in calls[0] and "name=repo" in calls[0]
    assert row["merged_by_bot"] is True and row["ready_at"] == "2026-01-10T11:30:00Z"


# --- R1-C4 / C5 / C6 ------------------------------------------------------------


def _week() -> list[D.DecisionRecord]:
    return [
        D.pass_record(REPO, "go", decided_at=_at(0)),
        _r("hold", 1, 0, reason_code="batch-wait", checks="passing", ready_at=_at(0).isoformat()),
        _land(1, 40, 0),  # RIVET, 40 minutes, held by batch-wait the whole time
        _r("hold", 2, 0, reason_code="protected-path", checks="passing"),
        _land(2, 90, 0, actor="a-person", reason_code=D.BY_PERSON),  # by hand, 90 minutes
        _land(3, 10, 0),  # RIVET, 10 minutes: not slow
        D.pass_record(REPO, "stop", code="main-red", decided_at=_at(100)),
        D.pass_record(REPO, "go", decided_at=_at(130)),
        _land(4, 140, 95, actor="a-person", reason_code=D.BY_PERSON),  # waited through red main
        _land(5, 200, 170, actor="a-person", reason_code=D.BY_PERSON),  # nothing explains it
        _r("fix", 6, 0),
        _land(6, 50, 0),
        _r("fix", 7, 0),
        _r("hold", 7, 5, reason_code="fixer-handoff", checks="failing"),
        _r("revert", 3, 60, reason_code="broke-main"),
    ]


def test_r1_c4_ready_to_main_for_every_landing_and_by_who_landed_it():
    n = R.numbers(_week(), until=_at(240))
    assert n["lands"] == 6 and n["lands_by"] == {"rivet": 3, "person": 3}
    assert n["ready_to_main"]["rivet"] == {"count": 3, "p50_minutes": 40.0, "p90_minutes": 50.0}
    assert n["ready_to_main"]["person"]["p50_minutes"] == 45.0
    assert n["ready_to_main"]["all"]["count"] == 6


def test_r1_c4_holds_by_reason_with_time_held_and_green_pulls():
    n = R.numbers(_week(), until=_at(240))
    batch = n["holds_by_reason"]["batch-wait"]
    assert batch == {"pulls": 1, "minutes": 40.0, "median_minutes": 40.0, "still_held": 0, "green_pulls": 1}
    handoff = n["holds_by_reason"]["fixer-handoff"]
    assert handoff["still_held"] == 1 and handoff["minutes"] == 235.0 and handoff["green_pulls"] == 0


def test_r1_c4_fixer_success_and_spend_against_the_cap():
    n = R.numbers(_week(), until=_at(240), cap_usd=50.0)
    assert n["fixer"]["fixed_pulls"] == 2 and n["fixer"]["landed_after_fix"] == 1
    assert n["fixer"]["success_rate"] == 0.5 and n["fixer"]["handed_to_person"] == 1
    assert n["fixer"]["spend_usd"] is None and n["fixer"]["share_of_cap"] is None
    costed = R.numbers([_r("fix", 6, 0, cost_usd=2.5), _r("fix", 7, 1, cost_usd=10.0)], until=_at(5))
    assert costed["fixer"]["spend_usd"] == 12.5 and costed["fixer"]["share_of_cap"] == 0.25


def test_r1_c4_revert_rate_and_stops_by_reason():
    n = R.numbers(_week(), until=_at(240))
    assert n["reverted_lands"] == 1 and n["revert_rate"] == pytest.approx(1 / 6)
    assert n["stops_by_reason"] == {"main-red": {"count": 1, "minutes": 30.0}}


def test_r1_c5_each_slow_landing_says_why_it_waited_or_that_nothing_recorded_why():
    slow = {item["pr"]: item for item in R.numbers(_week(), until=_at(240), slow_minutes=15)["slow_landings"]}
    assert set(slow) == {1, 2, 4, 5, 6}
    assert slow[1]["holds"][0]["code"] == "batch-wait" and slow[1]["holds"][0]["checks"] == "passing"
    assert slow[2]["landed_by"] == "person" and slow[2]["holds"][0]["code"] == "protected-path"
    assert slow[4]["stops"] == [{"code": "main-red", "minutes": 30.0}] and slow[4]["explained"]
    assert slow[5]["explained"] is False
    text = "\n".join(R.render_numbers(REPO, R.numbers(_week(), until=_at(240))))
    assert "no lander decision recorded while it waited" in text and "batch-wait 40m (green)" in text


def test_r1_c6_no_data_is_said_plainly_never_zero():
    n = R.numbers([_r("hold", 1, 0, reason_code="draft")], until=_at(10))
    text = "\n".join(R.render_numbers(REPO, n))
    assert n["revert_rate"] is None and n["ready_to_main"]["all"]["p50_minutes"] is None
    assert n["fixer"]["success_rate"] is None
    assert "Ready to main: no data" in text and "Revert rate: no data" in text
    assert "Fixer: no data" in text and "Fixer spend: no data" in text and "$50 cap" in text
    report = R.build([], until=NOW, repos=[REPO])
    assert report["no_data"] == [REPO] and f"{REPO}: no data" in R.render(report)


def test_r1_c4_the_fleet_pools_every_repository_and_each_has_its_own():
    rows = _week() + [_land(9, 20, 0, repo=OTHER)]
    report = R.build(rows, until=_at(240), since=NOW - timedelta(days=14), repos=[REPO, OTHER, "example/quiet"])
    assert report["fleet"]["lands"] == 7 and set(report["repos"]) == {REPO, OTHER}
    assert report["no_data"] == ["example/quiet"]
    text = R.render(report)
    assert text.splitlines()[0].startswith("RIVET decision ledger") and "Fleet:" in text and "example/quiet: no data" in text


# --- R1-C7 ----------------------------------------------------------------


def test_r1_c7_the_report_verb_reads_records_and_says_where(registry, tmp_path):
    result = release_skills.ledger_report(
        {"_records": _week(), "since": "3650d", "repo": REPO}, _ctx(registry, tmp_path)
    )
    assert result.ok and result.value["repos"][REPO]["lands"] == 6
    assert "Read from: the records given" in result.value["text"]


def test_r1_c7_without_records_it_reads_the_gold_view_and_nothing_else():
    source = (RELEASE / "skills" / "__init__.py").read_text(encoding="utf-8")
    body = source[source.index("def ledger_report(") : source.index("def ledger_arm(")]
    assert "gold.records(" in body and "DbDecisionLedger" not in body and "lander_decisions" not in body
    ledger = source[source.index("def ledger(") : source.index("def _names(")]
    assert "gold.records(" in ledger and "DbDecisionLedger" not in ledger


def test_r1_c7_no_database_is_a_plain_error_not_a_traceback(registry, tmp_path, monkeypatch):
    from axiom.extensions.builtins.release import gold

    monkeypatch.setenv("AXIOM_DB_URL", "postgresql://axiom@127.0.0.1:1/refused")
    gold.forget()
    result = release_skills.ledger_report({"since": "14d"}, _ctx(registry, tmp_path))
    assert not result.ok and "gold.rivet_decisions" in result.errors[0]


def test_r1_c7_a_bad_window_is_refused(registry, tmp_path):
    assert not release_skills.ledger_report({"_records": [], "since": "two weeks"}, _ctx(registry, tmp_path)).ok


def test_r1_c7_the_report_is_a_read_on_cli_and_mcp(registry):
    spec = registry.spec("release.ledger_report")
    assert spec.effective_risk == "read" and spec.side_effects is False
    assert set(spec.surfaces) == {"cli", "mcp", "agent_tool"}


def test_r1_c7_the_cli_prints_the_report_and_needs_no_checkout(monkeypatch, capsys):
    monkeypatch.setattr(release_skills, "ledger_report", lambda p, c: release_skills.SkillResult(ok=True, value={"text": "THE REPORT"}))
    assert "ledger-report" in cli._NON_REPO_VERBS and "ledger-arm" in cli._NON_REPO_VERBS
    args = cli.build_parser().parse_args(["ledger-report", "--since", "14d", "--repo", REPO])
    assert args.since == "14d" and args.repo == REPO


# --- R1-C8 (real Postgres) ------------------------------------------------------


@pytest.fixture()
def release_pg(monkeypatch, real_postgres):
    import uuid

    from sqlalchemy import text

    from axiom.extensions.builtins.release import gold
    from axiom.extensions.builtins.release.db_models import Base
    from axiom.infra.db import normalize_extension_name, session_for

    monkeypatch.setenv("AXIOM_TEST_SCHEMA_SUFFIX", f"_t{uuid.uuid4().hex[:10]}")
    # The test's own suffixed schema, with the tables the models describe (the migration names
    # the node's schema, which a test never touches).
    with session_for("release") as session:
        session.execute(text(f'CREATE SCHEMA IF NOT EXISTS "{normalize_extension_name("release")}"'))
        session.commit()
        Base.metadata.create_all(session.connection())
        session.commit()
    DB.reset_provider()
    gold.forget()
    try:
        yield DB.DbDecisionLedger()
    finally:
        with session_for("release") as session:
            for name in ("release", "gold"):
                session.execute(text(f'DROP SCHEMA IF EXISTS "{normalize_extension_name(name)}" CASCADE'))
            session.commit()
        gold.forget()


def test_r1_c8_the_gold_view_projects_the_ledger_and_the_report_reads_it(release_pg, registry, tmp_path):
    from axiom.extensions.builtins.release import gold

    release_pg.append(_week() + [_land(9, 20, 0, repo=OTHER, cost_usd=1.25)])
    rows = gold.records(since=NOW - timedelta(days=1))
    assert len(rows) == len(_week()) + 1 and rows[0].decided_at <= rows[-1].decided_at
    assert {r.repo for r in gold.records(repos=[OTHER])} == {OTHER}
    from sqlalchemy import select

    with DB.session_scope() as session:
        v = gold.view()
        got = session.execute(select(v.c.actor, v.c.cost_usd, v.c.ready_at).where(v.c.repo == OTHER)).one()
    assert got[0] == "rivet" and got[1] == 1.25 and got[2] is not None
    result = release_skills.ledger_report({"since": "36500d"}, _ctx(registry, tmp_path))
    assert result.ok and result.value["source"] == "gold.rivet_decisions"
    assert result.value["fleet"]["lands"] == 7


# --- R1-C9 ----------------------------------------------------------------


def test_r1_c9_ingest_reads_named_repositories_and_every_repository_of_named_owners(registry, tmp_path, db_store):
    forge = _Forge()
    forge.add(1, [_land(1, 10, 0)])
    forge.owned["example"] = [REPO, OTHER]
    forge.merged[OTHER] = [_merge(4, 30)]
    result = release_skills.ledger_ingest(
        {"owners": "example,missing-owner", "repos": "example/third", "_source": forge, "_store": db_store, "_now": _at(40)},
        _ctx(registry, tmp_path),
    )
    assert result.ok
    assert [r["repo"] for r in result.value["repos"]] == [OTHER, REPO, "example/third"]
    assert result.value["added"] == 1 and result.value["by_person"] == 1
    assert any("missing-owner" in e for e in result.value["errors"])
    assert "3 repositories read" in result.value["text"]


# --- R1-C10 ---------------------------------------------------------------


def test_r1_c10_the_schedule_is_hosted_hourly_and_scheduled():
    manifest = tomllib.loads((RELEASE / "axiom-extension.toml").read_text(encoding="utf-8"))
    (block,) = [b for b in manifest["extension"]["schedule"] if b["action"] == "release.ledger_ingest"]
    assert block["hosted"] is True and block["params"] == {"scheduled": True}
    assert block["cadence"]["kind"] == "interval" and block["cadence"]["interval_seconds"] == 3600


def test_r1_c10_a_scheduled_run_on_a_node_nobody_armed_reads_nothing(registry, tmp_path):
    class NoCalls:
        def __getattr__(self, name):
            raise AssertionError(f"the forge was called: {name}")

    result = release_skills.ledger_ingest({"scheduled": True, "_source": NoCalls()}, _ctx(registry, tmp_path))
    assert result.ok and result.value["armed"] is False


def test_r1_c10_arming_writes_this_nodes_fleet_and_the_schedule_then_reads_it(registry, tmp_path, db_store):
    armed = release_skills.ledger_arm({"owners": "example", "repos": "example/third"}, _ctx(registry, tmp_path))
    assert armed.ok and I.read_fleet(tmp_path) == {"owners": ["example"], "repos": ["example/third"]}
    forge = _Forge()
    forge.owned["example"] = [REPO]
    forge.add(1, [_land(1, 10, 0)])
    ran = release_skills.ledger_ingest({"scheduled": True, "_source": forge, "_store": db_store}, _ctx(registry, tmp_path))
    assert ran.ok and ran.value["added"] == 1
    off = release_skills.ledger_arm({"off": True}, _ctx(registry, tmp_path))
    assert off.ok and I.read_fleet(tmp_path) is None


def test_r1_c10_arming_needs_something_to_read_and_a_dry_run_writes_nothing(registry, tmp_path):
    assert not release_skills.ledger_arm({}, _ctx(registry, tmp_path)).ok
    assert not release_skills.ledger_arm({"repos": "no-slash"}, _ctx(registry, tmp_path)).ok
    assert release_skills.ledger_arm({"owners": "example", "dry_run": True}, _ctx(registry, tmp_path)).ok
    assert I.read_fleet(tmp_path) is None


def test_r1_c10_arming_is_a_write_on_the_cli_only(registry):
    spec = registry.spec("release.ledger_arm")
    assert spec.effective_risk == "reversible-write" and set(spec.surfaces) == {"cli"}


# --- R1-C11 ---------------------------------------------------------------


def test_r1_c11_the_action_records_the_pull_requests_it_keeps_from_the_pass(tmp_path):
    sys.path.insert(0, str(ROOT / "actions" / "rivet-land" / "scripts"))
    try:
        import rivet_remind
    finally:
        sys.path.pop(0)
    held = [(7, "waiting", "auto-merge was turned off by someone"), (8, "reran", "re-ran a stale or cancelled check")]
    rivet_remind.record_held_back(tmp_path, REPO, [_pull(7), _pull(8)], held)
    rows = [(r.pr, r.decision, r.reason_code) for r in D.JsonlDecisionLedger(tmp_path).records() if r.pr]
    assert rows == [(7, "hold", "auto-merge-off"), (8, "rerun", "stale-red")]
