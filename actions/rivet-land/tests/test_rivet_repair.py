"""RIVET diagnoses before it repairs, in a job of its own, and learns from what happened.

Acceptance:
  RR-1 The memory outlives the runner: a second run knows what the first wrote. No database is
       touched on a hosted runner.
  RR-2 A memory another key signed is set aside and never read; two runs that save at once both keep
       their entries.
  RR-3 One failure has one signature on any commit; different failures, and logs that do not say
       what failed, never share one.
  RR-4 The log is read where the step failed, not at its end, which is the clean-up.
  RR-5 A cause confirmed twice is reused without a model; one wrong result stops that.
  RR-6 A runner fault, or a check red on main too, costs no model call and no repair.
  RR-7 A flaky test is re-run once per commit. Only a fixable fault of the pull request is repaired,
       with the diagnosis and past failures in the fixer's brief.
  RR-8 No answer from the model: nothing is repaired and nothing is remembered.
  RR-9 What happened next settles a diagnosis as right, wrong or unclear.
  RR-10 The control group does not see the memory, and the scorecard compares the two.
  RR-11 The landing pass starts the job only for a commit without a diagnosis, never without a
        key, and repairs nothing itself. Without a repair workflow it repairs as before.
  RR-12 On a node KEEL is asked first; on a hosted runner it is not.
  RR-14 Nothing that only helps can stop a repair: a memory that cannot be read, searched or saved,
        a report that fails, or one pull request that raises. A memory that could not be read is
        never written over.
  RR-13 Text that looks like a credential is not kept, and the App's key never reaches the job.
"""

from __future__ import annotations

import base64
import json
import re
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

ACTION = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ACTION / "scripts"))

import rivet_diagnose  # noqa: E402
import rivet_memory  # noqa: E402
import rivet_remind  # noqa: E402
import rivet_repair  # noqa: E402
import rivet_room  # noqa: E402

from axiom.extensions.builtins.release import llm_fixer  # noqa: E402
from axiom.extensions.builtins.release.fixes import Diagnosis, Fix  # noqa: E402
from axiom.extensions.builtins.release.lander.model import FailingCheck, OpenPull  # noqa: E402

SEED = rivet_memory.signing_seed("app key")
HEAD = "a" * 40
LOG = (
    "2026-12-30T01:02:03.1Z \x1b[36;1mpytest || echo ERROR: tests failed\x1b[0m\n"
    "2026-12-30T01:02:03.1Z FAILED tests/unit/test_a.py::test_login - AssertionError\n"
    "2026-12-30T01:02:04.1Z E   FATAL: password authentication failed for user octo\n"
    "2026-12-30T01:02:05.1Z ##[error]Process completed with exit code 1.\n"
    + "2026-12-30T01:02:06.1Z Set output 'ERROR count'\n" * 300
)


class GitHub:
    """The git API, in memory."""

    def __init__(self) -> None:
        self.refs: dict[str, str] = {}
        self.objects: dict[str, dict] = {}

    def __call__(self, method: str, path: str, body: dict | None):
        kind, _, rest = path.split("/git/")[1].partition("/")
        if method == "GET":
            if kind == "ref":
                return {"object": {"sha": self.refs[rest]}} if rest in self.refs else None
            return self.objects[rest]
        if kind == "refs":
            name = rest or body["ref"].removeprefix("refs/")
            self.refs[name] = body["sha"]
            return {}
        sha = f"{kind}{len(self.objects)}"
        self.objects[sha] = {**body, "tree": {"sha": body["tree"]}} if kind == "commits" else body
        return {"sha": sha}


def memory(tmp_path, hub=None, seed=SEED):
    where = tmp_path / f"m{len(list(tmp_path.iterdir()))}"
    return rivet_memory.RivetMemory(where, "octo/widgets", "octo", seed=seed, call=hub)


