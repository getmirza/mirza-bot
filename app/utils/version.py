"""Application version exposed to messenger users."""

from __future__ import annotations

import importlib.metadata
import tomllib
from pathlib import Path


def app_version() -> str:
    """Return the installed Mirza Bot package version."""
    try:
        return importlib.metadata.version("mirza-bot")
    except importlib.metadata.PackageNotFoundError:
        pyproject = Path(__file__).resolve().parents[1] / "pyproject.toml"
        project = tomllib.loads(pyproject.read_text())["project"]
        return str(project["version"])
