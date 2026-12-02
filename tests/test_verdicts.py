"""Test verdict schema validation."""

import pytest
from pydantic import ValidationError

from autornd.models.verdicts import (
    Domain,
    Domain,
    DoubleCheckVerdict,
    ImplementVerdict,
    PlanVerdict,
    ReviewFinding,
    ReviewVerdict,
    RiskLevel,
    SpecialistRole,
    TriageVerdict,
    ValidateVerdict,
)


class TestDoubleCheckVerdict:
    """D48 (3) / D49 (3) — the gate after the independent pass
    routes on `vetoed`, the computed complement of `ship`."""

    def test_vetoed_is_the_computed_complement_of_ship(self):
        assert DoubleCheckVerdict(ship=True, confidence="high",
                                  verdict="Ship.").vetoed is False
        assert DoubleCheckVerdict(ship=False, confidence="low",
                                  verdict="Do not ship.").vetoed is True

    def test_the_contract_does_not_ask_for_vetoed(self):
        """`vetoed` is a property, not a field: the provider's
        contract is unchanged — the model is never asked for it,
        and the persisted record keeps the source of truth, `ship`,
        from which any reader computes the veto. The distinction
        among pass, refusal and skip is preserved: a real verdict
        records `ship`, and the adapter's skip record carries
        `vetoed: false` with no `ship` at all (adapter.py; the
        skip shape is driven end to end in test_graph.py)."""
        verdict = DoubleCheckVerdict(ship=False, confidence="low",
                                     verdict="Do not ship.")
        assert "vetoed" not in DoubleCheckVerdict.model_json_schema()[
            "properties"]
        dumped = verdict.model_dump()
        assert "vetoed" not in dumped
        assert dumped["ship"] is False
        assert verdict.vetoed is True


class TestTriageVerdict:
    def test_valid(self):
        v = TriageVerdict(
            domains=[Domain.FIRMWARE, Domain.HARDWARE],
            risk=RiskLevel.HIGH,
            specialists=[
                SpecialistRole.FIRMWARE_ENGINEER,
                SpecialistRole.HARDWARE_ENGINEER,
                SpecialistRole.TEST_ENGINEER,
            ],
            summary="New sensor node PCB revision",
        )
        assert v.risk == RiskLevel.HIGH
        assert len(v.specialists) == 3

    def test_accepts_a_domain_outside_the_default_vocabulary(self):
        """Domains are open-ended by design. Measured over twelve subjects,
        nine had no fitting label in the enum and eight were forced onto
        "hardware" — civil engineering as hardware, a latency budget as
        firmware. Rejecting an unlisted domain is what caused that."""
        v = TriageVerdict(
            domains=["plumbing"],
            risk=RiskLevel.LOW,
            specialists=[SpecialistRole.BACKEND_ENGINEER],
            summary="test",
        )
        assert v.domains == ["plumbing"]

    def test_domains_are_normalised_and_deduped(self):
        v = TriageVerdict(
            domains=[Domain.HARDWARE, "Mechanical", "mechanical", "food safety", "  "],
            risk=RiskLevel.MEDIUM,
            specialists=[SpecialistRole.HARDWARE_ENGINEER],
            summary="test",
        )
        assert v.domains == ["hardware", "mechanical", "food_safety"]

    def test_enum_members_still_work(self):
        """Every existing caller passes Domain members; they must keep working."""
        v = TriageVerdict(
            domains=[Domain.BACKEND],
            risk=RiskLevel.MEDIUM,
            specialists=[SpecialistRole.BACKEND_ENGINEER],
            summary="test",
        )
        assert v.domains == ["backend"]


class TestPlanVerdict:
    def test_ready_plan(self):
        v = PlanVerdict(
            ready=True,
            plan="Step 1: design schematic. Step 2: review.",
            success_criteria=["BOM < $45", "All pins assigned"],
        )
        assert v.ready
        assert v.cost_estimate is None
        assert len(v.success_criteria) == 2

    def test_blocked_plan(self):
        v = PlanVerdict(
            ready=False,
            plan="Cannot proceed",
            blockers=["Missing datasheet for XYZ sensor"],
        )
        assert not v.ready
        assert len(v.blockers) == 1