def note(mem, *, sign="s1", pr=1, sha=HEAD, cause=rivet_diagnose.THIS, why="a test cleared the environment", **more):
    more = {"checks": ("Unit tests",), "fixable": True, "source": "model", "action": rivet_repair.TOLD, **more}
    return mem.remember(sign=sign, pr=pr, sha=sha, cause=cause, why=why, **more)


def pull(number=7, sha=HEAD, checks="failing", log_url="https://github.com/octo/widgets/actions/runs/11/job/22", **more):
    failing = (FailingCheck("Unit tests", log_url, "FAILURE", "2026-12-30T02:00:00Z"),) if checks == "failing" else ()
    return OpenPull(number, "add login", sha, "feat/login", files=("src/a.py",), checks=checks,
                    failing_checks=failing, **more)


def verdict(cause=rivet_diagnose.THIS, fixable=True, confidence=0.9, why="The login test lost its setting."):
    return {"cause": cause, "fixable": fixable, "confidence": confidence, "why": why, "how": "Set it in conftest.py."}


@pytest.fixture(autouse=True)
def _no_database(monkeypatch):
    import axiom.infra.db as db

    def refuse(*a, **k):
        raise AssertionError("a hosted runner has no database")

    monkeypatch.setattr(db, "platform_db_url", refuse)


# -- memory --------------------------------------------------------------------
def test_the_next_runner_remembers(tmp_path):  # RR-1
    hub = GitHub()
    first = memory(tmp_path, hub)
    note(first)
    first.save()
    second = memory(tmp_path, hub)
    [episode] = second.episodes()
    second.settle(episode, rivet_memory.CONFIRMED, "Fixed by changing conftest.py.")
    second.save()
    [episode] = memory(tmp_path, hub).episodes()
    assert episode.result == rivet_memory.CONFIRMED and "conftest.py" in episode.line()
    assert list(hub.refs) == ["rivet/memory"]  # never a branch


def test_nothing_new_writes_nothing(tmp_path):
    hub = GitHub()
    memory(tmp_path, hub).save()
    assert not hub.refs


def test_another_keys_memory_is_set_aside(tmp_path, capsys):  # RR-2
    hub = GitHub()
    theirs = memory(tmp_path, hub, seed=rivet_memory.signing_seed("someone else"))
    note(theirs)
    theirs.save()
    kept = hub.refs["rivet/memory"]
    ours = memory(tmp_path, hub)
    assert ours.episodes() == [] and "not signed by its key" in capsys.readouterr().out
    note(ours)
    ours.save()
    assert kept in [sha for name, sha in hub.refs.items() if "set-aside" in name]


def test_a_changed_file_is_not_read(tmp_path):  # RR-2
    hub = GitHub()
    mem = memory(tmp_path, hub)
    note(mem)
    mem.save()
    blob = next(o for o in hub.objects.values() if b"environment" in base64.b64decode(o.get("content", "")))
    blob["content"] = base64.b64encode(base64.b64decode(blob["content"]).replace(b"environment", b"moon")).decode()
    assert memory(tmp_path, hub).episodes() == []


def test_two_runs_at_once_both_keep_their_entries(tmp_path):  # RR-2
    hub = GitHub()
    one, two = memory(tmp_path, hub), memory(tmp_path, hub)
    note(one, pr=1)
    note(two, pr=2)
    one.save()
    two.save()
    assert {e.content["pr"] for e in memory(tmp_path, hub).episodes()} == {1, 2}


def test_a_credential_is_not_kept(tmp_path):  # RR-13
    mem = memory(tmp_path)
    note(mem, excerpt="token ghp_" + "a1B2" * 9)
    assert "ghp_" not in json.dumps([e.content for e in mem.episodes()])


def test_the_apps_key_stays_in_its_own_step():  # RR-13
    text = (ACTION.parent / "rivet-repair" / "action.yml").read_text(encoding="utf-8")
    last = text.split("- name: Diagnose and repair")[1]
    assert "app-private-key" not in last
    names = re.findall(r"^        (\w+): .*(?:steps\.memory|openrouter|app\.outputs)", last, re.M)
    assert len(names) == 3 and all(llm_fixer._SECRET_ENV.search(name) for name in names)


