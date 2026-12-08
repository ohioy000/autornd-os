"""The serving policy: every call's provider object, built in one place (owner's rulings of 2026-12-08).

"for all models we should use fp8 min if not 16 when available", "always us when possible and
never shared data", with MiniMax excepted while it is under test. Six settings, each empty by
default, become fields of the provider object chat(), chat_json(), decide() and rerank() send
(routing/openrouter.py, provider_preferences). With none set, every body is the one sent before,
byte for byte; the reference bodies below are written out here, not built by the code under test.

Each guarded line was proven by breaking it: the helper always adding a floor, the rerank post
dropping the object, the skip list ignored, zero retention sent on every tier, every model treated
as exempt, the policy resolved from the raw function name, and a validator removed.
"""

from __future__ import annotations

import copy
import json

import pytest

from autornd import config, profiles
from autornd.config import PINNABLE_TIERS, Settings, settings
from autornd.routing import openrouter
from autornd.routing.openrouter import (
    OpenRouterClient, provider_order_for, provider_preferences, rebuild_function_models,
)

POLICY = ("openrouter_quantizations", "openrouter_quantizations_skip",
          "openrouter_require_parameters", "openrouter_data_collection",
          "openrouter_zdr", "openrouter_policy_exempt")


class _Reply:
    def __init__(self, body: dict):
        self.status_code = 200
        self._body = body
        self.text = json.dumps(body)

    def json(self):
        return self._body


class _Capture:
    """Records every post, as sent, and answers it the way the route it went to answers."""

    is_closed = False

    def __init__(self, content: str = '{"queries": ["q"]}'):
        self.posts: list[tuple[str, dict]] = []
        self.content = content

    async def post(self, path, json):
        self.posts.append((path, copy.deepcopy(json)))
        usage = {"prompt_tokens": 1, "completion_tokens": 1, "cost": 0.0}
        if path.endswith("/rerank"):
            return _Reply({"results": [{"index": 0, "relevance_score": 1.0}], "usage": usage})
        if path.endswith("/decisions"):
            return _Reply({"answers": {}, "usage": {"input_tokens": 1, "cost": 0.0}})
        return _Reply({"choices": [{"message": {"content": self.content},
                                    "finish_reason": "stop"}],
                       "usage": usage, "provider": "Vendor"})

    async def aclose(self):
        pass


@pytest.fixture
def policy(monkeypatch):
    """Every serving setting empty and every model the suite's, so a test sets only what it names."""
    for name in POLICY:
        monkeypatch.setattr(settings, name, False if name == "openrouter_require_parameters" else "")
    monkeypatch.setattr(settings, "openrouter_provider_order", "")
    monkeypatch.setattr(settings, "openrouter_provider_fallbacks", "")
    monkeypatch.setattr(settings, "profile_models", "")
    monkeypatch.setattr(settings, "model_decision", "vendor/decider")
    monkeypatch.setattr(settings, "model_ranker", "vendor/reranker")
    monkeypatch.setattr(OpenRouterClient, "FUNCTION_MODELS", dict(OpenRouterClient.FUNCTION_MODELS))
    monkeypatch.setattr(profiles, "_active_profile", profiles._active_profile)
    rebuild_function_models()
    return monkeypatch


@pytest.fixture
def every_tier(policy):
    """A model on every tier, so each resolves to itself."""
    for tier in PINNABLE_TIERS:
        policy.setitem(OpenRouterClient.FUNCTION_MODELS, tier, f"vendor/{tier}")
    policy.setattr(settings, "model_premium", "vendor/premium")
    return policy


def _client() -> OpenRouterClient:
    client = OpenRouterClient(api_key="test", base_url="https://router.example/api/v1")
    client._client = _Capture()
    return client


