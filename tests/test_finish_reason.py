from contextlib import asynccontextmanager
from typing import Any

import pytest
from openai.types.chat import ChatCompletionChunk
from openai.types.chat.chat_completion_chunk import Choice, ChoiceDelta

from rqark_core._core.stream import ChunkHandler
from rqark_core.core import AgentCore, IncompleteTurnError
from rqark_core.types.chat import AssistantMessage, Chunk, Message, ToolCall, UserMessage
from rqark_core.types.provider import Provider


def _chunk(content: str = '', finish_reason: str | None = None, tool_calls: list[Any] | None = None) -> ChatCompletionChunk:
    delta = ChoiceDelta(content=content or None, tool_calls=tool_calls)
    return ChatCompletionChunk(id='c1', choices=[Choice(delta=delta, index=0, finish_reason=finish_reason)], created=0, model='m', object='chat.completion.chunk')


class _Stream:
    def __init__(self, chunks: list[ChatCompletionChunk]) -> None:
        self._chunks = chunks

    async def __aenter__(self) -> '_Stream':
        return self

    async def __aexit__(self, *exc: Any) -> bool:
        return False

    def __aiter__(self) -> '_Stream':
        return self

    async def __anext__(self) -> ChatCompletionChunk:
        if not self._chunks:
            raise StopAsyncIteration
        return self._chunks.pop(0)


@asynccontextmanager
async def _client(streams: list[list[ChatCompletionChunk]]):
    class Completions:
        async def create(self, **_params):
            return _Stream(streams.pop(0))

    class Chat:
        completions = Completions()

    class Client:
        chat = Chat()

        async def __aenter__(self) -> 'Client':
            return self

        async def __aexit__(self, *exc: Any) -> bool:
            return False

    yield Client()


async def _run(monkeypatch, *streams: list[ChatCompletionChunk]) -> tuple[list[Message], Exception | None]:
    core = AgentCore()
    monkeypatch.setattr(core, '_get_client', lambda _provider: _client(list(streams)))
    return await core.chat(Provider('m', 'http://x', 0, 'k'), [UserMessage('hi')])


async def _noop(_chunk: Chunk) -> None:
    return None


@pytest.mark.parametrize('finish_reason', [None, 'stop'])
async def test_handler_records_finish_reason(finish_reason):
    handler = ChunkHandler(_noop)
    await handler.handle(_chunk('hello', finish_reason))
    assert handler.finish_reason == finish_reason


async def test_handler_keeps_the_last_finish_reason():
    handler = ChunkHandler(_noop)
    await handler.handle(_chunk('he'))
    await handler.handle(_chunk('llo', 'length'))
    assert handler.finish_reason == 'length'


async def test_length_completion_is_an_error(monkeypatch):
    messages, error = await _run(monkeypatch, [_chunk('The answer is ', None), _chunk(finish_reason='length')])
    assert isinstance(error, IncompleteTurnError)
    assert [type(m).__name__ for m in messages] == ['UserMessage', 'AssistantMessage']
    assert messages[1].content == 'The answer is '


async def test_content_filter_is_an_error(monkeypatch):
    _, error = await _run(monkeypatch, [_chunk(finish_reason='content_filter')])
    assert isinstance(error, IncompleteTurnError)


async def test_empty_answer_with_stop_is_an_error(monkeypatch):
    messages, error = await _run(monkeypatch, [_chunk(finish_reason='stop')])
    assert isinstance(error, IncompleteTurnError)
    assert [type(m).__name__ for m in messages] == ['UserMessage']


async def test_stream_that_stops_with_no_content_is_an_error(monkeypatch):
    messages, error = await _run(monkeypatch, [])
    assert isinstance(error, IncompleteTurnError)
    assert [type(m).__name__ for m in messages] == ['UserMessage']


async def test_reasoning_only_answer_is_an_error(monkeypatch):
    _, error = await _run(monkeypatch, [_chunk(finish_reason='stop')])
    assert isinstance(error, IncompleteTurnError)


async def test_stop_with_content_is_a_finished_turn(monkeypatch):
    messages, error = await _run(monkeypatch, [_chunk('done', None), _chunk(finish_reason='stop')])
    assert error is None
    assert messages[-1].content == 'done'


async def test_stop_with_tool_call_is_not_an_error(monkeypatch):
    call = {'index': 0, 'id': 'c1', 'type': 'function', 'function': {'name': 'noop', 'arguments': '{}'}}
    first = [_chunk(tool_calls=[call]), _chunk(finish_reason='tool_calls')]
    second = [_chunk('done'), _chunk(finish_reason='stop')]
    messages, error = await _run(monkeypatch, first, second)
    assert error is None
    assert isinstance(messages[1], AssistantMessage)
    assert messages[1].tool_calls == [ToolCall('c1', 'function', 'noop', '{}')]
    assert messages[-1].content == 'done'


async def test_length_with_a_partial_tool_call_drops_the_tool_call(monkeypatch):
    call = {'index': 0, 'id': 'c1', 'type': 'function', 'function': {'name': 'noop', 'arguments': '{"a": 1'}}
    chunks = [_chunk('let me '), _chunk(tool_calls=[call]), _chunk(finish_reason='length')]
    messages, error = await _run(monkeypatch, chunks)
    assert isinstance(error, IncompleteTurnError)
    assert messages[-1].content == 'let me '
    assert messages[-1].tool_calls is None


async def test_length_with_only_a_partial_tool_call_keeps_no_message(monkeypatch):
    call = {'index': 0, 'id': 'c1', 'type': 'function', 'function': {'name': 'noop', 'arguments': '{"a": 1'}}
    chunks = [_chunk(tool_calls=[call]), _chunk(finish_reason='length')]
    messages, error = await _run(monkeypatch, chunks)
    assert isinstance(error, IncompleteTurnError)
    assert [type(m).__name__ for m in messages] == ['UserMessage']


async def _emitted(monkeypatch, *streams: list[ChatCompletionChunk]) -> tuple[list[Chunk], Exception | None]:
    core = AgentCore()
    emitted: list[Chunk] = []

    @core.on_chunk()
    async def on_chunk(ev):
        emitted.append(ev.payload)

    monkeypatch.setattr(core, '_get_client', lambda _provider: _client(list(streams)))
    _, error = await core.chat(Provider('m', 'http://x', 0, 'k'), [UserMessage('hi')])
    return emitted, error


async def test_incomplete_stream_does_not_emit_a_tool_calls_chunk(monkeypatch):
    call = {'index': 0, 'id': 'c1', 'type': 'function', 'function': {'name': 'noop', 'arguments': '{"a": 1'}}
    chunks = [_chunk('let me '), _chunk(tool_calls=[call]), _chunk(finish_reason='length')]
    emitted, error = await _emitted(monkeypatch, chunks)
    assert isinstance(error, IncompleteTurnError)
    assert not any(chunk.type == 'tool_calls' for chunk in emitted)
    assert emitted[-1].type == 'error'


async def test_completed_tool_call_still_emits_a_tool_calls_chunk(monkeypatch):
    call = {'index': 0, 'id': 'c1', 'type': 'function', 'function': {'name': 'noop', 'arguments': '{}'}}
    first = [_chunk(tool_calls=[call]), _chunk(finish_reason='tool_calls')]
    second = [_chunk('done'), _chunk(finish_reason='stop')]
    emitted, error = await _emitted(monkeypatch, first, second)
    assert error is None
    assert any(chunk.type == 'tool_calls' for chunk in emitted)
