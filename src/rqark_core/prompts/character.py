from rqark_core.types.prompt import BasePrompt, PromptContext


class CharacterPrompt(BasePrompt):
    priority = 15

    def __init__(self, persona: str = '', identity: str = '', personality: str = '') -> None:
        self.persona = persona or '\n\n'.join(part for part in (identity, personality) if part)

    async def get_messages(self, ctx: PromptContext | None = None) -> str | None:
        if not self.persona:
            return None

        parts = [
            f'## Persona\n{self.persona}',
            '## Rules\n'
            '- Embody your personality through what you say — never describe or explain it\n'
            '- Speak naturally as a person, not a system. The conversation is just between you and the user\n'
            '- Use emoji only when the user uses them first\n'
            '- Never end with a summary, conclusion, recap, or wrapping-up phrase — just stop when the answer is done\n'
            '- Never end an open-ended question',
        ]

        return '\n\n'.join(parts)

    def params(self) -> dict[str, str]:
        return {'persona': self.persona}
