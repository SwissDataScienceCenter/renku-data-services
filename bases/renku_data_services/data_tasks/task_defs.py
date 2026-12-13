"""The task definitions in form of coroutines."""

import asyncio
from datetime import timedelta

from authzed.api.v1 import (
    Consistency,
    LookupResourcesRequest,
    ObjectReference,
    ReadRelationshipsRequest,
    Relationship,
    RelationshipFilter,
    RelationshipUpdate,
    SubjectFilter,
    SubjectReference,
    WriteRelationshipsRequest,
)
from ulid import ULID

import renku_data_services.authz.admin_sync as admin_sync
import renku_data_services.search.core as search_core
from renku_data_services import errors
from renku_data_services.app_config import logging
from renku_data_services.authz.authz import ResourceType, _AuthzConverter, _Relation
from renku_data_services.authz.models import Scope
from renku_data_services.base_models.core import InternalServiceAdmin, ServiceAdminId
from renku_data_services.base_models.metrics import MetricsEvent
from renku_data_services.data_tasks.dependencies import DependencyManager
from renku_data_services.data_tasks.taskman import TaskDefininions
from renku_data_services.k8s.models import K8sObject, K8sObjectFilter
from renku_data_services.namespace.models import NamespaceKind
from renku_data_services.notebooks.constants import AMALTHEA_SESSION_GVK
from renku_data_services.notifications.models import UnsavedAlert
from renku_data_services.solr.entity_schema import all_migrations
from renku_data_services.solr.solr_client import DefaultSolrClient
from renku_data_services.solr.solr_migrate import SchemaMigrator
from renku_data_services.utils.core import get_effective_quota

logger = logging.getLogger(__name__)


async def update_search(dm: DependencyManager) -> None:
    """Update the SOLR with data from the search staging table."""
    migrator = SchemaMigrator(dm.config.solr)
    logger.info("Running/waiting for solr schema migration")
    await migrator.migrate(all_migrations)
    while True:
        async with DefaultSolrClient(dm.config.solr) as client:
            await search_core.update_solr(dm.search_updates_repo, client, 20)
        await asyncio.sleep(1)


async def send_metrics_to_posthog(dm: DependencyManager) -> None:
    """Send pending product metrics to posthog."""
    from posthog import Posthog

    posthog = Posthog(
        api_key=dm.config.posthog.api_key,
        host=dm.config.posthog.host,
        sync_mode=True,
        super_properties={"environment": dm.config.posthog.environment},
    )

    while True:
        try:
            metrics = dm.metrics_repo.get_unprocessed_metrics()

            processed_ids = []
            async for metric in metrics:
                try:
                    if metric.event == MetricsEvent.identify_user.value:
                        posthog.identify(
                            distinct_id=metric.anonymous_user_id,
                            timestamp=metric.timestamp,
                            properties=metric.metadata_ or {},
                            # This is sent to avoid duplicate events if multiple instances of data service are running.
                            # Posthog deduplicates events with the same timestamp, distinct_id, event, and uuid fields:
                            # https://github.com/PostHog/posthog/issues/17211#issuecomment-1723136534
                            uuid=metric.id.to_uuid4(),
                        )
                    else:
                        posthog.capture(
                            distinct_id=metric.anonymous_user_id,
                            timestamp=metric.timestamp,
                            event=metric.event,
                            properties=metric.metadata_ or {},
                            # This is sent to avoid duplicate events if multiple instances of data service are running.
                            # Posthog deduplicates events with the same timestamp, distinct_id, event, and uuid fields:
                            # https://github.com/PostHog/posthog/issues/17211#issuecomment-1723136534
                            uuid=metric.id.to_uuid4(),
                        )
                except Exception as e:
                    logger.error(f"Failed to process metrics event {metric.id}: {e}")
                else:
                    processed_ids.append(metric.id)

            await dm.metrics_repo.delete_processed_metrics(processed_ids)
        except (asyncio.CancelledError, KeyboardInterrupt) as e:
            logger.warning(f"Exiting: {e}")
            return
        else:
            # NOTE: Sleep 10 seconds between processing cycles
            await asyncio.sleep(10)


