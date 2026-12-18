import asyncio
import contextlib
import json
from collections.abc import AsyncGenerator, Callable, Coroutine
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from typing import Any, Literal, Protocol

import pytest
import pytest_asyncio
from authzed.api.v1 import Relationship, RelationshipUpdate, SubjectReference, WriteRelationshipsRequest
from sanic import Sanic
from sanic_testing.testing import SanicASGITestClient
from sqlalchemy import select
from ulid import ULID

import renku_data_services.search.core as search_core
from renku_data_services.authz.admin_sync import sync_admins_from_keycloak
from renku_data_services.authz.authz import _AuthzConverter
from renku_data_services.base_models import Slug
from renku_data_services.base_models.core import APIUser, InternalServiceAdmin, NamespacePath, ServiceAdminId
from renku_data_services.data_api.app import register_all_handlers
from renku_data_services.data_api.dependencies import DependencyManager
from renku_data_services.data_connectors.apispec import DataConnector, DataConnectorToProjectLink
from renku_data_services.k8s.clients import K8sClusterClient
from renku_data_services.k8s.config import from_kubeconfig_file, get_clusters
from renku_data_services.k8s.constants import ClusterId
from renku_data_services.k8s.watcher import K8sWatcher, k8s_object_handler
from renku_data_services.migrations.core import run_migrations_for_app
from renku_data_services.namespace.apispec import GroupResponse as ApiGroup
from renku_data_services.namespace.models import UserNamespace
from renku_data_services.notebooks.constants import AMALTHEA_SESSION_GVK
from renku_data_services.project.apispec import Project as ApiProject
from renku_data_services.search.apispec import SearchResult
from renku_data_services.secrets_storage_api.app import register_all_handlers as register_secrets_handlers
from renku_data_services.secrets_storage_api.dependencies import DependencyManager as SecretsDependencyManager
from renku_data_services.session import models as session_models
from renku_data_services.session import orm as session_schemas
from renku_data_services.solr import entity_schema
from renku_data_services.solr.solr_client import DefaultSolrAdminClient, DefaultSolrClient
from renku_data_services.solr.solr_migrate import SchemaMigrator
from renku_data_services.storage.rclone import RCloneValidator
from renku_data_services.users.dummy_kc_api import DummyKeycloakAPI
from renku_data_services.users.models import UserInfo
from renku_data_services.utils.middleware import validate_null_byte
from test.bases.renku_data_services.data_api.utils import (
    create_api_user_from_user_info,
    setup_amalthea,
)
from test.bases.renku_data_services.data_tasks.test_sync import get_kc_users
from test.utils import SanicReusableASGITestClient, TestDependencyManager


@pytest_asyncio.fixture(scope="session")
async def admin_user() -> UserInfo:
    return UserInfo(
        id="admin",
        first_name="Admin",
        last_name="Doe",
        email="admin.doe@gmail.com",
        namespace=UserNamespace(
            id=ULID(),
            underlying_resource_id="admin",
            created_by="admin",
            path=NamespacePath.from_strings("admin.doe"),
        ),
    )


@pytest_asyncio.fixture(scope="session")
async def regular_user() -> UserInfo:
    return UserInfo(
        id="user",
        first_name="User",
        last_name="Doe",
        email="user.doe@gmail.com",
        namespace=UserNamespace(
            id=ULID(),
            underlying_resource_id="user",
            created_by="user",
            path=NamespacePath.from_strings("user.doe"),
        ),
    )


@pytest_asyncio.fixture(scope="session")
async def member_1_user() -> UserInfo:
    return UserInfo(
        id="member-1",
        first_name="Member-1",
        last_name="Doe",
        email="member-1.doe@gmail.com",
        namespace=UserNamespace(
            id=ULID(),
            underlying_resource_id="member-1",
            created_by="member-1",
            path=NamespacePath.from_strings("member-1.doe"),
        ),
    )


@pytest_asyncio.fixture(scope="session")
async def member_2_user() -> UserInfo:
    return UserInfo(
        id="member-2",
        first_name="Member-2",
        last_name="Doe",
        email="member-2.doe@gmail.com",
        namespace=UserNamespace(
            id=ULID(),
            underlying_resource_id="member-2",
            created_by="member-2",
            path=NamespacePath.from_strings("member-2.doe"),
        ),
    )


