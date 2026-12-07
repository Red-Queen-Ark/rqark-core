import asyncio
from typing import Any

from rqark_core.core import AgentCore
from rqark_core.tools import SubAgent
from rqark_core.types.chat import AssistantMessage, Chunk, ToolCall, ToolMessage, UserMessage
from rqark_core.types.provider import Provider
from rqark_core.types.tool import BaseTool, ToolContext

PROVIDER = Provider('model', 'http://test', 0, 'key')


class _Core(AgentCore):
    def __init__(self, **kwargs: Any) -> None:
        self.events: list[str] = []
        super().__init__(**kwargs)


def _parent(core: AgentCore) -> Any:
    class Parent(AgentCore):
        def _spawn(self, agent_id: str, path: tuple[str, ...], tool_timeout: float, extras: dict[str, Any]) -> AgentCore:
            return core

    return Parent()


async def _run(tool: SubAgent, core: AgentCore) -> str:
    parent = _parent(core)
    return await tool.run(ctx=ToolContext(core=parent, provider=PROVIDER), prompt='go')


def test_a_slow_provider_that_keeps_streaming_is_not_cut_off(monkeypatch: Any):
    """The bug this guards: 600s was the whole wall clock, so a slow but live run died."""

    async def chat(self, provider, messages, prompts=(), tools=(), partial=None):
        for i in range(12):
            await asyncio.sleep(0.03)
            await self._emit_chunk(type('C', (), {'type': 'content', 'content': str(i)})())
        return [AssistantMessage('finished')], None

    monkeypatch.setattr(AgentCore, 'chat', chat)
    tool = SubAgent([], [], idle_timeout=0.2, timeout=10)
    result = asyncio.run(_run(tool, _Core()))
    assert result == 'finished'


def test_a_stalled_provider_stops_on_the_idle_clock_not_the_total(monkeypatch: Any):
    async def chat(self, provider, messages, prompts=(), tools=(), partial=None):
        await asyncio.sleep(30)
        return [AssistantMessage('never')], None

    monkeypatch.setattr(AgentCore, 'chat', chat)
    tool = SubAgent([], [], idle_timeout=0.1, startup_timeout=0.1, timeout=30)
    result = asyncio.run(_run(tool, _Core()))
    assert 'made no progress for 0.1s' in result


def test_the_first_token_gets_the_startup_window_not_the_idle_one(monkeypatch: Any):
    """The bug this guards: 60s counted from the call, so a slow first token read as idle."""

    async def chat(self, provider, messages, prompts=(), tools=(), partial=None):
        await asyncio.sleep(0.3)
        await self._emit_chunk(Chunk('content', 'hi'))
        return [AssistantMessage('finished')], None

    monkeypatch.setattr(AgentCore, 'chat', chat)
    tool = SubAgent([], [], idle_timeout=0.1, startup_timeout=1, timeout=10)
    assert asyncio.run(_run(tool, _Core())) == 'finished'


def test_a_running_tool_is_not_mistaken_for_a_stall(monkeypatch: Any):
    """The bug this guards: a tool call emits one chunk, then silence while it runs."""

    class Slow(BaseTool):
        @property
        def name(self) -> str:
            return 'slow'

        @property
        def timeout(self) -> float:
            return 0.3

        def get_openai_schema(self) -> dict[str, Any]:
            return {'type': 'function', 'function': {'name': 'slow', 'parameters': {}}}

        async def run(self, ctx: ToolContext | None = None, **kwargs: Any) -> str:
            await asyncio.sleep(0.3)
            return 'done'

    async def chat(self, provider, messages, prompts=(), tools=(), partial=None):
        await self._emit_chunk(Chunk('tool_calls', [ToolCall('a', 'function', 'slow', '{}')]))
        await asyncio.sleep(0.25)
        return [AssistantMessage('finished')], None

    monkeypatch.setattr(AgentCore, 'chat', chat)
    tool = SubAgent([], [Slow()], idle_timeout=0.1, timeout=10)
    assert asyncio.run(_run(tool, _Core())) == 'finished'


def test_a_stalled_run_reports_the_work_it_finished(monkeypatch: Any):
    calls = [ToolCall('a', 'function', 'read_file', '{"path": "x.py"}')]

    async def chat(self, provider, messages, prompts=(), tools=(), partial=None):
        await self._emit_message(AssistantMessage('reading the file', tool_calls=calls))
        partial.extend([messages[0], AssistantMessage('reading the file', tool_calls=calls), ToolMessage('a', 'import os\n', 'read_file', '{"path": "x.py"}')])
        await asyncio.sleep(30)
        return [AssistantMessage('never')], None

    monkeypatch.setattr(AgentCore, 'chat', chat)
    tool = SubAgent([], [], idle_timeout=0.1, timeout=30)
    result = asyncio.run(_run(tool, _Core()))
    assert 'made no progress' in result
    assert 'task: go' in result
    assert 'call read_file({"path": "x.py"})' in result
    assert 'result read_file: import os' in result


def test_a_run_that_finishes_returns_the_last_message(monkeypatch: Any):
    async def chat(self, provider, messages, prompts=(), tools=(), partial=None):
        return [UserMessage('go'), AssistantMessage('the answer')], None

    monkeypatch.setattr(AgentCore, 'chat', chat)
    tool = SubAgent([], [], idle_timeout=0.2, timeout=10)
    assert asyncio.run(_run(tool, _Core())) == 'the answer'


def test_a_provider_error_is_still_reported(monkeypatch: Any):
    async def chat(self, provider, messages, prompts=(), tools=(), partial=None):
        return [UserMessage('go')], ValueError('boom')

    monkeypatch.setattr(AgentCore, 'chat', chat)
    tool = SubAgent([], [], idle_timeout=0.2, timeout=10)
    assert asyncio.run(_run(tool, _Core())) == 'boom'


def test_the_inner_deadline_fires_before_the_outer_tool_cancel(monkeypatch: Any):
    """`ToolHandler` cancels at `tool.timeout`; the inner loop must return first."""
    status: dict[str, str] = {}

    async def chat(self, provider, messages, prompts=(), tools=(), partial=None):
        status['ran'] = 'started'
        await asyncio.sleep(30)
        return [AssistantMessage('never')], None

    monkeypatch.setattr(AgentCore, 'chat', chat)
    tool = SubAgent([], [], idle_timeout=30, timeout=1)
    result = asyncio.run(_run(tool, _Core()))
    assert 'still running after 1s' in result
    assert status['ran'] == 'started'


def test_the_partial_render_is_capped():
    from rqark_core.tools.subagent import MAX_PARTIAL_CHARS, _render_partial

    turn = [ToolMessage(f'{i}', 'x' * 2000, 'exec', '{}') for i in range(10)]
    rendered = _render_partial(turn)
    assert len(rendered) <= MAX_PARTIAL_CHARS + 2