async def generate_user_namespaces(dm: DependencyManager) -> None:
    """Generate namespaces for users if there are none."""
    while True:
        try:
            await dm.group_repo.generate_user_namespaces()
        except (asyncio.CancelledError, KeyboardInterrupt) as e:
            logger.warning(f"Exiting: {e}")
        else:
            await asyncio.sleep(dm.config.short_task_period_s)


async def sync_user_namespaces(dm: DependencyManager) -> None:
    """Lists all user namespaces in the database and adds them to Authzed and the event queue."""
    user_namespaces = dm.group_repo._get_user_namespaces()
    logger.info("Start syncing user namespaces to the authorization DB and message queue")
    num_authz: int = 0
    num_events: int = 0
    num_total: int = 0
    async for user_namespace in user_namespaces:
        num_total += 1
        authz_change = dm.authz._add_user_namespace(user_namespace.namespace)
        session = dm.config.db.async_session_maker()
        tx = session.begin()
        await tx.start()
        try:
            await dm.authz.client.WriteRelationships(authz_change.apply)
            num_authz += 1
        except Exception as err:
            # NOTE: We do not roll back the authz changes here because it is OK if something is in Authz DB
            # but not in the message queue but not vice versa.
            logger.error(f"Failed to sync user namespace {user_namespace} because {err}")
            await tx.rollback()
        else:
            await tx.commit()
        finally:
            await session.close()
    logger.info(f"Wrote authorization changes for {num_authz}/{num_total} user namespaces")
    logger.info(f"Wrote to event queue database for {num_events}/{num_total} user namespaces")


async def bootstrap_user_namespaces(dm: DependencyManager) -> None:
    """Synchronize user namespaces to the authorization database only if none are already present."""
    while True:
        try:
            rels = aiter(
                dm.authz.client.ReadRelationships(
                    ReadRelationshipsRequest(
                        relationship_filter=RelationshipFilter(
                            resource_type=ResourceType.user_namespace.value, optional_relation=_Relation.owner.value
                        )
                    )
                )
            )
            num_rels = 0
            for _ in range(5):
                if await anext(rels, None) is not None:
                    num_rels += 1
            if num_rels >= 5:
                logger.info(
                    "Found at least 5 user namespace in the authorization database, "
                    "will not sync user namespaces to authorization."
                )
                return
            await sync_user_namespaces(dm)
        except (asyncio.CancelledError, KeyboardInterrupt) as e:
            logger.warning(f"Exiting: {e}")
        else:
            if dm.config.dummy_stores:
                # only run once in tests
                return
            await asyncio.sleep(dm.config.short_task_period_s)