@pytest_asyncio.fixture(scope="session")
async def project_members(member_1_user: UserInfo, member_2_user: UserInfo) -> list[dict[str, str]]:
    """List of a project's members."""
    return [{"id": member_1_user.id, "role": "viewer"}, {"id": member_2_user.id, "role": "owner"}]


@pytest_asyncio.fixture(scope="session")
async def users(admin_user, regular_user, member_1_user, member_2_user) -> list[UserInfo]:
    return [
        admin_user,
        regular_user,
        member_1_user,
        member_2_user,
    ]


@pytest_asyncio.fixture
async def admin_headers(admin_user: UserInfo) -> dict[str, str]:
    """Authentication headers for an admin user."""
    access_token = json.dumps(
        {
            "is_admin": True,
            "id": admin_user.id,
            "name": f"{admin_user.first_name} {admin_user.last_name}",
            "first_name": admin_user.first_name,
            "last_name": admin_user.last_name,
            "email": admin_user.email,
            "full_name": f"{admin_user.first_name} {admin_user.last_name}",
        }
    )
    return {"Authorization": f"Bearer {access_token}"}


@pytest.fixture
def regular_user_access_token(regular_user: UserInfo) -> str:
    return json.dumps(
        {
            "is_admin": False,
            "id": regular_user.id,
            "name": f"{regular_user.first_name} {regular_user.last_name}",
            "first_name": regular_user.first_name,
            "last_name": regular_user.last_name,
            "email": regular_user.email,
            "full_name": f"{regular_user.first_name} {regular_user.last_name}",
        }
    )


@pytest.fixture
def regular_user_ssh_access_token(regular_user: UserInfo) -> str:
    return json.dumps(
        {
            "is_admin": False,
            "id": regular_user.id,
            "name": f"{regular_user.first_name} {regular_user.last_name}",
            "first_name": regular_user.first_name,
            "last_name": regular_user.last_name,
            "roles": ["ssh-proxy"],
            "email": regular_user.email,
            "full_name": f"{regular_user.first_name} {regular_user.last_name}",
        }
    )


@pytest_asyncio.fixture
async def user_headers(regular_user_access_token: str) -> dict[str, str]:
    """Authentication headers for a normal user."""
    return {"Authorization": f"Bearer {regular_user_access_token}"}


@pytest_asyncio.fixture
async def regular_user_api_user(regular_user: UserInfo, regular_user_access_token: str) -> APIUser:
    return create_api_user_from_user_info(regular_user, regular_user_access_token, is_admin=False)


@pytest_asyncio.fixture
async def member_1_headers(member_1_user: UserInfo) -> dict[str, str]:
    """Authentication headers for a normal user."""
    access_token = json.dumps(
        {"is_admin": False, "id": member_1_user.id, "name": f"{member_1_user.first_name} {member_1_user.last_name}"}
    )
    return {"Authorization": f"Bearer {access_token}"}


@pytest_asyncio.fixture
async def member_2_headers(member_2_user: UserInfo) -> dict[str, str]:
    """Authentication headers for a normal user."""
    access_token = json.dumps(
        {"is_admin": False, "id": member_2_user.id, "name": f"{member_2_user.first_name} {member_2_user.last_name}"}
    )
    return {"Authorization": f"Bearer {access_token}"}


@pytest_asyncio.fixture
async def unauthorized_headers() -> dict[str, str]:
    """Authentication headers for an anonymous user (did not log in)."""
    return {"Authorization": "Bearer {}"}


@pytest.fixture
def headers_from_user(
    admin_user: UserInfo,
    admin_headers: dict[str, str],
    regular_user: UserInfo,
    user_headers: dict[str, str],
    member_1_user: UserInfo,
    member_1_headers: dict[str, str],
    member_2_user: UserInfo,
    member_2_headers: dict[str, str],
    unauthorized_headers: dict[str, str],
) -> Callable[[UserInfo], dict[str, str]]:
    def _headers_from_user(user: UserInfo) -> dict[str, str]:
        match user.id:
            case admin_user.id:
                return admin_headers
            case regular_user.id:
                return user_headers
            case member_1_user.id:
                return member_1_headers
            case member_2_user.id:
                return member_2_headers
            case _:
                return unauthorized_headers

    return _headers_from_user


