"""Dependency management for data api."""

from __future__ import annotations

import functools
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, cast

from yaml import safe_load

import renku_data_services.base_models as base_models
import renku_data_services.capacity_reservation
import renku_data_services.connected_services
import renku_data_services.crc
import renku_data_services.data_connectors
import renku_data_services.notifications
import renku_data_services.platform
import renku_data_services.project.v1
import renku_data_services.renku_apps
import renku_data_services.repositories
import renku_data_services.search
import renku_data_services.storage
import renku_data_services.users
from renku_data_services.authn.api.core import ScopeVerifier
from renku_data_services.authn.dummy import DummyAuthenticator, DummyUserStore
from renku_data_services.authn.gitlab import EmptyGitlabAuthenticator, GitlabAuthenticator
from renku_data_services.authn.keycloak import KcUserStore, KeycloakAuthenticator
from renku_data_services.authn.renku import RenkuSelfAuthenticator, RenkuSelfTokenMint
from renku_data_services.authz.authz import Authz
from renku_data_services.capacity_reservation.db import CapacityReservationRepository, OccurrenceRepository
from renku_data_services.connected_services.db import ConnectedServicesRepository
from renku_data_services.connected_services.oauth_http import DefaultOAuthHttpClientFactory, OAuthHttpClientFactory
from renku_data_services.crc import models as crc_models
from renku_data_services.crc.constants import DEFAULT_RUNTIME_PLATFORM
from renku_data_services.crc.db import (
    ClusterConfigFinder,
    ClusterRepository,
    MemberRepository,
    QuotaRepository,
    ResourceFlavorRepository,
    ResourcePoolRepository,
    StorageFlavorRepository,
    StorageQuotaRepository,
)
from renku_data_services.crc.remote_cluster import RemoteClusterSshSetup
from renku_data_services.data_api.config import Config
from renku_data_services.data_connectors.db import (
    DataConnectorRepository,
    DataConnectorSecretRepository,
)
from renku_data_services.data_connectors.deposits.envidat import EnvidatClient
from renku_data_services.data_connectors.deposits.scicat import ScicatAPIClient
from renku_data_services.data_connectors.deposits.zenodo import ZenodoAPIClient
from renku_data_services.git.gitlab import DummyGitlabAPI, EmptyGitlabAPI, GitlabAPI
from renku_data_services.k8s.client_interfaces import K8sClient
from renku_data_services.k8s.clients import (
    DepositUploadJobClient,
    K8sClusterClientsPool,
    K8sPriorityClassClient,
    K8sResourceQuotaClient,
    K8sSecretClient,
)
from renku_data_services.k8s.config import KubeConfigEnv
from renku_data_services.k8s.db import K8sDbCache
from renku_data_services.message_queue.db import ReprovisioningRepository
from renku_data_services.metrics.core import StagingMetricsService
from renku_data_services.metrics.db import MetricsRepository
from renku_data_services.namespace.db import GroupRepository
from renku_data_services.notebooks.api.classes.data_service import DummyGitProviderHelper, GitProviderHelper
from renku_data_services.notebooks.config import GitProviderHelperProto, get_clusters
from renku_data_services.notebooks.constants import AMALTHEA_SESSION_GVK, JUPYTER_SESSION_GVK
from renku_data_services.notebooks.data_sources import DataSourceRepository
from renku_data_services.notebooks.image_check import ImageCheckRepository
from renku_data_services.notebooks.ssh_proxy import SSHSessionAuthorize
from renku_data_services.notifications.db import NotificationsRepository
from renku_data_services.persisted_logs.db import (
    AmaltheaSessionPersistedLogsReadRepository,
    ImageBuildPersistedLogsReadRepository,
)
from renku_data_services.platform.db import PlatformRepository, UrlRedirectRepository
from renku_data_services.project.db import (
    ProjectMemberRepository,
    ProjectMigrationRepository,
    ProjectRepository,
    ProjectSessionSecretRepository,
)
from renku_data_services.renku_apps.k8s_client import KNATIVE_SERVICE_GVK, RenkuAppsK8sClient
from renku_data_services.renku_apps.repository import RenkuAppsRepository
from renku_data_services.repositories.db import GitRepositoriesRepository
from renku_data_services.resource_usage.core import ResourceUsageService
from renku_data_services.resource_usage.db import ResourceRequestsRepo
from renku_data_services.search import query_manual
from renku_data_services.search.db import SearchUpdatesRepo
from renku_data_services.search.reprovision import SearchReprovision
from renku_data_services.secrets.db import LowLevelUserSecretsRepo, UserSecretsRepo
from renku_data_services.session.constants import BUILD_RUN_GVK, TASK_RUN_GVK
from renku_data_services.session.db import SessionRepository
from renku_data_services.session.k8s_client import ShipwrightClient
from renku_data_services.storage.db import ProjectStorageV2Repository
from renku_data_services.storage.rclone import RCloneValidator
from renku_data_services.users.db import SSHKeyRepository, UserPreferencesRepository
from renku_data_services.users.db import UserRepo as KcUserRepo
from renku_data_services.users.dummy_kc_api import DummyKeycloakAPI
from renku_data_services.users.kc_api import IKeycloakAPI, KeycloakAPI
from renku_data_services.users.models import UnsavedUserInfo
from renku_data_services.utils.core import merge_api_specs