async def fix_mismatched_project_namespace_ids(dm: DependencyManager) -> None:
    """Fixes a problem where the project namespace relationship for projects has the wrong group ID."""
    while True:
        try:
            api_user = InternalServiceAdmin(id=ServiceAdminId.migrations)
            res = dm.authz.client.ReadRelationships(
                ReadRelationshipsRequest(
                    consistency=Consistency(fully_consistent=True),
                    relationship_filter=RelationshipFilter(
                        resource_type=ResourceType.project,
                        optional_relation=_Relation.project_namespace.value,
                        optional_subject_filter=SubjectFilter(subject_type=ResourceType.group.value),
                    ),
                )
            )
            async for rel in res:
                logger.info(f"Checking project namespace - group relation {rel} for correct group ID")
                project_id = rel.relationship.resource.object_id
                try:
                    project = await dm.project_repo.get_project(api_user, project_id)
                except errors.MissingResourceError:
                    logger.info(f"Couldn't find project {project_id}, deleting relation")
                    await dm.authz.client.WriteRelationships(
                        WriteRelationshipsRequest(
                            updates=[
                                RelationshipUpdate(
                                    operation=RelationshipUpdate.OPERATION_DELETE,
                                    relationship=rel.relationship,
                                ),
                            ]
                        )
                    )
                    continue

                if project.namespace.kind != NamespaceKind.group:
                    continue
                correct_group_id = project.namespace.underlying_resource_id
                authzed_group_id = rel.relationship.subject.object.object_id
                if authzed_group_id != correct_group_id:
                    logger.info(
                        f"The project namespace ID in Authzed {authzed_group_id} "
                        f"does not match the expected group ID {correct_group_id}, correcting it..."
                    )
                    await dm.authz.client.WriteRelationships(
                        WriteRelationshipsRequest(
                            updates=[
                                RelationshipUpdate(
                                    operation=RelationshipUpdate.OPERATION_TOUCH,
                                    relationship=Relationship(
                                        resource=rel.relationship.resource,
                                        relation=rel.relationship.relation,
                                        subject=SubjectReference(
                                            object=ObjectReference(
                                                object_type=ResourceType.group.value, object_id=str(correct_group_id)
                                            )
                                        ),
                                    ),
                                ),
                                RelationshipUpdate(
                                    operation=RelationshipUpdate.OPERATION_DELETE,
                                    relationship=rel.relationship,
                                ),
                            ]
                        )
                    )
        except (asyncio.CancelledError, KeyboardInterrupt) as e:
            logger.warning(f"Exiting: {e}")
        else:
            if dm.config.dummy_stores:
                # only run once in tests
                return
            await asyncio.sleep(dm.config.short_task_period_s)


async def migrate_groups_make_all_public(dm: DependencyManager) -> None:
    """Update existing groups to make them public."""
    while True:
        try:
            all_groups = dm.authz.client.ReadRelationships(
                ReadRelationshipsRequest(
                    relationship_filter=RelationshipFilter(
                        resource_type=ResourceType.group.value,
                        optional_relation=_Relation.group_platform.value,
                    )
                )
            )
            all_group_ids: set[str] = set()
            async for group in all_groups:
                all_group_ids.add(group.relationship.resource.object_id)
            logger.info(f"All groups = {len(all_group_ids)}")
            logger.info(f"All groups = {all_group_ids}")

            public_groups = dm.authz.client.LookupResources(
                LookupResourcesRequest(
                    resource_object_type=ResourceType.group.value,
                    permission=Scope.READ.value,
                    subject=SubjectReference(object=_AuthzConverter.anonymous_user()),
                )
            )
            public_group_ids: set[str] = set()
            async for group in public_groups:
                public_group_ids.add(group.resource_object_id)
            logger.info(f"Public groups = {len(public_group_ids)}")
            logger.info(f"Public groups = {public_group_ids}")

            groups_to_process = all_group_ids - public_group_ids
            logger.info(f"Groups to process = {groups_to_process}")

            all_users = SubjectReference(object=_AuthzConverter.all_users())
            all_anon_users = SubjectReference(object=_AuthzConverter.anonymous_users())
            for group_id in groups_to_process:
                group_res = _AuthzConverter.group(ULID.from_str(group_id))
                all_users_are_viewers = Relationship(
                    resource=group_res,
                    relation=_Relation.public_viewer.value,
                    subject=all_users,
                )
                all_anon_users_are_viewers = Relationship(
                    resource=group_res,
                    relation=_Relation.public_viewer.value,
                    subject=all_anon_users,
                )
                authz_change = WriteRelationshipsRequest(
                    updates=[
                        RelationshipUpdate(operation=RelationshipUpdate.OPERATION_TOUCH, relationship=rel)
                        for rel in [all_users_are_viewers, all_anon_users_are_viewers]
                    ]
                )
                await dm.authz.client.WriteRelationships(authz_change)
                logger.info(f"Made group {group_id} public")
        except (asyncio.CancelledError, KeyboardInterrupt) as e:
            logger.warning(f"Exiting: {e}")
        else:
            if dm.config.dummy_stores:
                # only run once in tests
                return
            await asyncio.sleep(dm.config.short_task_period_s)