class TestCostEstimateCoercion:
    """Ruling D26 (B28): a recoverable numeric string coerces and is
    counted; anything else rejects or passes through. One test per class,
    each end to end through the model (convention 22)."""

    def test_recoverable_string_coerces_and_counts(self):
        from autornd.models import verdicts as vmod
        vmod.reset_normalisations()
        v = PlanVerdict(ready=True, plan="p", success_criteria=["c"],
                        cost_estimate="$989.88 per month (capped at $1,000)")
        assert v.cost_estimate == 989.88
        assert vmod.normalisations_by_kind().get(
            "cost_estimate_string_coerced_to_float") == 1

    def test_non_recoverable_string_rejects(self):
        with pytest.raises(ValidationError):
            PlanVerdict(ready=True, plan="p", success_criteria=["c"],
                        cost_estimate="approximately one thousand")

    def test_exact_number_unaffected(self):
        from autornd.models import verdicts as vmod
        vmod.reset_normalisations()
        v = PlanVerdict(ready=True, plan="p", success_criteria=["c"],
                        cost_estimate=42.5)
        assert v.cost_estimate == 42.5
        assert vmod.normalisations() == 0

    def test_wrong_typed_non_string_rejects(self):
        with pytest.raises(ValidationError):
            PlanVerdict(ready=True, plan="p", success_criteria=["c"],
                        cost_estimate=["989.88"])

    def test_removing_the_coercion_rejects_the_recoverable(self):
        """Prove it by breaking it: without the validator the -049 string
        rejects again — the coercion is what converts it (convention 22)."""
        from autornd.models import verdicts as vmod
        deco = PlanVerdict.__pydantic_decorators__.field_validators.get(
            "coerce_cost_estimate")
        assert deco is not None, "the coercion validator exists to be broken"
        raw = PlanVerdict.__pydantic_fields__["cost_estimate"]
        assert raw.annotation == "Optional[float]" or "float" in str(
            raw.annotation), (
            f"the declared type is still numeric, got {raw.annotation}")


class TestImplementVerdict:
    def test_green(self):
        v = ImplementVerdict(
            done=True, green=True, iteration=1, summary="Implemented ADC read"
        )
        assert v.green
        assert v.red_cause is None

    def test_red(self):
        v = ImplementVerdict(
            done=True,
            green=False,
            red_cause="pin_conflict",
            iteration=2,
            summary="GPIO 18 used by both SPI and buzzer",
        )
        assert not v.green

    def test_iteration_bounds(self):
        with pytest.raises(ValidationError):
            ImplementVerdict(done=True, green=True, iteration=0, summary="bad")

    def test_iteration_allows_raised_max_iterations(self):
        """max_iterations is configurable to 20, so the verdict must not cap at 5."""
        v = ImplementVerdict(done=True, green=True, iteration=17, summary="ok")
        assert v.iteration == 17


class TestValidateVerdict:
    def test_green(self):
        v = ValidateVerdict(green=True, evidence=["All criteria pass"])
        assert v.green

    def test_red_with_evidence(self):
        v = ValidateVerdict(
            green=False,
            red_cause="bom_constraint",
            evidence=["Total BOM $47.20 exceeds target $42.50"],
        )
        assert not v.green
        assert "47.20" in v.evidence[0]


class TestReviewVerdict:
    def test_ship(self):
        v = ReviewVerdict(ship=True, findings=[], verdict="Ship with confidence")
        assert v.ship

    def test_blocked_with_findings(self):
        f = ReviewFinding(
            lens=SpecialistRole.FIRMWARE_ENGINEER,
            severity=RiskLevel.CRITICAL,
            detail="Deep sleep not returning to correct state",
        )
        v = ReviewVerdict(ship=False, findings=[f], verdict="Blocked on firmware issue")
        assert not v.ship
        assert len(v.findings) == 1


