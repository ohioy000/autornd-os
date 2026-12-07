"""Substantive asks in the three-outcome check (owner's ruling of 2026-12-06).

Run 87 ended completed with both of its value asks open: the only asks it
answered were ground rules, ask 9 (format, "label each step") and ask 11 (step,
"state what code outputs"). Read strictly, a run whose answer leaves a value or
verdict ask open and answers none of them does not complete; it ends partial
when something was proved. A run that leaves only steps, constraints or
formats open, or that answers a value or verdict ask, reads as before.
"""

from __future__ import annotations

from autornd.graph.checks import blocked_on_unmet

REQUEST = ("Give a better lower bound. Give an upper bound for odd k. "
           "Label each step proved or cited. Show the code output.")
ASKS = [{"number": 1, "quote": "Give a better lower bound", "kind": "value"},
        {"number": 2, "quote": "Give an upper bound for odd k", "kind": "value"},
        {"number": 3, "quote": "Label each step proved or cited", "kind": "format"},
        {"number": 4, "quote": "Show the code output", "kind": "step"}]


def _check(blocked_on=(), answered=(), proved=(), asks=ASKS, strict=True):
    return blocked_on_unmet(blocked_on=list(blocked_on), asks=asks, request=REQUEST,
                            answered=list(answered), proved=list(proved), strict=strict)


class TestRun87:
    def test_ground_rules_answered_with_both_values_open_is_partial(self):
        result = _check(blocked_on=[{"ask": 1, "why": "no bound"},
                                    {"ask": 2, "why": "no bound"}],
                        answered=[{"ask": 3, "why": "labelled"},
                                  {"ask": 4, "why": "printed"}],
                        proved=["E[X] = C(m,3)/q."])
        assert result.passed is False
        assert result.data["partial"] is True
        assert result.data["answered"] == [3, 4]
        assert [o["ask"] for o in result.data["open"]] == [1, 2]

    def test_with_nothing_proved_it_fails_without_partial(self):
        result = _check(blocked_on=[{"ask": 1, "why": "no bound"}],
                        answered=[{"ask": 3, "why": "labelled"}])
        assert result.passed is False
        assert result.data["partial"] is False

    def test_the_kind_is_read_whatever_its_spelling(self):
        asks = [dict(a, kind=" Value ") if a["number"] == 1 else a for a in ASKS]
        result = _check(blocked_on=[{"ask": 1, "why": "no bound"}],
                        answered=[{"ask": 3, "why": "labelled"}], asks=asks)
        assert result.passed is False

    def test_the_lenient_reading_is_unchanged(self):
        result = _check(blocked_on=[{"ask": 1, "why": "no bound"}],
                        answered=[{"ask": 3, "why": "labelled"}], strict=False)
        assert result.passed is True


class TestWhatStillCompletes:
    def test_one_value_answered_and_the_other_open(self):
        result = _check(blocked_on=[{"ask": 2, "why": "no bound"}],
                        answered=[{"ask": 1, "why": "proved"}])
        assert result.passed is True
        assert result.data["answered"] == [1]

    def test_a_step_answered_with_only_a_format_open(self):
        result = _check(blocked_on=[{"ask": 3, "why": "unlabelled"}],
                        answered=[{"ask": 4, "why": "printed"}])
        assert result.passed is True

    def test_a_step_answered_with_no_value_ask_open(self):
        # Runs 57 and 61: the answer was complete but numbered under a step
        # ask, and no value or verdict ask was listed open.
        result = _check(answered=[{"ask": 4, "why": "printed"}])
        assert result.passed is True
        assert result.data["partial"] is False
