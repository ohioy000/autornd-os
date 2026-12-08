"""Preflight reads every seat's endpoints against the serving policy (the serving plan of 2026-12-08).

Rollout step 2: before the owner sets a rule in .env, preflight shows, for each seat, how many endpoints
the rules leave, or which rule removed the last one, since with fallbacks off OpenRouter answers 404 when
none passes and that must never happen mid-run. An order entry whose every endpoint is below the floor
fails; so does one that does not take reasoning where the seat sends it, with require_parameters on.
Data collection and zero retention are not in the endpoint listing; the capped probe checks them. With
no policy set, preflight says nothing new.

Provider-free: the catalogue and the endpoint listings are doubles, and the guard on the reasoning list
drives each seat's real call through a recording client.
"""

from __future__ import annotations

from unittest.mock import AsyncMock

import pytest

import autornd.preflight as preflight
from autornd.config import settings
from autornd.preflight import REASONING_FUNCTIONS, check_policy, policy_parameters
from autornd.routing.openrouter import OpenRouterClient
from tests.conftest import make_mock_response

ALL = ["response_format", "max_tokens", "temperature", "reasoning"]
NO_REASONING = ["response_format", "max_tokens", "temperature"]


def _endpoint(tag: str, quantization: str | None, params: list[str] | None = ALL) -> dict:
    entry = {"tag": tag, "provider_name": tag.split("/")[0].title()}
    if quantization is not None:
        entry["quantization"] = quantization
    if params is not None:
        entry["supported_parameters"] = list(params)
    return entry


@pytest.fixture
def policy(monkeypatch):
    """Every serving setting empty, so a test sets only what it names."""
    for name in ("openrouter_quantizations", "openrouter_quantizations_skip",
                 "openrouter_data_collection", "openrouter_zdr", "openrouter_policy_exempt",
                 "openrouter_provider_order", "openrouter_provider_fallbacks", "profile_models"):
        monkeypatch.setattr(settings, name, "")
    monkeypatch.setattr(settings, "openrouter_require_parameters", False)
    return monkeypatch


FLOOR = "fp8,mxfp8,fp16,bf16,fp32"


class TestNothingSetSaysNothing:
    def test_no_policy_no_finding(self, policy):
        targets = {"triage": ("vendor/t", [])}
        listings = {"vendor/t": [_endpoint("alpha/fp4", "fp4")]}
        assert check_policy(targets, listings) == []


class TestTheFloorIsRead:
    def test_an_order_entry_below_the_floor_fails_and_the_seat_counts_what_is_left(self, policy):
        """Break-proof: drop the floor rule from _policy_rules and this fails."""
        policy.setattr(settings, "openrouter_quantizations", FLOOR)
        targets = {"engineering": ("vendor/e", ["alpha/fp4", "beta/fp8"])}
        listings = {"vendor/e": [_endpoint("alpha/fp4", "fp4"), _endpoint("beta/fp8", "fp8")]}
        found = {f.subject: f for f in check_policy(targets, listings)}
        entry = found["policy engineering via alpha/fp4"]
        assert not entry.ok and "precision floor" in entry.detail and "fp4" in entry.detail
        seat = found["policy engineering"]
        assert seat.ok and seat.detail.startswith("1 of 2 endpoints of vendor/e qualify")

    def test_no_precision_given_is_unknown_and_below_the_floor(self, policy):
        policy.setattr(settings, "openrouter_quantizations", FLOOR)
        targets = {"research": ("vendor/r", ["together"])}
        listings = {"vendor/r": [_endpoint("together", None)]}
        found = {f.subject: f for f in check_policy(targets, listings)}
        assert not found["policy research"].ok
        assert "unknown" in found["policy research"].detail

    def test_a_skipped_tier_is_not_held_to_the_floor(self, policy):
        policy.setattr(settings, "openrouter_quantizations", FLOOR)
        policy.setattr(settings, "openrouter_quantizations_skip", "search")
        targets = {"search": ("vendor/s", [])}
        listings = {"vendor/s": [_endpoint("maker", None, ["max_tokens", "temperature"])]}
        found = {f.subject: f for f in check_policy(targets, listings)}
        assert found["policy search"].ok

    def test_an_unordered_seat_reads_every_endpoint(self, policy):
        policy.setattr(settings, "openrouter_quantizations", FLOOR)
        targets = {"triage": ("vendor/t", [])}
        listings = {"vendor/t": [_endpoint("alpha/fp4", "fp4"), _endpoint("beta/fp8", "fp8"),
                                 _endpoint("gamma/bf16", "bf16")]}
        found = {f.subject: f for f in check_policy(targets, listings)}
        assert found["policy triage"].detail.startswith("2 of 3 endpoints")


