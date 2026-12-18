"""Business logic for ssh proxy."""

from typing import cast

from renku_data_services import errors
from renku_data_services.app_config import logging
from renku_data_services.crc.db import ClusterRepository
from renku_data_services.crc.remote_cluster import auth_key_secret_name
from renku_data_services.k8s.constants import DEFAULT_K8S_CLUSTER
from renku_data_services.k8s.models import K8sObject, K8sObjectFilter
from renku_data_services.notebooks.constants import AMALTHEA_SESSION_GVK
from renku_data_services.notebooks.models import SshSessionData
from renku_data_services.resource_usage.core import K8sClient
from renku_data_services.session.models import FrontendVariant
from renku_data_services.users.core import fingerprint_ssh_public_key
from renku_data_services.users.db import SSHKeyRepository

logger = logging.getLogger(__file__)


class SSHSessionAuthorize:
    """Provides methods to check ssh access to sessions."""

    def __init__(self, ssh_key_repo: SSHKeyRepository, k8s_client: K8sClient, cluster_repo: ClusterRepository) -> None:
        self.__ssh_key_repo = ssh_key_repo
        self.__k8s_client = k8s_client
        self.__cluster_repo = cluster_repo

    async def authorize_session_or_remote_cluster_access(self, public_key: str, session_id: str) -> SshSessionData:
        """Authorizes a session name coming from a remote cluster or a specific user acces to the given session."""

        fp = fingerprint_ssh_public_key(public_key)
        if fp is None:
            logger.warning(f"No fingerprint could be derived from public key: {public_key}")
            raise errors.MissingResourceError(message="public key is invalid")

        user_or_cluster = await self.__ssh_key_repo.get_user_or_cluster_by_fingerprint(fp)
        if user_or_cluster is None:
            logger.debug(f"No cluster or user found for pubkey: {fp}")
            raise errors.MissingResourceError(
                message="The session you are trying to access does not exist  or you are not authorized to access it."
            )

        kind, id_ = user_or_cluster
        if kind == "cluster":
            logger.debug(f"Check cluster access for session {session_id}")
            return await self._check_session_exists(session_id)
        else:
            logger.debug(f"Check user access for session {session_id}")
            return await self._check_user_access(str(id_), session_id)

    async def _check_session_exists(self, session_id: str) -> SshSessionData:
        session_filter = K8sObjectFilter(gvk=AMALTHEA_SESSION_GVK, name=session_id)
        logger.debug(f"Search sessions: {session_filter}")
        sessions = [obj async for obj in self.__k8s_client.list(session_filter)]
        logger.debug(f"Found sessions: {len(sessions)}")
        if not sessions:
            raise errors.MissingResourceError(
                message="The session you are trying to access does not exist  or you are not authorized to access it."
            )

        self._check_session_is_ssh(session_id, sessions[0])

        # For the remote cluster, we just return "default settings" as it already knows
        # how to connect to its own sessions.
        return SshSessionData.default(session_id)

    def _check_session_is_ssh(self, id: str, session: K8sObject) -> None:
        """Check whether the session as ssh frontend enabled."""
        frontend_variant_label = "renku.io/frontend-variant"
        variant = cast(str, session.manifest.get("metadata", {}).get("labels", {}).get(frontend_variant_label))
        if variant != FrontendVariant.ssh.value:
            logger.debug(f"Session {id} has no ssh frontend")
            raise errors.MissingResourceError(
                message="The session you are trying to access does not exist or you are not authorized to access it."
            )

    async def authorize_session(self, public_key: str, session_id: str) -> SshSessionData:
        """Authorize access to a specific session by a specific user identified by `public_key`."""
        fingerprint = fingerprint_ssh_public_key(public_key)
        logger.debug(f"Authorize public key for ssh access: {fingerprint}")
        user_id = await self.__ssh_key_repo.get_user_id_by_fingerprint(fingerprint) if fingerprint else None
        logger.debug(f"Found user for public key: {user_id}")
        if user_id is None:
            # NOTE: malformed and unknown keys are both a plain "no", so the proxy has one failure branch.
            raise errors.MissingResourceError(message="No registered SSH key matches the provided key.")
        return await self._check_user_access(user_id, session_id)

    async def _check_user_access(self, user_id: str, session_id: str) -> SshSessionData:
        session_filter = K8sObjectFilter(gvk=AMALTHEA_SESSION_GVK, name=session_id, user_id=user_id)
        logger.debug(f"Search sessions: {session_filter}")
        sessions = [obj async for obj in self.__k8s_client.list(session_filter)]
        logger.debug(f"Found sessions: {len(sessions)}")
        if not sessions:
            raise errors.MissingResourceError(message="The session does not exist or is not accessible.")

        self._check_session_is_ssh(session_id, sessions[0])

        logger.debug(f"Returning data for {sessions[0]}")
        return await self.__session_data(sessions[0], session_id)

    async def __session_data(self, session: K8sObject, session_id: str) -> SshSessionData:
        """Point the proxy at the remote cluster's ssh service if the session runs on one."""
        if session.cluster == DEFAULT_K8S_CLUSTER:
            logger.debug(f"Return session data for default cluster: {session_id}")
            return SshSessionData.default(session_id)

        cluster = await self.__cluster_repo.select(session.cluster)
        if cluster.ssh_settings is None:
            logger.debug(f"Cluster ({session.cluster}) without ssh settings, return default settings")
            return SshSessionData.default(session_id)

        ssh_settings = cluster.ssh_settings
        logger.info(f"Session {session_id} is on remote cluster {cluster.id}, targeting {ssh_settings.target_host}")
        return SshSessionData(
            target_host=ssh_settings.target_host,
            target_port=ssh_settings.target_port,
            target_user=session_id,
            host_key_pub=ssh_settings.public_host_key,
            auth_key_priv=f"{auth_key_secret_name}/{cluster.id}",
        )
