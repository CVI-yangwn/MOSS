"""Compatibility shim for pip < 21.3 / setuptools < 64 editable installs.

Canonical package metadata lives in ``pyproject.toml``; this shim parses it
with zero third-party dependencies so ``pip install -e .`` works across both
legacy (setup.py-based) and modern (PEP 660) toolchains without metadata drift.
"""

from __future__ import annotations

import re
from pathlib import Path
from setuptools import find_packages, setup

ROOT = Path(__file__).resolve().parent
PYPROJECT = ROOT / "pyproject.toml"


def _load_pyproject() -> dict:
    text = PYPROJECT.read_text(encoding="utf-8")
    try:
        import tomllib  # Python 3.11+

        return tomllib.loads(text)
    except ModuleNotFoundError:
        pass

    # Minimal zero-dependency fallback for Python 3.10 when tomli is absent.
    data: dict = {"project": {"dependencies": [], "scripts": {}}, "tool": {"setuptools": {"package-data": {}}}}
    section = ""
    in_deps = False
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("[") and line.endswith("]"):
            section = line[1:-1].strip()
            in_deps = False
            continue
        if section == "project":
            if in_deps:
                if line.startswith("]"):
                    in_deps = False
                    continue
                m = re.match(r'^"([^"]+)"', line)
                if m:
                    data["project"]["dependencies"].append(m.group(1))
                continue
            if line.startswith("dependencies") and "[" in line:
                in_deps = True
                for item in re.findall(r'"([^"]+)"', line.split("[", 1)[1]):
                    data["project"]["dependencies"].append(item)
                if "]" in line:
                    in_deps = False
                continue
            m = re.match(r'^([A-Za-z0-9_-]+)\s*=\s*"([^"]*)"', line)
            if m:
                data["project"][m.group(1)] = m.group(2)
        elif section == "project.scripts":
            m = re.match(r'^([A-Za-z0-9_-]+)\s*=\s*"([^"]*)"', line)
            if m:
                data["project"]["scripts"][m.group(1)] = m.group(2)
        elif section == "tool.setuptools.package-data":
            m = re.match(r'^([A-Za-z0-9_-]+)\s*=\s*\[(.*)\]', line)
            if m:
                data["tool"]["setuptools"]["package-data"][m.group(1)] = re.findall(r'"([^"]+)"', m.group(2))
    return data


_meta = _load_pyproject()
_proj = _meta.get("project", {})
_scripts = _proj.get("scripts", {}) or {"moss": "moss.cli:main"}
_pkg_data = (
    _meta.get("tool", {}).get("setuptools", {}).get("package-data")
    or {"moss": ["static/**/*", "start_claude_tmux.sh"]}
)

setup(
    name=_proj.get("name", "moss"),
    version=_proj.get("version", "0.1.0"),
    description=_proj.get("description", "MOSS — Unified Web Control Plane for AI Coding Agents"),
    python_requires=_proj.get("requires-python", ">=3.10"),
    packages=find_packages(include=["moss*"]),
    package_data=_pkg_data,
    include_package_data=True,
    install_requires=list(_proj.get("dependencies", [])),
    entry_points={
        "console_scripts": [f"{cmd}={target}" for cmd, target in _scripts.items()],
    },
)