async def _bodies(client: OpenRouterClient) -> dict[str, dict]:
    """One call down each path; the body each one posted, by path name."""
    await client.chat(function="triage", system_prompt="s", user_message="u")
    await client.chat_json(function="research", system_prompt="s", user_message="u",
                           temperature=0.0, max_tokens=100, reasoning={"effort": "medium"})
    await client.decide({"request": "r"}, {"q": {"type": "noul"}})
    await client.rerank("vendor/reranker", "query", ["a", "b"], 1)
    chat, chat_json, decide, rerank = (body for _, body in client._client.posts)
    return {"chat": chat, "chat_json": chat_json, "decide": decide, "rerank": rerank}


class TestNothingSetChangesNothing:
    """With every new setting empty the bodies are today's, key for key and byte for byte."""

    @staticmethod
    def _today(order: list[str] | None) -> dict[str, dict]:
        provider = ({"provider": {"order": order, "allow_fallbacks": False}} if order else {})
        messages = [{"role": "system", "content": "s"}, {"role": "user", "content": "u"}]
        return {
            "chat": {"model": settings.model_triage, "messages": messages, "temperature": 0.3,
                     "max_tokens": 16384, "usage": {"include": True}, **provider},
            "chat_json": {"model": settings.model_research, "messages": messages,
                          "temperature": 0.0, "max_tokens": 100,
                          "response_format": {"type": "json_object"},
                          "reasoning": {"effort": "medium"}, "usage": {"include": True},
                          **provider},
            "decide": {"model": "vendor/decider", "state": {"request": "r"},
                       "questions": {"q": {"type": "noul"}}, **provider},
            # The ranker never sent a provider object, order or not.
            "rerank": {"model": "vendor/reranker", "query": "query", "documents": ["a", "b"],
                       "top_n": 1},
        }

    async def test_with_no_order_every_body_is_todays(self, policy):
        sent = await _bodies(_client())
        for path, body in self._today(None).items():
            assert json.dumps(sent[path]) == json.dumps(body), path

    async def test_with_a_general_order_every_body_is_todays(self, policy):
        policy.setattr(settings, "openrouter_provider_order", "Alpha, Beta")
        sent = await _bodies(_client())
        for path, body in self._today(["Alpha", "Beta"]).items():
            assert json.dumps(sent[path]) == json.dumps(body), path

    def test_the_helper_sends_nothing_where_nothing_was_sent(self, policy):
        for tier in (*PINNABLE_TIERS, "independent", "tier3_arm_a"):
            assert provider_preferences(tier, "vendor/m") is None, tier

    def test_the_exemption_and_skip_alone_send_nothing(self, policy):
        """Two lists that only narrow a rule are not a rule: with no rule set they add nothing."""
        policy.setattr(settings, "openrouter_quantizations_skip", "search")
        policy.setattr(settings, "openrouter_policy_exempt", "vendor/m")
        assert provider_preferences("triage", "vendor/m") is None
        assert openrouter.policy_in_force() is False


class TestTheFloorReachesEveryCallPath:
    async def test_all_four_paths_send_the_floor_as_set(self, policy):
        policy.setattr(settings, "openrouter_quantizations", "fp8,fp16")
        sent = await _bodies(_client())
        for path in ("chat", "chat_json", "decide", "rerank"):
            assert sent[path]["provider"]["quantizations"] == ["fp8", "fp16"], path

    async def test_the_floor_rides_beside_the_order(self, policy):
        policy.setattr(settings, "openrouter_quantizations", "fp8")
        policy.setattr(settings, "openrouter_provider_order", "triage:Alpha")
        client = _client()
        await client.chat(function="triage", system_prompt="s", user_message="u")
        (_, body), = client._client.posts
        assert body["provider"] == {"order": ["Alpha"], "allow_fallbacks": False,
                                    "quantizations": ["fp8"]}

    async def test_a_skipped_ranker_sends_no_object_at_all(self, policy):
        """The plan's remedy if /rerank refuses the object: skip the ranker, and it posts as before."""
        policy.setattr(settings, "openrouter_quantizations", "fp8")
        policy.setattr(settings, "openrouter_data_collection", "deny")
        policy.setattr(settings, "openrouter_quantizations_skip", "ranker")
        client = _client()
        await client.rerank("vendor/reranker", "query", ["a"], 1)
        (_, body), = client._client.posts
        assert "provider" not in body


