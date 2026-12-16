"""A rollback asked for after the adopted table was renamed refuses before it touches anything.

Found in the ADR-265 cutover rehearsal: after ``silver.signals`` became ``silver.readings``
(a view stays under the old name), ``adopt.rollback`` passed its row check through the view
and then failed inside the runner with a database error that named no remedy.
"""

from __future__ import annotations

import pytest

from axiom.extensions.builtins.data_platform.timeseries import adopt
from axiom.extensions.builtins.data_platform.timeseries.contract import TimeseriesContract


class _Cur:
    def __init__(self, row):
        self.row, self.asked = row, []

    def execute(self, query, params=()):
        self.asked.append((" ".join(query.split()), params))

    def fetchone(self):
        return self.row


def _contract() -> TimeseriesContract:
    return TimeseriesContract(schema="silver", table="signals", time_column="ts")


@pytest.mark.parametrize("kind", ["r", "p"])
def test_a_name_that_is_still_a_table_is_not_refused(kind):
    cur = _Cur((kind,))
    assert adopt.renamed_away_refusal(cur, _contract()) is None
    assert cur.asked[0][1] == ("silver", "signals")


def test_a_view_under_the_adopted_name_is_refused_with_the_order_to_undo_in():
    said = adopt.renamed_away_refusal(_Cur(("v",)), _contract())
    assert "silver.signals is no longer a table (it is a view)" in said
    assert "Nothing changed" in said and "Undo the rename first" in said


def test_a_name_that_is_gone_is_refused():
    assert "it is gone" in adopt.renamed_away_refusal(_Cur(None), _contract())


def test_the_refusal_is_an_adoption_refusal_so_callers_treat_it_as_nothing_changed():
    assert issubclass(adopt.TableRenamedAway, adopt.AdoptionRefused)