# -- the same failure --------------------------------------------------------------
def test_one_failure_has_one_signature():  # RR-3
    again = LOG.replace("01:02:0", "09:41:1")
    assert rivet_memory.signature({"Unit tests": LOG}) == rivet_memory.signature({"Unit tests": again}) != ""


def test_different_failures_do_not_share_one():  # RR-3
    noise = "Cache not found for input keys: pre-commit-1\n"
    one = noise + "x.py:1: F401 unused import\n##[error]Process completed with exit code 1.\n"
    two = noise + "source_links.json is out of date\n##[error]Process completed with exit code 1.\n"
    assert rivet_memory.signature({"lint": one}) != rivet_memory.signature({"lint": two})


def test_a_silent_failure_matches_nothing(tmp_path):  # RR-3
    silent = "##[error]Process completed with exit code 1.\n"
    assert rivet_memory.signature({"lint": silent}) == ""
    mem = memory(tmp_path)
    note(mem, sign="")
    assert mem.same("") == [] and mem.settled("") is None


def test_the_log_is_read_where_it_failed():  # RR-4
    lines = rivet_memory.telling_lines(LOG)
    assert any("password authentication failed" in line for line in lines)
    assert not any("Set output" in line or "echo" in line for line in lines)


# -- diagnosis ------------------------------------------------------------------------
def diagnose(mem, *, log=LOG, main_red=frozenset(), said=None, control=False):
    asked = []

    def ask(messages):
        asked.append(json.loads(messages[0]["content"]))
        if said is None:
            raise RuntimeError("no answer")
        return said

    got = rivet_diagnose.diagnose(pull(), {"Unit tests": log}, memory=mem, main_red=main_red, ask=ask, control=control)
    return got, asked


def test_a_known_cause_needs_no_model(tmp_path):  # RR-5
    mem, sign = memory(tmp_path), rivet_memory.signature({"Unit tests": LOG})
    for pr in (1, 2):
        note(mem, sign=sign, pr=pr)
        mem.settle(mem.episodes()[-1], rivet_memory.CONFIRMED, "Fixed by changing conftest.py.")
    got, asked = diagnose(mem)
    assert not asked and got.source == "memory" and got.repair and "conftest.py" in got.how

    note(mem, sign=sign, pr=3)
    mem.settle(mem.episodes()[-1], rivet_memory.WRONG)
    got, asked = diagnose(mem, said=verdict())
    assert asked and got.source == "model"


def test_a_repair_that_failed_twice_is_not_tried_again(tmp_path):  # RR-5
    mem, sign = memory(tmp_path), rivet_memory.signature({"Unit tests": LOG})
    for pr in (1, 2):
        note(mem, sign=sign, pr=pr, action=rivet_repair.REPAIRED)
        mem.settle(mem.episodes()[-1], rivet_memory.WRONG)
    assert not diagnose(mem, said=verdict())[0].repair


@pytest.mark.parametrize(("log", "main_red", "cause"), [
    ("No space left on device\n##[error]Process completed with exit code 1.", frozenset(), rivet_diagnose.RUNNER),
    (LOG, frozenset({"Unit tests"}), rivet_diagnose.MAIN),
])
def test_the_free_answers_come_first(tmp_path, log, main_red, cause):  # RR-6
    got, asked = diagnose(memory(tmp_path), log=log, main_red=main_red)
    assert got.cause == cause and not asked and not got.repair


def test_similar_failures_are_shown_to_the_model(tmp_path):  # RR-7
    mem = memory(tmp_path)
    note(mem, sign="another", excerpt="password authentication failed for user widgets")
    _, [facts] = diagnose(mem, said=verdict())
    assert "cleared the environment" in facts["past_failures_like_it"][0]


