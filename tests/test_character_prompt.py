from rqark_core.prompts import CharacterPrompt


async def test_persona_is_rendered():
    text = await CharacterPrompt('Angel Holiday, a private assistant.').get_messages()

    assert text is not None
    assert '## Persona\nAngel Holiday, a private assistant.' in text


async def test_an_empty_persona_renders_nothing():
    assert await CharacterPrompt().get_messages() is None


async def test_legacy_identity_and_personality_are_merged():
    text = await CharacterPrompt(identity='Angel', personality='Energetic').get_messages()

    assert text is not None
    assert '## Persona\nAngel\n\nEnergetic' in text


async def test_persona_wins_over_legacy_fields():
    text = await CharacterPrompt('New', identity='Old', personality='Old too').get_messages()

    assert text is not None
    assert 'New' in text
    assert 'Old' not in text


def test_params_report_persona_only():
    assert CharacterPrompt('Angel', identity='Ignored').params() == {'persona': 'Angel'}