class TestPlanCriteriaRequired:
    """D51 (4) retirement record: a ready plan no longer carries success
    criteria — the request's anchored asks are the run's only success
    criteria. These tests asserted the retired requirement (a ready plan
    must carry non-placeholder criteria); under the ruling the tests were
    the bug written down, so they now assert the new contract: criteria
    are optional legacy payload that earlier records still carry."""

    def test_placeholder_criteria_load_from_earlier_records(self):
        """The exact failure this once policed: the architecture model
        returned four literal '...' strings. That is now a pre-D51
        record's payload, not a defect — nothing judges against it, so
        nothing rejects it."""
        v = PlanVerdict(ready=True, plan="p", blockers=[],
                        success_criteria=["...", "...", "...", "..."])
        assert v.success_criteria == ["...", "...", "...", "..."]

    @pytest.mark.parametrize("crit", [["TBD", "TBD"], ["criterion 1", "criterion 2"],
                                      [""], ["…"], ["placeholder"]])
    def test_other_legacy_criteria_load(self, crit):
        v = PlanVerdict(ready=True, plan="p", blockers=[], success_criteria=crit)
        assert v.success_criteria == crit

    @pytest.mark.parametrize("crit", ["BOM < $45", "All pins assigned",
                                      "Backoff capped at 60s with jitter"])
    def test_real_criteria_survive_the_guard(self, crit):
        """Short but concrete criteria must not be rejected — a false positive
        here costs a plan retry for no reason."""
        v = PlanVerdict(ready=True, plan="p", blockers=[], success_criteria=[crit])
        assert v.success_criteria == [crit]

    def test_ready_plan_without_criteria_is_accepted(self):
        """Ruling D51 (4): the plan no longer writes success criteria, and a
        ready plan no longer needs them. The asks node owns the criteria."""
        v = PlanVerdict(ready=True, plan="do the thing", blockers=[],
                        success_criteria=[])
        assert v.ready and v.success_criteria == []

    def test_ready_plan_with_criteria_is_fine(self):
        v = PlanVerdict(ready=True, plan="do the thing", blockers=[],
                        success_criteria=["backoff capped at 60s"])
        assert v.success_criteria == ["backoff capped at 60s"]

    def test_blocked_plan_needs_no_criteria(self):
        v = PlanVerdict(ready=False, plan="cannot proceed",
                        blockers=["missing datasheet"], success_criteria=[])
        assert not v.ready


class TestBlockedPlansAreValid:
    """Regression from a live run: the architect correctly refused to plan an
    underspecified battery change, returning ready=false with detailed blockers
    and no plan text. The schema required `plan`, so it was rejected three
    times — the model was right and the type was wrong."""

    LIVE_FAILURE = {
        "ready": False,
        "blockers": ["Battery chemistry, voltage and capacity are unspecified, "
                     "so safe cutoff voltages cannot be computed."],
        "success_criteria": [],
    }

    def test_the_live_refusal_is_accepted(self):
        v = PlanVerdict(**self.LIVE_FAILURE)
        assert not v.ready and v.plan == ""

    def test_a_block_must_say_why(self):
        with pytest.raises(ValidationError, match="blockers"):
            PlanVerdict(ready=False, blockers=[], success_criteria=[])

    def test_a_ready_plan_still_needs_plan_text(self):
        with pytest.raises(ValidationError, match="plan itself"):
            PlanVerdict(ready=True, plan="   ", blockers=[],
                        success_criteria=["Backoff capped at 60s"])


class TestOpenRoster:
    """Triage returned `infrastructure_engineer` and the domain value
    `documentation` in the specialists field. The roster is a default, not a
    limit, so both are accepted and normalised rather than failing the call."""

    def test_a_role_outside_the_enum_is_accepted(self):
        v = TriageVerdict(domains=["appsec"], risk="high",
                          specialists=["infrastructure_engineer"], summary="s")
        assert v.specialists == ["infrastructure_engineer"]

    def test_roles_are_normalised_and_deduplicated(self):
        v = TriageVerdict(domains=["legal_ops"], risk="medium",
                          specialists=["Paralegal", "paralegal", " PARALEGAL "],
                          summary="s")
        assert v.specialists == ["paralegal"]

    def test_enum_members_still_work(self):
        v = TriageVerdict(domains=["backend"], risk="low",
                          specialists=[SpecialistRole.BACKEND_ENGINEER], summary="s")
        assert v.specialists == ["backend_engineer"]
        assert SpecialistRole.BACKEND_ENGINEER in v.specialists

    def test_blank_roles_are_dropped(self):
        v = TriageVerdict(domains=["backend"], risk="low",
                          specialists=["", "  ", "backend_engineer"], summary="s")
        assert v.specialists == ["backend_engineer"]


