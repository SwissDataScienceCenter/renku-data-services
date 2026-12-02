"""Required interfaces for k8s clients."""

from __future__ import annotations

from collections.abc import AsyncIterable, AsyncIterator
from typing import Protocol

from kr8s import ServerError

from renku_data_services.app_config import logging
from renku_data_services.k8s.constants import ClusterId
from renku_data_services.k8s.models import (
    DeletePropagationPolicy,
    K8sObject,
    K8sObjectFilter,
    K8sObjectMeta,
    K8sPatch,
    K8sPatches,
    K8sPriorityClass,
    K8sResourceQuota,
    K8sSecret,
)

logger = logging.getLogger(__name__)


class ResourceQuotaClient(Protocol):
    """Methods to manipulate ResourceQuota kubernetes resources."""

    def list_resource_quota(
        self, label_selector: dict[str, str], cluster_id: ClusterId
    ) -> AsyncIterable[K8sResourceQuota]:
        """List resource quotas."""
        ...

    async def read_resource_quota(self, name: str, cluster_id: ClusterId) -> K8sResourceQuota:
        """Get a resource quota."""
        ...

    async def create_resource_quota(self, quota: K8sPatch, cluster_id: ClusterId) -> K8sResourceQuota:
        """Create a resource quota."""
        ...

    async def delete_resource_quota(self, name: str, cluster_id: ClusterId) -> None:
        """Delete a resource quota."""
        ...

    async def patch_resource_quota(self, name: str, patch: K8sPatches, cluster_id: ClusterId) -> K8sResourceQuota:
        """Update a resource quota."""
        ...


class SecretClient(Protocol):
    """Methods to manipulate Secret kubernetes resources."""

    async def get_secret(self, secret: K8sObjectMeta) -> K8sSecret | None:
        """Get a secret."""
        ...

    async def create_secret(self, secret: K8sSecret) -> K8sSecret:
        """Create a secret."""
        ...

    async def patch_secret(self, secret: K8sObjectMeta, patch: K8sPatches) -> K8sSecret:
        """Patch an existing secret."""
        ...

    async def delete_secret(self, secret: K8sObjectMeta) -> None:
        """Delete a secret."""
        ...


class PriorityClassClient(Protocol):
    """Methods to manipulate kubernetes Priority Class resources."""

    async def create_priority_class(self, priority_class: K8sPriorityClass) -> K8sPriorityClass:
        """Create a priority class."""
        ...

    async def read_priority_class(self, meta: K8sObjectMeta) -> K8sPriorityClass | None:
        """Retrieve a priority class."""
        ...

    async def delete_priority_class(
        self,
        meta: K8sObjectMeta,
        propagation_policy: DeletePropagationPolicy = DeletePropagationPolicy.foreground,
    ) -> None:
        """Delete a priority class."""
        ...


class K8sClient(Protocol):
    """Methods to manipulate resources on a Kubernetes cluster."""

    async def create(self, obj: K8sObject, refresh: bool) -> K8sObject:
        """Create the k8s object."""
        ...

    async def patch(self, meta: K8sObjectMeta, patch: K8sPatches) -> K8sObject:
        """Patch a k8s object.

        If the patch is a list we assume that we have a rfc6902 json patch like
        `[{ "op": "add", "path": "/a/b/c", "value": [ "foo", "bar" ] }]`.
        If the patch is a dictionary then it is considered to be a rfc7386 json merge patch.
        """
        ...

    async def create_or_patch(self, obj_create: K8sObject, obj_patch: K8sPatches, refresh: bool) -> K8sObject:
        """Create and on a 409 error, do a patch.

        This is an upsert operation where the later one wins.
        """
        # NOTE: For kinds cached by `K8sCachedClusterClient`: a
        # failing create will delete the object from the cache and
        # only the subsequent patch will bring it back. The time in
        # between, readers see it as missing.
        try:
            result = await self.create(obj_create, refresh)
        except ServerError as e:
            if e.response is None or e.response.status_code != 409:
                raise
            # NOTE: If the response code is 409, it means that the object already exists
            logger.debug(f"Patching object {obj_create.namespace}/{obj_create.name} on conflict")
            result = await self.patch(obj_create, obj_patch)
        return result

    async def delete(
        self, meta: K8sObjectMeta, propagation_policy: DeletePropagationPolicy = DeletePropagationPolicy.foreground
    ) -> None:
        """Delete a k8s object."""
        ...

    async def get(self, meta: K8sObjectMeta) -> K8sObject | None:
        """Get a specific k8s object, None is returned if the object does not exist."""
        ...

    def list(self, _filter: K8sObjectFilter) -> AsyncIterable[K8sObject]:
        """List all k8s objects."""
        ...

    async def logs(self, meta: K8sObjectMeta, max_log_lines: int | None = None) -> dict[str, AsyncIterator[str]]:
        """Get the logs of a specific pod, keyed by container names."""
