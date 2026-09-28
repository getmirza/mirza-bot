"""Public application version behavior."""

import tomllib
from importlib.metadata import PackageNotFoundError
from pathlib import Path
from unittest.mock import patch

from apps.bots.common.menu import resolve_menu_action
from utils.version import app_version


def test_installed_version_matches_release() -> None:
    with patch("importlib.metadata.version", return_value="9.9.9"):
        assert app_version() == "9.9.9"


def test_source_checkout_version_matches_pyproject() -> None:
    pyproject = Path(__file__).resolve().parents[1] / "pyproject.toml"
    expected = str(tomllib.loads(pyproject.read_text())["project"]["version"])

    with patch(
        "importlib.metadata.version",
        side_effect=PackageNotFoundError,
    ):
        assert app_version() == expected


def test_version_command_is_routable() -> None:
    assert resolve_menu_action("/version") == "version"