@pytest_asyncio.fixture
async def bootstrap_admins(
    sanic_client_with_migrations, app_manager_instance: DependencyManager, event_loop, admin_user: UserInfo
) -> None:
    authz = app_manager_instance.authz
    rels: list[RelationshipUpdate] = []
    sub = SubjectReference(object=_AuthzConverter.user(admin_user.id))
    rels.append(
        RelationshipUpdate(
            operation=RelationshipUpdate.OPERATION_TOUCH,
            relationship=Relationship(resource=_AuthzConverter.platform(), relation="admin", subject=sub),
        )
    )
    await authz.client.WriteRelationships(WriteRelationshipsRequest(updates=rels))


@pytest_asyncio.fixture(scope="session")
async def sanic_app_no_migrations(app_manager: DependencyManager, users: list[UserInfo], admin_user: UserInfo) -> Sanic:
    app_manager.kc_api = DummyKeycloakAPI(users=get_kc_users(users), user_roles={admin_user.id: ["renku-admin"]})
    app = Sanic(app_manager.app_name)
    app = register_all_handlers(app, app_manager)
    app.register_middleware(validate_null_byte, "request")
    validator = RCloneValidator()
    app.ext.dependency(validator)
    return app


@pytest_asyncio.fixture(scope="session")
async def sanic_client_no_migrations(sanic_app_no_migrations: Sanic) -> AsyncGenerator[SanicASGITestClient, None]:
    async with SanicReusableASGITestClient(sanic_app_no_migrations) as client:
        yield client


@pytest_asyncio.fixture
async def sanic_client_with_migrations(
    sanic_client_no_migrations: SanicASGITestClient, app_manager_instance
) -> SanicASGITestClient:
    run_migrations_for_app("common")

    return sanic_client_no_migrations


@pytest_asyncio.fixture
async def sanic_client(
    sanic_client_with_migrations: SanicASGITestClient, app_manager_instance, bootstrap_admins
) -> SanicASGITestClient:
    await app_manager_instance.kc_user_repo.initialize(app_manager_instance.kc_api)
    await sync_admins_from_keycloak(app_manager_instance.kc_api, app_manager_instance.authz)
    await app_manager_instance.group_repo.generate_user_namespaces()
    return sanic_client_with_migrations


@pytest_asyncio.fixture
async def sanic_client_with_solr(sanic_client: SanicASGITestClient, app_manager) -> SanicASGITestClient:
    migrator = SchemaMigrator(app_manager.config.solr)
    await migrator.migrate(entity_schema.all_migrations)

    return sanic_client


class SearchReprovisionCall(Protocol):
    """The type for the `search_reprovision` fixture."""

    async def __call__(
        self,
        app_manager_instance: DependencyManager,
        migrate_solr_schema: bool = True,
        clear_index: bool = False,
    ) -> None: ...


@pytest_asyncio.fixture
async def search_reprovision(search_push_updates) -> SearchReprovisionCall:
    admin = InternalServiceAdmin(id=ServiceAdminId.search_reprovision)

    async def search_reprovision_helper(
        app_manager_instance: DependencyManager,
        migrate_solr_schema: bool = True,
        clear_index: bool = False,
        schema_version: Literal["latest"] | int = "latest",
    ) -> None:
        await app_manager_instance.search_reprovisioning.run_reprovision(admin, migrate_solr_schema, schema_version)
        await search_push_updates(app_manager_instance, clear_index=clear_index)

    return search_reprovision_helper


@pytest_asyncio.fixture
async def search_push_updates():
    async def search_push_updates_helper(
        app_manager_instance: DependencyManager,
        clear_index: bool = False,
    ) -> None:
        async with DefaultSolrClient(app_manager_instance.config.solr) as client:
            if clear_index:
                res = await client.delete("_type:*")
                assert res.status_code == 200, res.text
                async with DefaultSolrAdminClient(app_manager_instance.config.solr) as admin_client:
                    res = await admin_client.reload(None)
                    assert res.status_code == 200, res.text
            responses = await search_core.update_solr(
                app_manager_instance.search_updates_repo,
                client,
                10,
            )
            assert len(responses) == 0, responses

    return search_push_updates_helper


class SearchQueryCall(Protocol):
    """The type for the `search_query` fixture."""

    async def __call__(
        self, client: SanicASGITestClient, query_str: str, user: UserInfo | None = None
    ) -> SearchResult: ...


@pytest_asyncio.fixture
async def search_query(
    admin_user: UserInfo,
) -> SearchQueryCall:
    async def search_query_helper(
        client: SanicASGITestClient,
        query_str: str,
        user: UserInfo | None = None,
    ) -> SearchResult:
        headers = __make_headers(user, admin=user.id == admin_user.id) if user is not None else {}
        _, response = await client.get("/api/data/search/query", params={"q": query_str}, headers=headers or {})
        assert response.status_code == 200, response.text
        return SearchResult.model_validate(response.json)

    return search_query_helper