async def migrate_user_namespaces_make_all_public(dm: DependencyManager) -> None:
    """Update existing user namespaces to make them public."""
    while True:
        try:
            all_user_namespaces = dm.authz.client.ReadRelationships(
                ReadRelationshipsRequest(
                    relationship_filter=RelationshipFilter(
                        resource_type=ResourceType.user_namespace.value,
                        optional_relation=_Relation.user_namespace_platform.value,
                    )
                )
            )
            all_user_namespace_ids: set[str] = set()
            async for ns in all_user_namespaces:
                all_user_namespace_ids.add(ns.relationship.resource.object_id)
            logger.info(f"All user namespaces = {len(all_user_namespace_ids)}")
            logger.info(f"All user namespaces = {all_user_namespace_ids}")

            public_user_namespaces = dm.authz.client.LookupResources(
                LookupResourcesRequest(
                    resource_object_type=ResourceType.user_namespace.value,
                    permission=Scope.READ.value,
                    subject=SubjectReference(object=_AuthzConverter.anonymous_user()),
                )
            )
            public_user_namespace_ids: set[str] = set()
            async for ns in public_user_namespaces:
                public_user_namespace_ids.add(ns.resource_object_id)
            logger.info(f"Public user namespaces = {len(public_user_namespace_ids)}")
            logger.info(f"Public user namespaces = {public_user_namespace_ids}")

            namespaces_to_process = all_user_namespace_ids - public_user_namespace_ids
            logger.info(f"User namespaces to process = {namespaces_to_process}")

            all_users = SubjectReference(object=_AuthzConverter.all_users())
            all_anon_users = SubjectReference(object=_AuthzConverter.anonymous_users())
            for ns_id in namespaces_to_process:
                namespace_res = _AuthzConverter.user_namespace(ULID.from_str(ns_id))
                all_users_are_viewers = Relationship(
                    resource=namespace_res,
                    relation=_Relation.public_viewer.value,
                    subject=all_users,
                )
                all_anon_users_are_viewers = Relationship(
                    resource=namespace_res,
                    relation=_Relation.public_viewer.value,
                    subject=all_anon_users,
                )
                authz_change = WriteRelationshipsRequest(
                    updates=[
                        RelationshipUpdate(operation=RelationshipUpdate.OPERATION_TOUCH, relationship=rel)
                        for rel in [all_users_are_viewers, all_anon_users_are_viewers]
                    ]
                )
                await dm.authz.client.WriteRelationships(authz_change)
                logger.info(f"Made user namespace {ns_id} public")
        except (asyncio.CancelledError, KeyboardInterrupt) as e:
            logger.warning(f"Exiting: {e}")
        else:
            if dm.config.dummy_stores:
                # only run once in tests
                return
            await asyncio.sleep(dm.config.short_task_period_s)


async def users_sync(dm: DependencyManager) -> None:
    """Sync all users from keycloak."""
    while True:
        try:
            await dm.syncer.users_sync(dm.kc_api)

        except (asyncio.CancelledError, KeyboardInterrupt) as e:
            logger.warning(f"Exiting: {e}")
        else:
            await asyncio.sleep(dm.config.long_task_period_s)


async def events_sync(dm: DependencyManager) -> None:
    """Sync users DB from keycloak."""
    while True:
        try:
            await dm.syncer.events_sync(dm.kc_api)

        except (asyncio.CancelledError, KeyboardInterrupt) as e:
            logger.warning(f"Exiting: {e}")
        else:
            await asyncio.sleep(dm.config.long_task_period_s)


async def sync_admins_from_keycloak(dm: DependencyManager) -> None:
    """Sync all users from keycloak."""
    while True:
        try:
            await admin_sync.sync_admins_from_keycloak(dm.kc_api, dm.authz)

        except (asyncio.CancelledError, KeyboardInterrupt) as e:
            logger.warning(f"Exiting: {e}")
        else:
            await asyncio.sleep(dm.config.long_task_period_s)


