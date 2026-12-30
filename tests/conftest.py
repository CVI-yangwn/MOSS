"""Shared test isolation fixtures."""

import pytest


@pytest.fixture(autouse=True)
def _access_gate_off(monkeypatch):
    # The suite drives the app with a non-loopback test client; the gate has its
    # own tests (test_access_gate.py), which switch it back on.
    monkeypatch.setenv("MOSS_ACCESS_GATE", "off")


@pytest.fixture(autouse=True)
def _isolated_completion_notifier(monkeypatch, tmp_path):
    # The notifier remembers which sessions deliver lifecycle hooks and persists
    # that under MOSS_HOME; never read or write the real one from a test.
    from moss.services import completion_notifier

    monkeypatch.setenv("MOSS_HOME", str(tmp_path / "moss_home"))
    completion_notifier.reset_for_tests()
    yield
    completion_notifier.reset_for_tests()


@pytest.fixture(autouse=True)
def _never_touch_the_real_hermes_config(monkeypatch):
    # launch_env("hermes") / app startup register a hook in <HERMES_HOME>/config.yaml.
    # Tests must never edit the developer's real Hermes config; the hermes_hooks
    # tests turn this back on against a temp home.
    monkeypatch.setenv("MOSS_HERMES_HOOKS", "0")


@pytest.fixture(autouse=True)
def _never_touch_real_system_hooks(monkeypatch):
    # launch_env(..., system mode) installs lifecycle hooks into ~/.gemini
    # and ~/.codex. Keep tests isolated from the developer's real
    # dotfiles unless a test explicitly enables MOSS_SYSTEM_HOOKS=1 with a temp HOME.
    monkeypatch.setenv("MOSS_SYSTEM_HOOKS", "0")