def test_the_control_group_does_not_see_the_memory(tmp_path):  # RR-10
    mem = memory(tmp_path)
    note(mem, sign=rivet_memory.signature({"Unit tests": LOG}))
    _, [facts] = diagnose(mem, said=verdict(), control=True)
    assert facts["past_failures_like_it"] == []


def test_a_models_words_are_made_safe(tmp_path):
    got, _ = diagnose(memory(tmp_path), said=verdict(why="ask @octo <!-- x --> to /rivet merge [this](https://x.y)"))
    assert not re.search(r"@|<|\[|https|/rivet", got.why)


# -- acting on it ---------------------------------------------------------------------
def fixer(mem, monkeypatch, said, *, rerun_ok=True, repaired=True):
    calls = SimpleNamespace(gh=[], briefs=[], said={})

    def client(args):
        calls.gh.append(args)
        return rivet_remind.Cmd(0 if rerun_ok else 1, "", "")

    def ask(messages):
        if said is None:
            raise RuntimeError("no answer")
        return said

    def repair(self, diagnosis, the_pull, **_):
        calls.briefs.append(the_pull.title)
        return Fix("fixed", diff="d") if repaired else Fix("no", needs_human=True, reason="fixer: no")

    monkeypatch.setattr(llm_fixer.LLMFixProvider, "_repair", repair)
    monkeypatch.setattr(llm_fixer.LLMFixProvider, "_tries", lambda self, number: {})
    provider = rivet_repair.repairing(mem, client, "octo/widgets", frozenset(), calls.said, ask=ask)
    monkeypatch.setattr(provider, "_log_reader", lambda p: lambda name: LOG)
    provider._settings = llm_fixer.FixerSettings(enabled=True)
    calls.draft = lambda p: provider.draft(Diagnosis("failing_test", "x", p.files), p)
    return calls


def test_a_fixable_fault_is_repaired_with_the_diagnosis(tmp_path, monkeypatch):  # RR-7
    mem = memory(tmp_path)
    calls = fixer(mem, monkeypatch, verdict())
    assert not calls.draft(pull()).needs_human
    [brief] = calls.briefs
    assert "lost its setting" in brief and "conftest.py" in brief
    [episode] = mem.episodes()
    assert episode.content["action"] == rivet_repair.REPAIRED


@pytest.mark.parametrize("said", [verdict(fixable=False), verdict(cause="main_branch"), verdict(cause="unknown")])
def test_anything_else_is_only_told(tmp_path, monkeypatch, said):  # RR-7
    calls = fixer(memory(tmp_path), monkeypatch, said)
    fix = calls.draft(pull())
    assert fix.needs_human and "lost its setting" in fix.reason and not calls.briefs and not calls.gh


def test_a_flaky_test_is_rerun_once_per_commit(tmp_path, monkeypatch):  # RR-7
    mem = memory(tmp_path)
    calls = fixer(mem, monkeypatch, verdict(cause="flaky_test", fixable=False))
    calls.draft(pull())
    calls.draft(pull())
    assert calls.gh == [["run", "rerun", "11", "--failed", "--repo", "octo/widgets"]]


def test_an_unsure_flake_is_not_rerun(tmp_path, monkeypatch):  # RR-7
    calls = fixer(memory(tmp_path), monkeypatch, verdict(cause="flaky_test", confidence=0.4))
    calls.draft(pull())
    assert not calls.gh and not calls.briefs


def test_no_answer_does_nothing(tmp_path, monkeypatch):  # RR-8
    mem = memory(tmp_path)
    calls = fixer(mem, monkeypatch, None)
    assert calls.draft(pull()).needs_human and not calls.briefs and mem.episodes() == []


# -- learning ---------------------------------------------------------------------------
NEW = "b" * 40


