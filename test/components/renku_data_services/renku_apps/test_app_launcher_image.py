"""Tests for the app launcher image check."""

import pytest

from renku_data_services.session.models import LauncherType, app_launcher_image_is_valid

_PRIVATE_PREFIX = "harbor.example.org/renku-builds-private/"


@pytest.mark.parametrize(
    "launcher_type,image,private_prefix,expected",
    [
        (LauncherType.app, "harbor.example.org/renku-builds/renku-build:abc", _PRIVATE_PREFIX, True),
        (LauncherType.app, f"{_PRIVATE_PREFIX}renku-build:abc", _PRIVATE_PREFIX, False),
        (LauncherType.app, f"{_PRIVATE_PREFIX}renku-build:abc", None, True),
        (LauncherType.app, f"{_PRIVATE_PREFIX}renku-build:abc", "", True),
        (LauncherType.interactive, f"{_PRIVATE_PREFIX}renku-build:abc", _PRIVATE_PREFIX, True),
        (LauncherType.non_interactive, f"{_PRIVATE_PREFIX}renku-build:abc", _PRIVATE_PREFIX, True),
    ],
)
def test_app_launcher_image_is_valid(
    launcher_type: LauncherType, image: str, private_prefix: str | None, expected: bool
) -> None:
    assert app_launcher_image_is_valid(launcher_type, image, private_prefix) is expected
