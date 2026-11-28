import asyncio
from typing import Any

from rqark_core._core.stream import ToolHandler
from rqark_core.types.chat import AssistantMessage, Chunk, Message, ToolCall, ToolMessage
from rqark_core.types.tool import BaseTool, ToolContext

CALLS = [ToolCall('slow', 'function', 'slow_tool', '{}'), ToolCall('fast', 'function', 'fast_tool', '{}')]


class _Tool(BaseTool):
    def __init__(self, name: str, delay: float, result: str = '') -> None:
        self._name = name
        self.delay = delay
        self.result = result or name

    @property
    def name(self) -> str:
        return self._name

    def get_openai_schema(self) -> dict[str, Any]:
        return {'type': 'function', 'function': {'name': self._name, 'parameters': {}}}

    async def run(self, ctx: ToolContext | None = None, **kwargs: Any) -> str:
        await asyncio.sleep(self.delay)
        return self.result


def _handler(log: list[Message], events: list[tuple[str, str]]) -> ToolHandler:
    async def emit_message(message: Message) -> None:
        log.append(message)
        events.append(('message', getattr(message, 'tool_call_id', '')))

    async def emit_chunk(chunk: Chunk) -> None:
        content = chunk.content
        events.append(('chunk', content.tool_call_id if isinstance(content, ToolMessage) else ''))

    return ToolHandler(5, emit_chunk, emit_message)


async def test_fast_result_is_emitted_before_the_slow_tool_finishes():
    """The bug this guards: `gather` used to hold every result until the slowest tool returned."""
    times: dict[str, float] = {}
    loop = asyncio.get_running_loop()

    class Timed(_Tool):
        async def run(self, ctx: ToolContext | None = None, **kwargs: Any) -> str:
            await asyncio.sleep(self.delay)
            times[f'{self.name}_done'] = loop.time()
            return self.result

    async def emit_message(_message: Message) -> None:
        return None

    async def emit_chunk(chunk: Chunk) -> None:
        content = chunk.content
        if isinstance(content, ToolMessage):
            times[f'{content.tool_call_id}_emitted'] = loop.time()

    tools = {'slow_tool': Timed('slow_tool', 0.05), 'fast_tool': Timed('fast_tool', 0.0)}
    await ToolHandler(5, emit_chunk, emit_message).use_tools(AssistantMessage(tool_calls=CALLS), tools, [], ToolContext())
    assert times['fast_emitted'] < times['slow_tool_done']


async def test_history_keeps_the_call_order_not_the_completion_order():
    history: list[Message] = []
    handler = _handler([], [])
    tools = {'slow_tool': _Tool('slow_tool', 0.05), 'fast_tool': _Tool('fast_tool', 0.0)}
    await handler.use_tools(AssistantMessage(tool_calls=CALLS), tools, history, ToolContext())
    assert [m.tool_call_id for m in history] == ['slow', 'fast']
    assert [m.content for m in history] == ['slow_tool', 'fast_tool']


async def test_every_call_gets_exactly_one_message_and_one_chunk():
    history: list[Message] = []
    events: list[tuple[str, str]] = []
    tools = {'slow_tool': _Tool('slow_tool', 0.01), 'fast_tool': _Tool('fast_tool', 0.0)}
    await _handler([], events).use_tools(AssistantMessage(tool_calls=CALLS), tools, history, ToolContext())
    assert len(history) == 2
    assert sorted(call_id for kind, call_id in events if kind == 'message') == ['fast', 'slow']
    assert sorted(call_id for kind, call_id in events if kind == 'chunk') == ['fast', 'slow']


async def test_a_tool_that_raises_still_answers_before_the_call_returns():
    class Boom(BaseTool):
        @property
        def name(self) -> str:
            return 'boom'

        def get_openai_schema(self) -> dict[str, Any]:
            return {}

        async def run(self, ctx: ToolContext | None = None, **kwargs: Any) -> str:
            raise RuntimeError('kaboom')

    history: list[Message] = []
    events: list[tuple[str, str]] = []
    calls = [ToolCall('b', 'function', 'boom', '{}')]
    await _handler([], events).use_tools(AssistantMessage(tool_calls=calls), {'boom': Boom()}, history, ToolContext())
    assert len(history) == 1
    assert history[0].content == 'Error: kaboom'
    assert ('chunk', 'b') in events


async def test_emit_never_overlaps():
    """Two emits in flight at once would let a reader take the later seq first and drop it."""
    order: list[str] = []
    inside = 0
    peak = 0

    async def emit_message(_message: Message) -> None:
        nonlocal inside, peak
        inside += 1
        peak = max(peak, inside)
        await asyncio.sleep(0.01)
        inside -= 1

    async def emit_chunk(chunk: Chunk) -> None:
        nonlocal inside, peak
        inside += 1
        peak = max(peak, inside)
        content = chunk.content
        if isinstance(content, ToolMessage):
            order.append(content.tool_call_id)
        await asyncio.sleep(0.01)
        inside -= 1

    calls = [ToolCall(str(i), 'function', 'fast_tool', '{}') for i in range(4)]
    tools = {'fast_tool': _Tool('fast_tool', 0.0)}
    await ToolHandler(5, emit_chunk, emit_message).use_tools(AssistantMessage(tool_calls=calls), tools, [], ToolContext())
    assert peak == 1
    assert sorted(order) == ['0', '1', '2', '3']


async def test_a_missing_tool_answers_without_leaving_a_spinner():
    history: list[Message] = []
    events: list[tuple[str, str]] = []
    calls = [ToolCall('x', 'function', 'nope', '{}')]
    await _handler([], events).use_tools(AssistantMessage(tool_calls=calls), {}, history, ToolContext())
    assert history[0].content == "Error: tool 'nope' not found"
    assert ('chunk', 'x') in events


async def test_timeout_still_emits_one_result():
    history: list[Message] = []
    events: list[tuple[str, str]] = []
    calls = [ToolCall('t', 'function', 'slow_tool', '{}')]
    tools = {'slow_tool': _Tool('slow_tool', 1.0)}
    await ToolHandler(0.01, lambda c: _noop(c, events), lambda m: _noop_msg(m, events)).use_tools(AssistantMessage(tool_calls=calls), tools, history, ToolContext())
    assert len(history) == 1
    assert 'timed out' in history[0].content
    assert ('chunk', 't') in events


async def _noop(chunk: Chunk, events: list[tuple[str, str]]) -> None:
    content = chunk.content
    if isinstance(content, ToolMessage):
        events.append(('chunk', content.tool_call_id))


async def _noop_msg(message: Message, events: list[tuple[str, str]]) -> None:
    events.append(('message', getattr(message, 'tool_call_id', '')))


async def test_no_tool_calls_is_a_no_op():
    history: list[Message] = []
    await _handler([], []).use_tools(AssistantMessage(), {}, history, ToolContext())
    assert history == []
