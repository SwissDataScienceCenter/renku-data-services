"""Notebooks service API."""

from dataclasses import dataclass

from sanic import Request, empty, json
from sanic.response import HTTPResponse, JSONResponse
from sanic_ext import validate

from renku_data_services import base_models
from renku_data_services.app_config import logging
from renku_data_services.app_config.config import SshProxyConfig
from renku_data_services.authn.renku import RenkuSelfTokenMint
from renku_data_services.authz.authz import Authz
from renku_data_services.base_api.auth import authenticate, authenticate_2
from renku_data_services.base_api.blueprint import BlueprintFactoryResponse, CustomBlueprint
from renku_data_services.base_api.misc import validate_query
from renku_data_services.base_models import AnonymousAPIUser, APIUser, AuthenticatedAPIUser
from renku_data_services.base_models.metrics import MetricsService
from renku_data_services.base_models.validation import validated_json
from renku_data_services.connected_services.models import ConnectionStatus
from renku_data_services.connected_services.oauth_http import OAuthHttpClientFactory
from renku_data_services.crc.db import ClusterRepository, ResourcePoolRepository
from renku_data_services.data_connectors.db import (
    DataConnectorRepository,
    DataConnectorSecretRepository,
)
from renku_data_services.errors import errors
from renku_data_services.notebooks import apispec
from renku_data_services.notebooks.api.classes.image import Image
from renku_data_services.notebooks.config import GitProviderHelperProto, NotebooksConfig
from renku_data_services.notebooks.constants import SSH_PROXY_ROLE
from renku_data_services.notebooks.core_sessions import (
    patch_session,
    refresh_session_deadline,
    start_session,
    validate_session_post_request,
)
from renku_data_services.notebooks.data_sources import DataSourceRepository
from renku_data_services.notebooks.image_check import ImageCheckRepository
from renku_data_services.notebooks.models import SessionType
from renku_data_services.notebooks.ssh_proxy import SSHSessionAuthorize
from renku_data_services.project.db import ProjectRepository, ProjectSessionSecretRepository
from renku_data_services.repositories.db import GitRepositoriesRepository
from renku_data_services.resource_usage.core import ResourceUsageService
from renku_data_services.resource_usage.db import ResourceRequestsRepo
from renku_data_services.session.config import BuildsConfig
from renku_data_services.session.db import SessionRepository
from renku_data_services.storage.db import ProjectStorageV2Repository
from renku_data_services.users.db import UserRepo

logger = logging.getLogger(__name__)