class TestSkippedTiersGetNoFloor:
    """The skip list takes the floor off the tiers it names, and off no other."""

    @pytest.fixture
    def every_tier_set(self, every_tier):
        every_tier.setattr(settings, "openrouter_quantizations", "fp8,bf16")
        return every_tier

    @pytest.mark.parametrize("skip", ["search,decision", "recompute,search,decision", "check"])
    def test_exactly_the_named_tiers_lose_the_floor(self, every_tier_set, skip):
        every_tier_set.setattr(settings, "openrouter_quantizations_skip", skip)
        skipped = set(skip.split(","))
        for tier in PINNABLE_TIERS:
            preferences = provider_preferences(tier, f"vendor/{tier}") or {}
            assert ("quantizations" in preferences) is (tier not in skipped), tier

    def test_the_other_rules_stay_on_a_skipped_tier(self, every_tier_set):
        every_tier_set.setattr(settings, "openrouter_quantizations_skip", "search")
        every_tier_set.setattr(settings, "openrouter_require_parameters", True)
        every_tier_set.setattr(settings, "openrouter_data_collection", "deny")
        assert provider_preferences("search", "vendor/search") == {
            "require_parameters": True, "data_collection": "deny"}


class TestDataRulesAreSent:
    def test_require_parameters_and_the_data_rule_reach_every_tier(self, policy):
        policy.setattr(settings, "openrouter_require_parameters", True)
        policy.setattr(settings, "openrouter_data_collection", "deny")
        for tier in (*PINNABLE_TIERS, "independent"):
            preferences = provider_preferences(tier, "vendor/m")
            assert preferences == {"require_parameters": True, "data_collection": "deny"}, tier

    def test_zero_retention_goes_to_the_named_tiers_and_only_there(self, every_tier):
        every_tier.setattr(settings, "openrouter_zdr", "premium,research")
        for tier in PINNABLE_TIERS:
            preferences = provider_preferences(tier, f"vendor/{tier}") or {}
            assert ("zdr" in preferences) is (tier in ("premium", "research")), tier
            if "zdr" in preferences:
                assert preferences["zdr"] is True

    def test_all_sends_zero_retention_on_every_tier(self, policy):
        policy.setattr(settings, "openrouter_zdr", "all")
        for tier in (*PINNABLE_TIERS, "independent"):
            assert provider_preferences(tier, "vendor/m") == {"zdr": True}, tier

    async def test_the_rules_reach_the_wire(self, policy):
        policy.setattr(settings, "openrouter_require_parameters", True)
        policy.setattr(settings, "openrouter_data_collection", "deny")
        policy.setattr(settings, "openrouter_zdr", "all")
        sent = await _bodies(_client())
        for path in ("chat", "chat_json", "decide", "rerank"):
            assert sent[path]["provider"] == {"require_parameters": True,
                                              "data_collection": "deny", "zdr": True}, path


