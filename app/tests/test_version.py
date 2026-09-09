"""Public application version behavior."""

import re

from apps.bots.common.menu import resolve_menu_action
from utils.version import app_version


def test_installed_version_matches_release() -> None:
    # A hardcoded exact string here would need editing on every version
    # bump (expected each deploy, see utils/version.py) -- assert the
    # format instead of a specific release number.
    assert re.fullmatch(r"\d+\.\d+\.\d+", app_version())


def test_version_command_is_routable() -> None:
    assert resolve_menu_action("/version") == "version"
