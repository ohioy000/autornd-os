"""The mathematics workflow's page readers escape formulas (owner's ruling of 2026-12-07).

On mathematics pages the reader copied LaTeX with bare backslashes, its JSON did
not parse, and the passages were lost (four readings in run 6 on kaylab). A
strict rule for what is new rather than a looser base: only a context node with
escape_formulas: true tells its readers to write each backslash as two, as JSON
requires. The passage itself stays exact, so the page check still finds it.
Every other reader prompt is byte-identical.

Provider-free: the reader's reply is scripted, and the workflow tests run the
real graph and engine behind the recording double of tests/test_domain_workflow.py.
"""

from __future__ import annotations

import pytest

from autornd.config import settings
from autornd.knowledge import research
from autornd.knowledge.research import (READER_ESCAPE_RULE, READER_PASSAGES, READER_PROMPT,
                                        _read_chunk, escape_formulas)
from autornd.engine.workflow import WorkflowEngine
from tests.test_domain_workflow import DEFAULT, REQUEST, _double

BS = chr(92)


class Reply:
    def __init__(self, content):
        self.content = content


class Reader:
    def __init__(self, content='{"passages": []}'):
        self.content, self.prompts = content, []

    async def chat(self, user_message, **kw):
        self.prompts.append(user_message)
        return Reply(self.content)


@pytest.mark.asyncio
class TestTheReaderPrompt:
    async def test_off_the_prompt_is_byte_identical(self):
        reader = Reader()
        await _read_chunk(reader, "q", "stretch")
        assert reader.prompts == [READER_PROMPT.format(
            limit=READER_PASSAGES, question="q", chunk="stretch")]

    async def test_on_the_prompt_carries_the_rule(self):
        reader = Reader()
        token = escape_formulas.set(True)
        try:
            await _read_chunk(reader, "q", "stretch")
        finally:
            escape_formulas.reset(token)
        assert reader.prompts[0].endswith(READER_ESCAPE_RULE)
        assert BS + BS in READER_ESCAPE_RULE

    async def test_an_escaped_formula_parses_and_stays_exact(self):
        reader = Reader('{"passages": ["Let ' + BS + BS + 'frac{1}{2} hold."]}')
        assert await _read_chunk(reader, "q", "stretch") == ["Let " + BS + "frac{1}{2} hold."]

    async def test_a_bare_backslash_still_fails_as_before(self):
        reader = Reader('{"passages": ["Let ' + BS + 'mathbb{F} hold."]}')
        assert await _read_chunk(reader, "q", "stretch") == []

    async def test_a_bare_frac_is_corrupted_silently_which_is_why_the_rule_is_strict(self):
        """A bare \\f is a JSON form feed: the passage parses, changed, and the page
        check drops it. Only the escaped spelling keeps the formula."""
        reader = Reader('{"passages": ["Let ' + BS + 'frac{1}{2} hold."]}')
        assert await _read_chunk(reader, "q", "stretch") == ["Let " + chr(12) + "rac{1}{2} hold."]


@pytest.mark.asyncio
class TestTheWorkflowSetsIt:
    async def _seen(self, db_session, monkeypatch, workflow_file=None):
        from autornd.graph import adapter
        monkeypatch.setattr(settings, "autornd_workflow", "answer-and-recompute")
        seen = []

        async def context(*a, **k):
            seen.append(escape_formulas.get())
            return ""

        monkeypatch.setattr(adapter, "build_phase_context", context)
        client, _ = _double()
        await WorkflowEngine(client, db_session).execute(REQUEST, workflow_file=workflow_file)
        return seen

    async def test_the_mathematics_context_node_turns_it_on_and_off_again(
            self, db_session, monkeypatch):
        assert await self._seen(db_session, monkeypatch) == [True]
        assert escape_formulas.get() is False

    async def test_the_default_workflow_does_not(self, db_session, monkeypatch):
        assert await self._seen(db_session, monkeypatch, str(DEFAULT)) == [False]


def test_the_rule_lives_beside_the_reader():
    assert research.READER_ESCAPE_RULE is READER_ESCAPE_RULE