@dataclass(kw_only=True)
class NotebooksNewBP(CustomBlueprint):
    """Handlers for manipulating notebooks for the new Amalthea operator."""

    authenticator: base_models.Authenticator
    internal_gitlab_authenticator: base_models.Authenticator
    internal_token_mint: RenkuSelfTokenMint
    nb_config: NotebooksConfig
    cluster_repo: ClusterRepository
    data_connector_repo: DataConnectorRepository
    data_connector_secret_repo: DataConnectorSecretRepository
    git_provider_helper: GitProviderHelperProto
    oauth_client_factory: OAuthHttpClientFactory
    data_source_repo: DataSourceRepository
    image_check_repo: ImageCheckRepository
    project_repo: ProjectRepository
    project_session_secret_repo: ProjectSessionSecretRepository
    project_storage_v2_repo: ProjectStorageV2Repository
    rp_repo: ResourcePoolRepository
    session_repo: SessionRepository
    user_repo: UserRepo
    metrics: MetricsService
    git_repositories_repo: GitRepositoriesRepository
    builds_config: BuildsConfig
    resource_usage_service: ResourceUsageService
    resource_requests_repo: ResourceRequestsRepo
    authz: Authz
    ssh_proxy_config: SshProxyConfig
    ssh_authorize: SSHSessionAuthorize

    def start(self) -> BlueprintFactoryResponse:
        """Start a session with the new operator."""

        @authenticate_2(self.authenticator, self.internal_gitlab_authenticator)
        @validate(json=apispec.SessionPostRequest)
        async def _handler(
            request: Request,
            user: AuthenticatedAPIUser | AnonymousAPIUser,
            internal_gitlab_user: APIUser,
            body: apispec.SessionPostRequest,
        ) -> JSONResponse:
            launch_request = validate_session_post_request(body=body)
            session, created = await start_session(
                request=request,
                launch_request=launch_request,
                user=user,
                internal_gitlab_user=internal_gitlab_user,
                nb_config=self.nb_config,
                git_provider_helper=self.git_provider_helper,
                cluster_repo=self.cluster_repo,
                data_connector_secret_repo=self.data_connector_secret_repo,
                data_connector_repo=self.data_connector_repo,
                project_repo=self.project_repo,
                project_session_secret_repo=self.project_session_secret_repo,
                project_storage_v2_repo=self.project_storage_v2_repo,
                rp_repo=self.rp_repo,
                session_repo=self.session_repo,
                user_repo=self.user_repo,
                metrics=self.metrics,
                image_check_repo=self.image_check_repo,
                data_source_repo=self.data_source_repo,
                git_repositories_repo=self.git_repositories_repo,
                builds_config=self.builds_config,
                internal_token_mint=self.internal_token_mint,
                resource_usage_service=self.resource_usage_service,
                authz=self.authz,
                ssh_proxy_config=self.ssh_proxy_config,
            )
            status = 201 if created else 200
            return json(session.as_apispec(self.ssh_proxy_config).model_dump(exclude_none=True, mode="json"), status)

        return "/sessions", ["POST"], _handler

    def get_all(self) -> BlueprintFactoryResponse:
        """Get all sessions for a user."""

        @authenticate(self.authenticator)
        @validate_query(query=apispec.SessionsGetParametersQuery)
        async def _handler(
            _: Request, user: AuthenticatedAPIUser | AnonymousAPIUser, query: apispec.SessionsGetParametersQuery
        ) -> HTTPResponse:
            session_mode: SessionType | None = None
            match query.session_type:
                case apispec.SessionType.interactive:
                    session_mode = SessionType.interactive
                case apispec.SessionType.non_interactive:
                    session_mode = SessionType.non_interactive

            sessions = await self.nb_config.k8s_v2_client.list_sessions(user.id, session_mode)
            output: list[dict] = []
            for session in sessions:
                output.append(session.as_apispec(self.ssh_proxy_config).model_dump(exclude_none=True, mode="json"))
            return json(output)

        return "/sessions", ["GET"], _handler

    def get_one(self) -> BlueprintFactoryResponse:
        """Get a specific session for a user."""

        @authenticate(self.authenticator)
        async def _handler(_: Request, user: AuthenticatedAPIUser | AnonymousAPIUser, session_id: str) -> HTTPResponse:
            as_proxy = SSH_PROXY_ROLE in user.roles
            session = await self.nb_config.k8s_v2_client.get_session(session_id, None if as_proxy else user.id)
            if session is None or (as_proxy and not session.likely_ssh()):
                raise errors.MissingResourceError(
                    message=f"The session with ID {session_id} does not exist.", quiet=True
                )
            return json(session.as_apispec(self.ssh_proxy_config).model_dump(exclude_none=True, mode="json"))

        return "/sessions/<session_id>", ["GET"], _handler

    def delete(self) -> BlueprintFactoryResponse:
        """Fully delete a session with the new operator."""

        @authenticate(self.authenticator)
        async def _handler(_: Request, user: AuthenticatedAPIUser | AnonymousAPIUser, session_id: str) -> HTTPResponse:
            await self.nb_config.k8s_v2_client.delete_session(session_id, user.id)
            await self.metrics.session_stopped(user, metadata={"session_id": session_id})
            return empty()

        return "/sessions/<session_id>", ["DELETE"], _handler

    def patch(self) -> BlueprintFactoryResponse:
        """Patch a session."""

        @authenticate_2(self.authenticator, self.internal_gitlab_authenticator)
        @validate(json=apispec.SessionPatchRequest)
        async def _handler(
            request: Request,
            user: AuthenticatedAPIUser | AnonymousAPIUser,
            internal_gitlab_user: APIUser,
            session_id: str,
            body: apispec.SessionPatchRequest,
        ) -> HTTPResponse:
            if SSH_PROXY_ROLE in user.roles:
                # The role may only refresh the deadline, and only with "now": an explicit
                # timestamp would let it backdate the session into hibernation. The exact-body
                # comparison keeps any future SessionPatchRequest field fail-closed.
                if (
                    set(body.model_dump(exclude_none=True)) != {"lastInteraction"}
                    or body.lastInteraction != apispec.CurrentTime.now
                ):
                    raise errors.ForbiddenError(message="The ssh-proxy role may only refresh the session deadline.")
                new_session = await refresh_session_deadline(nb_config=self.nb_config, session_id=session_id, user=user)
                return json(new_session.as_apispec(self.ssh_proxy_config).model_dump(exclude_none=True, mode="json"))
            new_session = await patch_session(
                request=request,
                body=body,
                session_id=session_id,
                user=user,
                internal_gitlab_user=internal_gitlab_user,
                nb_config=self.nb_config,
                git_provider_helper=self.git_provider_helper,
                cluster_repo=self.cluster_repo,
                data_connector_secret_repo=self.data_connector_secret_repo,
                project_repo=self.project_repo,
                project_session_secret_repo=self.project_session_secret_repo,
                rp_repo=self.rp_repo,
                session_repo=self.session_repo,
                metrics=self.metrics,
                image_check_repo=self.image_check_repo,
                data_source_repo=self.data_source_repo,
                builds_config=self.builds_config,
                internal_token_mint=self.internal_token_mint,
                resource_usage_service=self.resource_usage_service,
                resource_requests_repo=self.resource_requests_repo,
                project_storage_v2_repo=self.project_storage_v2_repo,
                authz=self.authz,
                ssh_proxy_config=self.ssh_proxy_config,
            )
            return json(new_session.as_apispec(self.ssh_proxy_config).model_dump(exclude_none=True, mode="json"))

        return "/sessions/<session_id>", ["PATCH"], _handler

    def logs(self) -> BlueprintFactoryResponse:
        """Get logs from the session."""

        @authenticate(self.authenticator)
        @validate(query=apispec.SessionsSessionIdLogsGetParametersQuery)
        async def _handler(
            _: Request,
            user: AuthenticatedAPIUser | AnonymousAPIUser,
            session_id: str,
            query: apispec.SessionsSessionIdLogsGetParametersQuery,
        ) -> HTTPResponse:
            logs = await self.nb_config.k8s_v2_client.get_session_logs(session_id, user.id, query.max_lines)
            return json(apispec.SessionLogsResponse.model_validate(logs).model_dump(exclude_none=True))

        return "/sessions/<session_id>/logs", ["GET"], _handler

    def check_docker_image(self) -> BlueprintFactoryResponse:
        """Return the availability of the docker image."""

        @authenticate(self.authenticator)
        @validate(query=apispec.SessionsImagesGetParametersQuery)
        async def _check_docker_image(
            request: Request,
            user: AnonymousAPIUser | AuthenticatedAPIUser,
            query: apispec.SessionsImagesGetParametersQuery,
        ) -> JSONResponse:
            image = Image.from_path(query.image_url)
            result = await self.image_check_repo.check_image(
                user=user,
                image_src=image,
            )
            logger.info(f"Checked image {query.image_url}: {result}")

            conn = None
            if result.connection:
                match result.connection.status:
                    case ConnectionStatus.connected:
                        if result.error is not None:
                            status = apispec.ImageConnectionStatus.invalid_credentials
                        else:
                            status = apispec.ImageConnectionStatus.connected

                    case ConnectionStatus.pending:
                        status = apispec.ImageConnectionStatus.pending

                conn = apispec.ImageConnection(
                    id=str(result.connection.id), provider_id=result.connection.provider_id, status=status
                )

            provider: apispec.ImageProvider | None = None
            if result.client:
                provider = apispec.ImageProvider(
                    id=result.client.id, name=result.client.display_name, url=result.client.url
                )

            platforms = None
            if result.platforms:
                platforms = [apispec.ImagePlatform.model_validate(p) for p in result.platforms]

            resp = apispec.ImageCheckResponse(
                accessible=result.accessible,
                platforms=platforms,
                connection=conn,
                provider=provider,
            )

            return json(resp.model_dump(exclude_none=True, mode="json"))

        return "/sessions/images", ["GET"], _check_docker_image

    def authorize(self) -> BlueprintFactoryResponse:
        """Authorize a session name."""

        @authenticate(self.authenticator)
        @validate(json=apispec.SessionAuthorizeRequest)
        async def _authorize(
            _: Request, user: base_models.APIUser, body: apispec.SessionAuthorizeRequest, session_id: str
        ) -> JSONResponse:
            if SSH_PROXY_ROLE not in user.roles:
                logger.debug(f"No {SSH_PROXY_ROLE} in user roles: {user.roles}")
                raise errors.ForbiddenError()

            session_data = await self.ssh_authorize.authorize_session_or_remote_cluster_access(
                body.public_key, session_id
            )
            result = apispec.SessionAuthorizeResponse(
                target_host=session_data.target_host,
                target_port=session_data.target_port,
                target_user=session_data.target_user,
                host_key_pub=session_data.host_key_pub,
                auth_key_priv=session_data.auth_key_priv,
            )
            return validated_json(apispec.SessionAuthorizeResponse, result)

        return "/sessions/<session_id>/authorize", ["POST"], _authorize
