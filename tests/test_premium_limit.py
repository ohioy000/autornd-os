"""A premium call needs a spend limit from the caller (owner's ruling, 2026-12-03).

**Why.** The premium model costs several times the other seats, and run 6 showed an abstract question can
use a long reply: the architecture model spent all 65,536 tokens of its reasoning twice and wrote nothing.
So the harness asks the caller for a limit before any premium spend, and spends it on the premium run:
60 percent buys the reply and its reasoning, 40 percent buys pages for the run to read.
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from autornd.config import settings
from autornd.graph.adapter import PhaseRunner
from autornd.profiles import load_profile, reset_profile, set_profile
from autornd.routing import openrouter
from autornd.routing.openrouter import (PREMIUM_MAX_REPLY_TOKENS, OpenRouterClient,
                                        PremiumLimitNeeded)

MODEL = "vendor/premium-model"
# Per token: '$1' per million prompt tokens, '$5' per million completion tokens.
RATES = (1e-6, 5e-6)


@pytest.fixture(autouse=True)
def _narrow_reading():
    """Wide reading is set for a run's own task; a test that sets it in the
    shared test context must not leave it set for the next."""
    from autornd.knowledge.research import reading_chars
    token = reading_chars.set(0)
    yield
    reading_chars.reset(token)


@pytest.fixture
def premium(monkeypatch):
    monkeypatch.setattr(settings, "model_premium", MODEL)
    monkeypatch.setitem(openrouter._model_pricing, MODEL, RATES)
    return OpenRouterClient(api_key="test")


class TestThePremiumReplyNeedsALimit:
    def test_no_limit_refuses_before_any_spend_and_names_the_price(self, premium):
        with pytest.raises(PremiumLimitNeeded) as caught:
            premium.premium_reply_tokens(MODEL, 4096)
        assert caught.value.model == MODEL and caught.value.rate == RATES[1]
        assert "premium_limit_usd" in str(caught.value)
        # 65,536 tokens at '$5' per million is about '$0.33'.
        assert "$0.33" in str(caught.value)

    def test_the_reply_is_capped(self, premium):
        premium.premium_limit = 100.0
        assert premium.premium_reply_tokens(MODEL, 4096) == PREMIUM_MAX_REPLY_TOKENS

    def test_the_reply_never_gets_less_than_the_node_asked(self, premium):
        premium.premium_limit = 0.01
        assert premium.premium_reply_tokens(MODEL, 4096) == 4096

    def test_a_model_with_no_rate_keeps_what_it_asked(self, premium, monkeypatch):
        monkeypatch.delitem(openrouter._model_pricing, MODEL)
        premium.premium_limit = 1.0
        assert premium.premium_reply_tokens(MODEL, 4096) == 4096

    def test_a_limit_is_needed_only_when_a_premium_model_is_set(self, premium, monkeypatch):
        assert premium.needs_premium_limit()
        premium.premium_limit = 1.0
        assert not premium.needs_premium_limit()
        premium.premium_limit = None
        monkeypatch.setattr(settings, "model_premium", "")
        assert not premium.needs_premium_limit()

    async def test_a_premium_chat_with_no_limit_is_refused_before_the_post(self, premium):
        with pytest.raises(PremiumLimitNeeded):
            await premium.chat("premium", "system", "user")


class TestTriageStopsAndAsks:
    def _verdict(self, *roles):
        return SimpleNamespace(specialists=list(roles))

    def test_a_premium_role_with_no_limit_stops_the_run_after_triage(self, premium):
        set_profile(load_profile("engineering"))
        try:
            with pytest.raises(PremiumLimitNeeded):
                PhaseRunner(premium)._ask_for_a_premium_limit(
                    self._verdict("applied_mathematician"))
        finally:
            reset_profile()

    async def test_the_triage_phase_asks_before_it_returns(self, premium, monkeypatch):
        from unittest.mock import AsyncMock

        from autornd.engine import phases
        monkeypatch.setattr(phases, "run_triage", AsyncMock(
            return_value=(self._verdict("applied_mathematician"), None)))
        set_profile(load_profile("engineering"))
        try:
            with pytest.raises(PremiumLimitNeeded):
                await PhaseRunner(premium)._phase_triage(None, SimpleNamespace(request="x"))
        finally:
            reset_profile()

    def test_a_premium_role_with_a_limit_goes_on(self, premium):
        premium.premium_limit = 1.0
        set_profile(load_profile("engineering"))
        try:
            PhaseRunner(premium)._ask_for_a_premium_limit(
                self._verdict("applied_mathematician"))
        finally:
            reset_profile()

    def test_no_premium_role_goes_on_with_no_limit(self, premium):
        set_profile(load_profile("engineering"))
        try:
            PhaseRunner(premium)._ask_for_a_premium_limit(self._verdict("electrical_engineer"))
        finally:
            reset_profile()


class TestTheApiCarriesTheLimit:
    def test_the_limit_is_added_to_the_run_ceiling(self, monkeypatch):
        from autornd.api import routes
        monkeypatch.setattr(settings, "run_spend_ceiling_usd", 2.0)
        client = routes._bound_client(1.5)
        assert client.premium_limit == 1.5
        assert client.spend_ceiling == 3.5

    def test_no_limit_leaves_the_ceiling_alone(self, monkeypatch):
        from autornd.api import routes
        monkeypatch.setattr(settings, "run_spend_ceiling_usd", 2.0)
        client = routes._bound_client()
        assert client.premium_limit is None and client.spend_ceiling == 2.0

    def test_a_limit_out_of_bounds_is_refused(self):
        from pydantic import ValidationError

        from autornd.api.routes import WorkflowRequest
        for bad in (0, -1, 101):
            with pytest.raises(ValidationError):
                WorkflowRequest(request="x", premium_limit_usd=bad)


@pytest.mark.asyncio
class TestTheCallerIsToldWhatToSet:
    async def test_a_stopped_run_reports_the_model_and_its_price(
            self, api_client, tmp_path, monkeypatch):
        """The run ends blocked, and its detail carries a typed record of the ask."""
        from unittest.mock import AsyncMock

        from autornd.api import routes
        from tests.test_api import _wire_file_backed_run
        routes._run_gate._in_flight.clear()
        made, _ = await _wire_file_backed_run(tmp_path, monkeypatch)
        real = routes.OpenRouterClient

        def _asking():
            client = real()
            client.chat_json = AsyncMock(side_effect=PremiumLimitNeeded(MODEL, RATES[1]))
            return client
        monkeypatch.setattr(routes, "OpenRouterClient", _asking)
        resp = await api_client.post("/api/workflows/sync",
                                     json={"request": "Prove the bound."})
        routes._run_gate._in_flight.clear()
        wf_id = resp.json()["data"]["id"]
        detail = (await api_client.get(f"/api/workflows/{wf_id}")).json()["data"]
        asked = detail["premium_limit_needed"]
        assert asked["model"] == MODEL
        assert asked["rate_per_output_token"] == RATES[1]
        assert asked["example_reply_cost"] == round(RATES[1] * 65_536, 4)
        assert "premium_limit_usd" in (detail.get("error") or "")


class TestAPremiumCallTakesItsModelsServing:
    """A profile's own pin carries its serving (routing/pins.py)."""

    def _profile_pins(self, monkeypatch, pins):
        monkeypatch.setattr(openrouter, "pinned_order", lambda tier: pins.get(tier))
        monkeypatch.setattr(openrouter, "active_pin", lambda tier: None)

    def test_with_no_premium_model_it_takes_the_architecture_serving(self, monkeypatch):
        """Found 2026-12-03: it took the engineering serving, which need not host
        the architecture model the call runs on."""
        monkeypatch.setattr(settings, "model_premium", "")
        self._profile_pins(monkeypatch, {"engineering": ["EngHost"], "architecture": ["ArchHost"]})
        assert openrouter.provider_order_for("premium") == ["ArchHost"]

    def test_with_a_premium_model_it_takes_its_own_pin(self, monkeypatch):
        monkeypatch.setattr(settings, "model_premium", MODEL)
        # The table startup rebuilds from settings (rebuild_function_models).
        monkeypatch.setitem(OpenRouterClient.FUNCTION_MODELS, "premium", MODEL)
        self._profile_pins(monkeypatch, {"architecture": ["ArchHost"], "premium": ["PremHost"]})
        assert openrouter.provider_order_for("premium") == ["PremHost"]


