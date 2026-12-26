from pathlib import Path

from rqark_core.types.prompt import BasePrompt, PromptContext


class WorkspacePrompt(BasePrompt):
    priority = 40

    def __init__(self, cwd: Path | None = None):
        self.cwd = cwd or Path.cwd()

    async def get_messages(self, ctx: PromptContext | None = None) -> str:
        return (
            f'## Workspace\n'
            f'Current workspace: {self.cwd}\n'
            f'This is the directory you work in. Pass paths to tools relative to it instead of prefixing them with {self.cwd}, '
            f'and exec already runs in this directory, so do not cd to it.'
        )
