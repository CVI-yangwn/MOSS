"""The composer no longer carries a Model/API switcher.

Switching models from the chat composer was unreliable across harnesses, so it
was removed; models are changed in the Remote terminal (``/model``) or for new
sessions in Settings. Guard against the half-removed state coming back.
"""

from pathlib import Path


HTML = (Path(__file__).parents[1] / "moss" / "static" / "index.html").read_text()


def test_composer_switcher_symbols_are_gone():
    for name in ("composerAgentConfigOpen", "openComposerAgentConfig", "switchCurrentAgentModel",
                 "saveComposerAgentConfig", "probeComposerHarnessModels", "piLiveConfig",
                 "harnessLiveModels", "syncComposerAgentKind"):
        assert name not in HTML, name


def test_settings_agent_config_is_kept():
    assert "async function saveAgentSettings(" in HTML
    assert "function normalizeComposerAgentKind(" in HTML
