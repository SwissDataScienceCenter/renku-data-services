"""Database access for project storage classes."""

from __future__ import annotations

from collections.abc import AsyncGenerator, AsyncIterator, Callable
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING, Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncScalarResult, AsyncSession
from sqlalchemy.orm import selectinload
from ulid import ULID

from renku_data_services import base_models, errors
from renku_data_services.app_config import logging
from renku_data_services.authz.authz import Authz, ResourceType
from renku_data_services.authz.models import Scope
from renku_data_services.base_models import RESET
from renku_data_services.crc import orm as rp_schemas
from renku_data_services.crc.db import StorageQuotaRepository
from renku_data_services.k8s.constants import ClusterId
from renku_data_services.k8s.models import K8sPersistentVolumeClaimV2
from renku_data_services.project import orm as project_schemas
from renku_data_services.storage import constants, models
from renku_data_services.storage import orm as schemas

if TYPE_CHECKING:
    from renku_data_services.notebooks.api.classes.k8s_client import NotebookK8sClient

logger = logging.getLogger(__name__)


class ProjectStorageV2Repository:
    """Repository for project storages v2."""

    def __init__(
        self, session_maker: Callable[..., AsyncSession], storage_quota_repo: StorageQuotaRepository, authz: Authz
    ) -> None:
        self.session_maker = session_maker
        self.storage_quota_repo = storage_quota_repo
        self.authz = authz

    async def get_all_project_storages(
        self,
        session: AsyncSession,
        user: base_models.APIUser,
        project_id: ULID | None = None,
        storage_quota_id: ULID | None = None,
    ) -> AsyncIterator[models.ProjectStorageV2]:
        """Get all visible project storages from the database.

        The result can be filtered with project_id and storage_quota_id.
        """
        stream = await self._get_all_project_storages_orm(
            session=session, user=user, project_id=project_id, storage_quota_id=storage_quota_id
        )
        async for storage_orm in stream:
            yield storage_orm.dump()

    async def _get_all_project_storages_orm(
        self,
        session: AsyncSession,
        user: base_models.APIUser,
        project_id: ULID | None = None,
        storage_quota_id: ULID | None = None,
    ) -> AsyncScalarResult[schemas.ProjectStorageV2ORM]:
        project_ids: list[str]
        if project_id:
            authorized = await self.authz.has_permission(user, ResourceType.project, project_id, Scope.READ)
            project_ids = [str(project_id)] if authorized else []
        else:
            project_ids = await self.authz.resources_with_permission(user, user.id, ResourceType.project, Scope.READ)
        stmt = select(schemas.ProjectStorageV2ORM).order_by(schemas.ProjectStorageV2ORM.id.asc())
        stmt = stmt.where(schemas.ProjectStorageV2ORM.project_id.in_(project_ids))
        if storage_quota_id:
            stmt = stmt.where(schemas.ProjectStorageV2ORM.storage_quota_id == storage_quota_id)
        return await session.stream_scalars(stmt)

    async def get_project_storage_or_none(
        self, session: AsyncSession, user: base_models.APIUser, storage_id: ULID
    ) -> models.ProjectStorageV2 | None:
        """Get a project storage from the database."""
        storage_orm = await self._get_project_storage_or_none_orm(session=session, user=user, storage_id=storage_id)
        return storage_orm.dump() if storage_orm is not None else None

    async def get_project_storage(
        self, session: AsyncSession, user: base_models.APIUser, storage_id: ULID
    ) -> models.ProjectStorageV2:
        """Get a project storage from the database."""
        storage = await self.get_project_storage_or_none(session=session, user=user, storage_id=storage_id)
        if storage is None:
            raise errors.MissingResourceError(
                message=f"Project storage with ID '{str(storage_id)}' does not exist or you do not have access to it."
            )
        return storage

    async def _get_project_storage_or_none_orm(
        self, session: AsyncSession, user: base_models.APIUser, storage_id: ULID
    ) -> schemas.ProjectStorageV2ORM | None:
        stmt = select(schemas.ProjectStorageV2ORM).where(schemas.ProjectStorageV2ORM.id == storage_id)
        res = await session.scalars(stmt)
        storage_orm = res.one_or_none()
        if storage_orm is None:
            return None
        authorized = await self.authz.has_permission(user, ResourceType.project, storage_orm.project_id, Scope.READ)
        return storage_orm if authorized else None

    async def get_project_storage_from_project_id_or_none(
        self, session: AsyncSession, user: base_models.APIUser, project_id: ULID
    ) -> models.ProjectStorageV2 | None:
        """Get the unique project storage linked to a specific project ID from the database."""
        storage_orm = await self._get_project_storage_from_project_id_or_none_orm(
            session=session, user=user, project_id=project_id
        )
        return storage_orm.dump() if storage_orm is not None else None

    async def _get_project_storage_from_project_id_or_none_orm(
        self, session: AsyncSession, user: base_models.APIUser, project_id: ULID
    ) -> schemas.ProjectStorageV2ORM | None:
        authorized = await self.authz.has_permission(user, ResourceType.project, project_id, Scope.READ)
        if not authorized:
            return None
        stmt = select(schemas.ProjectStorageV2ORM).where(schemas.ProjectStorageV2ORM.project_id == project_id)
        res = await session.scalars(stmt)
        return res.one_or_none()

    async def insert_project_storage(
        self, session: AsyncSession, user: base_models.APIUser, project_storage: models.UnsavedProjectStorageV2
    ) -> models.ProjectStorageV2:
        """Insert a new project storage into the database."""
        if user.id is None:
            raise errors.ForbiddenError(message="You do not have the required permissions for this operation.")

        project_id = project_storage.project_id
        project_orm = self._get_project_orm_or_none(session=session, user=user, project_id=project_id)
        if project_orm is None:
            raise errors.MissingResourceError(
                message=f"Project with ID '{project_id}' does not exist or you do not have access to it."
            )

        authorized = await self.authz.has_permission(user, ResourceType.project, project_id, Scope.DELETE)
        if not authorized:
            raise errors.ForbiddenError(
                message=f"You do not have the required permissions to add storage to project '{project_id}'."
            )

        existing_storage_orm = await self._get_existing_project_storage_or_none_orm(
            session=session, user=user, project_id=project_id
        )
        if existing_storage_orm:
            raise errors.ValidationError(message=f"There is already a project storage for project '{project_id}'.")

        storage_quota = await self.storage_quota_repo.get_storage_quota(
            session=session, user=user, storage_quota_id=project_storage.storage_quota_id
        )
        if project_storage.requested_size_bytes < storage_quota.storage_flavor.min_size_bytes:
            raise errors.ValidationError(
                message=f"The requested storage size ({project_storage.requested_size_bytes}) "
                f"for project '{project_id}' "
                f"is lower than the minimum size of {storage_quota.storage_flavor.min_size_bytes}."
            )
        if project_storage.requested_size_bytes > storage_quota.max_size_bytes:
            raise errors.ValidationError(
                message=f"The requested storage size ({project_storage.requested_size_bytes}) "
                f"for project '{project_id}' "
                f"is higher than the maximum size of {storage_quota.max_size_bytes}."
            )
        # Validate that there is enough free space in the quota
        resources = await self.storage_quota_repo.get_storage_quota_resources(
            session=session, user=user, storage_quota_id=project_storage.storage_quota_id
        )
        if project_storage.requested_size_bytes > resources.free_size_bytes:
            raise errors.ValidationError(
                message=f"The requested storage size ({project_storage.requested_size_bytes}) "
                f"for project '{project_id}' "
                f"is higher than the remaining size {resources.free_size_bytes} in the quota."
            )

        storage_orm = schemas.ProjectStorageV2ORM(
            project_id=project_id,
            storage_quota_id=storage_quota.id,
            requested_size=project_storage.requested_size_bytes,
            actual_size=None,
            mount_path=project_storage.mount_path,
            k8s_pvc_name=None,
            k8s_pvc_status=None,
            created_by_id=user.id,
        )

        session.add(storage_orm)
        await session.flush()
        return storage_orm.dump()

    async def _get_project_orm_or_none(
        self, session: AsyncSession, user: base_models.APIUser, project_id: ULID
    ) -> project_schemas.ProjectORM | None:
        authorized = await self.authz.has_permission(user, ResourceType.project, project_id, Scope.READ)
        if not authorized:
            return None
        stmt = select(project_schemas.ProjectORM).where(project_schemas.ProjectORM.id == project_id)
        res = await session.scalars(stmt)
        return res.one_or_none()

    async def _get_existing_project_storage_or_none_orm(
        self, session: AsyncSession, user: base_models.APIUser, project_id: ULID
    ) -> schemas.ProjectStorageV2ORM | None:
        stmt = select(schemas.ProjectStorageV2ORM).where(schemas.ProjectStorageV2ORM.project_id == project_id)
        res = await session.scalars(stmt)
        return res.one_or_none()

    async def get_or_create_backing_pvc(
        self,
        k8s_client: NotebookK8sClient,
        session: AsyncSession,
        user: base_models.APIUser,
        storage_id: ULID,
        expected_cluster_id: ClusterId,
    ) -> models.ProjectStorageV2:
        """Get or create the Persistent Volume Claim backing a project storage.

        The expected_cluster_id attribute must correspond to the same cluster where the PVC will be used.
        """
        storage_orm = await self._get_project_storage_or_none_orm(session=session, user=user, storage_id=storage_id)
        if storage_orm is None:
            raise errors.MissingResourceError(
                message=f"Project storage with ID '{str(storage_id)}' does not exist or you do not have access to it."
            )

        # Get the storage class, resource pool and cluster for the project storage
        # NOTE: no authorization: the user can see the storage so we MUST determine the correct attributes for it
        sq_orm = await self._get_storage_quota_and_resource_pool_without_authz_or_none_orm(
            session=session, storage_quota_id=storage_orm.storage_quota_id
        )
        if sq_orm is None:
            raise errors.ProgrammingError(
                message=f"Storage quota with ID '{storage_orm.storage_quota_id}' does not exist "
                f"from project storage '{storage_id}'."
            )
        rp_orm = sq_orm.resource_pool
        cluster_id = ClusterId(rp_orm.cluster_id) if rp_orm.cluster_id is not None else None
        cluster = await k8s_client.cluster_by_id(cluster_id=cluster_id)
        if cluster.id != expected_cluster_id:
            raise errors.ValidationError(
                message=f"Project storage with ID '{storage_id}' cannot be used in cluster '{expected_cluster_id}'."
            )
        namespace = cluster.namespace

        # Check if the PVC should already exist
        if storage_orm.k8s_pvc_name:
            meta = K8sPersistentVolumeClaimV2.meta(
                name=storage_orm.k8s_pvc_name, namespace=namespace, cluster_id=cluster.id
            )
            pvc = await k8s_client.get_persistent_volume_claim_v2(meta)
            if pvc is None:
                raise errors.ProgrammingError(
                    message=f"Storage quota with ID '{storage_orm.storage_quota_id}' has lost its persistent volume."
                )
            # Update the storage attributes from k8s
            async with self._with_locked_project_storage(session=session, storage_orm=storage_orm) as locked_orm:
                locked_orm.k8s_pvc_status = pvc.get_status()
                locked_orm.actual_size = pvc.get_actual_size()
                await session.flush()
                await session.refresh(locked_orm)
                return locked_orm.dump()

        # Create the PVC
        async with self._with_locked_project_storage(session=session, storage_orm=storage_orm) as locked_orm:
            k8s_pvc_name = f"{constants.PROJECT_STORAGE_V2_PVC_PREFIX}-{str(locked_orm.id).lower()}"
            new_pvc = K8sPersistentVolumeClaimV2.new(
                name=k8s_pvc_name,
                namespace=namespace,
                cluster=cluster.id,
                access_modes=["ReadWriteMany"],
                storage_class_name=sq_orm.storage_flavor.k8s_storage_class_name,
                size=locked_orm.requested_size,
                labels=dict(),
                annotations={
                    "renku.io/storage_id": str(locked_orm.id),
                    "renku.io/project_id": str(locked_orm.project_id),
                    "renku.io/resource_pool_id": str(rp_orm.id),
                    "renku.io/storage_quota_id": str(sq_orm.id),
                },
            )
            pvc = await k8s_client.create_persistent_volume_claim_v2(new_pvc)
            locked_orm.k8s_pvc_name = k8s_pvc_name
            locked_orm.k8s_pvc_status = pvc.get_status()
            locked_orm.actual_size = pvc.get_actual_size()
            await session.flush()
            await session.refresh(locked_orm)
            return locked_orm.dump()

    @asynccontextmanager
    async def _with_locked_project_storage(
        self, session: AsyncSession, storage_orm: schemas.ProjectStorageV2ORM
    ) -> AsyncGenerator[schemas.ProjectStorageV2ORM]:
        """Lock a project storage for updates."""
        stmt = (
            select(schemas.ProjectStorageV2ORM)
            .where(schemas.ProjectStorageV2ORM.id == storage_orm.id)
            .with_for_update(key_share=True)
        )
        res = await session.scalars(stmt)
        locked_orm = res.one()
        yield locked_orm
        await session.flush()

    async def _get_storage_quota_and_resource_pool_without_authz_or_none_orm(
        self, session: AsyncSession, storage_quota_id: ULID
    ) -> rp_schemas.StorageQuotaORM | None:
        stmt = (
            select(rp_schemas.StorageQuotaORM)
            .where(rp_schemas.StorageQuotaORM.id == storage_quota_id)
            .options(selectinload(schemas.StorageQuotaORM.resource_pool))
        )
        res = await session.scalars(stmt)
        return res.one_or_none()

    async def handle_project_storage_for_session(
        self,
        k8s_client: NotebookK8sClient,
        user: base_models.APIUser,
        project_id: ULID,
        expected_cluster_id: ClusterId,
    ) -> models.ProjectStorageV2 | None:
        """Handle project storage for a session.

        If project storage exists for the given project_id, then ensure
        that a Persistent Volume Claim exists in Kubernetes and return updated project storage.
        The session will run in the cluster identified by expected_cluster_id:
        this method will raise an error if the project storage exists in a
        different Kubernetes cluster.

        If there is no project storage, return None.
        """
        async with self.session_maker() as session, session.begin():
            storage = await self.get_project_storage_from_project_id_or_none(
                session=session,
                user=user,
                project_id=project_id,
            )
            if storage is None:
                return None
            storage_with_pvc = await self.get_or_create_backing_pvc(
                k8s_client=k8s_client,
                session=session,
                user=user,
                storage_id=storage.id,
                expected_cluster_id=expected_cluster_id,
            )
            return storage_with_pvc

    async def update_project_storage(
        self,
        k8s_client: NotebookK8sClient,
        session: AsyncSession,
        user: base_models.APIUser,
        storage_id: ULID,
        patch: models.ProjectStorageV2Patch,
        etag: str,
    ) -> models.ProjectStorageV2:
        """Update a project storage in the database."""
        storage_orm = await self._get_project_storage_or_none_orm(session=session, user=user, storage_id=storage_id)
        if storage_orm is None:
            raise errors.MissingResourceError(
                message=f"Project storage with ID '{str(storage_id)}' does not exist or you do not have access to it."
            )
        authorized = await self.authz.has_permission(user, ResourceType.project, storage_orm.project_id, Scope.DELETE)
        if not authorized:
            raise errors.ForbiddenError(
                message="You do not have the required permissions to update storage "
                f"from project '{storage_orm.project_id}'."
            )
        # TODO: check unsafe updates

        current_etag = storage_orm.dump().etag
        if current_etag != etag:
            raise errors.ConflictError(message=f"Current ETag is {current_etag}, not {etag}.")

        # Get the storage class, resource pool and cluster for the project storage
        # NOTE: no authorization: the user can delete the storage so we MUST determine the correct attributes for it
        sq_orm = await self._get_storage_quota_and_resource_pool_without_authz_or_none_orm(
            session=session, storage_quota_id=storage_orm.storage_quota_id
        )
        if sq_orm is None:
            raise errors.ProgrammingError(
                message=f"Storage quota with ID '{storage_orm.storage_quota_id}' does not exist "
                f"from project storage '{storage_id}'."
            )
        rp_orm = sq_orm.resource_pool
        cluster_id = ClusterId(rp_orm.cluster_id) if rp_orm.cluster_id is not None else None
        cluster = await k8s_client.cluster_by_id(cluster_id=cluster_id)
        namespace = cluster.namespace

        if patch.requested_size_bytes is not None and patch.requested_size_bytes != storage_orm.requested_size:
            # Validate that there is enough free space in the quota
            current_size = storage_orm.requested_size
            if (
                storage_orm.k8s_pvc_name
                and storage_orm.actual_size is not None
                and storage_orm.actual_size > current_size
            ):
                current_size = storage_orm.actual_size
            if patch.requested_size_bytes > current_size:
                increment_size = patch.requested_size_bytes - current_size
                resources = await self.storage_quota_repo.get_storage_quota_resources(
                    session=session, user=user, storage_quota_id=storage_orm.storage_quota_id
                )
                if increment_size > resources.free_size_bytes:
                    raise errors.ValidationError(
                        message=f"The requested storage size extension ({increment_size}) "
                        f"for project '{storage_orm.project_id}' "
                        f"is higher than the remaining size {resources.free_size_bytes} in the quota."
                    )

            async with self._with_locked_project_storage(session=session, storage_orm=storage_orm) as locked_orm:
                if locked_orm.k8s_pvc_name:
                    current_size = locked_orm.requested_size
                    if (
                        locked_orm.k8s_pvc_name
                        and locked_orm.actual_size is not None
                        and locked_orm.actual_size > current_size
                    ):
                        current_size = locked_orm.actual_size
                    if patch.requested_size_bytes < current_size:
                        raise errors.ValidationError(
                            message="The storage cannot be downsized "
                            f"({locked_orm.requested_size} -> {patch.requested_size_bytes}), only extended."
                        )

                    meta = K8sPersistentVolumeClaimV2.meta(
                        name=locked_orm.k8s_pvc_name, namespace=namespace, cluster_id=cluster.id
                    )
                    new_size_str = f"{patch.requested_size_bytes.to_gibi()}Gi"
                    k8s_pvc_patch: dict[str, Any] = {"spec": {"resources": {"requests": {"storage": new_size_str}}}}
                    pvc = await k8s_client.patch_persistent_volume_claim_v2(meta, k8s_pvc_patch)
                    locked_orm.k8s_pvc_status = pvc.get_status()
                locked_orm.requested_size = patch.requested_size_bytes
                locked_orm.actual_size = None
                await session.flush()
                await session.refresh(locked_orm)

        if patch.mount_path is not None:
            storage_orm.mount_path = patch.mount_path

        if patch.unsafe_project_id is not None and patch.unsafe_project_id != storage_orm.project_id:
            storage_orm.project_id = patch.unsafe_project_id
            await session.flush()
            await session.refresh(storage_orm)
            # NOTE: Update the PVC after flushing: if the `project_id` foreign key does not exist,
            # the transaction is aborted before we patch the annotations in Kubernetes
            if storage_orm.k8s_pvc_name:
                meta = K8sPersistentVolumeClaimV2.meta(
                    name=storage_orm.k8s_pvc_name, namespace=namespace, cluster_id=cluster.id
                )
                k8s_pvc_patch = {
                    "metadata": {
                        "annotations": {
                            "renku.io/project_id": str(storage_orm.project_id),
                        },
                    }
                }
                pvc = await k8s_client.patch_persistent_volume_claim_v2(meta, k8s_pvc_patch)

        if patch.unsafe_storage_quota_id is not None and patch.unsafe_storage_quota_id != storage_orm.storage_quota_id:
            # Chech that we do not move across clusters
            new_sq_orm = await self._get_storage_quota_and_resource_pool_without_authz_or_none_orm(
                session=session, storage_quota_id=patch.unsafe_storage_quota_id
            )
            if new_sq_orm is None:
                raise errors.ProgrammingError(
                    message=f"Storage quota with ID '{patch.unsafe_storage_quota_id}' does not exist."
                )
            new_rp_orm = new_sq_orm.resource_pool
            new_cluster_id = ClusterId(new_rp_orm.cluster_id) if new_rp_orm.cluster_id is not None else None
            new_cluster = await k8s_client.cluster_by_id(cluster_id=new_cluster_id)
            if new_cluster.id != cluster.id:
                raise errors.ValidationError(
                    message="The storage with ID '{storage_id}' cannot be moved to a different cluster "
                    f"({str(cluster.id)} -> {str(new_cluster.id)})."
                )

            storage_orm.storage_quota_id = patch.unsafe_storage_quota_id
            await session.flush()
            await session.refresh(storage_orm)
            # NOTE: Update the PVC after flushing: if the `storage_quota_id` foreign key does not exist,
            # the transaction is aborted before we patch the annotations in Kubernetes
            if storage_orm.k8s_pvc_name:
                meta = K8sPersistentVolumeClaimV2.meta(
                    name=storage_orm.k8s_pvc_name, namespace=namespace, cluster_id=cluster.id
                )
                k8s_pvc_patch = {
                    "metadata": {
                        "annotations": {
                            "renku.io/resource_pool_id": str(rp_orm.id),
                            "renku.io/storage_quota_id": str(sq_orm.id),
                        },
                    }
                }
                pvc = await k8s_client.patch_persistent_volume_claim_v2(meta, k8s_pvc_patch)

        if patch.unsafe_k8s_pvc_name is not None and patch.unsafe_k8s_pvc_name != storage_orm.k8s_pvc_name:
            storage_orm.k8s_pvc_name = patch.unsafe_k8s_pvc_name if patch.unsafe_k8s_pvc_name is not RESET else None
            storage_orm.actual_size = None
            storage_orm.k8s_pvc_status = None

        await session.flush()
        await session.refresh(storage_orm)
        return storage_orm.dump()

    async def delete_project_storage(
        self,
        k8s_client: NotebookK8sClient,
        session: AsyncSession,
        user: base_models.APIUser,
        storage_id: ULID,
    ) -> None:
        """Delete a project storage from the database."""
        storage_orm = await self._get_project_storage_or_none_orm(session=session, user=user, storage_id=storage_id)
        if storage_orm is None:
            return None
        authorized = await self.authz.has_permission(user, ResourceType.project, storage_orm.project_id, Scope.DELETE)
        if not authorized:
            raise errors.ForbiddenError(
                message="You do not have the required permissions to remove storage "
                f"from project '{storage_orm.project_id}'."
            )

        # Get the storage class, resource pool and cluster for the project storage
        # NOTE: no authorization: the user can delete the storage so we MUST determine the correct attributes for it
        sq_orm = await self._get_storage_quota_and_resource_pool_without_authz_or_none_orm(
            session=session, storage_quota_id=storage_orm.storage_quota_id
        )
        if sq_orm is None:
            raise errors.ProgrammingError(
                message=f"Storage quota with ID '{storage_orm.storage_quota_id}' does not exist "
                f"from project storage '{storage_id}'."
            )
        rp_orm = sq_orm.resource_pool
        cluster_id = ClusterId(rp_orm.cluster_id) if rp_orm.cluster_id is not None else None
        cluster = await k8s_client.cluster_by_id(cluster_id=cluster_id)
        namespace = cluster.namespace

        async with self._with_locked_project_storage(session=session, storage_orm=storage_orm) as locked_orm:
            if locked_orm.k8s_pvc_name:
                meta = K8sPersistentVolumeClaimV2.meta(
                    name=locked_orm.k8s_pvc_name, namespace=namespace, cluster_id=cluster.id
                )
                await k8s_client.delete_persistent_volume_claim_v2(meta)

            await session.delete(locked_orm)
            await session.flush()

        return None