async def initialize_session_environments(dm: DependencyManager) -> None:
    """Initialize session environments."""
    api_user = InternalServiceAdmin(id=ServiceAdminId.migrations)
    await dm.session_tasks.initialize_session_environments_task(requested_by=api_user)


async def activate_capacity_reservations(dm: DependencyManager) -> None:
    """Activate pending capacity reservation occurrences."""
    while True:
        try:
            await dm.capacity_reservation_tasks.activate_pending_occurrences_task()
        except (asyncio.CancelledError, KeyboardInterrupt) as e:
            logger.warning(f"Exiting: {e}")
        else:
            await asyncio.sleep(dm.config.x_short_task_period_s)


async def monitor_capacity_reservations(dm: DependencyManager) -> None:
    """Monitor active capacity reservation occurrences."""
    while True:
        try:
            await dm.capacity_reservation_tasks.monitor_active_occurrences_task()
        except (asyncio.CancelledError, KeyboardInterrupt) as e:
            logger.warning(f"Exiting: {e}")
        else:
            await asyncio.sleep(dm.config.x_short_task_period_s)


async def cleanup_orphaned_capacity_reservations(dm: DependencyManager) -> None:
    """Clean up capacity reservation deployments whose occurrences no longer exist."""
    while True:
        try:
            await dm.capacity_reservation_tasks.cleanup_orphaned_deployments_task()
        except (asyncio.CancelledError, KeyboardInterrupt) as e:
            logger.warning(f"Exiting: {e}")
        else:
            await asyncio.sleep(dm.config.x_short_task_period_s)


async def migrate_quota_priority_classes(dm: DependencyManager) -> None:
    """Update the priority classes and scopes of existing resource quotas and the default priority class."""
    if dm.config.dummy_stores:
        return
    while True:
        try:
            for cluster_id in await dm.resource_pool_query_repo.get_cluster_ids_without_quota():
                try:
                    await dm.quota_repo.ensure_default_priority_class(cluster_id)
                except Exception as e:
                    logger.warning(f"Could not ensure the default priority class in cluster {cluster_id}: {e}")
            for quota_id, cluster_id in await dm.resource_pool_query_repo.get_quota_ids():
                try:
                    await dm.quota_repo.migrate_quota(quota_id, cluster_id)
                except Exception as e:
                    logger.warning(f"Could not migrate quota {quota_id} in cluster {cluster_id}: {e}")
        except (asyncio.CancelledError, KeyboardInterrupt) as e:
            logger.warning(f"Exiting: {e}")
            return
        await asyncio.sleep(dm.config.long_task_period_s)


async def record_resource_requests(dm: DependencyManager) -> None:
    """Periodically record all resource requests."""
    interval_seconds = 600
    while True:
        await dm.resource_requests_recorder.record_resource_requests(timedelta(seconds=interval_seconds))
        await asyncio.sleep(interval_seconds)


def _extract_session_quota_metadata(session: K8sObject) -> tuple[str, str, int, int | None] | None:
    """Extract session name, user id, resource pool id and resource class id from an AmaltheaSession object."""
    manifest = session.manifest

    state = str(manifest.get("status", {}).get("state", "")).lower()
    if state != "running":
        return None

    labels = manifest.get("metadata", {}).get("labels", {})
    user_id = labels.get("renku.io/safe-username")
    if not user_id:
        return None

    annotations = manifest.get("metadata", {}).get("annotations", {})
    resource_pool_id_raw = annotations.get("renku.io/resource_pool_id")
    if resource_pool_id_raw is None:
        return None
    resource_pool_id = int(resource_pool_id_raw)

    resource_class_id_raw = annotations.get("renku.io/resource_class_id")
    resource_class_id = int(resource_class_id_raw) if resource_class_id_raw else None

    return session.name, user_id, resource_pool_id, resource_class_id


