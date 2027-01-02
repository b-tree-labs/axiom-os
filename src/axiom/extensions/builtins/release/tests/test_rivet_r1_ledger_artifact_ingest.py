# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""The decision ledger outlives a workflow run (R1, #2390): upload, ingest, read, and reverts.

A lander that runs as a forge workflow starts every run with an empty state directory, so
its decision records lasted one run. Each run now uploads them as a short-lived artifact
with one fixed name; a node ingests those artifacts into the release extension's own
database schema; ``release.ledger`` reads the database when there is one.

Acceptance rows:

- R1-B1  the records of a run are collected for upload; no records is not an error
- R1-B2  every workflow that decides uploads ``rivet-decisions``: 7 days, never failing the run
- R1-B3  every lander entry point records, because the actor itself does
- R1-B4  a database store behind the same two methods, in the extension's own schema
- R1-B5  ingest: new artifacts only, the same artifact twice adds nothing, a hold is one record
- R1-B6  ``axi release ledger-ingest`` is a write on the CLI only
- R1-B7  ``release.ledger`` reads the database when one is configured, else the file, and says which
- R1-B8  a revert RIVET makes is a record, so the revert rate is real
"""

from __future__ import annotations

import contextlib
import io
import json
import logging
import zipfile
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
import yaml

from axiom.extensions.builtins.release import auto_revert as AR
from axiom.extensions.builtins.release import cli
from axiom.extensions.builtins.release import skills as release_skills
from axiom.extensions.builtins.release.lander import decision_db as DB
from axiom.extensions.builtins.release.lander import decision_ingest as I
from axiom.extensions.builtins.release.lander import decisions as D
from axiom.extensions.builtins.release.lander.actor import ActorOutcome, ActorResult
from axiom.infra.skills import SkillContext, SkillRegistry

from .test_loop_s4_a_commit_that_breaks_main_is_reverted import CONFIG as REVERT_CONFIG
from .test_loop_s4_a_commit_that_breaks_main_is_reverted import REPO as REVERT_REPO
from .test_loop_s4_a_commit_that_breaks_main_is_reverted import Git, _real_red

REPO = "example/repo"
NOW = datetime(2026, 1, 10, 12, 0, tzinfo=UTC)
HEAD = "a" * 40
ROOT = Path(__file__).resolve().parents[6]
RELEASE = Path(D.__file__).resolve().parents[1]


@pytest.fixture(autouse=True)
def _no_ambient_database(monkeypatch):
    monkeypatch.delenv("AXIOM_DB_URL", raising=False)


@pytest.fixture()
def db_store():
    """The database store on a private in-memory SQLite database. Never a real one."""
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


def _record(decision: str, pr: int, *, at: datetime = NOW, **fields) -> D.DecisionRecord:
    base = {
        "repo": REPO,
        "pr": pr,
        "head_sha": HEAD,
        "decision": decision,
        "reason_code": "",
        "decided_at": at.isoformat(),
        "id": f"{decision}-{pr}-{int(at.timestamp())}",
    }
    base.update(fields)
    return D.DecisionRecord(**base)


def _zip(records, name: str = "decisions.jsonl") -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr(name, "".join(json.dumps(r.to_dict()) + "\n" for r in records))
    return buffer.getvalue()


class Artifacts:
    """The forge's artifact list and downloads, in memory."""

    def __init__(self) -> None:
        self.rows: list[dict] = []
        self.blobs: dict[int, bytes] = {}
        self.downloads: list[int] = []
        self.broken: set[int] = set()

    def add(self, artifact_id: int, records, *, run_id: int | None = None, expired: bool = False) -> None:
        self.rows.append({"id": artifact_id, "run_id": run_id or artifact_id * 10, "expired": expired})
        self.blobs[artifact_id] = _zip(records)

    def list_artifacts(self, repo: str, name: str, *, newer_than: int = 0) -> list[dict]:
        assert name == D.ARTIFACT_NAME
        return list(reversed(self.rows))  # the forge lists the newest first

    def download(self, repo: str, artifact_id: int) -> bytes:
        self.downloads.append(artifact_id)
        if artifact_id in self.broken:
            raise I.ArtifactUnavailable(f"artifact {artifact_id}: gone")
        return self.blobs[artifact_id]


