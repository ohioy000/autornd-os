"""The delivery's figure check reads a figure as the page prints it (final audit, 2026-12-02, slice 5).

**Why.** "The figures this answer gives for ask N stand in a passage found on its page" is the line a
reader trusts most. The audit found it printed beside a figure of the wrong sign (-40 degrees against a
page's 40), beside a figure read through a decimal comma (15 kW against a page's 1,5 kW), beside an ask
whose second result was on no page, and never beside a figure of seven digits, which was printed
1.23457e+06. The cautions also said a search had found nothing where no search was made, said nothing
when the whole request was the one ask, and called a passage on a page about another part "not found".
Each test below fails if the line it guards is put back.
"""
from __future__ import annotations

from autornd.api.routes import _cautions, _checked_figures, _gaps
from autornd.graph import checks


def _sources(*passages: str) -> list[dict]:
    return [{"findings": [{"quotes": [
        {"url": f"https://p{i}.example.org", "text": text, "status": "found"}
        for i, text in enumerate(passages)]}]}]


def _backed(results: list[dict], *passages: str) -> list[int]:
    return _checked_figures(results, _sources(*passages), [])[0]


class TestASignIsPartOfTheFigure:
    def test_a_negative_answer_is_not_confirmed_by_a_positive_page(self):
        assert _backed([{"ask": 1, "value": -40, "unit": "degrees Celsius"}],
                       "The lowest rated temperature is 40 degrees Celsius.") == []

    def test_a_positive_answer_is_not_confirmed_by_a_negative_page(self):
        assert _backed([{"ask": 1, "value": 40, "unit": "degrees Celsius"}],
                       "The lowest rated temperature is -40 degrees Celsius.") == []

    def test_a_negative_answer_is_confirmed_by_its_own_sign(self):
        for page in ("rated down to -40 degrees Celsius.", "rated down to \u221240 degrees Celsius."):
            assert _backed([{"ask": 1, "value": "-40", "unit": "degrees Celsius"}], page) == [1]

    def test_a_range_on_the_page_still_confirms_its_upper_end(self):
        assert _backed([{"ask": 1, "value": 10, "unit": "minutes"}], "Allow 5-10 minutes to settle.") == [1]


class TestACommaIsReadAsThePagePrintsIt:
    def test_a_decimal_comma_does_not_confirm_a_figure_ten_times_larger(self):
        assert _backed([{"ask": 1, "value": 15, "unit": "kW"}], "The rated output is 1,5 kW.") == []

    def test_a_thousands_comma_still_confirms(self):
        assert _backed([{"ask": 1, "value": 42000, "unit": "gallons"}], "A capacity of 42,000 gallons.") == [1]


class TestEveryResultOfAnAskMustStand:
    def test_an_ask_with_one_figure_on_no_page_is_not_confirmed(self):
        results = [{"ask": 1, "value": 25, "unit": "minutes"}, {"ask": 1, "value": 90, "unit": "minutes"}]
        assert _backed(results, "Fly for at least 25 minutes.") == []

    def test_an_ask_whose_results_all_stand_is_confirmed(self):
        results = [{"ask": 1, "value": 25, "unit": "minutes"}, {"ask": 1, "value": 90, "unit": "minutes"}]
        assert _backed(results, "Fly for at least 25 minutes, and 90 minutes at night.") == [1]


class TestALargeFigureIsPrintedWhole:
    def test_a_seven_digit_figure_is_confirmed_by_the_page_that_prints_it(self):
        assert _backed([{"ask": 1, "value": 1234567, "unit": "m"}], "A length of 1234567 m.") == [1]

    def test_a_seven_digit_figure_on_no_page_is_named_whole(self):
        _, unconfirmed = _checked_figures([{"ask": 1, "value": 1234567, "unit": "m"}],
                                          _sources("A length of 7 m."), [])
        assert unconfirmed == [{"ask": 1, "figures": ["1234567 m"]}]


class TestTheCautionsSayWhatHappened:
    def test_a_passage_on_a_page_about_another_part_is_called_that(self):
        sources = [{"findings": [{"quotes": [{"url": "u", "text": "t", "status": "other_part"}]}]}]
        out = _cautions(None, sources, has_answer=True)
        assert any("on a page about another part" in line for line in out)
        assert not any("was found on its page" in line for line in out)

    def test_a_claim_for_the_whole_request_is_told_what_it_rests_on(self):
        """No ask anchored: the whole request is ask 1, and the gate accepts a claim for it."""
        verdicts = [("asks", {"asks": []}),
                    ("implement", {"summary": "word " * 40, "results": [{"ask": 1, "value": None}],
                                   "not_stated": [{"ask": 1, "why": "x"}], "blocked_on": []}),
                    ("sources", {"findings": [{"proofs": [{"ask": 1, "chars": 9000, "url": "u"}]}]})]
        out = _gaps(verdicts, "What is the rated output of the unit described here?")
        assert any(line.startswith("The answer says ask 1 is not stated") for line in out)


class TestAnExponentTooLongToReadIsNoFigure:
    def test_an_exponent_of_thousands_of_digits_is_skipped_not_raised(self):
        assert checks._figures("1e" + "9" * 4400) == []
        assert checks._figures("5 x 10^" + "9" * 4400) == []


class TestAUnitOnBothSidesMustBeTheSameUnit:
    """Owner's ruling, 2026-12-02 (final audit S5-1): 25 minutes was confirmed by a page's 25 hours."""

    def test_minutes_are_not_confirmed_by_hours(self):
        assert _backed([{"ask": 1, "value": 25, "unit": "minutes"}], "Charge for 25 hours.") == []

    def test_minutes_are_confirmed_by_min(self):
        assert _backed([{"ask": 1, "value": 25, "unit": "minutes"}], "Charge for 25 min.") == [1]

    def test_a_page_with_no_unit_after_the_number_still_confirms(self):
        assert _backed([{"ask": 1, "value": 25, "unit": "minutes"}], "The limit is 25.") == [1]

    def test_one_matching_place_on_the_page_is_enough(self):
        assert _backed([{"ask": 1, "value": 25, "unit": "minutes"}],
                       "Rest 25 hours, then fly 25 minutes.") == [1]