class TestTheExemptionIsNarrow:
    """The exempt model loses the data rules and the US list; it keeps the floor and
    require_parameters, and a second model on the same tier keeps everything."""

    @pytest.fixture
    def everything_set(self, policy):
        policy.setattr(settings, "openrouter_provider_order", "check:usprovider,Alpha")
        policy.setattr(settings, "openrouter_quantizations", "fp8")
        policy.setattr(settings, "openrouter_require_parameters", True)
        policy.setattr(settings, "openrouter_data_collection", "deny")
        policy.setattr(settings, "openrouter_zdr", "all")
        policy.setattr(settings, "openrouter_policy_exempt", "vendor/under-test")
        return policy

    def test_the_exempt_model_keeps_the_floor_and_require_parameters_only(self, everything_set):
        assert provider_preferences("check", "vendor/under-test") == {
            "quantizations": ["fp8"], "require_parameters": True}

    def test_a_second_model_on_the_same_tier_keeps_everything(self, everything_set):
        assert provider_preferences("check", "vendor/other") == {
            "order": ["usprovider"], "allow_fallbacks": False, "quantizations": ["fp8"],
            "require_parameters": True, "data_collection": "deny", "zdr": True}

    def test_the_match_ignores_case(self, everything_set):
        assert "data_collection" not in provider_preferences("check", "Vendor/Under-Test")

    def test_a_profile_pin_on_the_exempt_model_keeps_its_serving(self, everything_set):
        """A pin is the owner's ratified serving for that model (G-2), not the US list."""
        everything_set.setattr(settings, "profile_models",
                               "engineering:check=vendor/under-test@maker")
        profiles.set_profile(profiles.ProjectProfile(stem="engineering"))
        preferences = provider_preferences("check", "vendor/under-test")
        assert preferences["order"] == ["maker"]
        assert "data_collection" not in preferences and "zdr" not in preferences

    async def test_the_exemption_reaches_the_wire(self, everything_set):
        everything_set.setitem(OpenRouterClient.FUNCTION_MODELS, "check", "vendor/under-test")
        client = _client()
        await client.chat(function="check", system_prompt="s", user_message="u")
        (_, body), = client._client.posts
        assert body["provider"] == {"quantizations": ["fp8"], "require_parameters": True}

    def test_every_exempt_model_is_named_in_a_warning(self, everything_set):
        everything_set.setattr(settings, "openrouter_policy_exempt", "vendor/one,vendor/two")
        lines = openrouter.exemption_warnings()
        assert len(lines) == 2
        assert "vendor/one" in lines[0] and "vendor/two" in lines[1]
        assert all("OPENROUTER_POLICY_EXEMPT" in line for line in lines)

    async def test_the_server_says_each_exempt_model_when_it_starts(self, everything_set, caplog):
        from unittest.mock import AsyncMock

        from autornd import main
        everything_set.setattr(main, "init_db", AsyncMock())
        everything_set.setattr(main, "end_stranded_runs", AsyncMock(return_value=0))
        everything_set.setattr(openrouter, "check_models",
                               AsyncMock(side_effect=RuntimeError("offline")))
        with caplog.at_level("WARNING", logger="autornd"):
            async with main.lifespan(main.app):
                pass
        said = [r.getMessage() for r in caplog.records if "vendor/under-test" in r.getMessage()]
        assert said and "exempt" in said[0]


class TestTierResolutionAgrees:
    """The order and the policy read one tier for a call: independent follows premium or
    architecture, a premium role with no premium model follows architecture, and a tier with
    no model of its own follows engineering."""

    @pytest.fixture
    def pinned(self, policy):
        policy.setattr(settings, "profile_models",
                       "engineering:premium=vendor/p@vendor-p,"
                       "engineering:architecture=vendor/a@vendor-a,"
                       "engineering:engineering=vendor/e@vendor-e")
        profiles.set_profile(profiles.ProjectProfile(stem="engineering"))
        rebuild_function_models()
        return policy

    def test_independent_follows_premium_for_the_order_and_the_policy(self, pinned):
        pinned.setattr(settings, "openrouter_zdr", "premium")
        preferences = provider_preferences("independent", "vendor/p")
        assert preferences["order"] == provider_order_for("independent") == ["vendor-p"]
        assert preferences["zdr"] is True

    def test_independent_with_no_premium_follows_architecture(self, pinned):
        pinned.setattr(settings, "profile_models",
                       "engineering:architecture=vendor/a@vendor-a")
        pinned.setattr(settings, "openrouter_zdr", "architecture")
        preferences = provider_preferences("independent", "vendor/a")
        assert preferences["order"] == provider_order_for("independent") == ["vendor-a"]
        assert preferences["zdr"] is True

    def test_a_premium_role_with_no_premium_model_follows_architecture(self, pinned):
        pinned.setattr(settings, "profile_models",
                       "engineering:architecture=vendor/a@vendor-a")
        pinned.setattr(settings, "openrouter_quantizations", "fp8")
        pinned.setattr(settings, "openrouter_quantizations_skip", "architecture")
        preferences = provider_preferences("premium", "vendor/a")
        assert preferences["order"] == provider_order_for("premium") == ["vendor-a"]
        assert "quantizations" not in preferences

    def test_a_tier_with_no_model_follows_engineering(self, pinned):
        pinned.setattr(settings, "openrouter_zdr", "engineering")
        preferences = provider_preferences("judge", "vendor/e")
        assert preferences["order"] == provider_order_for("judge") == ["vendor-e"]
        assert preferences["zdr"] is True