# --- R1-B1 ----------------------------------------------------------------


def test_r1_b1_the_records_of_a_run_are_collected_for_upload(tmp_path):
    state, out = tmp_path / "state", tmp_path / "out"
    D.JsonlDecisionLedger(state).append([_record("land", 1)])
    copied = D.collect_for_upload(state, out)
    assert copied == out / "decisions.jsonl"
    assert copied.read_bytes() == D.ledger_path(state).read_bytes()


def test_r1_b1_no_records_or_an_empty_file_is_nothing_to_upload_and_no_error(tmp_path):
    state, out = tmp_path / "state", tmp_path / "out"
    assert D.collect_for_upload(state, out) is None
    D.ledger_path(state).parent.mkdir(parents=True)
    D.ledger_path(state).write_text("", encoding="utf-8")
    assert D.collect_for_upload(state, out) is None
    assert not (out / "decisions.jsonl").exists()


def test_r1_b1_the_module_entry_point_always_exits_zero(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("AXI_STATE_DIR", str(tmp_path / "state"))
    assert D.main(["--collect", str(tmp_path / "out")]) == 0
    assert "no decision records" in capsys.readouterr().out
    D.JsonlDecisionLedger(tmp_path / "state").append([_record("land", 1)])
    assert D.main(["--collect", str(tmp_path / "out")]) == 0
    assert (tmp_path / "out" / "decisions.jsonl").exists()
    assert D.main(["--collect", "/dev/null/not-a-folder"]) == 0


# --- R1-B2 ----------------------------------------------------------------


def _steps(path: Path, job: str | None) -> list[dict]:
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    return data["jobs"][job]["steps"] if job else data["runs"]["steps"]


@pytest.mark.parametrize(
    ("path", "job", "decides"),
    [
        (".github/workflows/rivet-lander.yml", "land", "Land eligible pull requests"),
        (".github/workflows/loop-auto-revert.yml", "auto-revert", "Judge the commit; revert only when AXIOM_AUTO_REVERT is 1"),
        ("actions/rivet-land/action.yml", None, "RIVET land"),
    ],
)
def test_r1_b2_each_workflow_that_decides_uploads_its_records(path, job, decides):
    steps = _steps(ROOT / path, job)
    names = [step.get("name") for step in steps]
    collect = next(step for step in steps if "lander.decisions --collect" in str(step.get("run", "")))
    upload = next(step for step in steps if str(step.get("with", {}).get("name")) == D.ARTIFACT_NAME)
    assert names.index(decides) < names.index(collect["name"]) < names.index(upload["name"])
    for step in (collect, upload):
        assert step["continue-on-error"] is True
        assert "always()" in step["if"]
    assert "upload-artifact@" in upload["uses"]
    settings = upload["with"]
    assert settings["retention-days"] == 7
    assert settings["if-no-files-found"] == "ignore"
    assert settings["overwrite"] is True
    assert str(settings["path"]).endswith("rivet-decisions/decisions.jsonl")
    assert "rivet-decisions" in collect["run"]


def test_r1_b2_the_artifact_has_one_fixed_name():
    assert D.ARTIFACT_NAME == "rivet-decisions"


# --- R1-B3 ----------------------------------------------------------------


def test_r1_b3_the_actor_records_so_every_entry_point_does(tmp_path):
    from axiom.extensions.builtins.release.lander import actor

    assert getattr(actor.run_actor, "__wrapped__", None) is not None

    class Config:
        land_method = "merge"

    @D.records_decisions
    def fake_actor(pulls, *, repo, config, state_dir, **_):
        return ActorResult(outcomes=[ActorOutcome(7, "landed", "", "", HEAD, ("verify", "land"))])

    result = fake_actor([], repo=REPO, config=Config(), state_dir=tmp_path)
    assert result.outcomes[0].status == "landed"
    rows = [r for r in D.JsonlDecisionLedger(tmp_path).records(REPO) if r.pr]
    assert [(r.pr, r.decision, r.land_method) for r in rows] == [(7, "land", "merge")]


def test_r1_b3_a_recorder_that_cannot_write_returns_the_actors_result_untouched():
    @D.records_decisions
    def fake_actor(pulls, **_):
        return ActorResult(outcomes=[ActorOutcome(7, "landed", "", "", HEAD, ())])

    assert fake_actor([]).outcomes[0].number == 7


def test_r1_b3_the_lander_names_the_recorder_exactly_once():
    lander = RELEASE / "lander"
    marks = [
        path.name
        for path in sorted(lander.glob("*.py"))
        if path.name != "decisions.py"
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip() == "@records_decisions" or "record_pass(" in line
    ]
    assert marks == ["actor.py"]


# --- R1-B4 ----------------------------------------------------------------


def test_r1_b4_the_database_store_has_the_same_two_methods(db_store):
    db_store.append([_record("land", 1), _record("hold", 2, reason_code="draft", repo="example/other")])
    assert sorted((r.repo, r.pr) for r in db_store.records()) == [("example/other", 2), (REPO, 1)]
    only = db_store.records(REPO)
    assert only == [_record("land", 1)]


def test_r1_b4_appending_the_same_record_twice_adds_nothing(db_store):
    assert db_store.append([_record("land", 1)]) == 1
    assert db_store.append([_record("land", 1), _record("land", 2)]) == 1
    assert [r.pr for r in db_store.records(REPO)] == [1, 2]


def test_r1_b4_a_record_with_no_id_is_keyed_on_what_it_says(db_store):
    bare = _record("land", 1, id="")
    assert db_store.append([bare]) == 1
    assert db_store.append([_record("land", 1, id="")]) == 0
    assert db_store.append([_record("land", 1, id="", at=NOW + timedelta(minutes=1))]) == 1


def test_r1_b4_records_come_back_in_the_order_they_were_decided(db_store):
    db_store.append([_record("land", 2, at=NOW + timedelta(hours=1)), _record("land", 1)])
    assert [r.pr for r in db_store.records(REPO)] == [1, 2]


def test_r1_b4_the_models_name_no_schema_and_the_migration_names_it_on_every_op():
    from axiom.extensions.builtins.release.db_models import EXTENSION_SCHEMA, DecisionRow, IngestCursor

    assert EXTENSION_SCHEMA == "release"
    assert DecisionRow.__table__.schema is None and IngestCursor.__table__.schema is None
    source = (RELEASE / "migrations" / "versions" / "0001_decision_ledger.py").read_text(encoding="utf-8")
    upgrade = source.split("def upgrade()")[1].split("def downgrade()")[0]
    ops = upgrade.count("op.create_table(") + upgrade.count("op.create_index(")
    assert ops == upgrade.count("schema=SCHEMA") == 4
    assert 'SCHEMA = "release"' in source and "public" not in source
    assert "drop" not in upgrade and "alter" not in upgrade.lower()


def test_r1_b4_the_manifest_declares_the_schema_and_its_migrations():
    import tomllib

    manifest = tomllib.loads((RELEASE / "axiom-extension.toml").read_text(encoding="utf-8"))
    assert manifest["database"] == {"needs_schema": True, "migrations_path": "migrations"}
    assert (RELEASE / "migrations" / "env.py").exists()


def test_r1_b4_the_migration_creates_the_tables_the_models_describe():
    """The migration's columns are the models' columns, read from the file: no database."""
    from axiom.extensions.builtins.release.db_models import Base

    source = (RELEASE / "migrations" / "versions" / "0001_decision_ledger.py").read_text(encoding="utf-8")
    for table in Base.metadata.sorted_tables:
        assert f'"{table.name}"' in source
        for column in table.columns:
            assert f'sa.Column("{column.name}"' in source, f"{table.name}.{column.name}"


# --- R1-B5 ----------------------------------------------------------------


def test_r1_b5_ingest_takes_new_artifacts_and_remembers_where_it_stopped(db_store):
    forge = Artifacts()
    forge.add(11, [_record("hold", 1, reason_code="draft")])
    forge.add(12, [_record("land", 1, at=NOW + timedelta(hours=1))])
    first = I.ingest(REPO, forge, db_store)
    assert (first["artifacts"], first["added"], first["last_artifact_id"], first["last_run_id"]) == (2, 2, 12, 120)
    assert forge.downloads == [11, 12]  # oldest first

    forge.add(13, [_record("land", 2, at=NOW + timedelta(hours=2))])
    second = I.ingest(REPO, forge, db_store)
    assert (second["artifacts"], second["added"]) == (1, 1)
    assert forge.downloads == [11, 12, 13]
    assert [r.pr for r in db_store.records(REPO)] == [1, 1, 2]


def test_r1_b5_nothing_new_downloads_nothing_and_adds_nothing(db_store):
    forge = Artifacts()
    forge.add(11, [_record("land", 1)])
    I.ingest(REPO, forge, db_store)
    again = I.ingest(REPO, forge, db_store)
    assert (again["artifacts"], again["added"]) == (0, 0)
    assert forge.downloads == [11]


def test_r1_b5_the_same_artifact_ingested_twice_adds_nothing_even_with_no_memory(db_store):
    forge = Artifacts()
    forge.add(11, [_record("hold", 1, reason_code="draft")])
    forge.add(12, [_record("hold", 1, reason_code="draft", at=NOW + timedelta(hours=1))])
    forge.add(13, [_record("land", 1, at=NOW + timedelta(hours=2))])
    assert I.ingest(REPO, forge, db_store)["added"] == 2
    before = db_store.records(REPO)
    again = I.ingest(REPO, forge, db_store, since_artifact_id=0)
    assert (again["artifacts"], again["added"]) == (3, 0)
    assert db_store.records(REPO) == before


def test_r1_b5_a_hold_repeated_by_runs_that_remember_nothing_is_one_record(db_store):
    forge = Artifacts()
    for step in range(4):
        forge.add(11 + step, [_record("hold", 1, reason_code="review-pending", at=NOW + timedelta(hours=step))])
    forge.add(20, [_record("hold", 1, reason_code="merge-conflict", at=NOW + timedelta(hours=9))])
    result = I.ingest(REPO, forge, db_store)
    assert (result["added"], result["unchanged_holds"]) == (2, 3)
    rows = db_store.records(REPO)
    assert [r.reason_code for r in rows] == ["review-pending", "merge-conflict"]
    assert rows[0].decided_at == NOW.isoformat()  # when the hold began


def test_r1_b5_an_expired_artifact_is_passed_over(db_store):
    forge = Artifacts()
    forge.add(11, [_record("land", 1)], expired=True)
    forge.add(12, [_record("land", 2)])
    result = I.ingest(REPO, forge, db_store)
    assert forge.downloads == [12]
    assert (result["added"], result["expired"], result["last_artifact_id"]) == (1, 1, 12)


def test_r1_b5_a_download_that_fails_stops_there_and_is_tried_again_next_time(db_store):
    forge = Artifacts()
    forge.add(11, [_record("land", 1)])
    forge.add(12, [_record("land", 2)])
    forge.add(13, [_record("land", 3)])
    forge.broken.add(12)
    result = I.ingest(REPO, forge, db_store)
    assert (result["added"], result["last_artifact_id"]) == (1, 11)
    assert result["errors"] and "12" in result["errors"][0]
    forge.broken.clear()
    assert I.ingest(REPO, forge, db_store)["added"] == 2


def test_r1_b5_records_for_another_repository_and_damaged_lines_are_left_out(db_store):
    forge = Artifacts()
    forge.add(11, [])
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr(
            "decisions.jsonl",
            json.dumps(_record("land", 1).to_dict())
            + "\nnot json\n"
            + json.dumps(_record("land", 9, repo="example/other").to_dict())
            + "\n",
        )
    forge.blobs[11] = buffer.getvalue()
    result = I.ingest(REPO, forge, db_store)
    assert (result["added"], result["skipped"]) == (1, 2)
    assert db_store.records() == [_record("land", 1)]


def test_r1_b5_a_file_that_is_not_an_archive_is_an_error_not_a_crash(db_store):
    forge = Artifacts()
    forge.add(11, [_record("land", 1)])
    forge.blobs[11] = b"not a zip"
    result = I.ingest(REPO, forge, db_store)
    assert result["added"] == 0 and result["errors"] and result["last_artifact_id"] == 0


def test_r1_b5_the_forge_calls_are_the_artifact_list_and_one_download():
    calls: list[list[str]] = []

    def runner(args: list[str]) -> bytes:
        calls.append(args)
        if args[-1].endswith("/zip"):
            return _zip([_record("land", 1)])
        return json.dumps({"artifacts": [
            {"id": 5, "expired": False, "workflow_run": {"id": 50}, "created_at": "x"},
            {"id": 4, "expired": True, "workflow_run": {"id": 40}, "created_at": "x"},
        ]}).encode()

    source = I.GhArtifacts(runner)
    rows = source.list_artifacts(REPO, D.ARTIFACT_NAME)
    assert rows == [{"id": 5, "run_id": 50, "expired": False}, {"id": 4, "run_id": 40, "expired": True}]
    assert calls[0] == [f"repos/{REPO}/actions/artifacts?name=rivet-decisions&per_page=100&page=1"]
    assert source.download(REPO, 5).startswith(b"PK")
    assert calls[1] == [f"repos/{REPO}/actions/artifacts/5/zip"]


def test_the_artifact_list_is_read_only_as_far_back_as_the_last_ingest():
    pages: list[int] = []

    def runner(args: list[str]) -> bytes:
        page = int(args[-1].rsplit("=", 1)[1])
        pages.append(page)
        ids = range(1000 - 100 * page, 900 - 100 * page, -1) if page <= 5 else ()
        return json.dumps({"artifacts": [{"id": i, "workflow_run": {"id": i}} for i in ids]}).encode()

    source = I.GhArtifacts(runner)
    rows = source.list_artifacts(REPO, D.ARTIFACT_NAME, newer_than=850)
    assert pages == [1, 2]
    assert {row["id"] for row in rows} >= set(range(851, 901))
    pages.clear()
    assert len(source.list_artifacts(REPO, D.ARTIFACT_NAME)) == 500
    assert pages == [1, 2, 3, 4, 5, 6]


def test_a_reached_reserve_is_reported_and_the_cursor_stays(db_store):
    from axiom.extensions.builtins.release.github_reads import ReserveReached

    def runner(args: list[str]) -> bytes:
        raise ReserveReached("kept for people")

    result = I.ingest(REPO, I.GhArtifacts(runner), db_store)
    assert result["errors"] == ["kept for people"] and result["last_artifact_id"] == 0


# --- R1-B6 ----------------------------------------------------------------


@pytest.fixture
def registry() -> SkillRegistry:
    reg = SkillRegistry()
    release_skills.bind(reg)
    return reg


def _ctx(registry, tmp_path) -> SkillContext:
    return SkillContext(registry=registry, state_dir=tmp_path, logger=logging.getLogger("t"))


def test_r1_b6_the_ingest_verb_runs_the_ingest_and_says_what_it_did(registry, tmp_path, db_store, capsys):
    forge = Artifacts()
    forge.add(11, [_record("land", 1)])
    params = {"repo": REPO, "_source": forge, "_store": db_store}
    result = release_skills.ledger_ingest(params, _ctx(registry, tmp_path))
    text = result.value["text"]
    assert result.ok and result.value["added"] == 1
    assert REPO in text and "1 new record" in text and "1 artifact" in text
    again = release_skills.ledger_ingest(params, _ctx(registry, tmp_path))
    assert again.ok and again.value["added"] == 0
    assert capsys.readouterr().out == ""  # the CLI prints, never the skill


def test_r1_b6_the_cli_prints_what_the_ingest_returns(tmp_path, db_store, monkeypatch, capsys):
    forge = Artifacts()
    forge.add(11, [_record("land", 1)])
    monkeypatch.setenv("AXI_STATE_DIR", str(tmp_path))
    monkeypatch.setattr(I, "GhArtifacts", lambda runner: forge)
    assert cli.main(["ledger-ingest", "--repo", REPO]) == 0
    assert "1 new record from 1 artifact" in capsys.readouterr().out
    assert cli.main(["ledger-ingest", "--repo", REPO, "--format", "json"]) == 0
    shown = json.loads(capsys.readouterr().out)
    assert shown["added"] == 0 and "text" not in shown


def test_r1_b6_an_ingest_that_could_not_finish_is_not_ok(registry, tmp_path, db_store, capsys):
    forge = Artifacts()
    forge.add(11, [_record("land", 1)])
    forge.broken.add(11)
    result = release_skills.ledger_ingest({"repo": REPO, "_source": forge, "_store": db_store}, _ctx(registry, tmp_path))
    capsys.readouterr()
    assert not result.ok and result.errors


def test_r1_b6_ingest_needs_a_repository(registry, tmp_path, db_store, capsys):
    result = release_skills.ledger_ingest({"repo": "local", "_store": db_store}, _ctx(registry, tmp_path))
    capsys.readouterr()
    assert not result.ok and "owner/name" in result.errors[0]


def test_r1_b6_the_ingest_is_a_write_on_the_cli_only(registry):
    spec = registry.spec("release.ledger_ingest")
    assert spec.effective_risk == "reversible-write" and spec.side_effects is True
    assert set(spec.surfaces) == {"cli"}
    assert set(spec.inputs) == {"repo", "repos", "owners", "scheduled", "format"}
    args = cli.build_parser().parse_args(["ledger-ingest", "--repo", REPO])
    assert (args.verb, args.repo) == ("ledger-ingest", REPO)
    assert "ledger-ingest" in cli._NON_REPO_VERBS


# --- R1-B7 ----------------------------------------------------------------


def test_r1_b7_with_no_database_configured_the_file_is_read_and_named(registry, tmp_path, capsys):
    D.JsonlDecisionLedger(tmp_path).append([_record("land", 1)])
    result = release_skills.ledger({"repo": REPO}, _ctx(registry, tmp_path))
    out = result.value["text"]
    assert result.value["source"] == "file" and result.value["lands"] == 1
    assert "decisions.jsonl" in out


def test_r1_b7_with_a_database_configured_the_database_is_read_and_named(registry, tmp_path, db_store, monkeypatch, capsys):
    monkeypatch.setenv("AXIOM_DB_URL", "postgresql://configured.invalid/db")
    D.JsonlDecisionLedger(tmp_path).append([_record("land", 1)])
    db_store.append([_record("land", 1), _record("land", 2)])
    # Serving reads gold (R1-C7): the database is read through the gold view, stood in for here.
    from axiom.extensions.builtins.release import gold

    monkeypatch.setattr(gold, "records", lambda repos=None, since=None, **_: db_store.records(repos[0]))
    result = release_skills.ledger({"repo": REPO}, _ctx(registry, tmp_path))
    out = result.value["text"]
    assert result.value["source"] == "database" and result.value["lands"] == 2
    assert "database" in out and "decisions.jsonl" not in out


def test_r1_b7_a_database_that_cannot_be_reached_falls_back_to_the_file_and_says_so(registry, tmp_path, monkeypatch, capsys):
    @contextlib.contextmanager
    def refuses():
        raise OSError("connection refused")
        yield  # pragma: no cover

    DB.set_provider(refuses)
    try:
        monkeypatch.setenv("AXIOM_DB_URL", "postgresql://configured.invalid/db")
        D.JsonlDecisionLedger(tmp_path).append([_record("land", 1)])
        result = release_skills.ledger({"repo": REPO}, _ctx(registry, tmp_path))
    finally:
        DB.reset_provider()
    out = result.value["text"]
    assert result.value["source"] == "file" and result.value["lands"] == 1
    assert "could not be read" in out and "decisions.jsonl" in out


# --- R1-B8 ----------------------------------------------------------------


def test_r1_b8_a_revert_rivet_makes_is_a_record_naming_the_pull_request(tmp_path):
    forge, git = _real_red(), Git()
    ledger = D.JsonlDecisionLedger(tmp_path)
    decision = AR.decide(forge, REVERT_CONFIG, REVERT_REPO, "c1")
    AR.carry_out(forge, REVERT_CONFIG, decision, git=git, act=True, sender=lambda r, a: None, ledger=ledger)
    (row,) = ledger.records(REVERT_REPO)
    assert (row.decision, row.pr, row.head_sha, row.reason_code) == ("revert", 41, "c1", "broke-main")
    assert row.status == "reverted" and "Unit Tests" in row.reason
    assert row.author == "dev-one" and row.source_run == "2"


def test_r1_b8_the_revert_rate_is_then_real(tmp_path):
    forge, git = _real_red(), Git()
    ledger = D.JsonlDecisionLedger(tmp_path)
    ledger.append([_record("land", 41, repo=REVERT_REPO), _record("land", 42, repo=REVERT_REPO)])
    decision = AR.decide(forge, REVERT_CONFIG, REVERT_REPO, "c1")
    AR.carry_out(forge, REVERT_CONFIG, decision, git=git, act=True, sender=lambda r, a: None, ledger=ledger)
    assert D.summarize(ledger.records(REVERT_REPO))["revert_rate"] == 0.5


def test_r1_b8_a_dry_run_and_a_revert_that_did_not_apply_record_nothing(tmp_path):
    ledger = D.JsonlDecisionLedger(tmp_path)
    forge = _real_red()
    AR.carry_out(forge, REVERT_CONFIG, AR.decide(forge, REVERT_CONFIG, REVERT_REPO, "c1"), git=Git(), act=False, ledger=ledger)
    forge = _real_red()
    AR.carry_out(
        forge, REVERT_CONFIG, AR.decide(forge, REVERT_CONFIG, REVERT_REPO, "c1"),
        git=Git(fail="conflict"), act=True, sender=lambda r, a: None, ledger=ledger,
    )
    assert ledger.records() == []


def test_r1_b8_a_ledger_that_fails_never_stops_the_revert():
    class Broken:
        def append(self, records):
            raise OSError("the store is away")

    forge, git = _real_red(), Git()
    decision = AR.decide(forge, REVERT_CONFIG, REVERT_REPO, "c1")
    AR.carry_out(forge, REVERT_CONFIG, decision, git=git, act=True, sender=lambda r, a: None, ledger=Broken())
    assert decision.revert_sha == "r1" and [i["labels"] for i in forge.issues][1:] == [["reverted-work"]]


def test_r1_b8_a_commit_that_names_no_pull_request_is_still_recorded():
    assert D.pull_number_from_subject("feat: widget (#41)") == 41
    assert D.pull_number_from_subject("Merge pull request #7 from example/branch") == 7
    assert D.pull_number_from_subject("a direct push") == 0