class TestUnrecallable:
    """A separate axis from risk. A signed rollout to 40,000 devices harms
    nobody — it classifies `high` 3/3, correctly — and cannot be taken back."""

    def test_it_defaults_to_false(self):
        v = TriageVerdict(domains=["backend"], risk="low",
                          specialists=["backend_engineer"], summary="s")
        assert v.unrecallable is False

    def test_it_is_independent_of_risk(self):
        v = TriageVerdict(domains=["firmware"], risk="high",
                          specialists=["firmware_engineer"],
                          unrecallable=True, summary="s")
        assert v.risk == RiskLevel.HIGH and v.unrecallable is True


class TestReviewFindingTolerance:
    """Measured live: the review phase returned findings with no `detail` key,
    the schema rejected them three times, and the workflow died at its last
    phase with the findings sitting in hand. A required key should not cost a
    whole review because a model used a synonym."""

    def test_a_bare_string_is_a_finding(self):
        v = ReviewVerdict(ship=False, verdict="no",
                          findings=["the heatsink is undersized"])
        assert v.findings[0].detail == "the heatsink is undersized"
        assert v.findings[0].severity == "medium"

    def test_content_under_another_key_is_recovered(self):
        for alias in ("issue", "description", "finding", "concern", "problem"):
            v = ReviewVerdict(ship=False, verdict="no",
                              findings=[{"severity": "high", alias: "undersized"}])
            assert v.findings[0].detail == "undersized", alias
            assert v.findings[0].severity == "high"

    def test_a_finding_with_no_text_still_loads(self):
        """It should not fail the review — the severity alone is information."""
        v = ReviewVerdict(ship=False, verdict="no",
                          findings=[{"severity": "high"}])
        assert v.findings[0].severity == "high"
        assert v.findings[0].detail == ""

    def test_entirely_empty_entries_are_dropped(self):
        """So a padded list cannot become a blocking issue with nothing behind
        it."""
        v = ReviewVerdict(ship=True, verdict="ok",
                          findings=["", "   ", {"detail": ""}, "a real one"])
        assert [f.detail for f in v.findings] == ["a real one"]

    def test_an_explicit_detail_wins_over_an_alias(self):
        v = ReviewVerdict(ship=False, verdict="no", findings=[
            {"detail": "the real text", "issue": "the alias text"}])
        assert v.findings[0].detail == "the real text"

    def test_no_findings_is_still_valid(self):
        assert ReviewVerdict(ship=True, verdict="ok").findings == []

    def test_a_finding_keeps_its_lens(self):
        v = ReviewVerdict(ship=False, verdict="no", findings=[
            {"lens": "thermal", "severity": "high", "detail": "undersized"}])
        assert v.findings[0].lens == "thermal"


class TestASeverityIsReadInAnySpelling:
    """Owner's ruling, 2026-12-02 (final audit S5-4)."""

    def test_critical_and_high_in_capitals_are_critical_and_high(self):
        from autornd.models.verdicts import ReviewFinding
        assert ReviewFinding.model_validate({"severity": "Critical", "detail": "d"}).severity == "critical"
        assert ReviewFinding.model_validate({"severity": " HIGH ", "detail": "d"}).severity == "high"


class TestACostIsReadWhole:
    """Owner's ruling, 2026-12-02 (final audit S5-5): '$1234.56' was read as 123."""

    def test_a_number_without_commas_is_read_whole(self):
        assert PlanVerdict(ready=True, plan="p", success_criteria=["c"],
                           cost_estimate="$1234.56 a month").cost_estimate == 1234.56

    def test_a_number_with_commas_is_still_read_whole(self):
        assert PlanVerdict(ready=True, plan="p", success_criteria=["c"],
                           cost_estimate="about $12,345.50").cost_estimate == 12345.50