@pytest_asyncio.fixture
async def create_project(user_headers, admin_headers, regular_user, admin_user):
    async def create_project_helper(
        sanic_client: SanicASGITestClient,
        name: str,
        admin: bool = False,
        members: list[dict[str, str]] | None = None,
        description: str | None = None,
        **payload,
    ) -> dict[str, Any]:
        if members is None:
            members = []
        headers = admin_headers if admin else user_headers
        user = admin_user if admin else regular_user
        payload = payload.copy()
        if "name" not in payload:
            payload.update({"name": name})
        if "namespace" not in payload:
            payload.update({"namespace": f"{user.first_name}.{user.last_name}".lower()})
        if "description" not in payload and description is not None:
            payload.update({"description": description})

        _, response = await sanic_client.post("/api/data/projects", headers=headers, json=payload)

        assert response.status_code == 201, response.text
        project = response.json

        if members:
            _, response = await sanic_client.patch(
                f"/api/data/projects/{project['id']}/members", headers=headers, json=members
            )

            assert response.status_code == 200, response.text

        return project

    return create_project_helper


class CreateProjectCall(Protocol):
    async def __call__(
        self,
        sanic_client: SanicASGITestClient,
        name: str,
        user: UserInfo | None = None,
        members: list[dict[str, str]] | None = None,
        **payload,
    ) -> ApiProject: ...


@pytest_asyncio.fixture
async def create_project_model(regular_user: UserInfo, admin_user: UserInfo) -> CreateProjectCall:
    async def create_project_helper(
        sanic_client: SanicASGITestClient,
        name: str,
        user: UserInfo | None = None,
        members: list[dict[str, str]] | None = None,
        **payload,
    ) -> ApiProject:
        if "name" not in payload:
            payload.update({"name": name})

        user = user or regular_user
        headers = __make_headers(user, admin=user.id == admin_user.id)
        if "namespace" not in payload:
            payload.update({"namespace": user.namespace.path.serialize()})

        _, response = await sanic_client.post("/api/data/projects", headers=headers, json=payload)

        assert response.status_code == 201, response.text
        project = response.json

        if members:
            _, response = await sanic_client.patch(
                f"/api/data/projects/{project['id']}/members", headers=headers, json=members
            )

            assert response.status_code == 200, response.text

        return ApiProject.model_validate(project)

    return create_project_helper


class CreateUserCall(Protocol):
    async def __call__(self, app_manager_instance: TestDependencyManager, user: APIUser) -> UserInfo: ...


@pytest_asyncio.fixture
async def create_user() -> CreateUserCall:
    async def create_user_helper(app_manager_instance: TestDependencyManager, user: APIUser) -> UserInfo:
        repo = app_manager_instance.kc_user_repo
        info = await repo.get_or_create_user(user, user.id or "")
        if info is None:
            raise Exception(f"User {user} could not be created")
        return info

    return create_user_helper


@pytest_asyncio.fixture
async def create_project_copy(user_headers, headers_from_user):
    async def create_project_copy_helper(
        sanic_client: SanicASGITestClient,
        id: str,
        namespace: str,
        name: str,
        *,
        user: UserInfo | None = None,
        members: list[dict[str, str]] = None,
        **payload,
    ) -> dict[str, Any]:
        headers = headers_from_user(user) if user is not None else user_headers
        copy_payload = {"slug": Slug.from_name(name).value}
        copy_payload.update(payload)
        copy_payload.update({"namespace": namespace, "name": name})

        _, response = await sanic_client.post(f"/api/data/projects/{id}/copies", headers=headers, json=copy_payload)
        assert response.status_code == 201, response.text
        project = response.json

        if members:
            _, response = await sanic_client.patch(
                f"/api/data/projects/{project['id']}/members", headers=headers, json=members
            )
            assert response.status_code == 200, response.text

        return project

    return create_project_copy_helper