class TestAPremiumRunGetsMoreRoom:
    """Owner's ruling, 2026-12-03: hard problems get "way more context", budgeted."""

    def test_the_reply_gets_sixty_percent_of_what_is_left(self, premium):
        premium.premium_limit = 1.0
        # 60 cents at '$5' per million is 120,000 tokens, give or take float rounding.
        assert premium.premium_reply_tokens(MODEL, 4096) in (119_999, 120_000)
        premium.spend_by_function["premium"] = 0.5
        assert premium.premium_reply_tokens(MODEL, 4096) in (59_999, 60_000)

    def test_a_premium_run_with_a_limit_reads_wide(self, premium, monkeypatch):
        monkeypatch.setattr(OpenRouterClient, "FUNCTION_MODELS", {"premium": MODEL})
        monkeypatch.setitem(openrouter._model_context, MODEL, 1_000_000)
        import contextvars

        from autornd.knowledge import research

        def triage():
            set_profile(load_profile("engineering"))
            try:
                PhaseRunner(premium)._ask_for_a_premium_limit(
                    SimpleNamespace(specialists=["applied_mathematician"]))
            finally:
                reset_profile()
            return research._max_documents(), research._whole_chars()

        premium.premium_limit = 0.1
        wide = contextvars.copy_context().run(triage)
        # 4 cents at '$1' per million prompt tokens is 40,000 tokens, 160,000
        # characters, over twelve pages.
        assert wide == (research.MAX_DOCUMENTS * 2, 160_000 // (research.MAX_DOCUMENTS * 2))
        # Another run's task does not read wide.
        assert research._max_documents() == research.MAX_DOCUMENTS

    def test_a_run_with_no_premium_role_reads_as_before(self, premium):
        import contextvars

        from autornd.knowledge import research

        def triage():
            set_profile(load_profile("engineering"))
            try:
                PhaseRunner(premium)._ask_for_a_premium_limit(
                    SimpleNamespace(specialists=["electrical_engineer"]))
            finally:
                reset_profile()
            return research._max_documents()

        premium.premium_limit = 1.0
        assert contextvars.copy_context().run(triage) == research.MAX_DOCUMENTS

    def test_a_wide_run_hands_on_more_of_a_long_page(self):
        import contextvars

        from autornd.knowledge import research
        page = "\n".join(f"line {i} of filler text about something else" if i % 50
                         else f"line {i}: the cutoff voltage is stated here"
                         for i in range(3000))

        def read():
            # Room for 12,000 characters a page: ten excerpts of 1,200.
            research.reading_chars.set(12_000 * research.MAX_DOCUMENTS * 2)
            return research._excerpts(page, {"cutoff"})
        narrow = research._excerpts(page, {"cutoff"})
        wide = contextvars.copy_context().run(read)
        assert len(narrow) == research.DOCUMENT_EXCERPTS
        assert len(wide) == 10

    async def test_a_premium_lead_is_told_to_check_its_reading(self, monkeypatch):
        from autornd.engine import phases
        seen = {}

        class Lead:
            router_function = "premium"
            name = "Applied Mathematician"

            async def run(self, client, prompt, **kw):
                seen["prompt"] = prompt
                raise RuntimeError("stop here")
        monkeypatch.setattr(phases, "select_lead", lambda *a: (Lead(), []))
        with pytest.raises(RuntimeError, match="stop here"):
            await phases.run_implement(None, "Prove it.", None, [], 1)
        assert phases.PREMIUM_WORK_NOTE in seen["prompt"]


class TestThePagesAreBoughtFromFortyPercent:
    """Owner's ruling, 2026-12-03: 60 40, reasoning first; context from the limit by simple sums."""

    @pytest.fixture
    def windows(self, premium, monkeypatch):
        monkeypatch.setattr(OpenRouterClient, "FUNCTION_MODELS",
                            {"premium": MODEL, "engineering": "vendor/other"})
        monkeypatch.setitem(openrouter._model_context, MODEL, 1_000_000)
        monkeypatch.setitem(openrouter._model_context, "vendor/other", 1_000_000)
        return premium

    def test_forty_percent_at_the_prompt_rate_four_characters_a_token(self, windows):
        windows.premium_limit = 0.1
        # 4 cents at '$1' per million is 40,000 tokens.
        assert windows.premium_reading_chars(MODEL) == 160_000

    def test_the_pages_fit_half_the_smallest_window(self, windows, monkeypatch):
        monkeypatch.setitem(openrouter._model_context, "vendor/other", 200_000)
        windows.premium_limit = 10.0
        assert windows.premium_reading_chars(MODEL) == 100_000 * 4

    def test_the_pages_leave_the_premium_window_room_for_the_reply(self, windows):
        windows.premium_limit = 10.0
        # The reply buys 1.2 million tokens, capped at 524,288.
        fits = 1_000_000 - PREMIUM_MAX_REPLY_TOKENS - openrouter.PREMIUM_PROMPT_ROOM_TOKENS
        assert windows.premium_reading_chars(MODEL) == fits * 4

    def test_a_window_nobody_stated_is_taken_small(self, windows, monkeypatch):
        monkeypatch.delitem(openrouter._model_context, "vendor/other")
        windows.premium_limit = 10.0
        assert windows.premium_reading_chars(MODEL) == (
            openrouter.UNKNOWN_CONTEXT_TOKENS // 2 * 4)

    def test_a_seat_that_does_not_read_the_pages_does_not_cap_them(self, windows, monkeypatch):
        monkeypatch.setitem(OpenRouterClient.FUNCTION_MODELS, "search", "vendor/small")
        monkeypatch.setitem(openrouter._model_context, "vendor/small", 1_000)
        windows.premium_limit = 0.1
        assert windows.premium_reading_chars(MODEL) == 160_000

    def test_no_limit_or_no_rate_reads_as_any_other_run(self, windows, monkeypatch):
        assert windows.premium_reading_chars(MODEL) == 0
        windows.premium_limit = 1.0
        monkeypatch.delitem(openrouter._model_pricing, MODEL)
        assert windows.premium_reading_chars(MODEL) == 0

    def test_a_small_budget_never_reads_less_than_another_run(self):
        import contextvars

        from autornd.knowledge import research

        def read():
            research.reading_chars.set(1)
            return research._whole_chars(), research._excerpt_count()
        assert contextvars.copy_context().run(read) == (
            research.DOCUMENT_WHOLE_CHARS, research.DOCUMENT_EXCERPTS)


@pytest.mark.asyncio
class TestAPremiumCallWaitsForItsReply:
    """Run 13 (2026-12-03) failed at the client's 120-second wait on a long premium reply."""

    async def _timeout_of(self, function, monkeypatch):
        seen = {}

        class Client:
            async def post(self, path, json, **kw):
                seen.update(kw)
                return "ok"
        client = OpenRouterClient(api_key="test")
        await client._post_retrying_transient_faults(
            Client(), "/chat/completions", {}, MODEL, function, 0, 100, [None])
        return seen.get("timeout")

    async def test_a_premium_call_waits_as_long_as_the_run_budget(self, monkeypatch):
        monkeypatch.setattr(settings, "run_time_budget_seconds", 1800.0)
        timeout = await self._timeout_of("premium", monkeypatch)
        assert timeout.read == 1800.0 and timeout.connect == 120.0

    async def test_any_other_call_keeps_the_client_wait(self, monkeypatch):
        assert await self._timeout_of("engineering", monkeypatch) is None
