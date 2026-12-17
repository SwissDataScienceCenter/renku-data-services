"""Data service app."""

from sanic import Sanic
from ulid import ULID

from renku_data_services import errors
from renku_data_services.authn.api.blueprints import InternalAuthenticationBP
from renku_data_services.base_api.error_handler import CustomErrorHandler
from renku_data_services.base_api.misc import MiscBP, RootInternalBP
from renku_data_services.base_models.core import Slug
from renku_data_services.capacity_reservation.blueprints import CapacityReservationBP
from renku_data_services.connected_services.blueprints import OAuth2ClientsBP, OAuth2ConnectionsBP
from renku_data_services.crc import apispec
from renku_data_services.crc.blueprints import (
    ClassesBP,
    ClustersBP,
    QuotaBP,
    ResourceFlavorsBP,
    ResourcePoolMembersBP,
    ResourcePoolsBP,
    ResourcePoolUsersBP,
    StorageFlavorsBP,
    StorageQuotasBP,
    UserResourcePoolsBP,
)
from renku_data_services.data_api.dependencies import DependencyManager
from renku_data_services.data_connectors.blueprints import DataConnectorsBP
from renku_data_services.namespace.blueprints import GroupsBP
from renku_data_services.notebooks.blueprints import NotebooksNewBP
from renku_data_services.notifications.blueprints import NotificationsBP
from renku_data_services.persisted_logs.blueprints import PersistedLogsBP
from renku_data_services.platform.blueprints import PlatformConfigBP, PlatformUrlRedirectBP
from renku_data_services.project.blueprints import ProjectsBP, ProjectSessionSecretBP
from renku_data_services.project.v1.blueprints import ProjectsV1BP
from renku_data_services.renku_apps.blueprints import RenkuAppBP
from renku_data_services.repositories.blueprints import RepositoriesBP
from renku_data_services.resource_usage.blueprints import ResourceUsageBP
from renku_data_services.search.blueprints import SearchBP
from renku_data_services.search.reprovision import SearchReprovision
from renku_data_services.search.solr_user_query import UsernameResolve
from renku_data_services.session.blueprints import BuildsBP, EnvironmentsBP, SessionLaunchersBP
from renku_data_services.storage.blueprints import ProjectStorageV2BP, StorageSchemaBP
from renku_data_services.users.blueprints import KCUsersBP, SSHKeysBP, UserPreferencesBP, UserSecretsBP


def str_to_slug(value: str) -> Slug:
    """Convert a str to Slug."""
    try:
        return Slug(value)
    except errors.ValidationError as err:
        raise ValueError("Couldn't parse slug") from err


