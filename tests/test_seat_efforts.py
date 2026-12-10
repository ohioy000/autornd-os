"""The reasoning effort each seat asks for (owner's ruling of 2026-12-08, the serving plan).

xhigh on every seat, but the progress judge at max and the premium answer at high,
and the recompute samples with thinking off (the owner, later on 2026-12-08: a simple
step that should not think long); the check asks for low (the owner, 2026-12-10). The asks call and
the page reader are off again after the probe of 2026-12-08 (tests/test_176_review.py,
tests/test_reader_tier.py). Research and the asks call have their ceilings
raised with the effort, as do the page reader and the absence check: at xhigh
OpenRouter gives a budget model about 95% of a call's ceiling to reasoning. And
reasoning goes only to a model that can reason: the catalogue's supported_parameters,
read at startup, says which, so a seat whose model takes no reasoning is not left with
no provider when require_parameters is on.

Provider-free: every call is answered by a double that records what was sent.
"""

from __future__ import annotations

from unittest.mock import AsyncMock

import httpx
import pytest

from autornd import config
from autornd.config import SEAT_EFFORT, settings
from autornd.engine import phases, progress
from autornd.engine.compute_check import CHECK_EFFORT
from autornd.engine.phases import PREMIUM_EFFORT
from autornd.engine.progress import JUDGE_EFFORT, PROGRESS_MAX_TOKENS
from autornd.models.verdicts import TriageVerdict
from autornd.routing import openrouter
from autornd.routing.openrouter import (OpenRouterClient, model_can_reason,
                                        model_takes_temperature)
from tests.conftest import make_mock_response
from tests.test_serving_policy import _Capture


def _recording(reply: dict):
    """A client whose chat_json gives `reply` and records the options of each call."""
    client = OpenRouterClient(api_key="test")
    seen: list[dict] = []

    async def chat_json(function, system_prompt, user_message, **kw):
        seen.append({"function": function, **kw})
        return dict(reply), make_mock_response(reply)

    client.chat_json = AsyncMock(side_effect=chat_json)
    return client, seen


class TestTheLevelsAreTheRuledOnes:
    def test_each_constant_holds_its_ruled_level(self):
        assert SEAT_EFFORT == "xhigh"
        assert PREMIUM_EFFORT == "high"
        assert JUDGE_EFFORT == "max"
        assert CHECK_EFFORT == "low"  # the owner, 2026-12-10

    def test_the_raised_ceilings(self):
        from autornd.knowledge.absence import TERMS_MAX_TOKENS
        from autornd.knowledge.research import READER_MAX_TOKENS
        assert phases.ASKS_MAX_TOKENS == 65536
        assert READER_MAX_TOKENS == 65536
        assert TERMS_MAX_TOKENS == 65536
        assert config.Settings.model_fields["research_max_tokens"].default == 65536
        assert PROGRESS_MAX_TOKENS == 65536