default_resource_pool = crc_models.UnsavedResourcePool(
    name="default",
    classes=[
        crc_models.UnsavedResourceClass(
            name="small",
            cpu=0.5,
            memory=1,
            max_storage=20,
            gpu=0,
            default=True,
        ),
        crc_models.UnsavedResourceClass(
            name="medium",
            cpu=0.75,
            memory=1,
            max_storage=20,
            gpu=0,
            default=False,
        ),
        crc_models.UnsavedResourceClass(
            name="large",
            cpu=1.0,
            memory=2,
            max_storage=20,
            gpu=0,
            default=False,
        ),
    ],
    quota=None,
    public=True,
    default=True,
    platform=DEFAULT_RUNTIME_PLATFORM,
)


@dataclass
class DependencyManager:
    """Configuration for the Data service."""

    config: Config

    k8s_client: K8sClient
    user_store: base_models.UserStore
    authenticator: base_models.Authenticator
    gitlab_authenticator: base_models.Authenticator
    internal_authenticator: RenkuSelfAuthenticator
    quota_repo: QuotaRepository
    gitlab_client: base_models.GitlabAPIProtocol
    kc_api: IKeycloakAPI
    authz: Authz
    member_repo: MemberRepository
    rp_repo: ResourcePoolRepository
    resource_flavor_repo: ResourceFlavorRepository
    project_repo: ProjectRepository
    project_migration_repo: ProjectMigrationRepository
    group_repo: GroupRepository
    reprovisioning_repo: ReprovisioningRepository
    search_updates_repo: SearchUpdatesRepo
    search_reprovisioning: SearchReprovision
    session_repo: SessionRepository
    apps_k8s_client: RenkuAppsK8sClient | None
    apps_repo: RenkuAppsRepository | None
    user_preferences_repo: UserPreferencesRepository
    ssh_key_repo: SSHKeyRepository
    ssh_authorize: SSHSessionAuthorize
    kc_user_repo: KcUserRepo
    low_level_user_secrets_repo: LowLevelUserSecretsRepo
    user_secrets_repo: UserSecretsRepo
    project_member_repo: ProjectMemberRepository
    project_session_secret_repo: ProjectSessionSecretRepository
    connected_services_repo: ConnectedServicesRepository
    git_repositories_repo: GitRepositoriesRepository
    platform_repo: PlatformRepository
    data_connector_repo: DataConnectorRepository
    data_connector_secret_repo: DataConnectorSecretRepository
    cluster_repo: ClusterRepository
    remote_cluster_setup: RemoteClusterSshSetup
    data_source_repo: DataSourceRepository
    image_check_repo: ImageCheckRepository
    metrics_repo: MetricsRepository
    metrics: StagingMetricsService
    shipwright_client: ShipwrightClient | None
    url_redirect_repo: UrlRedirectRepository
    git_provider_helper: GitProviderHelperProto
    notifications_repo: NotificationsRepository
    oauth_http_client_factory: OAuthHttpClientFactory
    capacity_reservation_repo: CapacityReservationRepository
    occurrence_repo: OccurrenceRepository
    resource_requests_repo: ResourceRequestsRepo
    resource_usage_service: ResourceUsageService
    session_logs_repo: AmaltheaSessionPersistedLogsReadRepository
    build_logs_repo: ImageBuildPersistedLogsReadRepository
    zenodo_client: ZenodoAPIClient
    envidat_client: EnvidatClient
    scicat_client: ScicatAPIClient
    job_client: DepositUploadJobClient
    secret_client: K8sSecretClient
    internal_token_mint: RenkuSelfTokenMint
    internal_scope_verifier: ScopeVerifier
    storage_flavor_repo: StorageFlavorRepository
    storage_quota_repo: StorageQuotaRepository
    project_storage_v2_repo: ProjectStorageV2Repository

    spec: dict[str, Any] = field(init=False, repr=False, default_factory=dict)
    spec_v1: dict[str, Any] = field(init=False, repr=False, default_factory=dict)
    app_name: str = "renku_data_services"
    default_resource_pool_file: str | None = None
    default_resource_pool: crc_models.UnsavedResourcePool = default_resource_pool

    @staticmethod
    @functools.cache
    def load_apispec() -> dict[str, Any]:
        """Load apispec with caching.

        Note: loading these files takes quite some time and is repeated for each test. Having
        them cached in this method reduces that time significantly.
        """
        files = [
            renku_data_services.crc.__file__,
            renku_data_services.storage.__file__,
            renku_data_services.users.__file__,
            renku_data_services.project.__file__,
            renku_data_services.namespace.__file__,
            renku_data_services.session.__file__,
            renku_data_services.renku_apps.__file__,
            renku_data_services.connected_services.__file__,
            renku_data_services.repositories.__file__,
            renku_data_services.notebooks.__file__,
            renku_data_services.platform.__file__,
            renku_data_services.data_connectors.__file__,
            renku_data_services.search.__file__,
            renku_data_services.notifications.__file__,
            renku_data_services.capacity_reservation.__file__,
            renku_data_services.resource_usage.__file__,
            renku_data_services.persisted_logs.__file__,
            renku_data_services.authn.api.__file__,
        ]

        api_specs = []

        # NOTE: Read spec files required for Swagger
        for file in files:
            spec_file = Path(file).resolve().parent / "api.spec.yaml"
            with open(spec_file) as f:
                yaml_content = safe_load(f)
                if file == renku_data_services.search.__file__:
                    qm = query_manual.safe_manual_to_str()
                    yaml_content["paths"]["/search/query"]["get"]["description"] = qm

                api_specs.append(yaml_content)

        merged_spec = merge_api_specs(*api_specs)
        # NOTE: The merged spec is for the `latest` version. Other versions (`v1`, `v2`, ...) have their own spec files
        merged_spec["info"]["version"] = "latest"
        return merged_spec

    @staticmethod
    @functools.cache
    def load_apispec_v1() -> dict[str, Any]:
        """Load v1 apispec with caching."""
        # TODO: Change this to load all v1 spec files from all blueprints
        # TODO: Make this more general to load all versions of the API spec files
        spec_file = Path(renku_data_services.project.v1.__file__).resolve().parent / "api.spec.yaml"
        with open(spec_file) as f:
            return cast(dict[str, Any], safe_load(f))

    def __post_init__(self) -> None:
        self.spec = self.load_apispec()
        self.spec_v1 = self.load_apispec_v1()

    @classmethod
    def from_env(cls) -> DependencyManager:
        """Create a config from environment variables."""

        user_store: base_models.UserStore
        authenticator: base_models.Authenticator
        gitlab_authenticator: base_models.Authenticator
        gitlab_client: base_models.GitlabAPIProtocol
        shipwright_client: ShipwrightClient | None = None

        config = Config.from_env()
        kc_api: IKeycloakAPI

        oauth_http_client_factory = DefaultOAuthHttpClientFactory(
            config.secrets.encryption_key, config.db.async_session_maker
        )

        metrics_repo = MetricsRepository(session_maker=config.db.async_session_maker)
        metrics = StagingMetricsService(enabled=config.posthog.enabled, metrics_repo=metrics_repo)
        search_updates_repo = SearchUpdatesRepo(session_maker=config.db.async_session_maker)
        authz = Authz(config.authz_config)
        group_repo = GroupRepository(
            session_maker=config.db.async_session_maker,
            group_authz=authz,
            search_updates_repo=search_updates_repo,
        )
        kc_user_repo = KcUserRepo(
            session_maker=config.db.async_session_maker,
            group_repo=group_repo,
            search_updates_repo=search_updates_repo,
            encryption_key=config.secrets.encryption_key,
            metrics=metrics,
            authz=authz,
        )

        storage_flavor_repo = StorageFlavorRepository()
        storage_quota_repo = StorageQuotaRepository(
            storage_flavor_repo=storage_flavor_repo,
            authz=authz,
        )
        project_storage_v2_repo = ProjectStorageV2Repository(
            session_maker=config.db.async_session_maker,
            storage_quota_repo=storage_quota_repo,
            authz=authz,
        )

        project_repo = ProjectRepository(
            session_maker=config.db.async_session_maker,
            authz=authz,
            group_repo=group_repo,
            search_updates_repo=search_updates_repo,
            project_storage_v2_repo=project_storage_v2_repo,
        )

        k8s_db_cache = K8sDbCache(config.db.async_session_maker)
        default_kubeconfig = KubeConfigEnv()
        cluster_config_finder = ClusterConfigFinder(config.db.async_session_maker)
        kinds_to_cache = [AMALTHEA_SESSION_GVK, JUPYTER_SESSION_GVK, BUILD_RUN_GVK, TASK_RUN_GVK]
        if config.apps.enabled:
            kinds_to_cache.append(KNATIVE_SERVICE_GVK)
        client = K8sClusterClientsPool(
            lambda: get_clusters(
                kube_conf_root_dir=config.k8s_config_root,
                default_kubeconfig=default_kubeconfig,
                cluster_repo=cluster_config_finder,
                cache=k8s_db_cache,
                kinds_to_cache=kinds_to_cache,
            ),
        )
        remote_ssh_setup = RemoteClusterSshSetup(client, default_kubeconfig.get_namespace() or "default")
        cluster_repo = ClusterRepository(config.db.async_session_maker, remote_ssh_setup)

        quota_repo = QuotaRepository(K8sResourceQuotaClient(client), K8sPriorityClassClient(client))
        member_repo = MemberRepository(
            session_maker=config.db.async_session_maker,
            quotas_repo=quota_repo,
            user_repo=kc_user_repo,
            group_repo=group_repo,
            project_repo=project_repo,
            authz=authz,
        )
        connected_services_repo = ConnectedServicesRepository(
            session_maker=config.db.async_session_maker,
            encryption_key=config.secrets.encryption_key,
            oauth_client_factory=oauth_http_client_factory,
            member_repo=member_repo,
        )
        job_client = DepositUploadJobClient(client)
        secret_client = K8sSecretClient(client)

        if config.dummy_stores:
            authenticator = DummyAuthenticator()
            gitlab_authenticator = DummyAuthenticator()
            user_always_exists = os.environ.get("DUMMY_USERSTORE_USER_ALWAYS_EXISTS", "true").lower() == "true"
            user_store = DummyUserStore(user_always_exists=user_always_exists)
            gitlab_client = DummyGitlabAPI()
            dummy_users = [
                UnsavedUserInfo(id="user1", first_name="user1", last_name="doe", email="user1@doe.com"),
                UnsavedUserInfo(id="user2", first_name="user2", last_name="doe", email="user2@doe.com"),
            ]
            kc_api = DummyKeycloakAPI(users=[i.to_keycloak_dict() for i in dummy_users])
            git_provider_helper: GitProviderHelperProto = DummyGitProviderHelper()
        else:
            git_provider_helper = GitProviderHelper.create(connected_services_repo, config.enable_internal_gitlab)
            assert config.keycloak is not None

            authenticator = KeycloakAuthenticator.new(config.keycloak)
            if config.enable_internal_gitlab:
                assert config.gitlab_url
                gitlab_authenticator = GitlabAuthenticator(gitlab_url=config.gitlab_url)
                gitlab_client = GitlabAPI(gitlab_url=config.gitlab_url)
            else:
                gitlab_authenticator = EmptyGitlabAuthenticator()
                gitlab_client = EmptyGitlabAPI()
            user_store = KcUserStore(keycloak_url=config.keycloak.url, realm=config.keycloak.realm)
            kc_api = KeycloakAPI(
                keycloak_url=config.keycloak.url,
                client_id=config.keycloak.client_id,
                client_secret=config.keycloak.client_secret,
                realm=config.keycloak.realm,
            )
            if config.builds.enabled:
                k8s_db_cache = K8sDbCache(config.db.async_session_maker)
                shipwright_client = ShipwrightClient(
                    client=K8sClusterClientsPool(
                        lambda: get_clusters(
                            kube_conf_root_dir=config.k8s_config_root,
                            default_kubeconfig=default_kubeconfig,
                            cluster_repo=cluster_config_finder,
                            cache=k8s_db_cache,
                            kinds_to_cache=kinds_to_cache,
                        ),
                    ),
                    namespace=config.k8s_namespace,
                )

        internal_authenticator = RenkuSelfAuthenticator.from_config(config=config.internal_authn_config)
        internal_token_mint = RenkuSelfTokenMint.from_config(config=config.internal_authn_config)
        internal_scope_verifier = ScopeVerifier(
            deposit_config=config.deposit_config,
            notebook_k8s_client=config.nb_config.k8s_v2_client,
            job_client=job_client,
        )
        resource_requests_repo = ResourceRequestsRepo(
            session_maker=config.db.async_session_maker,
        )
        resource_usage_service = ResourceUsageService(repo=resource_requests_repo)
        rp_repo = ResourcePoolRepository(
            session_maker=config.db.async_session_maker,
            quotas_repo=quota_repo,
            authz=authz,
            resource_usage_service=resource_usage_service,
            resource_requests_repo=resource_requests_repo,
            member_repo=member_repo,
            cluster_repository=cluster_repo,
        )
        resource_flavor_repo = ResourceFlavorRepository(
            session_maker=config.db.async_session_maker, quotas_repo=quota_repo
        )
        reprovisioning_repo = ReprovisioningRepository(session_maker=config.db.async_session_maker)

        git_repositories_repo = GitRepositoriesRepository(
            session_maker=config.db.async_session_maker,
            oauth_client_factory=oauth_http_client_factory,
            internal_gitlab_url=config.gitlab_url,
            enable_internal_gitlab=config.enable_internal_gitlab,
        )
        project_session_secret_repo = ProjectSessionSecretRepository(
            session_maker=config.db.async_session_maker,
            authz=authz,
            user_repo=kc_user_repo,
            secret_service_public_key=config.secrets.public_key,
        )
        session_repo = SessionRepository(
            session_maker=config.db.async_session_maker,
            project_authz=authz,
            resource_pools=rp_repo,
            shipwright_client=shipwright_client,
            builds_config=config.builds,
            git_repositories_repo=git_repositories_repo,
        )
        project_migration_repo = ProjectMigrationRepository(
            session_maker=config.db.async_session_maker,
            authz=authz,
            project_repo=project_repo,
            session_repo=session_repo,
        )
        project_member_repo = ProjectMemberRepository(
            session_maker=config.db.async_session_maker,
            authz=authz,
        )
        user_preferences_repo = UserPreferencesRepository(
            session_maker=config.db.async_session_maker,
            user_preferences_config=config.user_preferences,
        )
        ssh_key_repo = SSHKeyRepository(session_maker=config.db.async_session_maker)
        ssh_authorize = SSHSessionAuthorize(ssh_key_repo, client, cluster_repo)
        low_level_user_secrets_repo = LowLevelUserSecretsRepo(
            session_maker=config.db.async_session_maker,
        )
        user_secrets_repo = UserSecretsRepo(
            session_maker=config.db.async_session_maker,
            low_level_repo=low_level_user_secrets_repo,
            user_repo=kc_user_repo,
            secret_service_public_key=config.secrets.public_key,
        )
        platform_repo = PlatformRepository(
            session_maker=config.db.async_session_maker,
        )
        url_redirect_repo = UrlRedirectRepository(session_maker=config.db.async_session_maker, authz=authz)
        data_connector_repo = DataConnectorRepository(
            session_maker=config.db.async_session_maker,
            authz=authz,
            project_repo=project_repo,
            group_repo=group_repo,
            search_updates_repo=search_updates_repo,
        )
        data_connector_secret_repo = DataConnectorSecretRepository(
            session_maker=config.db.async_session_maker,
            data_connector_repo=data_connector_repo,
            user_repo=kc_user_repo,
            secret_service_public_key=config.secrets.public_key,
            authz=authz,
        )
        data_source_repo = DataSourceRepository(
            user_repo=kc_user_repo,
            connected_services_repo=connected_services_repo,
            oauth_client_factory=oauth_http_client_factory,
            internal_token_mint=internal_token_mint,
        )
        apps_k8s_client: RenkuAppsK8sClient | None = None
        apps_repo: RenkuAppsRepository | None = None
        if config.apps.enabled:
            validator = RCloneValidator()
            apps_k8s_client = RenkuAppsK8sClient(
                client=client,
                cluster_repo=cluster_repo,
                storage_class=config.nb_config.cloud_storage.storage_class,
                default_affinity=config.nb_config.sessions.affinity_model,
                default_tolerations=config.nb_config.sessions.tolerations_model,
            )
            apps_repo = RenkuAppsRepository(
                authz=authz,
                session_repo=session_repo,
                rp_repo=rp_repo,
                project_repo=project_repo,
                k8s_client=apps_k8s_client,
                dc_secret_repo=data_connector_secret_repo,
                validator=validator,
            )
            project_repo.apps_cleanup = apps_repo
            session_repo.apps_cleanup = apps_repo
        image_check_repo = ImageCheckRepository(
            nb_config=config.nb_config,
            builds_config=config.builds,
            git_repositories_repo=git_repositories_repo,
            session_repo=session_repo,
            connected_services_repo=connected_services_repo,
            oauth_client_factory=oauth_http_client_factory,
        )
        search_reprovisioning = SearchReprovision(
            search_updates_repo=search_updates_repo,
            reprovisioning_repo=reprovisioning_repo,
            solr_config=config.solr,
            user_repo=kc_user_repo,
            group_repo=group_repo,
            project_repo=project_repo,
            data_connector_repo=data_connector_repo,
        )
        notifications_repo = NotificationsRepository(
            session_maker=config.db.async_session_maker,
            alertmanager_webhook_role=config.alertmanager_webhook_role,
        )
        capacity_reservation_repo = CapacityReservationRepository(
            session_maker=config.db.async_session_maker,
            cluster_repo=cluster_repo,
        )
        occurrence_repo = OccurrenceRepository(
            session_maker=config.db.async_session_maker,
        )
        session_logs_repo = AmaltheaSessionPersistedLogsReadRepository(authz=authz)
        build_logs_repo = ImageBuildPersistedLogsReadRepository(
            authz=authz,
            builds_config=config.builds,
            git_repositories_repo=git_repositories_repo,
        )
        return cls(
            config,
            k8s_client=client,
            authenticator=authenticator,
            gitlab_authenticator=gitlab_authenticator,
            internal_authenticator=internal_authenticator,
            gitlab_client=gitlab_client,
            user_store=user_store,
            quota_repo=quota_repo,
            kc_api=kc_api,
            member_repo=member_repo,
            rp_repo=rp_repo,
            resource_flavor_repo=resource_flavor_repo,
            reprovisioning_repo=reprovisioning_repo,
            search_updates_repo=search_updates_repo,
            search_reprovisioning=search_reprovisioning,
            project_repo=project_repo,
            project_migration_repo=project_migration_repo,
            project_member_repo=project_member_repo,
            project_session_secret_repo=project_session_secret_repo,
            group_repo=group_repo,
            session_repo=session_repo,
            apps_k8s_client=apps_k8s_client,
            apps_repo=apps_repo,
            user_preferences_repo=user_preferences_repo,
            ssh_key_repo=ssh_key_repo,
            ssh_authorize=ssh_authorize,
            kc_user_repo=kc_user_repo,
            user_secrets_repo=user_secrets_repo,
            connected_services_repo=connected_services_repo,
            git_repositories_repo=git_repositories_repo,
            platform_repo=platform_repo,
            data_connector_repo=data_connector_repo,
            data_connector_secret_repo=data_connector_secret_repo,
            remote_cluster_setup=remote_ssh_setup,
            cluster_repo=cluster_repo,
            data_source_repo=data_source_repo,
            image_check_repo=image_check_repo,
            metrics_repo=metrics_repo,
            metrics=metrics,
            shipwright_client=shipwright_client,
            authz=authz,
            low_level_user_secrets_repo=low_level_user_secrets_repo,
            url_redirect_repo=url_redirect_repo,
            git_provider_helper=git_provider_helper,
            notifications_repo=notifications_repo,
            oauth_http_client_factory=oauth_http_client_factory,
            capacity_reservation_repo=capacity_reservation_repo,
            occurrence_repo=occurrence_repo,
            resource_requests_repo=resource_requests_repo,
            resource_usage_service=resource_usage_service,
            session_logs_repo=session_logs_repo,
            build_logs_repo=build_logs_repo,
            zenodo_client=ZenodoAPIClient(),
            envidat_client=EnvidatClient(),
            scicat_client=ScicatAPIClient(config.deposit_config.scicat.api_url),
            job_client=job_client,
            secret_client=secret_client,
            internal_token_mint=internal_token_mint,
            internal_scope_verifier=internal_scope_verifier,
            storage_flavor_repo=storage_flavor_repo,
            storage_quota_repo=storage_quota_repo,
            project_storage_v2_repo=project_storage_v2_repo,
        )
