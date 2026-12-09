"""Core functions for resource usage."""

import asyncio
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Protocol

from renku_data_services.app_config import logging
from renku_data_services.errors import errors
from renku_data_services.k8s.client_interfaces import K8sClient
from renku_data_services.k8s.constants import DEFAULT_K8S_CLUSTER, ClusterId
from renku_data_services.k8s.models import GVK, K8sObject, K8sObjectFilter, K8sObjectMeta
from renku_data_services.resource_usage.db import ResourceRequestsRepo
from renku_data_services.resource_usage.metering import ResourceUsageMetering
from renku_data_services.resource_usage.model import (
    Credit,
    CreditPeriod,
    Interval,
    LimitWithUsage,
    ResourceDataFacade,
    ResourcePoolLimits,
    ResourcePoolLimitsWithUsage,
    ResourcePoolUsage,
    ResourcesRequest,
    UserQuota,
    to_utc,
)

logger = logging.getLogger(__file__)


class ResourceRequestsFetchProto(Protocol):
    """Protocol defining methods for getting resource requests."""

    def get_resources_requests_iter(self, capture_interval: timedelta) -> AsyncIterator[ResourcesRequest]:
        """Iterating through resource requests."""
        ...


class ResourceRequestsFetch(ResourceRequestsFetchProto):
    """Get resource request data."""

    def __init__(self, k8s_client: K8sClient) -> None:
        self._client = k8s_client

    async def _get_node(
        self, node_name: str | None, pod: K8sObject, node_cache: dict[str, ResourceDataFacade]
    ) -> ResourceDataFacade | None:
        if node_name:
            node_obj = node_cache.get(node_name)
            if node_obj is not None:
                return node_obj
            else:
                pod_node = await self._client.get(
                    K8sObjectMeta(
                        name=node_name, namespace=pod.namespace, cluster=pod.cluster, gvk=GVK(kind="node", version="v1")
                    )
                )
                if pod_node:
                    node_obj = ResourceDataFacade(pod_node)
                    node_cache[node_name] = node_obj
                    return node_obj
        return None

    async def get_resources_requests_iter(self, capture_interval: timedelta) -> AsyncIterator[ResourcesRequest]:
        """Iterating through resource requests.

        NOTE: Users of the resource requests log populated by this method expect the following:
        - One row (i.e. one item from the iterator) measures all resources that are available for a
          specific timespan and a specific uid. For example, for a Pod, each row contains its cpu,
          memory and gpu. If these were measured in separate rows for the exact same Pod calculating usage would break.
        - When the resource requests change from a value to NULL or vice versa, then the uid changes.
          This is unlikely to occur in Kubernetes but manipulating the data after it has been collected
          could cause such a scenario to occur.
        """

        logger.debug("Get pods and pvc from all clusters")

        date = datetime.now(UTC).replace(microsecond=0)
        pod_filter = K8sObjectFilter(
            gvk=GVK(kind="Pod", version="v1"), label_selector={"app.kubernetes.io/name": "AmaltheaSession"}
        )
        pvc_filter = K8sObjectFilter(gvk=GVK(kind="PersistentVolumeClaim", version="v1"))
        node_cache: dict[str, ResourceDataFacade] = {}
        async for pod in self._client.list(pod_filter):
            obj = ResourceDataFacade(obj=pod)
            node_obj: ResourceDataFacade | None = None
            try:
                node_obj = await self._get_node(obj.node_name, pod, node_cache)
            except Exception as ex:
                logger.debug(f"Cannot get node (ignoring): {ex}", exc_info=ex)
                node_obj = None

            rreq = ResourcesRequest.from_pod_and_node(obj, node_obj, pod.cluster, date, capture_interval)
            await self._amend_session_fallback(pod.cluster, obj, rreq)
            yield rreq

        async for pvc in self._client.list(pvc_filter):
            obj = ResourceDataFacade(obj=pvc)
            rreq = ResourcesRequest.from_pvc(obj, pvc.cluster, date, capture_interval)
            await self._amend_session_fallback(pvc.cluster, obj, rreq)
            yield rreq

    async def _amend_session_fallback(
        self, cluster_id: ClusterId | None, obj: ResourceDataFacade, rreq: ResourcesRequest
    ) -> None:
        """Modifies the argument with data retrieved from the amalthea session if applicable."""

        if not rreq.user_id and obj.session_instance_id:
            ams = await self._client.get(
                K8sObjectMeta(
                    name=obj.session_instance_id,
                    namespace=obj.namespace,
                    cluster=cluster_id or DEFAULT_K8S_CLUSTER,
                    gvk=GVK(kind="AmaltheaSession", version="v1"),
                )
            )
            if ams:
                amsObj = ResourceDataFacade(ams)
                rreq.user_id = rreq.user_id or amsObj.user_id
                rreq.project_id = rreq.project_id or amsObj.project_id
                rreq.launcher_id = rreq.launcher_id or amsObj.launcher_id
                if not rreq.resource_class_id:
                    rreq.resource_class_id = amsObj.resource_class_id
                if not rreq.resource_pool_id:
                    rreq.resource_pool_id = amsObj.resource_pool_id


