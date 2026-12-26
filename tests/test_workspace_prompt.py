from pathlib import Path

from rqark_core.prompts import WorkspacePrompt


async def test_workspace_prompt_names_the_directory():
    text = await WorkspacePrompt(Path('/workspace/acme/api')).get_messages()

    assert text is not None
    assert '## Workspace\nCurrent workspace: /workspace/acme/api\n' in text


async def test_workspace_prompt_asks_for_paths_relative_to_it():
    text = await WorkspacePrompt(Path('/workspace/acme/api')).get_messages()

    assert text is not None
    assert 'relative to it' in text
    assert 'exec already runs in this directory' in text
