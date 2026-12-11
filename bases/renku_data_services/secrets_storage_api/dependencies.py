"""Dependencies management of secrets storage."""

from __future__ import annotations

import os
from dataclasses import dataclass, field

from renku_data_services import base_models
from renku_data_services.authn.dummy import DummyAuthenticator
from renku_data_services.authn.keycloak import KeycloakAuthenticator
from renku_data_services.crc.db import ClusterConfigFinder, ClusterRepository
from renku_data_services.crc.remote_cluster import RemoteClusterSshSetup
from renku_data_services.k8s.client_interfaces import SecretClient
from renku_data_services.k8s.clients import (
    K8sClusterClientsPool,
    K8sSecretClient,
)
from renku_data_services.k8s.config import KubeConfigEnv, get_clusters
from renku_data_services.k8s.db import K8sDbCache
from renku_data_services.notebooks.constants import AMALTHEA_SESSION_GVK
from renku_data_services.resource_usage.core import K8sClient
from renku_data_services.secrets.db import LowLevelUserSecretsRepo
from renku_data_services.secrets_storage_api.config import Config
from renku_data_services.ssh_proxy.core import SSHSessionAuthorize
from renku_data_services.users.db import SSHKeyRepository


@dataclass
class DependencyManager:
    """Dependencies for secrets service."""

    authenticator: base_models.Authenticator
    config: Config
    secret_client: SecretClient
    ssh_key_repo: SSHKeyRepository
    ssh_authorize: SSHSessionAuthorize
    k8s_db_cache: K8sDbCache
    k8s_client: K8sClient
    cluster_repo: ClusterRepository
    _user_secrets_repo: LowLevelUserSecretsRepo | None = field(default=None, repr=False, init=False)

    @property
    def user_secrets_repo(self) -> LowLevelUserSecretsRepo:
        """The DB adapter for users."""
        if not self._user_secrets_repo:
            self._user_secrets_repo = LowLevelUserSecretsRepo(
                session_maker=self.config.db.async_session_maker,
            )
        return self._user_secrets_repo

    @classmethod
    def from_env(cls) -> DependencyManager:
        """Create a config from environment variables."""
        authenticator: base_models.Authenticator
        secret_client: SecretClient
        config = Config.from_env()
        cluster_config_finder = ClusterConfigFinder(session_maker=config.db.async_session_maker)
        default_kubeconfig = KubeConfigEnv()
        k8s_db_cache = K8sDbCache(session_maker=config.db.async_session_maker)
        client = K8sClusterClientsPool(
            lambda: get_clusters(
                kube_conf_root_dir=os.environ.get("K8S_CONFIGS_ROOT", "/secrets/kube_configs"),
                default_kubeconfig=default_kubeconfig,
                cluster_repo=cluster_config_finder,
                cache=k8s_db_cache,
                kinds_to_cache=[AMALTHEA_SESSION_GVK],
            )
        )
        secret_client = K8sSecretClient(client)
        remote_ssh_setup = RemoteClusterSshSetup(client, default_kubeconfig.get_namespace() or "default")
        cluster_repo = ClusterRepository(session_maker=config.db.async_session_maker, remote_ssh_setup=remote_ssh_setup)
        if config.dummy_stores:
            authenticator = DummyAuthenticator()
        else:
            assert config.keycloak is not None
            authenticator = KeycloakAuthenticator.new(config.keycloak)

        ssh_key_repo = SSHKeyRepository(session_maker=config.db.async_session_maker)
        ssh_authorize = SSHSessionAuthorize(ssh_key_repo=ssh_key_repo, k8s_client=client, cluster_repo=cluster_repo)

        return cls(
            config=config,
            authenticator=authenticator,
            secret_client=secret_client,
            ssh_key_repo=ssh_key_repo,
            ssh_authorize=ssh_authorize,
            k8s_db_cache=k8s_db_cache,
            k8s_client=client,
            cluster_repo=cluster_repo,
        )