def register_all_handlers(app: Sanic, dm: DependencyManager) -> Sanic:
    """Register all handlers on the application."""
    # WARNING: The regex is not actually used in most cases, instead the conversion function must raise a ValueError
    app.router.register_pattern("ulid", ULID.from_str, r"^[0-7][0-9A-HJKMNP-TV-Z]{25}$")
    app.router.register_pattern("renku_slug", str_to_slug, r"^[a-zA-Z0-9][a-zA-Z0-9-_.]*$")

    url_prefix = "/api/data"
    url_prefix_v1 = f"{url_prefix}/v1"

    resource_pools = ResourcePoolsBP(
        name="resource_pools",
        url_prefix=url_prefix,
        rp_repo=dm.rp_repo,
        authenticator=dm.authenticator,
        member_repo=dm.member_repo,
        cluster_repo=dm.cluster_repo,
        flavor_repo=dm.resource_flavor_repo,
    )
    classes = ClassesBP(
        name="classes",
        url_prefix=url_prefix,
        repo=dm.rp_repo,
        flavor_repo=dm.resource_flavor_repo,
        authenticator=dm.authenticator,
    )
    resource_flavors = ResourceFlavorsBP(
        name="resource_flavors",
        url_prefix=url_prefix,
        repo=dm.resource_flavor_repo,
        authenticator=dm.authenticator,
    )
    quota = QuotaBP(
        name="quota",
        url_prefix=url_prefix,
        rp_repo=dm.rp_repo,
        authenticator=dm.authenticator,
    )
    users = KCUsersBP(name="users", url_prefix=url_prefix, repo=dm.kc_user_repo, authenticator=dm.authenticator)
    user_secrets = UserSecretsBP(
        name="user_secrets",
        url_prefix=url_prefix,
        secret_repo=dm.user_secrets_repo,
        authenticator=dm.authenticator,
    )
    ssh_keys = SSHKeysBP(
        name="ssh_keys",
        url_prefix=url_prefix,
        ssh_key_repo=dm.ssh_key_repo,
        authenticator=dm.authenticator,
    )
    resource_pools_users = ResourcePoolUsersBP(
        name="resource_pool_users",
        url_prefix=url_prefix,
        repo=dm.member_repo,
        authenticator=dm.authenticator,
        kc_user_repo=dm.kc_user_repo,
    )
    resource_pools_members = ResourcePoolMembersBP(
        name="resource_pool_members",
        url_prefix=url_prefix,
        repo=dm.member_repo,
        authenticator=dm.authenticator,
    )
    user_resource_pools = UserResourcePoolsBP(
        name="user_resource_pools",
        url_prefix=url_prefix,
        repo=dm.member_repo,
        authenticator=dm.authenticator,
        kc_user_repo=dm.kc_user_repo,
    )
    clusters = ClustersBP(
        name="clusters",
        url_prefix=url_prefix,
        repo=dm.cluster_repo,
        authenticator=dm.authenticator,
    )
    storage_schema = StorageSchemaBP(
        name="storage_schema",
        url_prefix=url_prefix,
        data_source_repo=dm.data_source_repo,
        authenticator=dm.authenticator,
    )
    user_preferences = UserPreferencesBP(
        name="user_preferences",
        url_prefix=url_prefix,
        user_preferences_repo=dm.user_preferences_repo,
        authenticator=dm.authenticator,
    )
    misc = MiscBP(name="misc", url_prefix=url_prefix, apispec=dm.spec, version=dm.config.version, apispec_v1=dm.spec_v1)
    root = RootInternalBP(name="root", url_prefix="/")
    project_v1 = ProjectsV1BP(
        name="projects_v1",
        url_prefix=url_prefix_v1,
        project_repo=dm.project_repo,
        authenticator=dm.authenticator,
        metrics=dm.metrics,
    )
    project = ProjectsBP(
        name="projects",
        url_prefix=url_prefix,
        project_repo=dm.project_repo,
        project_member_repo=dm.project_member_repo,
        user_repo=dm.kc_user_repo,
        authenticator=dm.authenticator,
        data_connector_repo=dm.data_connector_repo,
        project_migration_repo=dm.project_migration_repo,
        session_repo=dm.session_repo,
        session_secret_repo=dm.project_session_secret_repo,
        metrics=dm.metrics,
        k8s_client=dm.config.nb_config.k8s_v2_client,
    )
    project_session_secrets = ProjectSessionSecretBP(
        name="project_session_secrets",
        url_prefix=url_prefix,
        session_secret_repo=dm.project_session_secret_repo,
        authenticator=dm.authenticator,
    )
    group = GroupsBP(
        name="groups",
        url_prefix=url_prefix,
        authenticator=dm.authenticator,
        group_repo=dm.group_repo,
        metrics=dm.metrics,
    )
    session_environments = EnvironmentsBP(
        name="session_environments",
        url_prefix=url_prefix,
        session_repo=dm.session_repo,
        authenticator=dm.authenticator,
    )
    session_launchers = SessionLaunchersBP(
        name="sessions_launchers",
        url_prefix=url_prefix,
        session_repo=dm.session_repo,
        authenticator=dm.authenticator,
        metrics=dm.metrics,
    )
    renku_apps = (
        RenkuAppBP(
            name="renku_apps",
            url_prefix=url_prefix,
            apps_repo=dm.apps_repo,
            authenticator=dm.authenticator,
        )
        if dm.config.apps.enabled and dm.apps_repo is not None
        else None
    )
    builds = (
        BuildsBP(
            name="builds",
            url_prefix=url_prefix,
            session_repo=dm.session_repo,
            authenticator=dm.authenticator,
        )
        if dm.config.builds.enabled
        else None
    )
    oauth2_clients = OAuth2ClientsBP(
        name="oauth2_clients",
        url_prefix=url_prefix,
        connected_services_repo=dm.connected_services_repo,
        oauth_http_client_factory=dm.oauth_http_client_factory,
        authenticator=dm.authenticator,
    )
    oauth2_connections = OAuth2ConnectionsBP(
        name="oauth2_connections",
        url_prefix=url_prefix,
        connected_services_repo=dm.connected_services_repo,
        oauth_client_factory=dm.oauth_http_client_factory,
        authenticator=dm.authenticator,
        internal_authenticator=dm.internal_authenticator,
        internal_token_mint=dm.internal_token_mint,
        internal_scope_verifier=dm.internal_scope_verifier,
    )
    repositories = RepositoriesBP(
        name="repositories",
        url_prefix=url_prefix,
        git_repositories_repo=dm.git_repositories_repo,
        authenticator=dm.authenticator,
        internal_gitlab_authenticator=dm.gitlab_authenticator,
    )
    notebooks_new = NotebooksNewBP(
        name="notebooks",
        url_prefix=url_prefix,
        authenticator=dm.authenticator,
        nb_config=dm.config.nb_config,
        cluster_repo=dm.cluster_repo,
        data_connector_repo=dm.data_connector_repo,
        data_connector_secret_repo=dm.data_connector_secret_repo,
        git_provider_helper=dm.git_provider_helper,
        data_source_repo=dm.data_source_repo,
        image_check_repo=dm.image_check_repo,
        internal_gitlab_authenticator=dm.gitlab_authenticator,
        metrics=dm.metrics,
        oauth_client_factory=dm.oauth_http_client_factory,
        project_repo=dm.project_repo,
        project_session_secret_repo=dm.project_session_secret_repo,
        project_storage_v2_repo=dm.project_storage_v2_repo,
        rp_repo=dm.rp_repo,
        session_repo=dm.session_repo,
        user_repo=dm.kc_user_repo,
        git_repositories_repo=dm.git_repositories_repo,
        builds_config=dm.config.builds,
        internal_token_mint=dm.internal_token_mint,
        resource_usage_service=dm.resource_usage_service,
        resource_requests_repo=dm.resource_requests_repo,
        authz=dm.authz,
        ssh_proxy_config=dm.config.ssh_proxy_config,
        ssh_authorize=dm.ssh_authorize,
    )
    platform_config = PlatformConfigBP(
        name="platform_config",
        url_prefix=url_prefix,
        platform_repo=dm.platform_repo,
        authenticator=dm.authenticator,
        authz=dm.authz,
    )
    platform_redirects = PlatformUrlRedirectBP(
        name="platform_redirects",
        url_prefix=url_prefix,
        url_redirect_repo=dm.url_redirect_repo,
        authenticator=dm.authenticator,
    )
    search = SearchBP(
        name="search2",
        url_prefix=url_prefix,
        authenticator=dm.authenticator,
        username_resolve=UsernameResolve.db(dm.kc_user_repo),
        search_reprovision=SearchReprovision(
            search_updates_repo=dm.search_updates_repo,
            reprovisioning_repo=dm.reprovisioning_repo,
            solr_config=dm.config.solr,
            user_repo=dm.kc_user_repo,
            group_repo=dm.group_repo,
            project_repo=dm.project_repo,
            data_connector_repo=dm.data_connector_repo,
        ),
        solr_config=dm.config.solr,
        authz=dm.authz,
        metrics=dm.metrics,
    )
    data_connectors = DataConnectorsBP(
        name="data_connectors",
        url_prefix=url_prefix,
        data_connector_repo=dm.data_connector_repo,
        data_connector_secret_repo=dm.data_connector_secret_repo,
        authenticator=dm.authenticator,
        metrics=dm.metrics,
        zenodo_client=dm.zenodo_client,
        envidat_client=dm.envidat_client,
        scicat_client=dm.scicat_client,
        connected_services_repo=dm.connected_services_repo,
        job_client=dm.job_client,
        secret_client=dm.secret_client,
        data_source_repo=dm.data_source_repo,
        dc_storage_class=dm.config.nb_config.cloud_storage.storage_class,
        secrets_storage_service_url=dm.config.nb_config.user_secrets.secrets_storage_service_url,
        k8s_client=dm.k8s_client,
        deposit_config=dm.config.deposit_config,
    )
    notifications = NotificationsBP(
        name="notifications",
        url_prefix=url_prefix,
        notifications_repo=dm.notifications_repo,
        authenticator=dm.authenticator,
        alertmanager_webhook_role=dm.config.alertmanager_webhook_role,
    )
    capacity_reservation = CapacityReservationBP(
        name="capacity_reservation",
        url_prefix=url_prefix,
        capacity_reservation_repo=dm.capacity_reservation_repo,
        occurrence_repo=dm.occurrence_repo,
        authenticator=dm.authenticator,
    )
    resource_usage = ResourceUsageBP(
        name="resource_usage",
        url_prefix=url_prefix,
        rr_repo=dm.resource_requests_repo,
        rr_svc=dm.resource_usage_service,
        authenticator=dm.authenticator,
        rp_repo=dm.rp_repo,
    )
    persisted_logs = (
        PersistedLogsBP(
            name="persisted_logs",
            url_prefix=url_prefix,
            session_logs_repo=dm.session_logs_repo,
            build_logs_repo=dm.build_logs_repo,
            authenticator=dm.authenticator,
            session_maker=dm.config.db.async_session_maker,
        )
        if dm.config.persisted_logs.enabled
        else None
    )
    internal_authentication = InternalAuthenticationBP(
        name="internal_authentication",
        url_prefix=url_prefix,
        internal_authenticator=dm.internal_authenticator,
        internal_token_mint=dm.internal_token_mint,
        internal_scope_verifier=dm.internal_scope_verifier,
    )
    storage_flavors = StorageFlavorsBP(
        name="storage_flavors",
        url_prefix=url_prefix,
        storage_flavor_repo=dm.storage_flavor_repo,
        authenticator=dm.authenticator,
        session_maker=dm.config.db.async_session_maker,
    )
    storage_quotas = StorageQuotasBP(
        name="storage_quotas",
        url_prefix=url_prefix,
        storage_quota_repo=dm.storage_quota_repo,
        authenticator=dm.authenticator,
        session_maker=dm.config.db.async_session_maker,
    )
    project_storages_v2 = ProjectStorageV2BP(
        name="project_storages_v2",
        url_prefix=url_prefix,
        k8s_client=dm.config.nb_config.k8s_v2_client,
        project_storage_v2_repo=dm.project_storage_v2_repo,
        authenticator=dm.authenticator,
        session_maker=dm.config.db.async_session_maker,
    )
    app.blueprint(
        [
            root.blueprint(),
            resource_pools.blueprint(),
            classes.blueprint(),
            resource_flavors.blueprint(),
            quota.blueprint(),
            resource_pools_users.blueprint(),
            resource_pools_members.blueprint(),
            users.blueprint(),
            user_secrets.blueprint(),
            ssh_keys.blueprint(),
            user_resource_pools.blueprint(),
            clusters.blueprint(),
            storage_schema.blueprint(),
            user_preferences.blueprint(),
            misc.blueprint(),
            project_v1.blueprint(),
            project.blueprint(),
            project_session_secrets.blueprint(),
            group.blueprint(),
            session_environments.blueprint(),
            session_launchers.blueprint(),
            oauth2_clients.blueprint(),
            oauth2_connections.blueprint(),
            repositories.blueprint(),
            notebooks_new.blueprint(),
            platform_config.blueprint(),
            search.blueprint(),
            data_connectors.blueprint(),
            platform_redirects.blueprint(),
            notifications.blueprint(),
            capacity_reservation.blueprint(),
            resource_usage.blueprint(),
            internal_authentication.blueprint(),
            storage_flavors.blueprint(),
            storage_quotas.blueprint(),
            project_storages_v2.blueprint(),
        ]
    )
    if builds is not None:
        app.blueprint(builds.blueprint())
    if persisted_logs is not None:
        app.blueprint(persisted_logs.blueprint())
    if renku_apps is not None:
        app.blueprint(renku_apps.blueprint())

    app.error_handler = CustomErrorHandler(apispec)
    app.config.OAS = False
    app.config.OAS_UI_REDOC = False
    app.config.OAS_UI_SWAGGER = False
    app.config.OAS_AUTODOC = False
    return app