async def _check_session_quota_and_send_alerts(dm: DependencyManager) -> None:
    """Check all active sessions and send alerts if the remaining user quota is below threshold."""
    admin_user = InternalServiceAdmin(id=ServiceAdminId.capacity_reservation)
    session_filter = K8sObjectFilter(gvk=AMALTHEA_SESSION_GVK)

    async for session in dm.k8s_client.list(session_filter):
        try:
            metadata = _extract_session_quota_metadata(session)
            if not metadata:
                continue

            session_name, user_id, resource_pool_id, resource_class_id = metadata

            usage = await dm.resource_usage_service.get_running_week(resource_pool_id=resource_pool_id, user_id=user_id)
            if not usage:
                continue

            total_quota = get_effective_quota(usage.pool_limits.user_limit.value, usage.pool_limits.total_limit.value)
            if total_quota <= 0:
                continue

            usage_p = (usage.user_usage.cost.value / total_quota) * 100
            usage_threshold_p = 100 - dm.config.session_quota_alert_remaining_threshold_p
            if usage_p <= usage_threshold_p:
                continue

            # NOTE: Without the resource_class_id, we cannot calculate the remaining time or know if quota is enforced
            # on the resource class
            if resource_class_id:
                if usage.user_usage.cost.value >= total_quota:
                    message = f"Your session {session_name} in resource pool {resource_pool_id} has exhausted its quota"
                    log_message = (
                        f"Session {session_name} for user {user_id} has exhausted its quota in resource pool "
                        f"{resource_pool_id}"
                    )
                    title = "Quota exhausted"

                    # NOTE: Only hibernate the session if quota_enforced is set on the resource class
                    quota_enforced = await dm.resource_requests_repo.get_quota_enforced(resource_class_id)
                    if quota_enforced:
                        message = f"{message} and has been paused"
                        log_message = f"{log_message} and has been paused"
                        title = "Session paused due to quota exhaustion"
                        await dm.k8s_client.patch(session, {"spec": {"hibernated": True}})

                    hibernation_alert = UnsavedAlert(
                        user_id=user_id,
                        event_type="session_quota_exhausted",
                        session_name=session_name,
                        title=title,
                        message=message,
                    )
                    await dm.notifications_repo.create_or_update_alert(user=admin_user, alert=hibernation_alert)
                    logger.info(log_message)
                    continue

                resource_class_cost = await dm.resource_requests_repo.find_resource_class_costs(
                    resource_pool_id, resource_class_id
                )

                if resource_class_cost and resource_class_cost.cost.value > 0:
                    remaining_credits = total_quota - usage.user_usage.cost.value
                    remaining_minutes = (remaining_credits / resource_class_cost.cost.value) * 60
                    if remaining_minutes < dm.config.session_quota_alert_critical_m:
                        critical_alert = UnsavedAlert(
                            user_id=user_id,
                            event_type="session_quota_critically_low",
                            session_name=session_name,
                            title="Session quota expiring soon",
                            message=f"Your session in resource pool {resource_pool_id} will run out of quota in "
                            + f"approximately {remaining_minutes:.0f} minutes.",
                        )
                        await dm.notifications_repo.create_or_update_alert(user=admin_user, alert=critical_alert)
                        logger.info(f"Created critical quota alert for user {user_id}, session {session_name}")
                        continue

            alert = UnsavedAlert(
                user_id=user_id,
                event_type="session_quota_low",
                session_name=session_name,
                title="Session quota running low",
                message=f"You have used {usage_p:.1f}% of your quota in resource pool {resource_pool_id}.",
            )
            await dm.notifications_repo.create_or_update_alert(user=admin_user, alert=alert)
            logger.info(f"Created quota alert for user {user_id}, session {session_name}")
        except Exception as e:
            logger.warning(f"Failed to check quota for pod: {e}", exc_info=True)
            continue


async def monitor_session_quota_and_send_alerts(dm: DependencyManager) -> None:
    """Periodically check session quotas and send alerts when the remaining quota is low."""
    while True:
        try:
            await _check_session_quota_and_send_alerts(dm)
        except (asyncio.CancelledError, KeyboardInterrupt) as e:
            logger.warning(f"Exiting: {e}")
        else:
            await asyncio.sleep(dm.config.session_quota_alert_check_interval_s)


