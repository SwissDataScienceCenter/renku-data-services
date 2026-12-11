"""Dependency management for data tasks."""

from dataclasses import dataclass

from renku_data_services.app_config import logging
from renku_data_services.authz.authz import Authz
from renku_data_services.capacity_reservation.db import CapacityReservationRepository, OccurrenceRepository
from renku_data_services.capacity_reservation.k8s_client import CapacityReservationK8sClient
from renku_data_services.capacity_reservation.tasks import CapacityReservationTasks
from renku_data_services.crc.db import (
    ClusterConfigFinder,
    ClusterRepository,
    QuotaRepository,
    ResourcePoolQueryRepository,
    StorageFlavorRepository,
    StorageQuotaRepository,
)
from renku_data_services.crc.remote_cluster import RemoteClusterSshSetup
from renku_data_services.data_tasks.config import Config
from renku_data_services.k8s.clients import (
    DummyPriorityClassClient,
    DummyResourceQuotaClient,
    K8sClusterClientsPool,
    K8sPriorityClassClient,
    K8sResourceQuotaClient,
)
from renku_data_services.k8s.config import KubeConfigEnv, get_clusters
from renku_data_services.k8s.db import K8sDbCache
from renku_data_services.metrics.core import StagingMetricsService
from renku_data_services.metrics.db import MetricsRepository
from renku_data_services.namespace.db import GroupRepository
from renku_data_services.notebooks.constants import AMALTHEA_SESSION_GVK
from renku_data_services.notifications.db import NotificationsRepository
from renku_data_services.persisted_logs.collector import PersistedLogsCollector
from renku_data_services.project.db import ProjectRepository
from renku_data_services.resource_usage.core import (
    DefaultResourcesRequestRecorder,
    NoopResourcesRequestRecorder,
    ResourceRequestsFetch,
    ResourcesRequestRecorder,
    ResourceUsageService,
)
from renku_data_services.resource_usage.db import ResourceRequestsRepo
from renku_data_services.search.db import SearchUpdatesRepo
from renku_data_services.session.db import SessionRepository
from renku_data_services.session.tasks import SessionTasks
from renku_data_services.storage.db import ProjectStorageV2Repository
from renku_data_services.storage.storage_sync import ProjectStorageK8sClient, ProjectStorageSyncHanlder
from renku_data_services.users.db import UserRepo, UsersSync
from renku_data_services.users.dummy_kc_api import DummyKeycloakAPI
from renku_data_services.users.kc_api import IKeycloakAPI, KeycloakAPI
from renku_data_services.users.models import UnsavedUserInfo

logger = logging.getLogger(__file__)