@pytest_asyncio.fixture
async def create_group(user_headers, admin_headers):
    async def create_group_helper(
        sanic_client: SanicASGITestClient,
        name: str,
        admin: bool = False,
        members: list[dict[str, str]] = None,
        **payload,
    ) -> dict[str, Any]:
        headers = admin_headers if admin else user_headers
        group_payload = {"slug": Slug.from_name(name).value}
        group_payload.update(payload)
        group_payload.update({"name": name})

        _, response = await sanic_client.post("/api/data/groups", headers=headers, json=group_payload)

        assert response.status_code == 201, response.text
        group = response.json

        if members:
            _, response = await sanic_client.patch(
                f"/api/data/groups/{group['slug']}/members", headers=headers, json=members
            )

            assert response.status_code == 200, response.text

        return group

    return create_group_helper


class CreateGroupCall(Protocol):
    async def __call__(
        self,
        sanic_client: SanicASGITestClient,
        name: str,
        user: UserInfo | None = None,
        members: list[dict[str, str]] | None = None,
        **payload,
    ) -> ApiGroup: ...


@pytest_asyncio.fixture
async def create_group_model(regular_user: UserInfo, admin_user: UserInfo) -> CreateGroupCall:
    async def create_group_helper(
        sanic_client: SanicASGITestClient,
        name: str,
        user: UserInfo | None = None,
        members: list[dict[str, str]] | None = None,
        **payload,
    ) -> ApiGroup:
        user = user or regular_user
        headers = __make_headers(user, admin=user.id == admin_user.id)
        group_payload = {"slug": Slug.from_name(name).value, "name": name}
        group_payload.update(payload)
        _, response = await sanic_client.post("/api/data/groups", headers=headers, json=group_payload)

        assert response.status_code == 201, response.text
        group = response.json

        if members:
            _, response = await sanic_client.patch(
                f"/api/data/groups/{group['slug']}/members", headers=headers, json=members
            )

            assert response.status_code == 200, response.text

        return ApiGroup.model_validate(group)

    return create_group_helper


@pytest_asyncio.fixture
async def create_session_environment(sanic_client: SanicASGITestClient, admin_headers):
    async def create_session_environment_helper(name: str, **payload) -> dict[str, Any]:
        payload = payload.copy()
        payload.update({"name": name})
        payload["description"] = payload.get("description") or "A session environment."
        payload["container_image"] = payload.get("container_image") or "some_image:some_tag"
        payload["environment_image_source"] = payload.get("environment_image_source") or "image"

        _, res = await sanic_client.post("/api/data/environments", headers=admin_headers, json=payload)

        assert res.status_code == 201, res.text
        assert res.json is not None
        return res.json

    return create_session_environment_helper


@pytest_asyncio.fixture
async def create_session_launcher(sanic_client: SanicASGITestClient, user_headers):
    async def create_session_launcher_helper(name: str, project_id: str, **payload) -> dict[str, Any]:
        payload = payload.copy()
        payload.update({"name": name, "project_id": project_id})
        payload["description"] = payload.get("description") or "A session launcher."
        if "environment" not in payload:
            payload["environment"] = {
                "environment_kind": "CUSTOM",
                "name": "Test",
                "container_image": "some_image:some_tag",
                "environment_image_source": "image",
            }

        _, res = await sanic_client.post("/api/data/session_launchers", headers=user_headers, json=payload)

        assert res.status_code == 201, res.text
        assert res.json is not None
        return res.json

    return create_session_launcher_helper


@pytest.fixture
def finish_image_build(app_manager_instance: DependencyManager):
    async def finish_image_build_helper(build_id: str):
        async_session_maker = app_manager_instance.config.db.async_session_maker
        async with async_session_maker() as session, session.begin():
            stmt = select(session_schemas.BuildORM).where(session_schemas.BuildORM.id == build_id)
            build_orm = await session.scalar(stmt)
            assert build_orm is not None
            build_orm.status = session_models.BuildStatus.succeeded
            build_orm.completed_at = datetime.now(tz=UTC)
            build_orm.result_image = "some_built_image:latest"
            build_orm.result_repository_url = "https://github.com/some/repo.git"
            build_orm.result_repository_git_commit_sha = "some_git_commit_sha"
            environment = build_orm.environment
            environment.container_image = build_orm.result_image
            build_env = session_models.BUILD_ENVIRONMENT_CONFIGS["vscodium"]
            environment.default_url = build_env.default_url
            environment.strip_path_prefix = build_env.strip_path_prefix
            environment.port = build_env.port
            environment.uid = build_env.uid
            environment.gid = build_env.gid
            environment.working_directory = build_env.working_directory
            environment.mount_directory = build_env.mount_directory
            environment.command = build_env.command
            environment.args = build_env.args

    return finish_image_build_helper