@pytest.mark.asyncio
class TestEachSeatSendsItsEffort:
    async def test_triage_sends_xhigh(self):
        """Break-proof: take reasoning= out of run_triage and this fails."""
        client, seen = _recording({"domains": ["backend"], "risk": "medium",
                                   "specialists": ["systems_architect"], "summary": "s"})
        await phases.run_triage(client, "Set the retry backoff to 60 seconds.")
        assert seen[0]["function"] == "triage"
        assert seen[0]["reasoning"] == {"effort": "xhigh"}

    async def test_the_architecture_plan_sends_xhigh(self):
        """Break-proof: take reasoning= out of run_plan and this fails."""
        client, seen = _recording({"ready": True, "plan": "p", "blockers": [],
                                   "success_criteria": ["c"]})
        triage = TriageVerdict(domains=["backend"], risk="medium",
                               specialists=["systems_architect"], summary="s")
        await phases.run_plan(client, "Build it.", triage, [], context="grounding")
        plan = [s for s in seen if s["function"] == "architecture"]
        assert len(plan) == 1
        assert plan[0]["reasoning"] == {"effort": "xhigh"}

    async def test_every_recompute_sample_leaves_thinking_to_the_model(self):
        """Corrected (rule 7) twice. The owner's ruling of 2026-12-08, after the serving
        plan: the samples are a simple step that should not think long, so each one
        sent thinking off where the plan's xhigh had been. Then the owner's choice after
        the probe of 2026-12-08: thinking off, two of three samples made a mistake the
        draft had avoided and blocked a right answer, so the samples send no reasoning
        option again, as before the plan, and the model thinks as briefly as it chooses
        (a median of 417 thinking tokens over 1,053 calls in November, none cut off).
        Break-proof: put thinking off or xhigh back on the sample call and this fails."""
        client, seen = _recording({"results": [{"ask": 1, "value": "2", "unit": ""}]})
        await phases.run_recompute(client, "Compute it.",
                                   asks=[{"number": 1, "quote": "the value", "kind": "value"}],
                                   samples=2)
        assert len(seen) == 2 and all(s["function"] == "recompute" for s in seen)
        assert all(s.get("reasoning") is None for s in seen)

    async def test_the_progress_judge_sends_max_with_its_ceiling(self):
        """Break-proof: put SEAT_EFFORT back in judge_progress and this fails."""
        client, seen = _recording({"progress": True, "fixed": ["a"], "unchanged": []})
        round_ = {"iteration": 1, "summary": "s", "problems": ["p"]}
        await progress.judge_progress(client, "r", round_, {**round_, "iteration": 2})
        assert seen[0]["function"] == "recompute"
        assert seen[0]["reasoning"] == {"effort": "max"}
        assert seen[0]["max_tokens"] == 65536

    async def test_the_progress_judge_runs_on_its_own_tier_when_that_has_a_model(
            self, monkeypatch):
        """The owner, 2026-12-08: the judge's new model was a fix for the mathematics
        workflow, not for the whole harness, so the judge has a tier of its own and the
        recompute samples keep theirs. With that tier unset the judge runs on the
        recompute tier, as the test above shows. Break-proof: name "recompute" in
        judge_progress again and this fails."""
        monkeypatch.setitem(OpenRouterClient.FUNCTION_MODELS, "progress", "vendor/progress-tier")
        client, seen = _recording({"progress": True, "fixed": ["a"], "unchanged": []})
        round_ = {"iteration": 1, "summary": "s", "problems": ["p"]}
        await progress.judge_progress(client, "r", round_, {**round_, "iteration": 2})
        assert seen[0]["function"] == "progress"
        assert seen[0]["reasoning"] == {"effort": "max"}
        assert seen[0]["max_tokens"] == 65536
        assert client.get_model("progress") == "vendor/progress-tier"


@pytest.fixture
def catalogue(monkeypatch):
    """An empty parameter table, so a test lists only the models it names."""
    monkeypatch.setattr(openrouter, "_model_parameters", {})
    return openrouter._model_parameters


def _client() -> OpenRouterClient:
    client = OpenRouterClient(api_key="test", base_url="https://router.example/api/v1")
    client._client = _Capture()
    return client


@pytest.mark.asyncio
class TestReasoningGoesOnlyToModelsThatCanReason:
    async def test_a_model_listed_without_reasoning_is_sent_none(self, catalogue):
        """Break-proof: take the gate out of chat() and this fails."""
        catalogue["vendor/plain"] = frozenset({"temperature", "max_tokens", "response_format"})
        client = _client()
        response = await client.chat(function="search", system_prompt="s", user_message="u",
                                     model="vendor/plain", reasoning={"effort": "xhigh"})
        _, body = client._client.posts[0]
        assert "reasoning" not in body
        assert response.record["effort"] is None

    async def test_a_model_listed_with_reasoning_is_sent_it(self, catalogue):
        catalogue["vendor/thinker"] = frozenset({"temperature", "max_tokens", "reasoning"})
        client = _client()
        await client.chat(function="research", system_prompt="s", user_message="u",
                          model="vendor/thinker", reasoning={"effort": "xhigh"})
        _, body = client._client.posts[0]
        assert body["reasoning"] == {"effort": "xhigh"}

    async def test_a_model_the_catalogue_does_not_list_is_sent_it_as_asked(self, catalogue):
        client = _client()
        await client.chat(function="research", system_prompt="s", user_message="u",
                          model="vendor/unlisted", reasoning={"effort": "xhigh"})
        _, body = client._client.posts[0]
        assert body["reasoning"] == {"effort": "xhigh"}
        assert model_can_reason("vendor/unlisted") is True

    async def test_a_dropped_option_is_not_counted_as_ignored_reasoning(self, catalogue):
        """The NO_REASONING counter reads what was sent: a model that cannot reason
        and was sent nothing is not a provider that dropped the setting."""
        catalogue["vendor/plain"] = frozenset({"temperature"})
        client = _client()
        await client.chat(function="search", system_prompt="s", user_message="u",
                          model="vendor/plain", reasoning={"effort": "xhigh"})
        assert client.no_reasoning_by_function == {}