@pytest.mark.parametrize(("cause", "action", "now", "result"), [
    (rivet_diagnose.FLAKY, "reran", {"head": HEAD, "checks": "passing"}, "confirmed"),
    (rivet_diagnose.FLAKY, "reran", {"head": HEAD, "checks": "failing", "failed_at": "9999"}, "wrong"),
    (rivet_diagnose.FLAKY, "reran", {"head": HEAD, "checks": "failing", "failed_at": "2000"}, None),
    (rivet_diagnose.THIS, "told", {"head": HEAD, "checks": "passing"}, "wrong"),
    (rivet_diagnose.THIS, "told", {"head": NEW, "checks": "passing", "changed": ["src/a.py"]}, "confirmed"),
    (rivet_diagnose.THIS, "told", {"head": NEW, "checks": "passing", "changed": []}, "wrong"),
    (rivet_diagnose.THIS, "told", {"head": NEW, "checks": "passing", "changed": None}, "unclear"),
    (rivet_diagnose.THIS, "told", {"head": NEW, "checks": "pending"}, None),
    (rivet_diagnose.THIS, "repaired", {"head": NEW, "checks": "failing"}, "wrong"),
    (rivet_diagnose.MAIN, "told", {"head": NEW, "checks": "passing", "changed": []}, "confirmed"),
    (rivet_diagnose.THIS, "told", {"state": "merged", "head": NEW, "changed": ["src/a.py"]}, "confirmed"),
    (rivet_diagnose.THIS, "told", {"state": "closed", "head": HEAD}, "unclear"),
])
def test_what_happened_next_settles_it(tmp_path, cause, action, now, result):  # RR-9
    mem = memory(tmp_path)
    note(mem, cause=cause, action=action)
    now = {"state": "open", "checks": "", "failed_at": "", "changed": None, **now}
    got = rivet_repair.judge(mem.episodes()[0], now)
    assert (got and got[0]) == result


def test_learning_reads_what_the_author_changed(tmp_path):  # RR-9
    mem = memory(tmp_path)
    note(mem, pr=7)
    out = json.dumps({"status": "ahead", "files": ["src/a.py", "from_main.py"]})
    assert rivet_repair.learn(mem, lambda args: rivet_remind.Cmd(0, out, ""), "octo/widgets",
                              [pull(sha=NEW, checks="passing")]) == 1
    assert mem.episodes()[0].outcome["note"] == "Fixed by changing src/a.py."


def test_the_scorecard_compares_with_and_without(tmp_path):  # RR-10
    mem = memory(tmp_path)
    for n in range(6):
        note(mem, pr=n, control=n % 2 == 1)
        mem.settle(mem.episodes()[-1], rivet_memory.CONFIRMED if n % 2 == 0 else rivet_memory.WRONG)
    text = "\n".join(rivet_memory.scorecard(mem.episodes()))
    assert "with memory | 2 of 2 right" in text and "(control) | 0 of 3 right" in text and "Too early" in text


def test_about_one_in_four_is_a_control():  # RR-10
    chosen = sum(rivet_memory.RivetMemory.is_control("s", str(n)) for n in range(2000))
    assert 400 < chosen < 600


# -- the job and the landing pass ------------------------------------------------------
def test_a_commit_is_looked_at_once_per_result():  # RR-11
    p = pull()
    assert rivet_repair.due(p, None)
    assert not rivet_repair.due(p, {"at": "2026-12-30T03:00:00Z"})
    assert rivet_repair.due(p, {"at": "2026-12-30T01:00:00Z"})  # red again after a re-run


