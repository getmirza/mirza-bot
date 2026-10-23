"""Application version exposed to messenger users and to error tracking."""

from __future__ import annotations

import importlib.metadata
import os
import re
import tomllib
from pathlib import Path

# Build-time commit, e.g. ``docker build --build-arg GIT_SHA=$(git rev-parse HEAD)``.
GIT_SHA_ENV = "GIT_SHA"
_SHA = re.compile(r"[0-9a-f]{7,40}")


def app_version() -> str:
    """Return the installed Mirza Bot package version."""
    try:
        return importlib.metadata.version("mirza-bot")
    except importlib.metadata.PackageNotFoundError:
        pyproject = Path(__file__).resolve().parents[1] / "pyproject.toml"
        project = tomllib.loads(pyproject.read_text())["project"]
        return str(project["version"])


def git_revision() -> str | None:
    """Return the build commit (first 12 hex digits of ``GIT_SHA``), if valid."""
    sha = (os.getenv(GIT_SHA_ENV) or "").strip().lower()
    return sha[:12] if _SHA.fullmatch(sha) else None


def release_label() -> str:
    """
    Return the error-tracking release: the code version, plus the commit if known.

    Derived from the running code, never from a hand-edited SENTRY_RELEASE that
    drifts from what is deployed (0.2.49 was reported while 0.2.50 ran).
    """
    version = app_version()
    revision = git_revision()
    return f"{version}+{revision}" if revision else version
