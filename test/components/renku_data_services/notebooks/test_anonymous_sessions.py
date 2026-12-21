"""Tests for the anonymous sessions switch."""

from types import SimpleNamespace
from typing import Any, cast

import pytest

from renku_data_services.base_models import AnonymousAPIUser
from renku_data_services.errors import errors
from renku_data_services.notebooks.core_sessions import start_session


def _kwargs(*, enabled: bool) -> dict[str, Any]:
    """Build start_session arguments; any use of a repository or client beyond the guard fails the test."""

    class _Fail:
        def __getattr__(self, name: str) -> Any:
            raise AssertionError(f"'{name}' must not be used when anonymous sessions are disabled")

    fail = _Fail()
    kwargs: dict[str, Any] = {
        name: fail
        for name in (
            "request",
            "launch_request",
            "internal_gitlab_user",
            "git_provider_helper",
            "cluster_repo",
            "data_connector_repo",
            "data_connector_secret_repo",
            "project_repo",
            "project_session_secret_repo",
            "project_storage_v2_repo",
            "rp_repo",
            "session_repo",
            "user_repo",
            "metrics",
            "image_check_repo",
            "data_source_repo",
            "git_repositories_repo",
            "builds_config",
            "internal_token_mint",
            "resource_usage_service",
            "authz",
            "ssh_proxy_config",
        )
    }
    kwargs["nb_config"] = SimpleNamespace(anonymous_sessions_enabled=enabled)
    return kwargs


@pytest.mark.asyncio
async def test_anonymous_user_cannot_start_session_when_disabled() -> None:
    kwargs = _kwargs(enabled=False)
    with pytest.raises(errors.ForbiddenError):
        await start_session(user=AnonymousAPIUser(id="anon-some-id"), **cast(Any, kwargs))
