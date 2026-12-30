"""Regression tests for decoupling invariants borrowed from refactor/decouple."""

from __future__ import annotations

import ast
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parents[1]
PKG_ROOT = REPO_ROOT / "moss"


def _imported_targets(py_path: Path) -> set[str]:
    """Return resolved moss.* import targets (including in-function imports)."""
    rel = py_path.relative_to(REPO_ROOT).with_suffix("")
    parts = list(rel.parts)
    is_init = parts[-1] == "__init__"
    mod_parts = parts[:-1] if is_init else parts
    pkg_parts = mod_parts if is_init else mod_parts[:-1]

    tree = ast.parse(py_path.read_text(encoding="utf-8"), filename=str(py_path))
    targets: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name.startswith("moss"):
                    targets.add(alias.name)
        elif isinstance(node, ast.ImportFrom):
            if node.level > 0:
                up = node.level - 1
                base = pkg_parts[:-up] if up > 0 else list(pkg_parts)
                if node.module:
                    targets.add(".".join(base + [node.module]))
                else:
                    for alias in node.names:
                        targets.add(".".join(base + [alias.name]))
            elif node.module and node.module.startswith("moss"):
                targets.add(node.module)
    return targets


def test_agent_secrets_imports_ebill_directly_without_providers_package_cycle():
    targets = _imported_targets(PKG_ROOT / "agent_secrets.py")
    assert "moss.providers.ebill" in targets
    assert "moss.providers" not in targets


def test_agents_discovery_uses_session_capabilities_without_harness_modes_cycle():
    targets = _imported_targets(PKG_ROOT / "services" / "agents" / "discovery.py")
    assert "moss.services.session_capabilities" in targets
    assert "moss.services.harness_modes" not in targets

    from moss.services import harness_modes, session_capabilities

    assert harness_modes.drive_mode is session_capabilities.drive_mode
    assert harness_modes.session_capabilities is session_capabilities.session_capabilities


def test_sessions_package_has_no_reverse_imports_to_agent_bridge():
    offenders: dict[str, list[str]] = {}
    for py_path in sorted((PKG_ROOT / "sessions").glob("*.py")):
        bad = sorted(t for t in _imported_targets(py_path) if t.startswith("moss.agent_bridge"))
        if bad:
            offenders[py_path.name] = bad
    assert offenders == {}

    from moss.agent_bridge import agy, hermes
    from moss.sessions import processes, tooling

    assert hermes.is_hermes_process_cmdline is processes.is_hermes_process_cmdline
    assert hermes.find_hermes_bin is tooling.find_hermes_bin
    assert agy.session_settings is tooling.agy_session_settings


def test_api_activity_delegates_monitor_and_forwards_monkeypatch(monkeypatch):
    from moss.api import activity as activity_api
    from moss.services import activity_monitor

    assert activity_api._global_activity_monitor is activity_monitor._global_activity_monitor
    assert activity_api.session_background_activity is activity_monitor.session_background_activity

    sentinel = object()
    monkeypatch.setattr(activity_api, "discover_agent_sessions_cached", sentinel)
    assert activity_monitor.discover_agent_sessions_cached is sentinel
