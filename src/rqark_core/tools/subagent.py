import asyncio
from collections.abc import Sequence
from typing import Any
from uuid import uuid4

from rqark_core.types.chat import AssistantMessage, Chunk, Message, ToolMessage, UserMessage
from rqark_core.types.event import AgentPayload
from rqark_core.types.prompt import BasePrompt
from rqark_core.types.tool import BaseTool, PlanItem, ToolContext

IDLE_TIMEOUT = 60
STARTUP_TIMEOUT = 300
ABSOLUTE_TIMEOUT = 1800
TOOL_TIMEOUT = 120
POLL_INTERVAL = 0.5
GUARD = 5
FIELD_LIMIT = 500
MAX_PARTIAL_CHARS = 4000

tool_prompt = """
## Subagent
Delegate aggressively to the subagent tool — it runs in its own context, keeping your main context clean and focused.
Use subagent when a task requires:
- Exploring multiple files or directories to understand code structure
- Searching the web and cross-referencing multiple sources
- Any investigation that would take 2+ tool calls
- Anything that risks cluttering your main context with too much data
Only keep it in main context if it is a single, trivial read (e.g. reading one known file).
You can also use multiple subagents in parallel when handling independent research tasks.
"""


def _clip(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[:limit] + '…'


def _render_partial(turn: Sequence[Message]) -> str:
    """Render the turn a stopped subagent had built, so the parent can resume it."""
    lines: list[str] = []
    for m in turn:
        if isinstance(m, UserMessage):
            lines.append(f'task: {_clip(m.content, FIELD_LIMIT)}')
        elif isinstance(m, AssistantMessage):
            if m.content:
                lines.append(f'assistant: {_clip(m.content, FIELD_LIMIT)}')
            for tc in m.tool_calls or []:
                lines.append(f'call {tc.name}({_clip(tc.arguments, FIELD_LIMIT)})')
        elif isinstance(m, ToolMessage):
            lines.append(f'result {m.tool_name}: {_clip(m.content, FIELD_LIMIT)}')
    text = '\n'.join(lines)
    if len(text) <= MAX_PARTIAL_CHARS:
        return text
    return '…\n' + text[-MAX_PARTIAL_CHARS:]


class SubAgent(BaseTool):
    def __init__(self, prompts: Sequence[BasePrompt], tools: Sequence[BaseTool], idle_timeout: float = IDLE_TIMEOUT, startup_timeout: float = STARTUP_TIMEOUT, timeout: float = ABSOLUTE_TIMEOUT, tool_timeout: float = TOOL_TIMEOUT):
        self.prompts = prompts
        self.tools = tools
        self._idle_timeout = idle_timeout
        self._startup_timeout = startup_timeout
        self._timeout = timeout
        self._tool_timeout = tool_timeout

    @property
    def name(self) -> str:
        return 'subagent'

    @property
    def display_key(self) -> str:
        return 'prompt'

    @property
    def timeout(self) -> float:
        return self._timeout

    def tool_prompt(self, ctx: ToolContext | None = None) -> str:
        return tool_prompt

    def get_openai_schema(self) -> dict[str, Any]:
        return {
            'type': 'function',
            'function': {
                'name': self.name,
                'description': 'Delegate an investigation or research task to an isolated subagent with its own context. The subagent runs independently, streams progress in real-time, and returns only the final result. Use this aggressively for multi-step research, exploring code, or any task that would clutter your main context.',
                'parameters': {
                    'type': 'object',
                    'properties': {'prompt': {'type': 'string', 'description': 'The task for the subagent. Be specific: what to investigate, what tools to use, what format the answer should be.'}},
                    'required': ['prompt'],
                },
            },
        }

    def _stopped(self, partial: Sequence[Message], reason: str) -> str:
        """Build the result of a stopped subagent out of whatever it had finished.

        A stopped run is reported as an error so the parent looks at it, but the
        partial turn travels with it and the parent is told to carry on from that
        work: re-sending the same task restarts it from nothing and can loop.
        """
        head = f'Error: subagent stopped because {reason}. The work it finished before stopping is kept below; continue from it yourself instead of delegating the same task again.'
        body = _render_partial(partial)
        return f'{head}\n\n{body}' if body else head

    def _tool_window(self) -> float:
        """How long the subagent may stay silent while a tool it called is running.

        A tool call emits one chunk and then nothing until its result lands, so the
        idle clock would stop a run whose own tool was still working. The window is
        the longest timeout the subagent's tools can take, plus the guard.
        """
        longest = max((t.timeout or self._tool_timeout for t in self.tools), default=self._tool_timeout)
        return longest + GUARD

    def _deadline(self) -> float:
        """Stay a few seconds inside the outer tool timeout.

        `ToolHandler` wraps this tool in `asyncio.wait_for(timeout)`, and a cancel
        there throws the partial turn away. The inner loop has to stop first so it
        can hand the partial result back as a normal return value.
        """
        return self._timeout - min(GUARD, self._timeout * 0.1)

    async def run(self, ctx: ToolContext | None = None, **kwargs: Any) -> str:
        id = str(uuid4())
        prompt: str | None = kwargs.get('prompt')
        if prompt is None:
            raise TypeError('prompt is required')
        assert ctx is not None
        provider = ctx.provider
        assert provider is not None
        parent = ctx.core
        assert parent is not None
        core = parent._spawn(agent_id=id, path=parent.path + (parent.agent_id,), tool_timeout=self._tool_timeout, extras=ctx.extras)

        loop = asyncio.get_running_loop()
        progress_at = loop.time()
        tools_until = 0.0
        started_output = False

        def touch() -> None:
            nonlocal progress_at, started_output
            progress_at = loop.time()
            started_output = True

        @core.on_chunk()
        async def forward_chunk(ev: AgentPayload[Chunk]):
            nonlocal tools_until
            touch()
            content = ev.payload.content
            if ev.payload.type == 'tool_calls' and isinstance(content, list):
                tools_until = loop.time() + self._tool_window()
            await parent._emit('chunk', ev)

        @core.on_message()
        async def forward_message(ev: AgentPayload[Message]):
            touch()
            await parent._emit('message', ev)

        @core.on_plan()
        async def forward_plan(ev: AgentPayload[list[PlanItem]]):
            touch()
            await parent._emit('plan', ev)

        partial: list[Message] = []
        started_at = loop.time()
        deadline = started_at + self._deadline()
        task = asyncio.create_task(core.chat(provider=provider, messages=[UserMessage(prompt)], prompts=self.prompts, tools=self.tools, partial=partial))

        reason = ''
        while not task.done():
            now = loop.time()
            budget = self._idle_timeout if started_output else self._startup_timeout
            idle_from = max(progress_at, tools_until)
            idle_left = idle_from + budget - now
            run_left = deadline - now
            if idle_left <= 0:
                reason = f'it made no progress for {budget:g}s'
                break
            if run_left <= 0:
                reason = f'it was still running after {now - started_at:.0f}s'
                break
            await asyncio.wait({task}, timeout=min(POLL_INTERVAL, idle_left, run_left))

        if reason:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            return self._stopped(partial, reason)

        new_messages, error = task.result()
        if error:
            return str(error)
        return new_messages[-1].content

    def params(self) -> dict[str, Any]:
        return {'prompts': [p.to_dict() for p in self.prompts], 'tools': [t.to_dict() for t in self.tools]}