@pytest_asyncio.fixture
async def create_data_connector(sanic_client: SanicASGITestClient, regular_user: UserInfo, user_headers):
    async def create_data_connector_helper(
        name: str, user: UserInfo | None = None, headers: dict[str, str] | None = None, **payload
    ) -> dict[str, Any]:
        user = user or regular_user
        headers = headers or user_headers
        dc_payload = {
            "name": name,
            "description": "A data connector",
            "visibility": "private",
            "namespace": user.namespace.path.serialize(),
            "storage": {
                "configuration": {
                    "type": "s3",
                    "provider": "AWS",
                    "region": "us-east-1",
                },
                "source_path": "bucket/my-folder",
                "target_path": "my/target",
            },
            "keywords": ["keyword 1", "keyword.2", "keyword-3", "KEYWORD_4"],
        }
        dc_payload.update(payload)

        _, response = await sanic_client.post("/api/data/data_connectors", headers=headers, json=dc_payload)

        assert response.status_code == 201, response.text
        return response.json

    return create_data_connector_helper


@pytest_asyncio.fixture
async def create_global_data_connector(
    sanic_client: SanicASGITestClient, user_headers: dict[str, str]
) -> Callable[[str], Coroutine[Any, Any, DataConnector]]:
    async def create_global_data_connector_helper(**storage: str) -> DataConnector:
        payload = {
            "storage": {
                "configuration": {"type": "s3", "provider": "AWS", "region": "us-east-1"},
                "source_path": "",
                "target_path": "",
            },
        }
        payload["storage"].update(storage)
        _, response = await sanic_client.post("/api/data/data_connectors/global", headers=user_headers, json=payload)
        assert response.status_code == 201, response.text

        return DataConnector.model_validate(response.json)

    return create_global_data_connector_helper


class CreateDataConnectorCall(Protocol):
    async def __call__(self, name: str, user: UserInfo | None = None, **payload) -> DataConnector: ...


@pytest_asyncio.fixture
async def create_data_connector_model(
    sanic_client: SanicASGITestClient, regular_user: UserInfo, admin_user: UserInfo
) -> CreateDataConnectorCall:
    async def create_dc_helper(name: str, user: UserInfo | None = None, **payload) -> DataConnector:
        user = user or regular_user
        headers = __make_headers(user, admin=user.id == admin_user.id)
        dc_payload = {
            "name": name,
            "visibility": "private",
            "namespace": user.namespace.path.serialize(),
            "storage": {
                "configuration": {
                    "type": "s3",
                    "provider": "AWS",
                    "region": "us-east-1",
                },
                "source_path": "bucket/my-folder",
                "target_path": "my/target",
            },
            "keywords": [],
        }
        dc_payload.update(payload)
        _, response = await sanic_client.post("/api/data/data_connectors", headers=headers, json=dc_payload)

        assert response.status_code == 201, response.text
        return DataConnector.model_validate(response.json)

    return create_dc_helper


@pytest_asyncio.fixture
def create_openbis_data_connector(sanic_client: SanicASGITestClient, regular_user: UserInfo, user_headers):
    async def create_openbis_data_connector_helper(
        name: str, session_token: str, user: UserInfo | None = None, headers: dict[str, str] | None = None, **payload
    ) -> Any:
        user = user or regular_user
        headers = headers or user_headers
        dc_payload = {
            "name": name,
            "description": "An openBIS data connector",
            "visibility": "private",
            "namespace": user.namespace.path.serialize(),
            "storage": {
                "configuration": {
                    "type": "openbis",
                    "host": "openbis-eln-lims.ethz.ch",  # Public openBIS demo instance.
                    "session_token": session_token,
                },
                "source_path": "/",
                "target_path": "my/target",
            },
            "keywords": ["keyword 1", "keyword.2", "keyword-3", "KEYWORD_4"],
        }
        dc_payload.update(payload)

        _, response = await sanic_client.post("/api/data/data_connectors", headers=headers, json=dc_payload)

        assert response.status_code == 201, response.text
        return response.json

    return create_openbis_data_connector_helper