class TestReasoningIsRequiredWhereItIsSent:
    def test_an_endpoint_without_reasoning_cannot_serve_a_seat_that_sends_it(self, policy):
        """Break-proof: leave reasoning out of policy_parameters and this fails."""
        policy.setattr(settings, "openrouter_require_parameters", True)
        targets = {"research": ("vendor/r", ["together"])}
        listings = {"vendor/r": [_endpoint("together", "fp8", NO_REASONING)]}
        found = {f.subject: f for f in check_policy(targets, listings)}
        assert not found["policy research via together"].ok
        assert "does not list reasoning" in found["policy research via together"].detail
        assert not found["policy research"].ok
        assert "no endpoint of vendor/r qualifies — require_parameters" in found["policy research"].detail

    def test_a_seat_that_sends_none_does_not_need_it(self, policy):
        policy.setattr(settings, "openrouter_require_parameters", True)
        targets = {"search": ("vendor/s", [])}
        listings = {"vendor/s": [_endpoint("maker", None, ["max_tokens", "temperature"])]}
        found = {f.subject: f for f in check_policy(targets, listings)}
        assert found["policy search"].ok

    def test_a_model_the_catalogue_lists_without_reasoning_is_not_asked_for_it(self, policy):
        """The client sends such a model no reasoning (model_can_reason), so no
        endpoint of it must take it."""
        policy.setattr(settings, "openrouter_require_parameters", True)
        assert "reasoning" not in policy_parameters("triage", "vendor/plain", {"vendor/plain": False})
        assert "reasoning" in policy_parameters("triage", "vendor/thinker", {"vendor/thinker": True})
        assert "reasoning" in policy_parameters("triage", "vendor/unlisted", {})

    def test_temperature_is_required_with_the_rest(self, policy):
        """OpenRouter filters on every parameter sent once require_parameters is on,
        temperature included, which the pin check reports only as information."""
        assert "temperature" in policy_parameters("search", "vendor/s")


class TestTemperatureIsRequiredOnlyWhereItIsSent:
    """The client sends no temperature to a model the catalogue lists without it
    (routing/openrouter.py, model_takes_temperature), so no endpoint of that model must
    take it. On 2026-12-08 every endpoint of the recompute tier's model lacked it and
    preflight failed the seat, rightly, while the client still sent it."""

    def test_a_model_the_catalogue_lists_without_temperature_is_not_asked_for_it(self, policy):
        """Break-proof: keep temperature in policy_parameters whatever the catalogue
        says and this fails."""
        assert "temperature" not in policy_parameters(
            "recompute", "vendor/no-temperature", temperatures={"vendor/no-temperature": False})
        assert "temperature" in policy_parameters(
            "recompute", "vendor/tempered", temperatures={"vendor/tempered": True})
        assert "temperature" in policy_parameters("recompute", "vendor/unlisted", temperatures={})

    def test_its_endpoints_then_serve_the_seat(self, policy):
        policy.setattr(settings, "openrouter_require_parameters", True)
        targets = {"recompute": ("vendor/no-temperature", ["maker"])}
        listings = {"vendor/no-temperature": [
            _endpoint("maker", None, ["response_format", "max_tokens", "reasoning"])]}
        served = {f.subject: f for f in check_policy(
            targets, listings, temperatures={"vendor/no-temperature": False})}
        assert served["policy recompute"].ok, served["policy recompute"].detail
        # Without the catalogue's word the call would send it, and the seat has none.
        refused = {f.subject: f for f in check_policy(targets, listings)}
        assert not refused["policy recompute"].ok
        assert "does not list temperature" in refused["policy recompute"].detail


class TestTheClosingLineNamesTheLastRule:
    def test_the_floor_then_the_parameters_remove_everything(self, policy):
        """Break-proof: have _closing pass whatever the rules say and this fails."""
        policy.setattr(settings, "openrouter_quantizations", FLOOR)
        policy.setattr(settings, "openrouter_require_parameters", True)
        targets = {"triage": ("vendor/t", [])}
        listings = {"vendor/t": [_endpoint("alpha/fp4", "fp4"),
                                 _endpoint("beta/fp8", "fp8", NO_REASONING)]}
        found = {f.subject: f for f in check_policy(targets, listings)}
        seat = found["policy triage"]
        assert not seat.ok
        assert "require_parameters" in seat.detail.split("removed the last")[0]
        assert "the floor: alpha/fp4 is fp4" in seat.detail
        assert "require_parameters: beta/fp8 does not list reasoning" in seat.detail

    def test_a_seat_with_no_listing_is_blind_and_fails(self, policy):
        policy.setattr(settings, "openrouter_quantizations", FLOOR)
        found = {f.subject: f for f in check_policy({"triage": ("vendor/t", [])}, {})}
        assert not found["policy triage"].ok and "blind" in found["policy triage"].detail