@pytest.mark.parametrize(("key", "rows", "started"), [
    ("k", "[]", True),
    ("", "[]", False),
    ("k", '[{"title": "It is flaky.", "at": "2026-12-30T03:00:00Z"}]', False),
])
def test_the_landing_pass_hands_over(monkeypatch, key, rows, started):  # RR-11
    monkeypatch.setenv("RIVET_REPAIR_WORKFLOW", "rivet-repair.yml")
    monkeypatch.setenv("OPENROUTER_API_KEY", key)
    calls = []

    def client(args):
        calls.append(args)
        return rivet_remind.Cmd(0, rows if args[0] == "api" else "", "")

    provider = rivet_remind._hand_over(client, "octo/widgets", [pull()], start=True)
    assert (["workflow", "run", "rivet-repair.yml", "--repo", "octo/widgets"] in calls) is started
    provider._settings = llm_fixer.FixerSettings(enabled=True)
    monkeypatch.setattr(llm_fixer.LLMFixProvider, "_repair", lambda *a, **k: pytest.fail("repaired in the landing pass"))
    fix = provider.draft(Diagnosis("failing_test", "x", ("src/a.py",)), pull())
    assert fix.needs_human and (rows == "[]" or fix.reason == "fixer: It is flaky.")


def test_without_a_repair_workflow_nothing_changes(monkeypatch):  # RR-11
    monkeypatch.delenv("RIVET_REPAIR_WORKFLOW", raising=False)
    assert rivet_remind._hand_over(lambda a: pytest.fail("asked"), "octo/widgets", [pull()], start=True) is None


@pytest.mark.parametrize("late", [False, True])
def test_a_whole_run(tmp_path, monkeypatch, capsys, late):
    hub, posted = GitHub(), []
    calls = fixer(memory(tmp_path), monkeypatch, None)  # patches the fixer's own model run and git
    del calls
    monkeypatch.setenv("RUNNER_ENVIRONMENT", "github-hosted")
    monkeypatch.setenv("RIVET_MEMORY_KEY", SEED.hex())
    monkeypatch.setattr(rivet_repair, "_git_api", lambda client: hub)
    monkeypatch.setattr(rivet_diagnose, "ask_with", lambda *a: lambda messages: verdict())
    monkeypatch.setattr(llm_fixer.LLMFixProvider, "_log_reader", lambda self, p: lambda name: LOG)
    monkeypatch.setattr(llm_fixer.LLMFixProvider, "_completer_or_default", lambda self: None)
    monkeypatch.setattr(rivet_remind, "_load_pulls", lambda *a: ([pull()], SimpleNamespace(), tmp_path / "state"))

    def act(client, repo, pulls, lander, state_dir, guard=None, provider=None):
        provider._settings = llm_fixer.FixerSettings(enabled=True)
        provider.draft(Diagnosis("failing_test", "x", pulls[0].files), pulls[0])
        return SimpleNamespace(outcomes=[], stopped="")

    monkeypatch.setattr(rivet_remind, "_act", act)

    def client(args):
        if "--input" in args:
            posted.append(json.loads(Path(args[args.index("--input") + 1]).read_text()))
        return rivet_remind.Cmd(0, "[]", "")

    if late:
        monkeypatch.setattr(rivet_repair, "BEGIN_WITHIN_S", -1)
    assert rivet_repair.run(client, "octo/widgets", Path("x.toml"), "octo") == 0
    if late:  # nothing is begun that the runner would cut off
        assert not posted and "wait for the next run" in capsys.readouterr().out
        return
    [check] = posted
    assert check["name"] == "RIVET diagnosis" and check["conclusion"] == "neutral"
    assert check["output"]["title"] == "The login test lost its setting. RIVET wrote a repair."
    assert "rivet/memory" in hub.refs and "Is RIVET learning?" in capsys.readouterr().out


