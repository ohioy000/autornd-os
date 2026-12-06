"""Strict ask numbers in the three-outcome check (owner's ruling of 2026-12-06).

Runs 48, 53 and 56 wrote the ask's number inside `why` and left `ask` empty.
Read leniently, an unnumbered blocked_on entry is a note, so run 56 ended
completed with ten asks open and none answered, against the owner's rule of
2026-12-05 that a run completes only when at least one ask is answered. Read
strictly (`strict: true`, the mathematics workflow), an unnumbered entry is an
open ask, and the run passes only with an ask answered by number.
"""

from __future__ import annotations

from autornd.graph.checks import blocked_on_unmet

REQUEST = "Give the bound on the set. State whether it is sharp."
ASKS = [{"number": 1, "quote": "Give the bound on the set", "kind": "value"},
        {"number": 2, "quote": "State whether it is sharp", "kind": "verdict"}]


def _check(blocked_on=(), answered=(), proved=(), strict=True):
    return blocked_on_unmet(blocked_on=list(blocked_on), asks=ASKS, request=REQUEST,
                            answered=list(answered), proved=list(proved), strict=strict)


class TestRun56ReadStrictly:
    def test_every_ask_open_by_text_with_a_lemma_is_partial(self):
        entries = [{"ask": None, "why": "1: no bound"}, {"ask": None, "why": "2: open"}]
        result = _check(blocked_on=entries, proved=["Lemma 1."])
        assert result.passed is False
        assert result.data["partial"] is True
        assert result.data["answered"] == []
        assert [o["why"] for o in result.data["open"]] == ["1: no bound", "2: open"]

    def test_the_lenient_reading_passed_it_which_is_why_the_ruling_was_made(self):
        entries = [{"ask": None, "why": "1: no bound"}]
        assert _check(blocked_on=entries, proved=["Lemma 1."], strict=False).passed is True

    def test_with_nothing_proved_it_fails_without_partial(self):
        result = _check(blocked_on=[{"ask": None, "why": "1: no bound"}])
        assert result.passed is False
        assert result.data["partial"] is False


class TestRun53ReadStrictly:
    def test_answers_numbered_only_in_their_text_answer_nothing(self):
        result = _check(answered=[{"ask": None, "why": "1: by counting"}],
                        proved=["Lemma 1."])
        assert result.passed is False
        assert result.data["partial"] is True


class TestANumberedAnswer:
    def test_with_nothing_blocked_passes_and_names_the_ask(self):
        result = _check(answered=[{"ask": 1, "why": "counted"}])
        assert result.passed is True
        assert result.data["answered"] == [1]

    def test_with_an_unnumbered_open_entry_passes_and_lists_it_open(self):
        result = _check(answered=[{"ask": 1, "why": "counted"}],
                        blocked_on=[{"ask": None, "why": "2: open"}])
        assert result.passed is True
        assert result.data["answered"] == [1]
        assert result.data["open"] == [{"ask": None, "why": "2: open"}]

    def test_with_the_other_ask_blocked_by_number_passes_with_it_open(self):
        result = _check(answered=[{"ask": 1, "why": "counted"}],
                        blocked_on=[{"ask": 2, "why": "open"}])
        assert result.passed is True
        assert result.data["answered"] == [1]
        assert [o["ask"] for o in result.data["open"]] == [2]

    def test_an_ask_also_blocked_on_answers_nothing(self):
        result = _check(answered=[{"ask": 1, "why": "counted"}],
                        blocked_on=[{"ask": 1, "why": "not really"}])
        assert result.passed is False
        assert result.data["answered"] == []

    def test_nothing_answered_and_nothing_blocked_fails(self):
        """The owner's rule: completed needs an answered ask."""
        assert _check().passed is False
        assert _check(proved=["Lemma 1."]).data["partial"] is True