@pytest.mark.asyncio
class TestTemperatureGoesOnlyToModelsThatTakeIt:
    """With require_parameters on, OpenRouter refuses an endpoint that does not list a
    parameter the call sends, and no endpoint of the recompute tier's model lists
    temperature (preflight on the owner's computer, 2026-12-08), so that seat had no
    provider at all. Before the serving plan require_parameters was off and the router
    did not filter on it. The catalogue says which models take it, as it says which
    can reason."""

    async def test_a_model_listed_without_temperature_is_sent_none(self, catalogue):
        """Break-proof: take the gate out of chat() and this fails."""
        catalogue["vendor/no-temperature"] = frozenset({"max_tokens", "response_format",
                                                        "reasoning"})
        client = _client()
        await client.chat(function="recompute", system_prompt="s", user_message="u",
                          model="vendor/no-temperature", temperature=0.0, max_tokens=512)
        _, body = client._client.posts[0]
        assert "temperature" not in body
        assert body["max_tokens"] == 512

    async def test_a_model_listed_with_temperature_is_sent_it(self, catalogue):
        catalogue["vendor/tempered"] = frozenset({"temperature", "max_tokens"})
        client = _client()
        await client.chat(function="engineering", system_prompt="s", user_message="u",
                          model="vendor/tempered", temperature=0.1)
        _, body = client._client.posts[0]
        assert body["temperature"] == 0.1

    async def test_a_model_the_catalogue_does_not_list_is_sent_it_as_asked(self, catalogue):
        client = _client()
        await client.chat(function="engineering", system_prompt="s", user_message="u",
                          model="vendor/unlisted", temperature=0.3)
        _, body = client._client.posts[0]
        assert body["temperature"] == 0.3
        assert model_takes_temperature("vendor/unlisted") is True
        assert model_takes_temperature(None) is True


@pytest.mark.asyncio
class TestTheCatalogueNamesEachModelsParameters:
    async def test_check_models_reads_supported_parameters_and_a_variant_takes_its_bases(
            self, monkeypatch, catalogue):
        """Break-proof: stop reading supported_parameters in check_models and this fails."""
        listed = [
            {"id": "vendor/thinker", "pricing": {"prompt": "0.000001", "completion": "0.000002"},
             "supported_parameters": ["temperature", "reasoning"]},
            {"id": "vendor/plain", "pricing": {"prompt": "0.000001", "completion": "0.000002"},
             "supported_parameters": ["temperature"]},
            {"id": "vendor/silent", "pricing": {"prompt": "0.000001", "completion": "0.000002"}},
        ]

        async def get(url, **kw):
            request = httpx.Request("GET", url)
            if url.endswith("/endpoints"):
                return httpx.Response(200, json={}, request=request)
            return httpx.Response(200, json={"data": listed}, request=request)

        fake = AsyncMock()
        fake.__aenter__ = AsyncMock(return_value=fake)
        fake.__aexit__ = AsyncMock(return_value=False)
        fake.get = AsyncMock(side_effect=get)
        monkeypatch.setattr(openrouter.httpx, "AsyncClient", lambda *a, **k: fake)
        for name in ("_model_pricing", "_model_per_request", "_model_status", "_model_context"):
            monkeypatch.setattr(openrouter, name, {})
        monkeypatch.setattr(settings, "model_check", "vendor/thinker:exacto")
        await openrouter.check_models()
        assert model_can_reason("vendor/thinker") is True
        assert model_can_reason("vendor/plain") is False
        assert model_can_reason("vendor/silent") is True
        assert model_can_reason("vendor/thinker:exacto") is True
        assert catalogue["vendor/thinker:exacto"] == frozenset({"temperature", "reasoning"})