@dataclass
class DependencyManager:
    """Configuration for the Data service."""

    config: Config
    search_updates_repo: SearchUpdatesRepo
    metrics_repo: MetricsRepository
    group_repo: GroupRepository
    project_repo: ProjectRepository
    authz: Authz
    syncer: UsersSync
    kc_api: IKeycloakAPI
    session_tasks: SessionTasks
    capacity_reservation_tasks: CapacityReservationTasks
    resource_requests_recorder: ResourcesRequestRecorder
    k8s_client: K8sClusterClientsPool
    notifications_repo: NotificationsRepository
    resource_usage_service: ResourceUsageService
    resource_requests_repo: ResourceRequestsRepo
    persisted_logs_collector: PersistedLogsCollector
    quota_repo: QuotaRepository
    resource_pool_query_repo: ResourcePoolQueryRepository
    project_storage_sync_hanlder: ProjectStorageSyncHanlder

    @classmethod
    def from_env(cls, cfg: Config | None = None) -> "DependencyManager":
        """Create a config from environment variables."""
        if cfg is None:
            cfg = Config.from_env()
        search_updates_repo = SearchUpdatesRepo(cfg.db.async_session_maker)
        metrics_repo = MetricsRepository(cfg.db.async_session_maker)
        metrics = StagingMetricsService(enabled=cfg.posthog.enabled, metrics_repo=metrics_repo)
        authz = Authz(cfg.authz)
        group_repo = GroupRepository(
            cfg.db.async_session_maker,
            group_authz=authz,
            search_updates_repo=search_updates_repo,
        )

        user_repo = UserRepo(
            session_maker=cfg.db.async_session_maker,
            group_repo=group_repo,
            search_updates_repo=search_updates_repo,
            encryption_key=None,
            metrics=metrics,
            authz=authz,
        )
        session_environment_repo = SessionRepository.make_session_environment_repo(
            session_maker=cfg.db.async_session_maker,
            project_authz=authz,
        )
        syncer = UsersSync(
            cfg.db.async_session_maker,
            group_repo=group_repo,
            user_repo=user_repo,
            metrics=metrics,
            authz=authz,
        )
        session_tasks = SessionTasks(session_environment_repo=session_environment_repo)
        k8s_db_cache = K8sDbCache(cfg.db.async_session_maker)
        default_kubeconfig = KubeConfigEnv()
        cluster_config_finder = ClusterConfigFinder(session_maker=cfg.db.async_session_maker)
        k8s_client = K8sClusterClientsPool(
            lambda: get_clusters(
                kube_conf_root_dir=cfg.k8s_config_root,
                default_kubeconfig=default_kubeconfig,
                cluster_repo=cluster_config_finder,
                cache=k8s_db_cache,
                kinds_to_cache=[AMALTHEA_SESSION_GVK],
            )
        )
        remote_ssh_setup = RemoteClusterSshSetup(k8s_client, default_kubeconfig.get_namespace() or "default")
        cluster_repo = ClusterRepository(session_maker=cfg.db.async_session_maker, remote_ssh_setup=remote_ssh_setup)
        cr_k8s_client = CapacityReservationK8sClient(client=k8s_client, cluster_repo=cluster_repo)
        capacity_reservation_tasks = CapacityReservationTasks(
            occurrence_repo=OccurrenceRepository(cfg.db.async_session_maker),
            capacity_reservation_repo=CapacityReservationRepository(
                cfg.db.async_session_maker, cluster_repo=cluster_repo
            ),
            k8s_client=cr_k8s_client,
        )

        quota_repo = (
            QuotaRepository(DummyResourceQuotaClient(), DummyPriorityClassClient())
            if cfg.dummy_stores
            else QuotaRepository(K8sResourceQuotaClient(k8s_client), K8sPriorityClassClient(k8s_client))
        )
        resource_pool_query_repo = ResourcePoolQueryRepository(
            session_maker=cfg.db.async_session_maker, quotas_repo=quota_repo, authz=None
        )

        resource_requests_repo = ResourceRequestsRepo(cfg.db.async_session_maker)
        resource_usage_service = ResourceUsageService(repo=resource_requests_repo)

        resource_requests_recorder: ResourcesRequestRecorder
        if cfg.enable_resource_request_tracking:
            resource_requests_recorder = DefaultResourcesRequestRecorder(
                repo=resource_requests_repo, fetch=ResourceRequestsFetch(k8s_client)
            )
        else:
            logger.warning("Resource request tracking is disabled!")
            resource_requests_recorder = NoopResourcesRequestRecorder()

        notifications_repo = NotificationsRepository(
            session_maker=cfg.db.async_session_maker,
            alertmanager_webhook_role=cfg.alertmanager_webhook_role,
        )

        kc_api: IKeycloakAPI
        if cfg.dummy_stores:
            dummy_users = [
                UnsavedUserInfo(id="user1", first_name="user1", last_name="doe", email="user1@doe.com"),
                UnsavedUserInfo(id="user2", first_name="user2", last_name="doe", email="user2@doe.com"),
            ]
            kc_api = DummyKeycloakAPI(users=[i.to_keycloak_dict() for i in dummy_users])
        else:
            assert cfg.keycloak is not None
            kc_api = KeycloakAPI(
                keycloak_url=cfg.keycloak.url,
                client_id=cfg.keycloak.client_id,
                client_secret=cfg.keycloak.client_secret,
                realm=cfg.keycloak.realm,
            )

        persisted_logs_collector = PersistedLogsCollector.from_config(
            config=cfg.persisted_logs,
            session_maker=cfg.db.async_session_maker,
        )

        storage_flavor_repo = StorageFlavorRepository()
        storage_quota_repo = StorageQuotaRepository(
            storage_flavor_repo=storage_flavor_repo,
            authz=authz,
        )
        project_storage_v2_repo = ProjectStorageV2Repository(
            session_maker=cfg.db.async_session_maker,
            storage_quota_repo=storage_quota_repo,
            authz=authz,
        )
        project_storage_sync_hanlder = ProjectStorageSyncHanlder(
            k8s_client=ProjectStorageK8sClient(client=k8s_client),
            project_storage_v2_repo=project_storage_v2_repo,
            session_maker=cfg.db.async_session_maker,
        )

        project_repo = ProjectRepository(
            session_maker=cfg.db.async_session_maker,
            group_repo=group_repo,
            search_updates_repo=search_updates_repo,
            project_storage_v2_repo=project_storage_v2_repo,
            authz=authz,
        )

        return cls(
            config=cfg,
            search_updates_repo=search_updates_repo,
            metrics_repo=metrics_repo,
            group_repo=group_repo,
            project_repo=project_repo,
            authz=authz,
            syncer=syncer,
            kc_api=kc_api,
            session_tasks=session_tasks,
            capacity_reservation_tasks=capacity_reservation_tasks,
            resource_requests_recorder=resource_requests_recorder,
            k8s_client=k8s_client,
            notifications_repo=notifications_repo,
            resource_usage_service=resource_usage_service,
            resource_requests_repo=resource_requests_repo,
            persisted_logs_collector=persisted_logs_collector,
            quota_repo=quota_repo,
            resource_pool_query_repo=resource_pool_query_repo,
            project_storage_sync_hanlder=project_storage_sync_hanlder,
        )