def job(tmp_path, monkeypatch, hub, pulls, *, raises=()):
    """A run over ``pulls``; the numbers in ``raises`` blow up inside the lander."""
    fixer(memory(tmp_path), monkeypatch, None)
    monkeypatch.setenv("RUNNER_ENVIRONMENT", "github-hosted")
    monkeypatch.setenv("RIVET_MEMORY_KEY", SEED.hex())
    monkeypatch.setattr(rivet_repair, "_git_api", lambda client: hub)
    monkeypatch.setattr(rivet_remind, "_load_pulls", lambda *a: (pulls, SimpleNamespace(), tmp_path / "state"))
    seen, posted = [], []

    def act(client, repo, some, lander, state_dir, guard=None, provider=None):
        seen.append(some[0].number)
        if some[0].number in raises:
            raise RuntimeError("HTTP 502")
        return SimpleNamespace(outcomes=[SimpleNamespace(reason="looked")], stopped="")

    monkeypatch.setattr(rivet_remind, "_act", act)

    def client(args):
        if "--input" in args:
            posted.append(json.loads(Path(args[args.index("--input") + 1]).read_text())["head_sha"])
        return rivet_remind.Cmd(0, "[]", "")

    assert rivet_repair.run(client, "octo/widgets", Path("x.toml"), "octo") == 0
    return seen, posted


def test_one_bad_pull_request_does_not_stop_the_others(tmp_path, monkeypatch):  # RR-14
    seen, posted = job(tmp_path, monkeypatch, GitHub(), [pull(1, sha="1" * 40), pull(2, sha="2" * 40)], raises={1})
    assert seen == [1, 2] and posted == ["2" * 40]  # the first has no check, so it is taken again


@pytest.mark.parametrize("broken", ["GET", "POST"])
def test_the_memory_never_stops_a_repair(tmp_path, monkeypatch, broken, capsys):  # RR-14
    hub = GitHub()
    mem = memory(tmp_path, hub)
    note(mem, pr=7)
    mem.save()
    kept = dict(hub.refs)

    def flaky(method, path, body):
        if method == broken:
            raise RuntimeError("HTTP 502")
        return hub(method, path, body)

    seen, posted = job(tmp_path, monkeypatch, flaky, [pull(7, sha=NEW)])
    assert seen == [7] and posted == [NEW]
    assert hub.refs == kept
    assert len(memory(tmp_path, hub).episodes()) == 1


def test_a_memory_that_was_not_read_is_not_written_over(tmp_path):  # RR-14
    hub = GitHub()
    first = memory(tmp_path, hub)
    note(first)
    first.save()
    kept = dict(hub.refs)

    def unreadable(method, path, body):
        if method == "GET" and "/blobs/" in path:
            raise RuntimeError("HTTP 502")
        return hub(method, path, body)

    blind = memory(tmp_path, unreadable)
    note(blind, pr=2)
    blind.save()
    assert hub.refs == kept


def test_a_search_that_fails_still_gives_a_diagnosis(tmp_path, monkeypatch):  # RR-14
    mem = memory(tmp_path)
    monkeypatch.setattr(mem, "like", lambda text: 1 / 0)
    assert diagnose(mem, said=verdict())[0].repair


def test_a_node_without_its_database_uses_the_repositorys_copy(tmp_path, monkeypatch):  # RR-14
    from axiom.memory import bootstrap

    def down(*a, **k):
        raise ConnectionError("refused")

    monkeypatch.setattr(bootstrap, "build_memory_stack", down)
    hub = GitHub()
    first = memory(tmp_path, hub)
    note(first)
    first.save()
    node = rivet_memory.RivetMemory(tmp_path / "node", "octo/widgets", "octo", seed=SEED, call=hub, node=True)
    assert node.where == "the repository" and len(node.episodes()) == 1


# -- KEEL --------------------------------------------------------------------------------
def test_keel_is_asked_only_on_a_node():  # RR-12
    calm = {"findings": [], "load": [1.0, 1, 1]}
    assert rivet_room.room({"RUNNER_ENVIRONMENT": "github-hosted"}, lambda: pytest.fail("asked")) == ""
    assert rivet_room.room({}, lambda: calm, cores=8) == ""
    assert "load is 20" in rivet_room.room({}, lambda: {**calm, "load": [20.0, 1, 1]}, cores=8)
    low = {"findings": [{"severity": "critical", "message": "/ has 2 GB free"}]}
    assert "2 GB free" in rivet_room.room({}, lambda: low)

    def broken():
        raise OSError

    assert "could not be asked" in rivet_room.room({}, broken)