class TestTheExemptionAndTheDataRulesAreNamed:
    def test_the_exemption_warning_and_the_probe_note_are_printed(self, policy):
        policy.setattr(settings, "openrouter_data_collection", "deny")
        policy.setattr(settings, "openrouter_policy_exempt", "vendor/under-test")
        targets = {"check": ("vendor/under-test", ["maker"])}
        listings = {"vendor/under-test": [_endpoint("maker", "fp8")]}
        findings = check_policy(targets, listings)
        subjects = [f.subject for f in findings]
        assert subjects[0] == "policy exempt" and "vendor/under-test" in findings[0].detail
        assert subjects[-1] == "policy data rules" and "probe" in findings[-1].detail

    def test_an_exempt_model_with_no_pin_is_read_unordered(self, policy):
        """Its calls go out with no order (provider_preferences), so every endpoint counts."""
        policy.setattr(settings, "openrouter_quantizations", FLOOR)
        policy.setattr(settings, "openrouter_policy_exempt", "vendor/under-test")
        policy.setattr(settings, "openrouter_provider_order", "check:alpha")
        targets = {"check": ("vendor/under-test", ["alpha"])}
        listings = {"vendor/under-test": [_endpoint("alpha", "fp4"), _endpoint("beta", "fp8")]}
        found = {f.subject: f for f in check_policy(targets, listings)}
        assert "policy check via alpha" not in found
        assert found["policy check"].ok and found["policy check"].detail.startswith("1 of 2")


@pytest.mark.asyncio
class TestRunReadsEverySeat:
    async def test_with_a_policy_set_an_unpinned_seat_is_read_and_closed(self, policy):
        """Break-proof: fetch only the pinned seats' listings in run() and this fails."""
        policy.setattr(settings, "openrouter_quantizations", FLOOR)
        fetched: list[str] = []
        triage_model = OpenRouterClient(api_key="x").get_model("triage")

        async def fake_fetch(path: str) -> dict:
            fetched.append(path)
            if path == "/models":
                return {"data": [{"id": triage_model, "supported_parameters": ALL}]}
            return {"data": {"endpoints": [_endpoint("alpha/fp8", "fp8")]}}

        policy.setattr(preflight, "_fetch", fake_fetch)
        findings = await preflight.run()
        assert f"/models/{triage_model}/endpoints" in fetched
        triage = next(f for f in findings if f.subject == "policy triage")
        assert triage.ok and triage.detail.startswith("1 of 1")

    async def test_the_catalogue_says_which_models_take_temperature(self, policy):
        """Break-proof: stop reading temperature from the catalogue in run() and this fails."""
        policy.setattr(settings, "openrouter_require_parameters", True)
        triage_model = OpenRouterClient(api_key="x").get_model("triage")
        no_temperature = ["response_format", "max_tokens", "reasoning"]

        async def fake_fetch(path: str) -> dict:
            if path == "/models":
                return {"data": [{"id": triage_model, "supported_parameters": no_temperature}]}
            return {"data": {"endpoints": [_endpoint("alpha/fp8", "fp8", no_temperature)]}}

        policy.setattr(preflight, "_fetch", fake_fetch)
        findings = await preflight.run()
        triage = next(f for f in findings if f.subject == "policy triage")
        assert triage.ok, triage.detail


class TestTheProgressJudgeIsASeatOfItsOwn:
    """The owner, 2026-12-08: the judge's own model is a fix for the mathematics
    workflow only, so it has its own tier, read like any other seat."""

    def test_with_its_own_model_it_is_read_under_its_own_name(self, policy):
        """Break-proof: leave progress out of _call_targets and this fails."""
        from autornd.routing.openrouter import provider_order_for

        policy.setitem(OpenRouterClient.FUNCTION_MODELS, "progress", "vendor/progress-tier")
        policy.setattr(settings, "openrouter_provider_order", "progress:maker/fp8")
        targets = preflight._call_targets()
        assert targets["progress"] == ("vendor/progress-tier", provider_order_for("progress"))
        assert provider_order_for("progress")
        model, note = preflight._pin_target("progress", {"progress": "vendor/progress-tier"})
        assert model == "vendor/progress-tier" and note == ""

    def test_unset_it_is_no_seat_and_a_pin_for_it_is_read_by_no_call(self, policy):
        """The judge then calls the recompute tier, which reads 'recompute:' entries."""
        assert "progress" not in preflight._call_targets()
        model, note = preflight._pin_target("progress", {"recompute": "vendor/r"})
        assert model is None and "MODEL_PROGRESS is unset" in note

    def test_the_setting_reaches_the_tier_map(self, policy):
        """Break-proof: leave progress out of rebuild_function_models and this fails."""
        from autornd.routing.openrouter import rebuild_function_models

        policy.setattr(OpenRouterClient, "FUNCTION_MODELS", dict(OpenRouterClient.FUNCTION_MODELS))
        policy.setattr(settings, "model_progress", "vendor/progress-tier")
        rebuild_function_models()
        client = OpenRouterClient(api_key="x")
        assert client.progress_model() == "vendor/progress-tier"
        assert client.progress_function() == "progress"

    def test_the_setting_is_optional_and_needs_a_vendor(self):
        from pydantic import ValidationError

        from autornd.config import _OPTIONAL_TIERS, PINNABLE_TIERS, Settings
        assert "model_progress" in _OPTIONAL_TIERS and "progress" in PINNABLE_TIERS
        assert Settings.model_fields["model_progress"].default == ""
        with pytest.raises(ValidationError):
            Settings(model_progress="no-vendor")


