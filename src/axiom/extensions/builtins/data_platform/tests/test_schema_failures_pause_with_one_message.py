# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""A database behind the code pauses the jobs it breaks and says so once, not once a minute.

On one install the schema was forty revisions behind, and every scheduled job that touched
a new column dead-lettered and sent its own notice, every minute. A schema error is not the
job's fault and retrying cannot fix it, so the job is paused with a reason that names the
fix, and each pass sends one notice covering every job it paused. The schema update
(`axiom.infra.schema_currency`) resumes them once every extension reaches its head.
"""

from __future__ import annotations

import pytest

from axiom.extensions.builtins.data_platform.services import orchestrator as orch
from axiom.infra import schema_currency as sc

SCHEMA_ERR = ('SkillDispatchError("program.followup_sweep failed: ProgrammingError: '
              '(psycopg2.errors.UndefinedColumn) column followup.approval does not exist")')
OTHER_ERR = "SkillDispatchError('data.refresh failed: MissingConfiguration: ...')"


@pytest.fixture
def svc(monkeypatch):
    sent, paused = [], []
    monkeypatch.setattr(orch._herald, "publish_event", lambda intent, summary, **kw: sent.append((intent, summary, kw)))
    monkeypatch.setattr(orch.pulse_api, "pause", lambda sid, reason, **kw: paused.append((sid, reason)))
    service = orch.OrchestratorService.__new__(orch.OrchestratorService)
    service._engine_ctx = None
    monkeypatch.setattr(orch, "engine_tick", lambda ctx: "report")
    return service, sent, paused


def _dead(service, sid, action, error):
    service._on_dead_letter({"schedule_id": sid, "action": action, "error": error, "envelope": {}})


# SN-1
def test_a_schema_failure_pauses_the_job_and_sends_nothing_by_itself(svc):
    service, sent, paused = svc
    _dead(service, "s1", "program.followup_sweep", SCHEMA_ERR)
    assert paused == [("s1", sc.SCHEMA_PAUSE_REASON)] and sent == []


# SN-2
def test_one_pass_sends_one_notice_naming_every_paused_job_and_the_fix(svc):
    service, sent, paused = svc
    _dead(service, "s1", "program.followup_sweep", SCHEMA_ERR)
    _dead(service, "s2", "program.followup_fire", SCHEMA_ERR.replace("UndefinedColumn", "UndefinedTable"))
    _dead(service, "s3", "flags.rollout_tick", SCHEMA_ERR)
    assert service.tick() == "report"
    assert len(sent) == 1
    intent, summary, kw = sent[0]
    assert "paused 3 scheduled jobs" in summary and "database is behind" in summary
    assert "db migrate upgrade" in summary
    assert sorted(kw["payload"]["jobs"]) == ["flags.rollout_tick", "program.followup_fire", "program.followup_sweep"]
    service.tick()
    assert len(sent) == 1, "the notice is sent once, not again on the next pass"


# SN-3
def test_any_other_failure_still_names_its_own_cause(svc):
    service, sent, paused = svc
    _dead(service, "s9", "data.refresh", OTHER_ERR)
    assert paused == [] and len(sent) == 1 and sent[0][0] == "data.dispatch.dead_letter"


# SN-4
@pytest.mark.parametrize(("text", "expected"), [
    (SCHEMA_ERR, True),
    (SCHEMA_ERR.replace("UndefinedColumn", "UndefinedTable"), True),
    (OTHER_ERR, False),
    ("ProgrammingError: syntax error at or near", False),
    (None, False),
])
def test_only_missing_tables_and_columns_count_as_schema_errors(text, expected):
    assert sc.is_schema_error(text) is expected