@pytest_asyncio.fixture
async def create_data_connector_and_link_project(
    regular_user, user_headers, admin_user, admin_headers, create_data_connector, link_data_connector
):
    async def create_data_connector_and_link_project_helper(
        name: str, project_id: str, admin: bool = False, **payload
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        headers = admin_headers if admin else user_headers
        user = admin_user if admin else regular_user

        data_connector = await create_data_connector(name, user=user, headers=headers, **payload)
        data_connector_id = data_connector["id"]
        data_connector_link = await link_data_connector(project_id, data_connector_id, headers=headers)

        return data_connector, data_connector_link.model_dump()

    return create_data_connector_and_link_project_helper


@pytest.fixture
def link_data_connector(
    sanic_client: SanicASGITestClient, user_headers: dict[str, str]
) -> Callable[[str, str, dict[str, str] | None], Coroutine[Any, Any, DataConnectorToProjectLink]]:
    async def _link_data_connector(
        project_id: str, data_connector_id: str, headers: dict[str, str] | None = None
    ) -> DataConnectorToProjectLink:
        headers = headers or user_headers
        payload = {"project_id": project_id}
        _, response = await sanic_client.post(
            f"/api/data/data_connectors/{data_connector_id}/project_links", headers=headers, json=payload
        )
        assert response.status_code == 201, response.text

        return DataConnectorToProjectLink.model_validate(response.json)

    return _link_data_connector


@pytest_asyncio.fixture
async def create_session_secret_slot(sanic_client: SanicASGITestClient, user_headers: dict[str, str]):
    async def create_session_secret_slot_helper(
        filename: str, project_id: str, **payload: dict[str, Any]
    ) -> dict[str, Any]:
        payload = payload.copy()
        payload.update({"filename": filename, "project_id": project_id})
        payload["description"] = payload.get("description") or "A secret slot."

        _, res = await sanic_client.post("/api/data/session_secret_slots", headers=user_headers, json=payload)

        assert res.status_code == 201, res.text
        assert res.json is not None
        return res.json

    return create_session_secret_slot_helper


@pytest.fixture
def create_storage_flavor(sanic_client: SanicASGITestClient, admin_headers: dict[str, str]):
    """Fixture for creating a new storage flavor."""

    async def create_storage_flavor_helper(
        headers: dict[str, str] | None = None, **kwargs: dict[str, Any]
    ) -> dict[str, Any]:
        headers = headers if headers is not None else admin_headers
        payload = {
            "k8s_storage_class_name": "some-storage-class",
            "display_name": "A storage flavor",
            "min_size": 8,
            "admin_documentation": "Admin docs.",
            "documentation": "User docs.",
        }
        payload.update(kwargs.copy())
        _, res = await sanic_client.post("/api/data/storage_flavors", headers=headers, json=payload)
        assert res.status_code == 201, res.text
        return res.json

    return create_storage_flavor_helper


@pytest.fixture
def create_storage_quota(
    sanic_client: SanicASGITestClient, admin_headers: dict[str, str], create_resource_pool, create_storage_flavor
):
    """Fixture for creating a new storage quota."""

    async def create_storage_quota_helper(**kwargs: dict[str, Any]) -> dict[str, Any]:
        payload = {
            "total_size": 64,
            "max_size": 16,
        }
        payload.update(kwargs.copy())
        if payload.get("resource_pool_id") is None:
            rp = await create_resource_pool(admin=True, public=False)
            payload["resource_pool_id"] = rp["id"]
        if payload.get("storage_flavor_id") is None:
            sf = await create_storage_flavor()
            payload["storage_flavor_id"] = sf["id"]
        _, res = await sanic_client.post("/api/data/storage_quotas", headers=admin_headers, json=payload)
        assert res.status_code == 201, res.text
        return res.json

    return create_storage_quota_helper


@pytest.fixture
def create_project_storage(
    sanic_client: SanicASGITestClient,
    admin_headers: dict[str, str],
    user_headers: dict[str, str],
    regular_user: UserInfo,
    create_resource_pool,
    create_storage_quota,
    create_project,
):
    """Fixture for creating a new project storage."""

    async def create_project_storage_helper(
        headers: dict[str, str] | None = None, **kwargs: dict[str, Any]
    ) -> dict[str, Any]:
        payload = {"requested_size": 16, "mount_path": "store"}
        payload.update(kwargs.copy())
        if payload.get("project_id") is None:
            project = await create_project(sanic_client, name="Test Project")
            payload["project_id"] = project["id"]
        if payload.get("storage_quota_id") is None:
            rp = await create_resource_pool(admin=True, public=False)
            _, res = await sanic_client.post(
                f"/api/data/resource_pools/{rp['id']}/members",
                headers=admin_headers,
                json=[{"member_type": "user", "id": regular_user.id, "role": "viewer"}],
            )
            sq = await create_storage_quota(resource_pool_id=rp["id"])
            payload["storage_quota_id"] = sq["id"]
        headers = headers if headers is not None else user_headers
        _, res = await sanic_client.post("/api/data/storages", headers=headers, json=payload)
        assert res.status_code == 201, res.text
        return res.json

    return create_project_storage_helper


@pytest_asyncio.fixture
async def create_resource_pool(cluster, sanic_client, user_headers, admin_headers, valid_resource_pool_payload):
    async def create_resource_pool_helper(admin: bool = False, **payload) -> dict[str, Any]:
        headers = admin_headers if admin else user_headers
        valid_resource_pool_payload.update(payload)
        _, res = await sanic_client.post("/api/data/resource_pools", headers=headers, json=valid_resource_pool_payload)
        assert res.status_code == 201, res.text
        assert res.json is not None
        return res.json

    return create_resource_pool_helper


_valid_resource_pool_payload: dict[str, Any] = {
    "name": "test-name",
    "classes": [
        {
            "cpu": 1.0,
            "memory": 10,
            "gpu": 0,
            "name": "test-class-name",
            "max_storage": 100,
            "default_storage": 1,
            "default": True,
            "node_affinities": [],
            "tolerations": [],
        },
        {
            "cpu": 2.0,
            "memory": 20,
            "gpu": 0,
            "name": "test-class-name",
            "max_storage": 200,
            "default_storage": 2,
            "default": False,
            "node_affinities": [],
            "tolerations": [],
        },
    ],
    "quota": {"cpu": 100, "memory": 100, "gpu": 0},
    "default": False,
    "public": True,
    "idle_threshold": 86400,
    "hibernation_threshold": 99999,
    "hibernation_warning_period": 888,
}


@pytest_asyncio.fixture
async def valid_resource_pool_payload() -> dict[str, Any]:
    return deepcopy(_valid_resource_pool_payload)


@pytest_asyncio.fixture
async def valid_resource_class_payload() -> dict[str, Any]:
    return deepcopy(_valid_resource_pool_payload["classes"][0])


@pytest_asyncio.fixture
async def secrets_sanic_client(
    secrets_storage_app_manager: SecretsDependencyManager, users: list[UserInfo]
) -> AsyncGenerator[SanicASGITestClient, None]:
    app = Sanic(secrets_storage_app_manager.config.app_name)
    app = register_secrets_handlers(app, secrets_storage_app_manager)
    async with SanicReusableASGITestClient(app) as client:
        yield client


def __make_headers(user: UserInfo, admin: bool = False) -> dict[str, str]:
    access_token = json.dumps(
        {
            "is_admin": admin,
            "id": user.id,
            "name": f"{user.first_name} {user.last_name}",
            "first_name": user.first_name,
            "last_name": user.last_name,
            "email": user.email,
            "full_name": f"{user.first_name} {user.last_name}",
        }
    )
    return {"Authorization": f"Bearer {access_token}"}


@pytest.fixture(scope="session")
def amalthea_installation(cluster):
    setup_amalthea("amalthea", "amalthea-sessions", "0.22.0", cluster)


@pytest_asyncio.fixture
async def amalthea_session_k8s_watcher(cluster, amalthea_installation, app_manager_instance):
    app_manager = app_manager_instance
    default_kubeconfig = await from_kubeconfig_file(cluster.kubeconfig)
    clusters: dict[ClusterId, K8sClusterClient] = {}
    async for client in get_clusters(
        kube_conf_root_dir=app_manager.config.k8s_config_root,
        default_kubeconfig=default_kubeconfig,
        cluster_repo=app_manager.cluster_repo,
    ):
        clusters[client.get_cluster().id] = client

    # sleep to give amalthea a chance to create the CRDs, otherwise the watcher can error out
    await asyncio.sleep(1)
    watcher = K8sWatcher(
        handler=k8s_object_handler(app_manager.config.nb_config.k8s_db_cache, app_manager.metrics, app_manager.rp_repo),
        clusters=clusters,
        kinds=[AMALTHEA_SESSION_GVK],
        db_cache=app_manager.config.nb_config.k8s_db_cache,
    )
    asyncio.create_task(watcher.start())
    yield
    with contextlib.suppress(TimeoutError):
        await watcher.stop(timeout=timedelta(seconds=1))
