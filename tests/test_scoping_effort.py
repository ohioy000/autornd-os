"""The research calls ask for xhigh reasoning effort and the research tier has
its own output ceiling (owner's rulings of 2026-11-21, correctness first, and
2026-12-08, the serving plan).

Measured: at the provider's default the scoping call spent 4,000 to 30,000
tokens reasoning and twice returned nothing at the 16,384-token cap on X12; at
medium it used 650 to 1,030 and all four hold-out units run through it were
right, and the tier asked for medium. The ruling of 2026-12-08 replaces medium
with xhigh, and raises the ceiling from 32,768 to 65,536 with it, since at xhigh
about 31,000 of 32,768 tokens could go to reasoning. These tests pinned medium
and 32,768 and are corrected for the ruling. What is pinned: all three
research-tier calls carry the effort option and the tier's ceiling.
"""

from __future__ import annotations

from unittest.mock import AsyncMock

import pytest

from autornd import config
from autornd.knowledge import context


@pytest.mark.asyncio
class TestTheResearchCallsAskForTheSeatEffort:
    async def test_analyze_request_sends_xhigh(self, monkeypatch):
        """Break-proof: remove `reasoning=` from the call in analyze_request
        and this fails."""
        monkeypatch.setattr(config.settings, "model_research", "vendor/research")
        client = AsyncMock()
        client.chat_json = AsyncMock(return_value=(
            {"objective": "o", "unknowns": ["u"], "blocking_unknowns": ["b"]}, None))
        scoping, unknowns = await context.analyze_request(client, "a request")
        assert client.chat_json.await_args.kwargs["reasoning"] == {"effort": "xhigh"}
        assert unknowns == ["b"]

    async def test_query_expansion_and_the_briefing_ask_for_it_too(self, monkeypatch):
        """Owner's ruling of 2026-11-21: medium for the tier, xhigh since the
        ruling of 2026-12-08. Found in the probe of 2026-11-21: query expansion
        at the provider's default took 24,253 tokens and 189 s on X12.
        Break-proof: remove `reasoning=` from either call and this fails."""
        monkeypatch.setattr(config.settings, "model_research", "vendor/research")
        seen = []

        async def chat_json(**kw):
            seen.append(kw)
            return ({"queries": ["q"], "briefing": "b"}, None)

        client = AsyncMock()
        client.chat_json = AsyncMock(side_effect=chat_json)
        await context.expand_queries(client, "a request")
        await context.synthesize_briefing(
            client, "a request", [{"tag": "t", "text": "x", "source": "s", "distance": 0.1}])
        assert len(seen) == 2
        assert all(kw["reasoning"] == {"effort": "xhigh"} for kw in seen)


class TestTheResearchTierHasItsOwnCeiling:
    async def test_the_three_research_calls_carry_the_ceiling(self, monkeypatch):
        """Break-proof: take `max_tokens=settings.research_max_tokens` out of any
        one of the three calls and this fails for that call."""
        monkeypatch.setattr(config.settings, "model_research", "vendor/research")
        monkeypatch.setattr(config.settings, "research_max_tokens", 12345)
        seen = []

        async def chat_json(**kw):
            seen.append(kw)
            return ({"queries": ["q"], "briefing": "b", "objective": "o",
                     "unknowns": [], "blocking_unknowns": []}, None)

        client = AsyncMock()
        client.chat_json = AsyncMock(side_effect=chat_json)
        await context.expand_queries(client, "a request")
        await context.analyze_request(client, "a request")
        await context.synthesize_briefing(
            client, "a request", [{"tag": "t", "text": "x", "source": "s", "distance": 0.1}])
        assert len(seen) == 3
        assert all(kw["max_tokens"] == 12345 for kw in seen)

    def test_the_default_is_raised_with_the_effort(self):
        assert config.Settings.model_fields["research_max_tokens"].default == 65536