class TestBadSettingsAreRefused:
    """A value OpenRouter does not know would leave a seat with no provider at its first call,
    mid-run; it stops the server at start with a plain sentence instead."""

    @pytest.mark.parametrize("name, value, said", [
        ("OPENROUTER_QUANTIZATIONS", "fp8,fp7", "'fp7' is not a precision"),
        ("OPENROUTER_QUANTIZATIONS_SKIP", "search,serch", "'serch' is not a tier"),
        ("OPENROUTER_REQUIRE_PARAMETERS", "maybe", "'maybe' is not on or off"),
        ("OPENROUTER_DATA_COLLECTION", "maybe", "'maybe' is not allow or deny"),
        ("OPENROUTER_ZDR", "premum", "'premum' is not a tier"),
        ("OPENROUTER_POLICY_EXEMPT", "notamodel", "'notamodel' is not a model id"),
    ])
    def test_start_up_stops_with_a_plain_sentence(self, monkeypatch, name, value, said):
        monkeypatch.setenv(name, value)
        with pytest.raises(SystemExit) as stopped:
            config._build_settings()
        text = str(stopped.value)
        assert "the serving policy is malformed" in text
        assert name in text and said in text
        assert "Traceback" not in text and "ValidationError" not in text

    def test_good_values_are_read_as_written(self):
        cfg = Settings(openrouter_quantizations=" FP8, bf16 ", openrouter_quantizations_skip="Search",
                       openrouter_require_parameters="1", openrouter_data_collection="DENY",
                       openrouter_zdr="all", openrouter_policy_exempt="Vendor/Model")
        assert cfg.openrouter_quantizations == "fp8,bf16"
        assert cfg.openrouter_quantizations_skip == "search"
        assert cfg.openrouter_require_parameters is True
        assert cfg.openrouter_data_collection == "deny"
        assert cfg.openrouter_zdr == "all"
        assert cfg.openrouter_policy_exempt == "vendor/model"

    def test_empty_values_are_off(self):
        cfg = Settings(openrouter_require_parameters="", openrouter_data_collection="")
        assert cfg.openrouter_require_parameters is False
        assert cfg.openrouter_data_collection == ""

    def test_a_malformed_tier_still_reports_as_a_tier(self, monkeypatch):
        """The new refusal must not swallow the one that was there."""
        monkeypatch.setenv("MODEL_TRIAGE", "nomodel")
        monkeypatch.setenv("OPENROUTER_DATA_COLLECTION", "maybe")
        with pytest.raises(SystemExit) as stopped:
            config._build_settings()
        assert "MODEL_TRIAGE" in str(stopped.value)


class TestHealthNamesThePolicy:
    async def test_the_policy_in_force_and_each_exempt_model_are_reported(self, api_client, policy):
        policy.setattr(settings, "openrouter_quantizations", "fp8,fp16")
        policy.setattr(settings, "openrouter_data_collection", "deny")
        policy.setattr(settings, "openrouter_policy_exempt", "vendor/under-test")
        body = (await api_client.get("/api/health")).json()
        reported = body["serving_policy"]
        assert reported["quantizations"] == ["fp8", "fp16"]
        assert reported["data_collection"] == "deny"
        assert reported["exempt_models"] == ["vendor/under-test"]
        assert reported["require_parameters"] is False

    async def test_with_nothing_set_it_says_so(self, api_client, policy):
        reported = (await api_client.get("/api/health")).json()["serving_policy"]
        assert reported["quantizations"] == [] and reported["exempt_models"] == []
        assert reported["data_collection"] is None and reported["zdr"] == []