async def collect_persisted_logs(dm: DependencyManager) -> None:
    """Collect persisted logs from Loki."""
    while True:
        try:
            await dm.persisted_logs_collector.collect_persisted_logs()
        except Exception as e:
            logger.warning(f"Failed to collect persisted logs: {e}", exc_info=True)
        else:
            await asyncio.sleep(1)


async def purge_expired_persisted_logs(dm: DependencyManager) -> None:
    """Purge expired persisted logs from the database."""
    while True:
        try:
            await dm.persisted_logs_collector.purge_expired_logs()
        except Exception as e:
            logger.warning(f"Failed to purge expired persisted logs: {e}", exc_info=True)
        else:
            await asyncio.sleep(dm.config.long_task_period_s)


async def sync_project_storage_pvcs(dm: DependencyManager) -> None:
    """Sync the state of PVCs backing project storages.

    This sync only visits project storages with a provisioned PVC and
    where the actual size is not known yet.
    """
    while True:
        try:
            await dm.project_storage_sync_hanlder.sync_storages()
        except Exception as e:
            logger.warning(f"Failed to sync project storage PVCs: {e}", exc_info=True)
        else:
            await asyncio.sleep(dm.config.short_task_period_s)


async def full_sync_project_storage_pvcs(dm: DependencyManager) -> None:
    """Full sync of the state of PVCs backing project storages.

    This sync will visit all project storages with a provisioned PVC.
    """
    while True:
        try:
            await dm.project_storage_sync_hanlder.full_sync_storages()
        except Exception as e:
            logger.warning(f"Failed to full sync project storage PVCs: {e}", exc_info=True)
        else:
            await asyncio.sleep(dm.config.long_task_period_s)


def all_tasks(dm: DependencyManager) -> TaskDefininions:
    """A dict of task factories to be managed in main."""
    # Impl. note: We pass the entire config to the coroutines, because
    # should such a task fail it will be restarted, which means the
    # coroutine is re-created. In this case it might be better to also
    # re-create its entire state. If we pass already created
    # repositories or other services (and they are not stateless) we
    # might capture this state and possibly won't recover by
    # re-entering the coroutine.
    return TaskDefininions(
        {
            "update_search": lambda: update_search(dm),
            "send_product_metrics": lambda: send_metrics_to_posthog(dm),
            "generate_user_namespace": lambda: generate_user_namespaces(dm),
            "bootstrap_user_namespaces": lambda: bootstrap_user_namespaces(dm),
            "fix_mismatched_project_namespace_ids": lambda: fix_mismatched_project_namespace_ids(dm),
            "migrate_groups_make_all_public": lambda: migrate_groups_make_all_public(dm),
            "migrate_user_namespaces_make_all_public": lambda: migrate_user_namespaces_make_all_public(dm),
            "users_sync": lambda: users_sync(dm),
            "events_sync": lambda: events_sync(dm),
            "sync_admins_from_keycloak": lambda: sync_admins_from_keycloak(dm),
            "initialize_session_environments": lambda: initialize_session_environments(dm),
            "activate_capacity_reservations": lambda: activate_capacity_reservations(dm),
            "monitor_capacity_reservations": lambda: monitor_capacity_reservations(dm),
            "cleanup_orphaned_capacity_reservations": lambda: cleanup_orphaned_capacity_reservations(dm),
            "record_resource_requests": lambda: record_resource_requests(dm),
            "migrate_quota_priority_classes": lambda: migrate_quota_priority_classes(dm),
            "monitor_session_quota_and_send_alerts": lambda: monitor_session_quota_and_send_alerts(dm),
            "collect_persisted_logs": lambda: collect_persisted_logs(dm),
            "purge_expired_persisted_logs": lambda: purge_expired_persisted_logs(dm),
            "sync_project_storage_pvcs": lambda: sync_project_storage_pvcs(dm),
            "full_sync_project_storage_pvcs": lambda: full_sync_project_storage_pvcs(dm),
        }
    )