@pytest.mark.asyncio
class TestTheReasoningListMatchesWhatIsSent:
    """The guard on REASONING_FUNCTIONS: each seat's real call, recorded."""

    async def _sent(self, monkeypatch) -> dict[str, set[bool]]:
        from autornd.engine import compute_check, phases, progress
        from autornd.knowledge import context, research
        from autornd.knowledge.absence import name_terms
        from autornd.models.verdicts import PlanVerdict, SpecialistRole, TriageVerdict
        from autornd.specialists.base import Specialist

        monkeypatch.setattr(settings, "model_research", "vendor/research")
        seen: dict[str, set[bool]] = {}
        replies = {
            "triage": {"domains": ["backend"], "risk": "medium",
                       "specialists": ["systems_architect"], "summary": "s",
                       "asks": [], "terms": []},
            "research": {"queries": ["q"], "briefing": "b"},
            "architecture": {"ready": True, "plan": "p", "blockers": [], "success_criteria": ["c"]},
            "recompute": {"results": [], "progress": True, "fixed": [], "unchanged": [],
                          "verdict": "held", "problems": []},
            "progress": {"progress": True, "fixed": [], "unchanged": []},
            "check": {"verdict": "held", "problems": []},
        }
        answer = {"reasoning": "r", "done": True, "green": True, "red_cause": None,
                  "iteration": 1, "summary": "the work"}

        async def chat_json(function, system_prompt, user_message, **kw):
            seen.setdefault(function, set()).add(bool(kw.get("reasoning")))
            data = dict(replies.get(function, answer))
            return data, make_mock_response(data)

        async def chat(function, system_prompt, user_message, **kw):
            seen.setdefault(function, set()).add(bool(kw.get("reasoning")))
            return make_mock_response({"passages": []})

        client = OpenRouterClient(api_key="test")
        client.chat_json = AsyncMock(side_effect=chat_json)
        client.chat = AsyncMock(side_effect=chat)
        triage = TriageVerdict(domains=["backend"], risk="medium",
                               specialists=["systems_architect"], summary="s")
        plan = PlanVerdict(ready=True, plan="p", blockers=[], success_criteria=["c"])

        def lead(function: str) -> Specialist:
            return Specialist(role=SpecialistRole.SYSTEMS_ARCHITECT, name="Lead",
                              domain="mathematics", system_prompt="You are a test lead.",
                              router_function=function)

        await phases.run_triage(client, "r")
        await phases.run_asks(client, "r")
        await phases.run_plan(client, "r", triage, [], context="grounding")
        await phases.run_recompute(client, "r", asks=[{"number": 1, "quote": "q", "kind": "value"}],
                                   samples=1)
        round_ = {"iteration": 1, "summary": "s", "problems": []}
        await progress.judge_progress(client, "r", round_, {**round_, "iteration": 2})
        # The judge on a tier of its own (the owner, 2026-12-08), as well as on recompute.
        monkeypatch.setitem(OpenRouterClient.FUNCTION_MODELS, "progress", "vendor/progress")
        await progress.judge_progress(client, "r", round_, {**round_, "iteration": 2})
        await phases.run_implement(client, "r", plan, [lead("engineering")], iteration=1)
        await phases.run_implement(client, "r", plan, [lead("premium")], iteration=1)
        try:
            await compute_check.run_compute_review(client, "r", "a")
        except Exception:
            pass  # the call was made and recorded; its reply shape is not the point
        await research._read_chunk(client, "q", "a stretch")
        await context.expand_queries(client, "r")
        await name_terms(client, "r", [{"number": 1, "quote": "the value", "kind": "value"}])
        return seen

    async def test_every_function_that_sends_reasoning_is_listed_and_no_other(self, monkeypatch):
        """Break-proof: drop a function from REASONING_FUNCTIONS, or list one that
        sends none, and this fails."""
        seen = await self._sent(monkeypatch)
        sending = {f for f, flags in seen.items() if True in flags}
        assert sending == set(REASONING_FUNCTIONS)