class ResourceUsageService:
    """Queries for resource usage and limits."""

    def __init__(self, repo: ResourceRequestsRepo, metering_client: ResourceUsageMetering | None = None) -> None:
        self._repo = repo
        self._metering_client = metering_client
        if metering_client is None:
            logger.warning(
                "No metering client configured, resource usage will not be queried from the metering service."
            )

    async def get_limits(self, resource_pool_id: int) -> ResourcePoolLimits | None:
        """Get resource pool limits.

        NOTE: Total limits are retrieved from the metering service, while user limits are retrieved from the database.
        If the resource pool does not exist, None is returned.
        """
        user_limit = await self._repo.find_user_limits(resource_pool_id)
        if user_limit is None:
            # This means the resource pool does not exist
            return None

        total_limit = CreditPeriod(Credit.unlimited(), Interval(None, None))
        if self._metering_client is not None:
            pool_limit = await self._metering_client.get_limit(resource_pool_id)
            if pool_limit is not None:
                total_limit = pool_limit

        return ResourcePoolLimits(pool_id=resource_pool_id, total_limit=total_limit, user_limit=user_limit)

    async def get_usage(
        self,
        resource_pool_id: int,
        user_id: str | None,
        start_date: datetime | None = None,
        end_date: datetime | None = None,
    ) -> ResourcePoolUsage | None:
        """Get resource pool usage for a given timeframe.

        The user usage is only included if a user_id is given.
        """
        if self._metering_client is None:
            return None

        start_date = to_utc(start_date)
        end_date = to_utc(end_date)
        if start_date is not None and end_date is not None and start_date >= end_date:
            raise errors.ValidationError(message="The start date must be before the end date.")

        total_usage_query = self._metering_client.get_usage(resource_pool_id, None, start_date, end_date)
        if user_id is None:
            return ResourcePoolUsage(total_usage=await total_usage_query, user_usage=None)

        total_usage, user_usage = await asyncio.gather(
            total_usage_query,
            self._metering_client.get_usage(resource_pool_id, user_id, start_date, end_date),
        )
        return ResourcePoolUsage(total_usage=total_usage, user_usage=user_usage)

    async def get_limits_with_usage(
        self,
        resource_pool_id: int,
        user_id: str | None,
    ) -> ResourcePoolLimitsWithUsage | None:
        """Get the limits and corresponding usage.

        The usage for the per-user limit is only included if a user_id is given.
        """
        if self._metering_client is None:
            return None

        limits = await self.get_limits(resource_pool_id)
        if limits is None:
            raise errors.MissingResourceError(message=f"The resource pool with ID {resource_pool_id} does not exist")

        total_usage_query = self._metering_client.get_usage(
            resource_pool_id, None, limits.total_limit.period.start, limits.total_limit.period.end
        )
        user_usage: Credit | None = None
        if user_id is None:
            total_usage = await total_usage_query
        else:
            total_usage, user_usage_period = await asyncio.gather(
                total_usage_query,
                self._metering_client.get_usage(
                    resource_pool_id, user_id, limits.user_limit.period.start, limits.user_limit.period.end
                ),
            )
            user_usage = user_usage_period.value

        # NOTE: The usage is queried for the period of the limit, so the period of the limit is used. The period that
        # the metering service reports back for the usage can differ slightly (e.g. it ends now, not in the future).
        return ResourcePoolLimitsWithUsage(
            pool_id=resource_pool_id,
            user=LimitWithUsage(limit=limits.user_limit.value, usage=user_usage, period=limits.user_limit.period),
            total=LimitWithUsage(
                limit=limits.total_limit.value, usage=total_usage.value, period=limits.total_limit.period
            ),
        )

    async def get_remaining_quota(self, resource_pool_id: int, user_id: str) -> CreditPeriod | None:
        """Compute how many credits the user has left in the resource pool and when that amount resets.

        See get_user_quota.
        """
        quota = await self.get_user_quota(resource_pool_id, user_id)
        return quota.remaining if quota else None

    async def get_user_quota(self, resource_pool_id: int, user_id: str) -> UserQuota | None:
        """Get the quota of a user in a resource pool.

        The remaining quota is the smaller of the pool balance in the metering service and what is left
        of the weekly per-user limit. It is None when there is no limit, never an unlimited balance, so
        callers only have to deal with finite values. Returns None if there is no metering service.
        """
        if not self._metering_client:
            return None
        pool_balance, weekly_usage, weekly_limit = await asyncio.gather(
            self._metering_client.get_balance(resource_pool_id),
            self._metering_client.get_usage_of_week(resource_pool_id, user_id),
            self._repo.find_user_limits(resource_pool_id),
        )
        candidates: list[CreditPeriod] = []
        if pool_balance is not None and not pool_balance.value.is_unlimited():
            candidates.append(pool_balance)
        if weekly_limit is not None and not weekly_limit.value.is_unlimited():
            candidates.append(CreditPeriod(weekly_limit.value - weekly_usage.value, weekly_limit.period))
        remaining = min(candidates, key=lambda balance: balance.value) if candidates else None
        return UserQuota(remaining=remaining, weekly_usage=weekly_usage.value)

    async def get_class_rates(self, resource_pool_id: int) -> dict[int, Credit]:
        """Get the credits per hour of each resource class in a resource pool from the metering service.

        Classes without a known rate are missing from the result, it is empty if there is no metering service.
        """
        if not self._metering_client:
            return {}
        return await self._metering_client.get_class_rates(resource_pool_id)
