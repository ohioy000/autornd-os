"""Triage judges purely abstract work by its difficulty, not its danger (owner's ruling, 2026-12-03).

**Why.** Run 6 put an open problem (the Kakeya question for Kerdock arms) to the harness, and triage rated it
low: nobody can be harmed by a proof. Low-risk work looks less up and is reviewed by fewer, which is backwards
for a research-level question. The rule sits in the guide every profile shares, because the risk axis must not
move with the profile.
"""
from __future__ import annotations

from unittest.mock import AsyncMock

import pytest

from autornd.engine import phases
from autornd.profiles import load_profile, reset_profile, set_profile
from autornd.routing.openrouter import ModelResponse


@pytest.mark.parametrize("name", ["engineering", "general", "science", "legal"])
async def test_every_profile_tells_triage_that_abstract_risk_is_difficulty(name):
    seen: dict[str, str] = {}

    async def chat_json(**kw):
        seen["user"] = kw["user_message"]
        return ({"domains": ["mathematics"], "risk": "high", "specialists": [], "summary": "s"},
                ModelResponse(content="{}", model="m", prompt_tokens=1, completion_tokens=1, cost=0.0))

    client = AsyncMock()
    client.chat_json = AsyncMock(side_effect=chat_json)
    set_profile(load_profile(name))
    try:
        await phases.run_triage(client, "How small can a Kakeya set for Kerdock arms be?")
    finally:
        reset_profile()
    prompt = seen["user"]
    assert "judge its risk by how hard it is to get right" in prompt
    assert "an open or unsolved problem" in prompt
    assert "Critical stays for harm" in prompt
