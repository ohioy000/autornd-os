"""Menu kinds in the asks step, tuned per workflow (owner's ruling of 2026-12-06).

The asks prompt is one general prompt written for engineering requests. On the
mathematics requests it filed the same kind of option as a step in run 60 and
as a value in run 57, and a ground rule ("state what code outputs", run 87) as
a step. A workflow may now add one paragraph saying how to file a menu and
the ground rules (`menu_kinds: true` on its asks node); the mathematics
workflow does, and every other workflow's prompt is byte-identical.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest

from autornd.engine import phases
from autornd.engine.phases import MENU_KINDS_INSTRUCTION
from autornd.graph.spec import load
from autornd.routing.openrouter import OpenRouterClient
from tests.conftest import make_mock_response, seal_double

ROOT = Path(__file__).resolve().parent.parent
REQUEST = "Any one of: (a) a proof; (b) a counterexample. Label each step proved or cited."


async def _prompt(**kw) -> str:
    client = OpenRouterClient(api_key="test")
    seen: list[str] = []

    async def chat_json(function, system_prompt, user_message, **_):
        seen.append(user_message)
        data = {"asks": []}
        client._account(function, 0.001)
        return data, make_mock_response(data, "mock-triage")

    client.chat_json = AsyncMock(side_effect=chat_json)
    seal_double(client)
    client.close = AsyncMock()
    await phases.run_asks(client, REQUEST, **kw)
    return seen[0]


@pytest.mark.asyncio
class TestThePrompt:
    async def test_without_menu_kinds_it_is_byte_identical_to_before(self):
        prompt = await _prompt()
        assert MENU_KINDS_INSTRUCTION.strip() not in prompt
        assert ("in a stated way.\n\nReturn JSON:") in prompt

    async def test_with_menu_kinds_it_carries_the_paragraph_once(self):
        prompt = await _prompt(menu_kinds=True)
        assert prompt.count(MENU_KINDS_INSTRUCTION.strip()) == 1
        assert ("in a stated way.\n\n" + MENU_KINDS_INSTRUCTION.strip()
                + "\n\nReturn JSON:") in prompt

    async def test_the_paragraph_names_options_values_and_rules_formats(self):
        text = MENU_KINDS_INSTRUCTION
        assert "each\noption as a value" not in text  # one sentence, not wrapped
        assert "each option as a value" in text
        assert "is a format" in text
        assert "as a constraint" in text


class TestTheWorkflows:
    def test_mathematics_turns_it_on(self):
        node = next(n for n in load(ROOT / "workflows" / "exhaustive_deep.yaml").nodes
                    if n.id == "asks")
        assert node.args.get("menu_kinds") is True

    def test_no_other_workflow_does(self):
        for path in sorted((ROOT / "workflows").glob("*.yaml")):
            if path.stem in ("exhaustive_deep", "linear3"):
                continue
            for node in load(path).nodes:
                assert not node.args.get("menu_kinds"), (path.name, node.id)


@pytest.mark.asyncio
class TestTheAdapterPassesIt:
    async def test_the_asks_node_hands_its_arg_to_the_phase(self, monkeypatch):
        from autornd.graph.adapter import PhaseRunner
        seen: dict[str, Any] = {}

        async def fake_run_asks(client, request, max_tokens=None, menu_kinds=False):
            seen["menu_kinds"] = menu_kinds
            return {"asks": []}, make_mock_response({"asks": []}, "mock")

        monkeypatch.setattr(phases, "run_asks", fake_run_asks)
        runner = PhaseRunner.__new__(PhaseRunner)
        runner.client = None
        runner._max_tokens = lambda node: None
        node = next(n for n in load(ROOT / "workflows" / "exhaustive_deep.yaml").nodes
                    if n.id == "asks")
        state = type("S", (), {"request": REQUEST})()
        await runner._phase_asks(node, state)
        assert seen["menu_kinds"] is True
