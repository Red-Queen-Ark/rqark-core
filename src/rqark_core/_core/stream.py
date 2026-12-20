from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from typing import TYPE_CHECKING, Any

from rqark_core.libs.event import EventFunction
from rqark_core.types.chat import AssistantMessage, Chunk, Message, ToolCall, ToolMessage, Usage
from rqark_core.types.tool import BaseTool, ToolContext

if TYPE_CHECKING:
    from openai.types.chat.chat_completion_chunk import ChatCompletionChunk, ChoiceDelta


class ChunkHandler:
    def __init__(self, _emit_chunk: EventFunction[Chunk]) -> None:
        self.content = ''
        self.reasoning = ''
        self.finish_reason: str | None = None
        self.usage: Usage | None = None
        self.tc_acc: dict[int, dict[str, Any]] = {}
        self._emit_chunk = _emit_chunk

    async def message(self) -> AssistantMessage:
        tool_calls: list[ToolCall] | None = None
        if self.tc_acc:
            tool_calls = [self._to_tool_call(self.tc_acc[i]) for i in sorted(self.tc_acc)]
            await self._emit_chunk(Chunk('tool_calls', tool_calls))
        if self.usage:
            await self._emit_chunk(Chunk('usage', self.usage))
        assistant_message = AssistantMessage(content=self.content, tool_calls=tool_calls, reasoning_content=self.reasoning or None, usage=self.usage)
        return assistant_message

    async def handle(self, chunk: ChatCompletionChunk) -> None:
        await self.handle_usage(chunk)
        if not chunk.choices:
            return
        choice = chunk.choices[0]
        if choice.finish_reason:
            self.finish_reason = choice.finish_reason
        delta: ChoiceDelta = choice.delta
        await self.handle_thinking(delta)
        await self.handle_content(delta)
        await self.handle_tool_calls(delta)

    async def handle_thinking(self, delta: ChoiceDelta) -> None:
        reasoning_content = getattr(delta, 'reasoning_content', None) or getattr(delta, 'reasoning', None)
        if reasoning_content:
            self.reasoning += reasoning_content
            await self._emit_chunk(Chunk('reasoning_content', reasoning_content))

    async def handle_content(self, delta: ChoiceDelta) -> None:
        if delta.content:
            self.content += delta.content
            await self._emit_chunk(Chunk('content', delta.content))

    async def handle_tool_calls(self, delta: ChoiceDelta) -> None:
        if delta.tool_calls:
            for tc in delta.tool_calls:
                if tc.index not in self.tc_acc:
                    self.tc_acc[tc.index] = {'id': '', 'type': 'function', 'function': {'name': '', 'arguments': ''}}
                acc = self.tc_acc[tc.index]
                if tc.id:
                    acc['id'] = tc.id
                if tc.function:
                    if tc.function.name:
                        acc['function']['name'] = tc.function.name
                    if tc.function.arguments:
                        acc['function']['arguments'] += tc.function.arguments

    async def handle_usage(self, chunk: ChatCompletionChunk) -> None:
        usage = chunk.usage
        if not usage:
            return
        # Providers disagree on which detail objects they send (and some omit them entirely),
        # so read the nested fields defensively instead of trusting the model shape.
        prompt_details = getattr(usage, 'prompt_tokens_details', None)
        completion_details = getattr(usage, 'completion_tokens_details', None)
        self.usage = Usage(
            prompt_tokens=getattr(usage, 'prompt_tokens', 0) or 0,
            completion_tokens=getattr(usage, 'completion_tokens', 0) or 0,
            total_tokens=getattr(usage, 'total_tokens', 0) or 0,
            cached_tokens=getattr(prompt_details, 'cached_tokens', 0) or 0,
            reasoning_tokens=getattr(completion_details, 'reasoning_tokens', 0) or 0,
        )

    def _to_tool_call(self, data: dict[str, Any]) -> ToolCall:
        return ToolCall(data['id'], data['type'], data['function']['name'], data['function']['arguments'])


class ToolHandler:
    def __init__(self, tool_timeout: float, _emit_chunk: EventFunction[Chunk], _emit_message: EventFunction[Message]) -> None:
        self.tool_timeout = tool_timeout
        self._emit_chunk = _emit_chunk
        self._emit_message = _emit_message

    def _parse_tool_args(self, args: str | None) -> dict[str, Any] | None:
        if not args:
            return {}
        try:
            return json.loads(args)
        except json.JSONDecodeError:
            return None

    async def use_tools(self, msg: AssistantMessage, tool_map: dict[str, BaseTool], history: list[Message], ctx: ToolContext) -> None:
        """Run every tool call of one assistant message concurrently and emit each as it lands.

        One lock serialises the emits so publish order stays equal to seq order; without it a
        reader drops the frame whose seq arrives out of order. History still takes the results
        in `msg.tool_calls` order so a stored or cancelled turn replays unchanged.
        """
        if not msg.tool_calls:
            return
        emit_lock = asyncio.Lock()
        results: dict[str, ToolMessage] = {}

        async def run(tc: ToolCall) -> None:
            tool_msg = await self._run_tool(tc, tool_map, ctx)
            results[tc.id] = tool_msg
            async with emit_lock:
                await self._emit_message(tool_msg)
                await self._emit_chunk(Chunk('tool_result', tool_msg))

        outcome = await asyncio.gather(*[run(tc) for tc in msg.tool_calls], return_exceptions=True)
        for tc, exc in zip(msg.tool_calls, outcome):
            if isinstance(exc, BaseException):
                tool_msg = ToolMessage(tc.id, f'Error: {exc}', tc.name, tc.arguments)
                results[tc.id] = tool_msg
                async with emit_lock:
                    await self._emit_message(tool_msg)
                    await self._emit_chunk(Chunk('tool_result', tool_msg))
            history.append(results[tc.id])

    async def _run_tool(self, tc: ToolCall, tool_map: dict[str, BaseTool], ctx: ToolContext) -> ToolMessage:
        name = tc.name
        args = tc.arguments
        tool = tool_map.get(name)
        if not tool:
            return ToolMessage(tc.id, f"Error: tool '{name}' not found", name, args)
        kwargs = self._parse_tool_args(args)
        if kwargs is None:
            return ToolMessage(tc.id, f"Error: tool '{name}' received invalid JSON arguments", name, args)
        timeout = tool.timeout if tool.timeout is not None else self.tool_timeout
        try:
            result = await asyncio.wait_for(tool.run(ctx=replace(ctx, tool_call_id=tc.id), **kwargs), timeout=timeout)
        except asyncio.TimeoutError:
            result = f"Error: tool '{name}' timed out after {timeout}s"
        except Exception as e:
            result = f'Error: {e}'
        return ToolMessage(tc.id, result, name, args)
