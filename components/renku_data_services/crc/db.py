"""Adapter based on SQLAlchemy.

These adapters currently do a few things (1) generate SQL queries, (2) apply resource access controls,
(3) fetch the SQL results and (4) format them into a workable representation. In the future and as the code
grows it is worth looking into separating this functionality into separate classes rather than having
it all in one place.
"""

from __future__ import annotations

import os
from asyncio import gather
from collections.abc import AsyncGenerator, AsyncIterator, Callable, Collection, Coroutine, Sequence
from dataclasses import asdict, dataclass, field, replace
from functools import wraps
from typing import TYPE_CHECKING, Any, Concatenate, Optional, ParamSpec, TypeVar
from uuid import uuid4

from sqlalchemy import NullPool, delete, false, select, true
from sqlalchemy.ext.asyncio import AsyncScalarResult, AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import contains_eager, joinedload, selectinload
from sqlalchemy.sql import Select, or_
from ulid import ULID

import renku_data_services.base_models as base_models
from renku_data_services import errors
from renku_data_services.app_config import logging
from renku_data_services.authz.authz import Authz, AuthzOperation
from renku_data_services.authz.models import Change, Member, MembershipChange, Role, Scope
from renku_data_services.base_models import RESET
from renku_data_services.base_models.bytesize import ByteSize
from renku_data_services.base_models.core import ResetType, ResourceType, Slug
from renku_data_services.connected_services.models import ConnectionStatus
from renku_data_services.connected_services.orm import OAuth2ClientORM, OAuth2ConnectionORM
from renku_data_services.crc import models
from renku_data_services.crc import orm as schemas
from renku_data_services.crc.constants import (
    DEFAULT_SESSION_PRIORITY_CLASS,
    PREEMPTIBLE_PRIORITY_VALUE,
    SESSION_PRIORITY_VALUE,
)
from renku_data_services.crc.core import (
    calculate_usage_hours,
    validate_resource_class_update,
    validate_resource_pool_update,
)
from renku_data_services.crc.models import (
    ClusterPatch,
    ClusterSettings,
    MemberType,
    ResourcePoolMemberIdentifier,
    SavedClusterSettings,
    SessionProtocol,
    SshKeyPair,
)
from renku_data_services.crc.orm import ClusterORM, ClusterSshSettingsORM
from renku_data_services.crc.remote_cluster import RemoteClusterSshSetup
from renku_data_services.k8s.client_interfaces import PriorityClassClient, ResourceQuotaClient
from renku_data_services.k8s.config import ClusterInfo
from renku_data_services.k8s.constants import DEFAULT_K8S_CLUSTER, ClusterId
from renku_data_services.k8s.models import DeletePropagationPolicy, K8sPriorityClass
from renku_data_services.resource_usage.core import ResourceUsageService
from renku_data_services.resource_usage.db import ResourceRequestsRepo
from renku_data_services.storage import orm as storage_schemas
from renku_data_services.users.db import UserRepo
from renku_data_services.utils.core import with_db_transaction

if TYPE_CHECKING:
    from renku_data_services.namespace.db import GroupRepository
    from renku_data_services.project.db import ProjectRepository

logger = logging.getLogger(__name__)


class _Base:
    def __init__(self, session_maker: Callable[..., AsyncSession], quotas_repo: QuotaRepository, authz: Authz) -> None:
        self.session_maker = session_maker
        self.quotas_repo = quotas_repo
        self.authz: Authz = authz


_ORM = TypeVar("_ORM", schemas.ResourcePoolORM, schemas.ResourceClassORM, schemas.StorageQuotaORM)


async def _filter_by_authz(
    api_user: base_models.APIUser,
    stmt: Select[tuple[_ORM]],
    authz: Authz | None,
) -> Select[tuple[_ORM]]:
    """Modifies a select query to list resource pools based on whether the user is logged in or not."""
    output = stmt
    if api_user.is_admin:
        return output
    if authz is None:
        raise errors.ProgrammingError(message="Authz must be set for non admin request")
    allowed_resource_pools = await authz.resources_with_permission(
        api_user, api_user.id, ResourceType.resource_pool, Scope.READ
    )
    allowed_ids = [int(id) for id in allowed_resource_pools]
    output = output.where(schemas.ResourcePoolORM.id.in_(allowed_ids))
    return output


_P = ParamSpec("_P")
_T = TypeVar("_T")


def _only_admins(
    f: Callable[Concatenate[Any, _P], Coroutine[Any, Any, _T]],
) -> Callable[Concatenate[Any, _P], Coroutine[Any, Any, _T]]:
    """Decorator that errors out if the user is not an admin.

    It expects the APIUser model to be a named parameter in the decorated function or
    to be the first parameter (after self).
    """

    @wraps(f)
    async def decorated_function(self: Any, *args: _P.args, **kwargs: _P.kwargs) -> _T:
        api_user = None
        if "api_user" in kwargs:
            api_user = kwargs["api_user"]
        elif len(args) >= 1:
            api_user = args[0]
        if api_user is not None and not isinstance(api_user, base_models.APIUser):
            raise errors.ProgrammingError(message="Expected user parameter is not of type APIUser.")
        if api_user is None:
            raise errors.UnauthorizedError(message="You do not have the required permissions for this operation.")
        if not api_user.is_admin:
            raise errors.ForbiddenError(message="You do not have the required permissions for this operation.")

        # the user is authenticated and is an admin
        response = await f(self, *args, **kwargs)
        return response

    return decorated_function


async def _get_flavor_orm(session: AsyncSession, flavor_id: ULID) -> schemas.ResourceFlavorORM:
    """Load a resource flavor or raise if it does not exist."""
    flavor = await session.scalar(select(schemas.ResourceFlavorORM).where(schemas.ResourceFlavorORM.id == flavor_id))
    if flavor is None:
        raise errors.MissingResourceError(message=f"Resource flavor with id {flavor_id} does not exist.")
    return flavor


async def _get_linked_classes(session: AsyncSession, flavor_id: ULID) -> list[schemas.ResourceClassORM]:
    """Load every resource class linked to a resource flavor."""
    res = await session.scalars(
        select(schemas.ResourceClassORM)
        .where(schemas.ResourceClassORM.resource_flavor_id == flavor_id)
        .order_by(schemas.ResourceClassORM.id)
    )
    return list(res)


async def _attach_flavors(session: AsyncSession, classes: Sequence[schemas.ResourceClassORM]) -> None:
    """Link every class that carries a flavor id to its flavor."""
    for cls in classes:
        if cls.resource_flavor_id is None:
            continue
        _link_flavor(cls, await _get_flavor_orm(session, cls.resource_flavor_id))


def _link_flavor(cls: schemas.ResourceClassORM, flavor: schemas.ResourceFlavorORM) -> None:
    """Link a resource class to a flavor, which then supplies all of its resource values."""
    cls.resource_flavor = flavor
    cls.cpu = None
    cls.memory = None
    cls.max_storage = None
    cls.default_storage = None
    cls.gpu = None


def _snapshot_flavor(cls: schemas.ResourceClassORM, flavor: schemas.ResourceFlavorORM) -> None:
    """Copy a flavor's resource values onto a resource class that is unlinked from it."""
    cls.cpu = flavor.cpu
    cls.memory = flavor.memory
    cls.max_storage = flavor.max_storage
    cls.default_storage = flavor.default_storage
    cls.gpu = flavor.gpu


async def _reject_classes_over_quota(
    session: AsyncSession, quotas_repo: QuotaRepository, flavor: schemas.ResourceFlavorORM
) -> None:
    """Refuse a flavor change that makes a linked resource class larger than the quota of its pool."""
    quotas: dict[tuple[str, ClusterId], models.Quota | None] = {}
    blockers: list[str] = []
    for cls in await _get_linked_classes(session, flavor.id):
        pool = cls.resource_pool
        if pool is None or pool.quota is None:
            continue
        key = (pool.quota, pool.get_cluster_id())
        if key not in quotas:
            quotas[key] = await quotas_repo.get_quota(key[0], key[1])
        quota = quotas[key]
        if quota is not None and not quota.is_resource_class_compatible(cls.dump()):
            blockers.append(f"{cls.name} (in {pool.name})")
    if blockers:
        raise errors.ConflictError(
            message=(
                f"The resource flavor {flavor.name} cannot be changed because the new values are larger than the "
                f"quota of the resource pools of these resource classes: {', '.join(blockers)}."
            )
        )


class ResourcePoolQueryRepository:
    """The adapter used for accessing resource pools with SQLAlchemy."""

    def __init__(
        self,
        session_maker: Callable[..., AsyncSession],
        quotas_repo: QuotaRepository,
        authz: Authz | None,
        resource_usage_service: ResourceUsageService | None = None,
        resource_requests_repo: ResourceRequestsRepo | None = None,
    ):
        self.session_maker = session_maker
        self.quotas_repo = quotas_repo
        self.authz = authz
        self.resource_usage_service = resource_usage_service
        self.resource_requests_repo = resource_requests_repo

    async def get_quota_ids(self) -> list[tuple[str, ClusterId]]:
        """Get the quota and cluster of every resource pool that has a quota."""
        async with self.session_maker() as session:
            res = await session.scalars(
                select(schemas.ResourcePoolORM).where(schemas.ResourcePoolORM.quota.is_not(None))
            )
            return [(rp.quota, rp.get_cluster_id()) for rp in res if rp.quota]

    async def get_cluster_ids_without_quota(self) -> set[ClusterId]:
        """Get the cluster of every resource pool that has no quota."""
        async with self.session_maker() as session:
            res = await session.scalars(select(schemas.ResourcePoolORM).where(schemas.ResourcePoolORM.quota.is_(None)))
            return {rp.get_cluster_id() for rp in res}

    async def get_resource_pools(
        self, api_user: base_models.APIUser, id: int | None = None, name: Optional[str] = None
    ) -> list[models.ResourcePool]:
        """Get resource pools from database."""
        async with self.session_maker() as session:
            stmt = (
                select(schemas.ResourcePoolORM)
                .options(selectinload(schemas.ResourcePoolORM.classes))
                .options(selectinload(schemas.ResourcePoolORM.cluster))
            )
            if name is not None:
                stmt = stmt.where(schemas.ResourcePoolORM.name == name)
            if id is not None:
                stmt = stmt.where(schemas.ResourcePoolORM.id == id)
            # NOTE: The line below ensures that the right users can access the right resources, do not remove.
            stmt = await _filter_by_authz(api_user, stmt, self.authz)
            res = await session.execute(stmt)
            orms = res.scalars().all()
            output: list[models.ResourcePool] = []
            for rp in orms:
                quota = await self.quotas_repo.get_quota(rp.quota, rp.get_cluster_id()) if rp.quota else None
                output.append(rp.dump(quota))
            return output

    async def get_resource_pool_from_class(
        self, api_user: base_models.APIUser, resource_class_id: int
    ) -> models.ResourcePool:
        """Get the resource pool the class belongs to."""
        async with self.session_maker() as session:
            stmt = (
                select(schemas.ResourcePoolORM)
                .where(schemas.ResourcePoolORM.classes.any(schemas.ResourceClassORM.id == resource_class_id))
                .options(selectinload(schemas.ResourcePoolORM.classes))
                .options(selectinload(schemas.ResourcePoolORM.cluster))
            )
            # NOTE: The line below ensures that the right users can access the right resources, do not remove.
            stmt = await _filter_by_authz(api_user, stmt, self.authz)
            res = await session.execute(stmt)
            orm = res.scalar()
            if orm is None:
                raise errors.MissingResourceError(
                    message=f"Could not find the resource pool where a class with ID {resource_class_id} exists."
                )
            quota = await self.quotas_repo.get_quota(orm.quota, orm.get_cluster_id()) if orm.quota else None
            return orm.dump(quota)

    async def get_resource_pool(
        self, api_user: base_models.APIUser, resource_pool_id: int, name: str | None = None
    ) -> models.ResourcePool:
        """Get a specific resource pool by ID with Authzed permission check."""
        async with self.session_maker() as session:
            stmt = (
                select(schemas.ResourcePoolORM)
                .where(schemas.ResourcePoolORM.id == resource_pool_id)
                .options(selectinload(schemas.ResourcePoolORM.classes))
                .options(selectinload(schemas.ResourcePoolORM.cluster))
            )
            stmt = await _filter_by_authz(api_user, stmt, self.authz)
            if name is not None:
                stmt = stmt.where(schemas.ResourcePoolORM.name == name)
            res = await session.execute(stmt)
            orm = res.scalar()
            if orm is None:
                raise errors.MissingResourceError(
                    message=f"The resource pool with id {resource_pool_id} cannot be found."
                )
            quota = await self.quotas_repo.get_quota(orm.quota, orm.get_cluster_id()) if orm.quota else None
            return orm.dump(quota)

    async def get_default_resource_pool(self) -> models.ResourcePool:
        """Get the default resource pool."""
        async with self.session_maker() as session:
            stmt = (
                select(schemas.ResourcePoolORM)
                .where(schemas.ResourcePoolORM.default == true())
                .options(selectinload(schemas.ResourcePoolORM.classes))
            )
            res = await session.scalar(stmt)
            if res is None:
                raise errors.ProgrammingError(
                    message="Could not find the default resource pool, but this has to exist."
                )
            quota = await self.quotas_repo.get_quota(res.quota, res.get_cluster_id()) if res.quota else None
            return res.dump(quota)

    async def get_default_resource_class(self) -> models.ResourceClass:
        """Get the default resource class in the default resource pool."""
        async with self.session_maker() as session:
            stmt = (
                select(schemas.ResourceClassORM)
                .where(schemas.ResourceClassORM.default == true())
                .where(schemas.ResourceClassORM.resource_pool.has(schemas.ResourcePoolORM.default == true()))
            )
            res = await session.scalar(stmt)
            if res is None:
                raise errors.ProgrammingError(
                    message="Could not find the default class from the default resource pool, but this has to exist."
                )
            return res.dump()

    async def filter_resource_pools(
        self,
        api_user: base_models.APIUser,
        cpu: float = 0,
        memory: int = 0,
        max_storage: int = 0,
        gpu: int = 0,
    ) -> list[models.ResourcePool]:
        """Get resource pools from database with indication of which resource class matches the specified criteria."""
        async with self.session_maker() as session:
            criteria = models.UnsavedResourceClass(
                name="criteria",
                cpu=cpu,
                gpu=gpu,
                memory=memory,
                max_storage=max_storage,
                # NOTE: the default storage has to be <= max_storage but is not used for filtering classes,
                # only the max_storage is used to filter resource classes that match a request
                default_storage=max_storage,
            )
            stmt = (
                select(schemas.ResourcePoolORM)
                .distinct()
                .options(selectinload(schemas.ResourcePoolORM.classes))
                .order_by(
                    schemas.ResourcePoolORM.id,
                    schemas.ResourcePoolORM.name,
                )
            )
            # NOTE: The line below ensures that the right users can access the right resources, do not remove.
            stmt = await _filter_by_authz(api_user, stmt, self.authz)
            res = await session.execute(stmt)
            output: list[models.ResourcePool] = []
            rp: schemas.ResourcePoolORM
            for rp in res.scalars().all():
                quota = await self.quotas_repo.get_quota(rp.quota, rp.get_cluster_id())
                credits_used = None
                enforcement_enabled = any([c.quota_enforced for c in rp.classes])
                # TODO: Enable resource usage reporting broadly when the resource usage
                # tracking / queries are more performant.
                if self.resource_usage_service and api_user.is_authenticated and enforcement_enabled:
                    usage_summary = await self.resource_usage_service.usage_of_running_week(rp.id, api_user.id)
                    if not usage_summary.is_empty():
                        credits_used = usage_summary.cost

                rp_model = rp.dump(quota, criteria, credits_used)

                if self.resource_requests_repo:
                    updated_classes = []
                    for resource_class in rp_model.classes:
                        usage_hours_remaining, usage_hours_total = await calculate_usage_hours(
                            self.resource_requests_repo,
                            rp.id,
                            resource_class.id,
                            credits_used.value if credits_used else 0,
                        )
                        updated_class = replace(
                            resource_class,
                            usage_hours_remaining=usage_hours_remaining,
                            usage_hours_total=usage_hours_total,
                        )
                        updated_classes.append(updated_class)

                    rp_model = replace(rp_model, classes=updated_classes)

                output.append(rp_model)
            return output

    async def get_classes(
        self,
        api_user: Optional[base_models.APIUser] = None,
        id: Optional[int] = None,
        name: Optional[str] = None,
        resource_pool_id: Optional[int] = None,
    ) -> list[models.ResourceClass]:
        """Get classes from the database."""
        async with self.session_maker() as session:
            if resource_pool_id is not None:
                rp = await session.scalar(
                    select(schemas.ResourcePoolORM).where(schemas.ResourcePoolORM.id == resource_pool_id)
                )
                if rp is None:
                    raise errors.MissingResourceError(
                        message=f"The resource pool with id {resource_pool_id} cannot be found."
                    )
            stmt = select(schemas.ResourceClassORM).join(
                schemas.ResourcePoolORM, schemas.ResourceClassORM.resource_pool, isouter=True
            )
            if resource_pool_id is not None:
                stmt = stmt.where(schemas.ResourcePoolORM.id == resource_pool_id)
            if id is not None:
                stmt = stmt.where(schemas.ResourceClassORM.id == id)
            if name is not None:
                stmt = stmt.where(schemas.ResourceClassORM.name == name)

            # Apply user access control if api_user is provided
            if api_user is not None:
                # NOTE: The line below ensures that the right users can access the right resources, do not remove.
                stmt = await _filter_by_authz(api_user, stmt, self.authz)

            res = await session.execute(stmt)
            orms = res.scalars().all()
            return [orm.dump() for orm in orms]

    async def get_resource_class(self, api_user: base_models.APIUser, id: int) -> models.ResourceClass:
        """Get a specific resource class by its ID."""
        classes = await self.get_classes(api_user, id)
        if len(classes) == 0:
            raise errors.MissingResourceError(message=f"The resource class with ID {id} cannot be found")
        return classes[0]


class ResourcePoolRepository(_Base):
    """The adapter used for accessing and modifying resource pools with SQLAlchemy."""

    def __init__(
        self,
        session_maker: Callable[..., AsyncSession],
        quotas_repo: QuotaRepository,
        authz: Authz,
        cluster_repository: ClusterRepository,
        resource_usage_service: ResourceUsageService | None = None,
        resource_requests_repo: ResourceRequestsRepo | None = None,
        member_repo: MemberRepository | None = None,
    ):
        super().__init__(session_maker, quotas_repo, authz)
        self.__query_repository = ResourcePoolQueryRepository(
            session_maker,
            quotas_repo,
            self.authz,
            resource_usage_service=resource_usage_service,
            resource_requests_repo=resource_requests_repo,
        )
        self.__cluster_repo = cluster_repository
        self.member_repo = member_repo

    async def initialize(self, async_connection_url: str, rp: models.UnsavedResourcePool) -> None:
        """Add the default resource pool if it does not already exist."""
        logger.info("Initializing default resource pool...")
        engine = create_async_engine(async_connection_url, poolclass=NullPool)
        session_maker = async_sessionmaker(
            engine,
            expire_on_commit=True,
        )
        async with session_maker() as session, session.begin():
            stmt = select(schemas.ResourcePoolORM).where(schemas.ResourcePoolORM.default == true())
            res = await session.execute(stmt)
            default_rp = res.scalars().first()
            if default_rp is None:
                logger.info("Creating default resource pool.")
                new_rp = await self._create_default_rp(rp, session=session)
                logger.info(f"Created resource pool {new_rp.id}")
            else:
                logger.info("Default resource pool already exists.")
        await engine.dispose(close=True)

    @with_db_transaction
    @Authz.authz_change(op=AuthzOperation.create, resource=ResourceType.resource_pool)
    async def _create_default_rp(self, rp: models.UnsavedResourcePool, session: AsyncSession) -> models.ResourcePool:
        default_rp = schemas.ResourcePoolORM.from_unsaved_model(new_resource_pool=rp, quota=None, cluster=None)
        session.add(default_rp)
        await session.flush()
        await session.refresh(default_rp)
        result = default_rp.dump(quota=None)
        return result

    async def get_resource_pools(
        self, api_user: base_models.APIUser, id: int | None = None, name: Optional[str] = None
    ) -> list[models.ResourcePool]:
        """Get resource pools from database."""
        return await self.__query_repository.get_resource_pools(api_user, id, name)

    async def get_resource_pool_from_class(
        self, api_user: base_models.APIUser, resource_class_id: int
    ) -> models.ResourcePool:
        """Get the resource pool the class belongs to."""
        return await self.__query_repository.get_resource_pool_from_class(api_user, resource_class_id)

    async def get_resource_pool(
        self, api_user: base_models.APIUser, resource_pool_id: int, name: str | None = None
    ) -> models.ResourcePool:
        """Get a specific resource pool by ID with Authzed permission check."""
        return await self.__query_repository.get_resource_pool(api_user, resource_pool_id, name)

    async def get_default_resource_pool(self) -> models.ResourcePool:
        """Get the default resource pool."""
        return await self.__query_repository.get_default_resource_pool()

    async def get_default_resource_class(self) -> models.ResourceClass:
        """Get the default resource class in the default resource pool."""
        return await self.__query_repository.get_default_resource_class()

    async def filter_resource_pools(
        self,
        api_user: base_models.APIUser,
        cpu: float = 0,
        memory: int = 0,
        max_storage: int = 0,
        gpu: int = 0,
    ) -> list[models.ResourcePool]:
        """Get resource pools from database with indication of which resource class matches the specified criteria."""
        return await self.__query_repository.filter_resource_pools(api_user, cpu, memory, max_storage, gpu)

    @with_db_transaction
    async def _get_connected_user_ids(self, provider_id: str, session: AsyncSession | None = None) -> list[str]:
        """Query all users with a connected OAuth2 connection to the given provider."""
        if session is None:
            raise errors.ProgrammingError(message="A session must be set to query the database")
        result = await session.scalars(
            select(OAuth2ConnectionORM.user_id)
            .where(OAuth2ConnectionORM.client_id == provider_id)
            .where(OAuth2ConnectionORM.status == ConnectionStatus.connected)
        )
        return list(result.all())

    @_only_admins
    async def insert_resource_pool(
        self, api_user: base_models.APIUser, new_resource_pool: models.UnsavedResourcePool
    ) -> models.ResourcePool:
        """Insert resource pool into database."""
        async with self.session_maker() as session, session.begin():
            provider_id = None
            if new_resource_pool.remote and new_resource_pool.remote.provider_id:
                provider_id = new_resource_pool.remote.provider_id
                client = await session.scalar(select(OAuth2ClientORM).where(OAuth2ClientORM.id == provider_id))
                if client is None:
                    raise errors.ValidationError(message=f"Provider ID's value is incorrect: '{provider_id}'")

            members = None
            if provider_id:
                user_ids = await self._get_connected_user_ids(provider_id, session=session)
                members = [ResourcePoolMemberIdentifier(member_type=MemberType.USER, member_id=uid) for uid in user_ids]

            result = await self._insert_resource_pool(
                api_user=api_user,
                new_resource_pool=new_resource_pool,
                session=session,
            )

            # TODO figure out how to ensure we can commit AUTHZ changes in the same DB session

            if members is not None and self.member_repo is not None:
                try:
                    await self.member_repo.grant_resource_pool_members(api_user, result.id, members, skip_missing=True)
                except errors.BaseError as e:
                    logger.warning(
                        f"Failed to auto-grant members to resource pool {result.id} for provider {provider_id}: {e}"
                    )

        return result

    @with_db_transaction
    @Authz.authz_change(op=AuthzOperation.create, resource=ResourceType.resource_pool)
    async def _insert_resource_pool(
        self, api_user: base_models.APIUser, new_resource_pool: models.UnsavedResourcePool, session: AsyncSession
    ) -> models.ResourcePool:
        cluster = None
        if new_resource_pool.cluster_id:
            cluster = await self.__cluster_repo.select(cluster_id=new_resource_pool.cluster_id)

        quota = None
        cluster_id = DEFAULT_K8S_CLUSTER if cluster is None else cluster.id
        if new_resource_pool.quota is not None:
            quota = await self.quotas_repo.create_quota(new_quota=new_resource_pool.quota, cluster_id=cluster_id)

        resource_pool = schemas.ResourcePoolORM.from_unsaved_model(
            new_resource_pool=new_resource_pool, quota=quota, cluster=cluster
        )
        await _attach_flavors(session, resource_pool.classes)
        if resource_pool.default:
            stmt = select(schemas.ResourcePoolORM).where(schemas.ResourcePoolORM.default == true())
            res = await session.execute(stmt)
            default_rps = res.unique().scalars().all()
            if len(default_rps) >= 1:
                raise errors.ValidationError(
                    message="There can only be one default resource pool and one already exists."
                )

        session.add(resource_pool)
        await session.flush()
        await session.refresh(resource_pool)
        if quota and any(rc.preemptible for rc in new_resource_pool.classes):
            await self.quotas_repo.ensure_preemptible_priority_class(quota.id, cluster_id)
        result = resource_pool.dump(quota=quota)
        return result

    async def get_classes(
        self,
        api_user: Optional[base_models.APIUser] = None,
        id: Optional[int] = None,
        name: Optional[str] = None,
        resource_pool_id: Optional[int] = None,
    ) -> list[models.ResourceClass]:
        """Get classes from the database."""
        return await self.__query_repository.get_classes(api_user, id, name, resource_pool_id)

    async def get_resource_class(self, api_user: base_models.APIUser, id: int) -> models.ResourceClass:
        """Get a specific resource class by its ID."""
        return await self.__query_repository.get_resource_class(api_user, id)

    @_only_admins
    async def insert_resource_class(
        self,
        api_user: base_models.APIUser,
        new_resource_class: models.UnsavedResourceClass,
        *,
        resource_pool_id: int | None = None,
    ) -> models.ResourceClass:
        """Insert a resource class in the database."""
        async with self.session_maker() as session, session.begin():
            resource_class = schemas.ResourceClassORM.from_unsaved_model(
                new_resource_class=new_resource_class, resource_pool_id=resource_pool_id
            )
            await _attach_flavors(session, [resource_class])
            shape = resource_class.shape
            new_resource_class = replace(
                new_resource_class,
                cpu=shape.cpu,
                memory=shape.memory,
                max_storage=shape.max_storage,
                default_storage=shape.default_storage,
                gpu=shape.gpu,
            )

            if resource_pool_id is not None:
                stmt = select(schemas.ResourcePoolORM).where(schemas.ResourcePoolORM.id == resource_pool_id)
                res = await session.execute(stmt)
                rp = res.scalars().first()
                if rp is None:
                    raise errors.MissingResourceError(
                        message=f"Resource pool with id {resource_pool_id} does not exist."
                    )
                resource_class.resource_pool = rp
                if resource_class.default and len(rp.classes) > 0 and any([icls.default for icls in rp.classes]):
                    raise errors.ValidationError(
                        message="There can only be one default resource class per resource pool."
                    )
                quota = await self.quotas_repo.get_quota(rp.quota, rp.get_cluster_id()) if rp.quota else None
                if quota and not quota.is_resource_class_compatible(new_resource_class):
                    raise errors.ValidationError(
                        message="The resource class {resource_class} is not compatible with the quota {quota}."
                    )
                if new_resource_class.preemptible:
                    if not rp.quota:
                        raise errors.ValidationError(
                            message="A resource pool without a quota cannot have preemptible resource classes."
                        )
                    await self.quotas_repo.ensure_preemptible_priority_class(rp.quota, rp.get_cluster_id())

            session.add(resource_class)
            await session.flush()
            await session.refresh(resource_class)
            return resource_class.dump()

    @_only_admins
    async def update_resource_pool(
        self, api_user: base_models.APIUser, resource_pool_id: int, update: models.ResourcePoolPatch
    ) -> models.ResourcePool:
        """Update an existing resource pool in the database."""
        async with self.session_maker() as session, session.begin():
            stmt = (
                select(schemas.ResourcePoolORM)
                .where(schemas.ResourcePoolORM.id == resource_pool_id)
                .options(selectinload(schemas.ResourcePoolORM.classes))
            )
            res = await session.scalars(stmt)
            rp = res.one_or_none()
            if rp is None:
                raise errors.MissingResourceError(message=f"Resource pool with id {resource_pool_id} cannot be found")
            old_provider_id = rp.remote_provider_id
            quota = await self.quotas_repo.get_quota(rp.quota, rp.get_cluster_id()) if rp.quota else None

            validate_resource_pool_update(existing=rp.dump(quota=quota), update=update)

            update_authz = False

            if update.name is not None:
                rp.name = update.name
            if update.public is not None:
                rp.public = update.public
                update_authz = True
            if update.default is not None:
                rp.default = update.default
                update_authz = True
            if update.idle_threshold == 0 or update.idle_threshold is RESET:
                # Using "0" removes the value
                rp.idle_threshold = None
                # If there is no idle threshold it makes no sense to keep the warninng period
                rp.hibernation_warning_period = None
            elif isinstance(update.idle_threshold, int):
                rp.idle_threshold = update.idle_threshold
            if update.hibernation_threshold == 0 or update.hibernation_threshold is RESET:
                # Using "0" removes the value
                rp.hibernation_threshold = None
            elif isinstance(update.hibernation_threshold, int):
                rp.hibernation_threshold = update.hibernation_threshold
            if update.hibernation_warning_period == 0 or update.hibernation_warning_period is RESET:
                rp.hibernation_warning_period = None
            elif isinstance(update.hibernation_warning_period, int):
                rp.hibernation_warning_period = update.hibernation_warning_period
            if update.platform is not None:
                rp.platform = update.platform
            if update.cpu_limit_factor == 0 or update.cpu_limit_factor is RESET:
                rp.cpu_limit_factor = None
            elif update.cpu_limit_factor is not None:
                rp.cpu_limit_factor = update.cpu_limit_factor

            match (update.cluster_id, rp.cluster_id):
                case ResetType.Reset, x if x is not None:
                    raise errors.ValidationError(
                        message="Resetting the cluster of an existing resource pool is not supported."
                    )
                case ULID(), ULID():
                    if update.cluster_id != rp.cluster_id:
                        raise errors.ValidationError(
                            message="Changing the cluster of an existing resource pool is not supported."
                        )

            cluster_id = rp.get_cluster_id()
            if update.quota is RESET and rp.quota:
                # Remove the existing quota
                await self.quotas_repo.delete_quota(name=rp.quota, cluster_id=cluster_id)
                rp.quota = None
                quota = None
            elif isinstance(update.quota, models.QuotaPatch) and rp.quota is None:
                # Create a new quota, the `update.quota` object has already been validated
                assert update.quota.cpu is not None
                assert update.quota.memory is not None
                assert update.quota.gpu is not None
                new_quota = models.UnsavedQuota(
                    cpu=update.quota.cpu,
                    memory=update.quota.memory,
                    gpu=update.quota.gpu,
                )
                quota = await self.quotas_repo.create_quota(new_quota=new_quota, cluster_id=cluster_id)
                rp.quota = quota.id
            elif isinstance(update.quota, models.QuotaPatch):
                assert rp.quota is not None
                assert quota is not None
                # Update the existing quota
                updated_quota = models.Quota(
                    cpu=update.quota.cpu if update.quota.cpu is not None else quota.cpu,
                    memory=update.quota.memory if update.quota.memory is not None else quota.memory,
                    gpu=update.quota.gpu if update.quota.gpu is not None else quota.gpu,
                    gpu_kind=update.quota.gpu_kind if update.quota.gpu_kind is not None else quota.gpu_kind,
                    id=quota.id,
                )
                quota = await self.quotas_repo.update_quota(quota=updated_quota, cluster_id=cluster_id)
                rp.quota = quota.id

            # Compute the effective pool kind after this update.
            if update.remote is RESET:
                effective_pool_kind: models.RemoteConfigurationKind | None = None
            elif update.remote is not None:
                effective_pool_kind = update.remote.kind
            else:
                effective_pool_kind = None
                if rp.remote_json is not None:
                    remote_kind = rp.remote_json.get("kind")
                    if remote_kind is not None:
                        effective_pool_kind = models.RemoteConfigurationKind(remote_kind)

            new_classes_coroutines = []
            if update.classes is not None:
                for rc in update.classes:
                    new_classes_coroutines.append(
                        self.update_resource_class(
                            api_user=api_user,
                            resource_pool_id=resource_pool_id,
                            resource_class_id=rc.id,
                            update=rc,
                            pool_kind=effective_pool_kind,
                        )
                    )

            if update.remote is RESET:
                rp.remote_provider_id = None
                rp.remote_json = None
            elif update.remote is not None:
                new_provider_id = (
                    update.remote.provider_id if update.remote.provider_id is not None else rp.remote_provider_id
                )
                if new_provider_id is not None and new_provider_id != rp.remote_provider_id:
                    client = await session.scalar(select(OAuth2ClientORM).where(OAuth2ClientORM.id == new_provider_id))
                    if client is None:
                        raise errors.MissingResourceError(
                            message=f"OAuth2 Client with id '{new_provider_id}' does not exist."
                        )
                rp.remote_provider_id = new_provider_id
                remote_json = rp.remote_json if rp.remote_json is not None else dict()
                remote_json.update(update.remote.to_dict())
                del remote_json["provider_id"]
                rp.remote_json = remote_json

            await gather(*new_classes_coroutines)

            preemptible_class_ids = {rc.id for rc in rp.classes if rc.preemptible}
            for rc in update.classes or []:
                if rc.preemptible is True:
                    preemptible_class_ids.add(rc.id)
                elif rc.preemptible is False:
                    preemptible_class_ids.discard(rc.id)
            if rp.quota and preemptible_class_ids:
                await self.quotas_repo.ensure_preemptible_priority_class(rp.quota, cluster_id)

            # Clear stale class remote_json when the pool is not FirecREST
            if effective_pool_kind != models.RemoteConfigurationKind.firecrest:
                updated_class_ids = {rc.id for rc in (update.classes or [])}
                for cls_orm in rp.classes:
                    if cls_orm.id not in updated_class_ids and cls_orm.remote_json is not None:
                        cls_orm.remote_json = None

            await session.flush()
            await session.refresh(rp)
            transaction_result = rp.dump(quota=quota)
            new_provider_id = transaction_result.remote.provider_id if transaction_result.remote else None
            old_members, new_members = None, None
            if old_provider_id != new_provider_id:
                # Get old
                if old_provider_id is not None:
                    old_user_ids = await self._get_connected_user_ids(old_provider_id, session=session)
                    old_members = [
                        ResourcePoolMemberIdentifier(member_type=MemberType.USER, member_id=uid) for uid in old_user_ids
                    ]
                # Get new
                if new_provider_id is not None:
                    new_user_ids = await self._get_connected_user_ids(new_provider_id, session=session)
                    new_members = [
                        ResourcePoolMemberIdentifier(member_type=MemberType.USER, member_id=uid) for uid in new_user_ids
                    ]
            if update_authz:
                transaction_result = await self._update_resource_pool(
                    api_user=api_user,
                    rp=transaction_result,
                    session=session,
                )

        # After transaction, sync memberships
        if self.member_repo is not None:
            # Revoke old
            if old_members is not None:
                try:
                    await self.member_repo.revoke_resource_pool_members(
                        api_user, resource_pool_id, old_members, skip_missing=True
                    )
                except errors.BaseError as e:
                    logger.warning(
                        f"Failed to auto-revoke members from resource pool {resource_pool_id} "
                        f"for provider {old_provider_id}: {e}"
                    )

            # Grant new
            if new_members is not None:
                try:
                    await self.member_repo.grant_resource_pool_members(
                        api_user, resource_pool_id, new_members, skip_missing=True
                    )
                except errors.BaseError as e:
                    logger.warning(
                        f"Failed to auto-grant members to resource pool {resource_pool_id} "
                        f"for provider {new_provider_id}: {e}"
                    )

        return transaction_result

    @with_db_transaction
    @Authz.authz_change(op=AuthzOperation.update, resource=ResourceType.resource_pool)
    async def _update_resource_pool(
        self,
        api_user: base_models.APIUser,
        rp: models.ResourcePool,
        session: AsyncSession,
    ) -> models.ResourcePool:
        return rp

    @_only_admins
    async def delete_resource_pool(self, api_user: base_models.APIUser, id: int) -> None:
        """Delete a resource pool from the database."""
        async with self.session_maker() as session, session.begin():
            await self._delete_resource_pool(
                api_user=api_user,
                id=id,
                session=session,
            )

    @with_db_transaction
    @Authz.authz_change(op=AuthzOperation.delete, resource=ResourceType.resource_pool)
    async def _delete_resource_pool(
        self, api_user: base_models.APIUser, id: int, session: AsyncSession
    ) -> models.DeletedResourcePool | None:
        stmt = select(schemas.ResourcePoolORM).where(schemas.ResourcePoolORM.id == id)
        res = await session.execute(stmt)
        rp = res.scalars().first()
        if rp is not None:
            if rp.default:
                raise errors.ValidationError(message="The default resource pool cannot be deleted.")
            await session.delete(rp)
            if rp.quota:
                await self.quotas_repo.delete_quota(rp.quota, rp.get_cluster_id())
            return models.DeletedResourcePool(id=id)
        return None

    @_only_admins
    async def delete_resource_class(
        self, api_user: base_models.APIUser, resource_pool_id: int, resource_class_id: int
    ) -> None:
        """Delete a specific resource class."""
        async with self.session_maker() as session, session.begin():
            stmt = (
                select(schemas.ResourceClassORM)
                .where(schemas.ResourceClassORM.id == resource_class_id)
                .where(schemas.ResourceClassORM.resource_pool_id == resource_pool_id)
            )
            res = await session.execute(stmt)
            cls = res.scalars().first()
            if cls is not None:
                if cls.default:
                    raise errors.ValidationError(message="The default resource class cannot be deleted.")
                await session.delete(cls)

    @_only_admins
    async def update_resource_class(
        self,
        api_user: base_models.APIUser,
        resource_pool_id: int,
        resource_class_id: int,
        update: models.ResourceClassPatch,
        *,
        pool_kind: models.RemoteConfigurationKind | None = None,
    ) -> models.ResourceClass:
        """Update a specific resource class."""
        async with self.session_maker() as session, session.begin():
            stmt = (
                select(schemas.ResourceClassORM)
                .where(schemas.ResourceClassORM.id == resource_class_id)
                .where(schemas.ResourceClassORM.resource_pool_id == resource_pool_id)
                .join(schemas.ResourcePoolORM, schemas.ResourceClassORM.resource_pool)
                .options(selectinload(schemas.ResourceClassORM.resource_pool))
            )
            res = await session.scalars(stmt)
            cls = res.one_or_none()
            if cls is None:
                raise errors.MissingResourceError(
                    message=(
                        f"The resource class with id {resource_class_id} does not exist, the resource pool with "
                        f"id {resource_pool_id} does not exist or the requested resource class is not "
                        "associated with the resource pool"
                    )
                )

            if pool_kind is None and cls.resource_pool is not None and cls.resource_pool.remote_json is not None:
                remote_kind = cls.resource_pool.remote_json.get("kind")
                if remote_kind is not None:
                    pool_kind = models.RemoteConfigurationKind(remote_kind)

            validate_resource_class_update(existing=cls.dump(), update=update)

            new_flavor_id = update.resource_flavor_id
            linked_after = cls.resource_flavor_id if new_flavor_id is None else new_flavor_id
            explicit_shape = [
                name
                for name in ("cpu", "memory", "max_storage", "default_storage", "gpu")
                if getattr(update, name) is not None
            ]
            if isinstance(linked_after, ULID) and explicit_shape:
                raise errors.ValidationError(
                    message=(
                        f"The fields {', '.join(explicit_shape)} cannot be set on a resource class that is linked to "
                        'a resource flavor. Change the flavor, or send "resource_flavor_id": "" in a PATCH to unlink '
                        "the class."
                    )
                )

            if new_flavor_id is RESET:
                if cls.resource_flavor_id is not None:
                    _snapshot_flavor(cls, await _get_flavor_orm(session, cls.resource_flavor_id))
                cls.resource_flavor_id = None
                cls.resource_flavor = None
            elif new_flavor_id is not None:
                flavor = await _get_flavor_orm(session, new_flavor_id)
                cls.resource_flavor_id = new_flavor_id
                _link_flavor(cls, flavor)

            # NOTE: updating the 'default' field is not supported, so it is skipped below
            if update.name is not None:
                cls.name = update.name
            if update.cpu is not None:
                cls.cpu = update.cpu
            if update.memory is not None:
                cls.memory = update.memory
            if update.max_storage is not None:
                cls.max_storage = update.max_storage
            if update.gpu is not None:
                cls.gpu = update.gpu
            if update.default_storage is not None:
                cls.default_storage = update.default_storage
            if update.quota_enforced is not None:
                cls.quota_enforced = update.quota_enforced
            if update.preemptible is not None:
                cls.preemptible = update.preemptible
            if pool_kind is None or pool_kind != models.RemoteConfigurationKind.firecrest:
                cls.remote_json = None
            if update.remote is not None:
                cls.remote_json = update.remote.to_dict()

            if update.node_affinities is not None:
                existing_affinities: dict[str, schemas.NodeAffinityORM] = {i.key: i for i in cls.node_affinities}
                new_affinities: dict[str, schemas.NodeAffinityORM] = {
                    i.key: schemas.NodeAffinityORM(
                        key=i.key,
                        required_during_scheduling=i.required_during_scheduling,
                    )
                    for i in update.node_affinities
                }
                for new_affinity_key, new_affinity in new_affinities.items():
                    if new_affinity_key in existing_affinities:
                        # UPDATE existing affinity
                        existing_affinity = existing_affinities[new_affinity_key]
                        if new_affinity.required_during_scheduling != existing_affinity.required_during_scheduling:
                            existing_affinity.required_during_scheduling = new_affinity.required_during_scheduling
                    else:
                        # CREATE a brand-new affinity
                        cls.node_affinities.append(new_affinity)
                # REMOVE an affinity
                for existing_affinity_key, existing_affinity in existing_affinities.items():
                    if existing_affinity_key not in new_affinities:
                        cls.node_affinities.remove(existing_affinity)

            if update.tolerations is not None:
                existing_tolerations: dict[str, schemas.TolerationORM] = {tol.key: tol for tol in cls.tolerations}
                new_tolerations: dict[str, schemas.TolerationORM] = {
                    tol: schemas.TolerationORM(key=tol) for tol in update.tolerations
                }
                for new_tol_key, new_tol in new_tolerations.items():
                    if new_tol_key not in existing_tolerations:
                        # CREATE a brand-new toleration
                        cls.tolerations.append(new_tol)
                # REMOVE a toleration
                for existing_tol_key, existing_tol in existing_tolerations.items():
                    if existing_tol_key not in new_tolerations:
                        cls.tolerations.remove(existing_tol)

            # NOTE: do we need to perform this check?
            if cls.resource_pool is None:
                raise errors.BaseError(
                    message="Unexpected internal error.",
                    detail=f"The resource class {resource_class_id} is not associated with any resource pool.",
                )

            await session.flush()
            await session.refresh(cls)

            cls_model = cls.dump()
            quota = (
                await self.quotas_repo.get_quota(cls_model.quota, cls.resource_pool.get_cluster_id())
                if cls_model.quota
                else None
            )
            if quota and not quota.is_resource_class_compatible(cls_model):
                raise errors.ValidationError(
                    message=f"The resource class {cls_model} is not compatible with the quota {quota}"
                )
            if cls_model.preemptible:
                if not cls_model.quota:
                    raise errors.ValidationError(
                        message="A resource pool without a quota cannot have preemptible resource classes."
                    )
                await self.quotas_repo.ensure_preemptible_priority_class(
                    cls_model.quota, cls.resource_pool.get_cluster_id()
                )

            return cls_model

    @_only_admins
    async def get_tolerations(self, api_user: base_models.APIUser, resource_pool_id: int, class_id: int) -> list[str]:
        """Get all tolerations of a resource class."""
        async with self.session_maker() as session:
            res_classes = await self.get_classes(api_user, class_id, resource_pool_id=resource_pool_id)
            if len(res_classes) == 0:
                raise errors.MissingResourceError(
                    message=f"The resource pool with ID {resource_pool_id} or the resource "
                    f"class with ID {class_id} do not exist, or they are not related."
                )
            stmt = select(schemas.TolerationORM).where(schemas.TolerationORM.resource_class_id == class_id)
            res = await session.execute(stmt)
            return [i.key for i in res.scalars().all()]

    @_only_admins
    async def delete_tolerations(self, api_user: base_models.APIUser, resource_pool_id: int, class_id: int) -> None:
        """Delete all tolerations for a specific resource class."""
        async with self.session_maker() as session, session.begin():
            res_classes = await self.get_classes(api_user, class_id, resource_pool_id=resource_pool_id)
            if len(res_classes) == 0:
                raise errors.MissingResourceError(
                    message=f"The resource pool with ID {resource_pool_id} or the resource "
                    f"class with ID {class_id} do not exist, or they are not related."
                )
            stmt = delete(schemas.TolerationORM).where(schemas.TolerationORM.resource_class_id == class_id)
            await session.execute(stmt)

    @_only_admins
    async def get_affinities(
        self, api_user: base_models.APIUser, resource_pool_id: int, class_id: int
    ) -> list[models.NodeAffinity]:
        """Get all affinities for a resource class."""
        async with self.session_maker() as session:
            res_classes = await self.get_classes(api_user, class_id, resource_pool_id=resource_pool_id)
            if len(res_classes) == 0:
                raise errors.MissingResourceError(
                    message=f"The resource pool with ID {resource_pool_id} or the resource "
                    f"class with ID {class_id} do not exist, or they are not related."
                )
            stmt = select(schemas.NodeAffinityORM).where(schemas.NodeAffinityORM.resource_class_id == class_id)
            res = await session.execute(stmt)
            return [i.dump() for i in res.scalars().all()]

    @_only_admins
    async def delete_affinities(self, api_user: base_models.APIUser, resource_pool_id: int, class_id: int) -> None:
        """Delete all affinities from a resource class."""
        async with self.session_maker() as session, session.begin():
            res_classes = await self.get_classes(api_user, class_id, resource_pool_id=resource_pool_id)
            if len(res_classes) == 0:
                raise errors.MissingResourceError(
                    message=f"The resource pool with ID {resource_pool_id} or the resource "
                    f"class with ID {class_id} do not exist, or they are not related."
                )
            stmt = delete(schemas.NodeAffinityORM).where(schemas.NodeAffinityORM.resource_class_id == class_id)
            await session.execute(stmt)

    async def get_quota(self, api_user: base_models.APIUser, resource_pool_id: int) -> models.Quota:
        """Get the quota of a resource pool."""
        rps = await self.get_resource_pools(api_user=api_user, id=resource_pool_id)
        if len(rps) < 1:
            raise errors.MissingResourceError(message=f"Cannot find the resource pool with ID {resource_pool_id}.")
        rp = rps[0]
        if rp.quota is None:
            raise errors.MissingResourceError(
                message=f"The resource pool with ID {resource_pool_id} does not have a quota."
            )
        return rp.quota

    @_only_admins
    async def update_quota(
        self,
        api_user: base_models.APIUser,
        resource_pool_id: int,
        update: models.QuotaPatch,
        quota_put_id: str | None = None,
    ) -> models.Quota:
        """Update the quota of a resource pool."""
        rps = await self.get_resource_pools(api_user=api_user, id=resource_pool_id)
        if len(rps) < 1:
            raise errors.MissingResourceError(message=f"Cannot find the resource pool with ID {resource_pool_id}.")
        rp = rps[0]
        if rp.quota is None:
            raise errors.MissingResourceError(
                message=f"The resource pool with ID {resource_pool_id} does not have a quota."
            )
        old_quota = rp.quota
        new_quota = models.Quota(
            cpu=update.cpu if update.cpu is not None else old_quota.cpu,
            memory=update.memory if update.memory is not None else old_quota.memory,
            gpu=update.gpu if update.gpu is not None else old_quota.gpu,
            gpu_kind=update.gpu_kind if update.gpu_kind is not None else old_quota.gpu_kind,
            id=quota_put_id or old_quota.id,
        )
        if new_quota.id != old_quota.id:
            raise errors.ValidationError(message="The 'id' field of a quota is immutable.")

        for rc in rp.classes:
            if not new_quota.is_resource_class_compatible(rc):
                raise errors.ValidationError(
                    message=f"The quota {new_quota} is not compatible with the resource class {rc}."
                )

        return await self.quotas_repo.update_quota(quota=new_quota, cluster_id=rp.get_cluster_id())


@dataclass
class Repository2Users:
    """Information about which users can access a specific resource pool."""

    resource_pool_id: int
    allowed: list[base_models.User] = field(default_factory=list)
    disallowed: list[base_models.User] = field(default_factory=list)


@dataclass
class ResourcePoolMemberResult:
    """A single member of a resource pool."""

    member_type: MemberType
    member_id: str
    role: str
    slug: str | None = None
    name: str | None = None
    email: str | None = None
    namespace: str | None = None


class MemberRepository(_Base):
    """The adapter used for accessing resource pool users with SQLAlchemy."""

    def __init__(
        self,
        session_maker: Callable[..., AsyncSession],
        quotas_repo: QuotaRepository,
        user_repo: UserRepo,
        group_repo: GroupRepository,
        project_repo: ProjectRepository,
        authz: Authz,
    ) -> None:
        super().__init__(session_maker, quotas_repo, authz)
        self.kc_user_repo = user_repo
        self.group_repo = group_repo
        self.project_repo = project_repo

    @with_db_transaction
    @_only_admins
    async def get_resource_pool_users(
        self,
        *,
        api_user: base_models.APIUser,
        resource_pool_id: int,
        keycloak_id: Optional[str] = None,
        session: AsyncSession | None = None,
    ) -> Repository2Users:
        """Get users of a specific resource pool using Authzed as the source of truth."""
        if session is None:
            raise errors.ProgrammingError(message="A session must be set to query the database")

        rp = await session.scalar(select(schemas.ResourcePoolORM).where(schemas.ResourcePoolORM.id == resource_pool_id))
        if rp is None:
            raise errors.MissingResourceError(message=f"Resource pool with id {resource_pool_id} does not exist")

        specific_user: base_models.User | None = None
        if keycloak_id is not None:
            specific_user_res = (
                await session.execute(select(schemas.UserORM).where(schemas.UserORM.keycloak_id == keycloak_id))
            ).scalar_one_or_none()
            specific_user = None if not specific_user_res else specific_user_res.dump()

        if rp.default:
            # Default pools use the no_default_access flag; preserve this behaviour
            # so that update_resource_pool_users can find disallowed users.
            disallowed_stmt = select(schemas.UserORM).where(schemas.UserORM.no_default_access == true())
            if keycloak_id:
                disallowed_stmt = disallowed_stmt.where(schemas.UserORM.keycloak_id == keycloak_id)
            disallowed_res = await session.execute(disallowed_stmt)
            disallowed = [user.dump() for user in disallowed_res.scalars().all()]
            allowed: list[base_models.User] = []
            if specific_user and specific_user not in disallowed:
                allowed = [specific_user]
            return Repository2Users(rp.id, allowed, disallowed)

        if rp.public and not rp.default:
            allowed = []
            if specific_user:
                allowed = [specific_user]
            return Repository2Users(rp.id, allowed, [])

        # Non-default, non-public pools: resolve from Authzed.
        user_ids = await self.authz.users_with_permission(
            api_user, ResourceType.resource_pool, resource_pool_id, Scope.READ
        )

        # Filter out platform admins; they have access via resource_pool_platform->is_admin
        # but should not appear in the user list.
        admin_ids = set(await self.authz._get_admin_user_ids())
        user_ids = [uid for uid in user_ids if uid not in admin_ids]

        if keycloak_id:
            if keycloak_id not in user_ids:
                return Repository2Users(resource_pool_id, allowed=[], disallowed=[])
            user = await self.kc_user_repo.get_user(id=keycloak_id, session=session)
            if user is None:
                raise errors.MissingResourceError(message=f"The user with id {keycloak_id} cannot be found.")
            return Repository2Users(
                resource_pool_id,
                allowed=[base_models.User(keycloak_id=keycloak_id, no_default_access=False)],
                disallowed=[],
            )

        # Batch-check which Authz-returned users still exist locally, reusing the same session
        # instead of opening a new DB session per user.
        existing_users = await self.kc_user_repo.get_users_by_ids(user_ids, session=session)
        existing_user_ids = {u.id for u in existing_users}
        allowed = [
            base_models.User(keycloak_id=uid, no_default_access=False) for uid in user_ids if uid in existing_user_ids
        ]

        return Repository2Users(resource_pool_id, allowed=allowed, disallowed=[])

    async def get_user_resource_pools(
        self,
        api_user: base_models.APIUser,
        keycloak_id: str,
        resource_pool_id: Optional[int] = None,
        resource_pool_name: Optional[str] = None,
    ) -> list[models.ResourcePool]:
        """Get resource pools that a specific user has access to."""
        async with self.session_maker() as session, session.begin():
            if not api_user.is_admin and api_user.id != keycloak_id:
                raise errors.ValidationError(
                    message="Users cannot query for resource pools that belong to other users."
                )

            stmt = select(schemas.ResourcePoolORM).options(selectinload(schemas.ResourcePoolORM.classes))
            stmt = stmt.where(
                or_(
                    schemas.ResourcePoolORM.public == true(),
                    schemas.ResourcePoolORM.users.any(schemas.UserORM.keycloak_id == keycloak_id),
                )
            )
            if resource_pool_name is not None:
                stmt = stmt.where(schemas.ResourcePoolORM.name == resource_pool_name)
            if resource_pool_id is not None:
                stmt = stmt.where(schemas.ResourcePoolORM.id == resource_pool_id)
            # NOTE: The line below ensures that the right users can access the right resources, do not remove.
            stmt = await _filter_by_authz(api_user, stmt, self.authz)
            res = await session.execute(stmt)
            rps: Sequence[schemas.ResourcePoolORM] = res.scalars().all()
            output: list[models.ResourcePool] = []
            for rp in rps:
                quota = await self.quotas_repo.get_quota(rp.quota, rp.get_cluster_id()) if rp.quota else None
                output.append(rp.dump(quota))
            return output

    async def _sync_user_resource_pool_membership(
        self,
        api_user: base_models.APIUser,
        user: schemas.UserORM,
        rps_to_add: Collection[schemas.ResourcePoolORM],
        rps_to_remove: Collection[schemas.ResourcePoolORM],
        session: AsyncSession,
    ) -> None:
        """Synchronize a user's resource pool memberships in SQL and Authz."""
        member_identifier = ResourcePoolMemberIdentifier(member_id=user.keycloak_id, member_type=MemberType.USER)
        for rp in rps_to_add:
            if rp not in user.resource_pools:
                user.resource_pools.append(rp)
            await self._grant_resource_pool_members(api_user, rp.id, [member_identifier])
            if rp.default or rp.public:
                await self._unprohibit_resource_pool_users(api_user, rp.id, [user.keycloak_id])
        for rp in rps_to_remove:
            if rp in user.resource_pools:
                user.resource_pools.remove(rp)
            await self._revoke_resource_pool_members(api_user, rp.id, [member_identifier])
            if rp.default or rp.public:
                await self._prohibit_resource_pool_users(api_user, rp.id, [user.keycloak_id])

    @with_db_transaction
    @_only_admins
    async def update_user_resource_pools(
        self,
        api_user: base_models.APIUser,
        keycloak_id: str,
        resource_pool_ids: list[int],
        append: bool = True,
        session: AsyncSession | None = None,
    ) -> list[models.ResourcePool]:
        """Update the resource pools that a specific user has access to."""
        if session is None:
            raise errors.ProgrammingError(message="A session must be set to query the database")
        kc_user = await self.kc_user_repo.get_user(keycloak_id)
        if kc_user is None:
            raise errors.MissingResourceError(message=f"The user with ID {keycloak_id} does not exist")
        stmt = (
            select(schemas.UserORM)
            .where(schemas.UserORM.keycloak_id == keycloak_id)
            .options(selectinload(schemas.UserORM.resource_pools))
        )
        res = await session.execute(stmt)
        user = res.scalars().first()
        if user is None:
            user = schemas.UserORM(keycloak_id=keycloak_id)
            session.add(user)
        stmt_rp = (
            select(schemas.ResourcePoolORM)
            .where(schemas.ResourcePoolORM.id.in_(resource_pool_ids))
            .options(selectinload(schemas.ResourcePoolORM.classes))
        )
        if user.no_default_access:
            stmt_rp = stmt_rp.where(schemas.ResourcePoolORM.default == false())
        res_rp = await session.execute(stmt_rp)
        rps_to_add = res_rp.scalars().all()
        if len(rps_to_add) != len(resource_pool_ids):
            missing_rps = set(resource_pool_ids).difference(set([i.id for i in rps_to_add]))
            raise errors.MissingResourceError(
                message=(
                    f"The resource pools with ids: {missing_rps} do not exist or user doesn't have access to "
                    "default resource pool."
                )
            )
        if user.no_default_access:
            default_rp = next((rp for rp in rps_to_add if rp.default), None)
            if default_rp:
                raise errors.ForbiddenError(
                    message=f"User with keycloak id {keycloak_id} cannot access the default resource pool"
                )
        existing_rp_ids = {rp.id for rp in user.resource_pools}
        new_rp_ids = {rp.id for rp in rps_to_add}
        if append:
            actual_add = [rp for rp in rps_to_add if rp.id not in existing_rp_ids]
            actual_remove: list[schemas.ResourcePoolORM] = []
        else:
            actual_add = list(rps_to_add)
            actual_remove = [rp for rp in user.resource_pools if rp.id not in new_rp_ids]
        await self._sync_user_resource_pool_membership(api_user, user, actual_add, actual_remove, session)
        output: list[models.ResourcePool] = []
        for rp in actual_add:
            quota = await self.quotas_repo.get_quota(rp.quota, rp.get_cluster_id()) if rp.quota else None
            output.append(rp.dump(quota))
        return output

    @with_db_transaction
    @_only_admins
    async def remove_user_resource_pools(
        self,
        api_user: base_models.APIUser,
        keycloak_id: str,
        resource_pool_ids: list[int],
        session: AsyncSession | None = None,
    ) -> None:
        """Remove a user from specific resource pools."""
        if session is None:
            raise errors.ProgrammingError(message="A session must be set to query the database")
        stmt = (
            select(schemas.UserORM)
            .where(schemas.UserORM.keycloak_id == keycloak_id)
            .options(selectinload(schemas.UserORM.resource_pools))
        )
        res = await session.execute(stmt)
        user = res.scalars().first()
        if user is not None:
            actual_remove = [rp for rp in user.resource_pools if rp.id in resource_pool_ids]
            await self._sync_user_resource_pool_membership(api_user, user, [], actual_remove, session)

    @_only_admins
    async def delete_resource_pool_user(
        self, api_user: base_models.APIUser, resource_pool_id: int, keycloak_id: str
    ) -> None:
        """Remove a user from a specific resource pool."""
        async with self.session_maker() as session, session.begin():
            rp_stmt = select(schemas.ResourcePoolORM).where(schemas.ResourcePoolORM.id == resource_pool_id)
            rp_res = await session.execute(rp_stmt)
            rp = rp_res.scalars().first()
            if rp is None:
                raise errors.MissingResourceError(message=f"Resource pool with id {resource_pool_id} does not exist")

            # SQL removal (existing logic)
            sub = (
                select(schemas.UserORM.id)
                .join(schemas.ResourcePoolORM, schemas.UserORM.resource_pools)
                .where(schemas.UserORM.keycloak_id == keycloak_id)
                .where(schemas.ResourcePoolORM.id == resource_pool_id)
            )
            stmt = delete(schemas.resource_pools_users).where(schemas.resource_pools_users.c.user_id.in_(sub))
            await session.execute(stmt)
            member_identifier = ResourcePoolMemberIdentifier(member_id=keycloak_id, member_type=MemberType.USER)
            await self._revoke_resource_pool_members(api_user, resource_pool_id, [member_identifier], session=session)
            if rp.default or rp.public:
                await self._prohibit_resource_pool_users(api_user, resource_pool_id, [keycloak_id], session=session)

    @_only_admins
    async def update_resource_pool_users(
        self, api_user: base_models.APIUser, resource_pool_id: int, user_ids: Collection[str], append: bool = True
    ) -> list[base_models.User]:
        """Update the users to have access to a specific resource pool."""
        async with self.session_maker() as session, session.begin():
            stmt = (
                select(schemas.ResourcePoolORM)
                .where(schemas.ResourcePoolORM.id == resource_pool_id)
                .options(
                    selectinload(schemas.ResourcePoolORM.users),
                    selectinload(schemas.ResourcePoolORM.classes),
                )
            )
            res = await session.execute(stmt)
            rp: Optional[schemas.ResourcePoolORM] = res.scalars().first()
            if rp is None:
                raise errors.MissingResourceError(
                    message=f"The resource pool with id {resource_pool_id} does not exist"
                )
            if rp.default:
                # NOTE: If the resource pool is default just check if any users are prevented from having
                # default resource pool access - and remove the restriction.
                all_existing_users = await self.get_resource_pool_users(
                    api_user=api_user, resource_pool_id=resource_pool_id, session=session
                )
                users_to_modify = [user for user in all_existing_users.disallowed if user.keycloak_id in user_ids]
                re_allowed_ids = [u.keycloak_id for u in users_to_modify]
                await self._unprohibit_resource_pool_users(api_user, resource_pool_id, re_allowed_ids, session=session)
                return await gather(
                    *[
                        self.update_user(
                            api_user=api_user, keycloak_id=no_default_user.keycloak_id, no_default_access=False
                        )
                        for no_default_user in users_to_modify
                    ]
                )
            stmt_usr = select(schemas.UserORM).where(schemas.UserORM.keycloak_id.in_(user_ids))
            res_usr = await session.execute(stmt_usr)
            users_to_add_exist = res_usr.scalars().all()
            user_ids_to_add_exist = [i.keycloak_id for i in users_to_add_exist]
            users_to_add_missing = [
                schemas.UserORM(keycloak_id=user_id) for user_id in user_ids if user_id not in user_ids_to_add_exist
            ]
            if append:
                rp_user_ids = {rp.id for rp in rp.users}
                users_to_add = [u for u in list(users_to_add_exist) + users_to_add_missing if u.id not in rp_user_ids]
                rp.users.extend(users_to_add)
                member_ids = [
                    ResourcePoolMemberIdentifier(member_id=uid, member_type=MemberType.USER) for uid in user_ids
                ]
                await self._grant_resource_pool_members(api_user, resource_pool_id, member_ids, session=session)
            else:
                current_user_ids = {u.keycloak_id for u in rp.users}
                new_user_ids = set(user_ids)
                to_remove_ids = current_user_ids - new_user_ids
                to_add_ids = new_user_ids - current_user_ids
                rp.users = list(users_to_add_exist) + users_to_add_missing
                if to_remove_ids:
                    to_remove = [
                        ResourcePoolMemberIdentifier(member_id=uid, member_type=MemberType.USER)
                        for uid in to_remove_ids
                    ]
                    await self._revoke_resource_pool_members(api_user, resource_pool_id, to_remove)
                if to_add_ids:
                    to_add = [
                        ResourcePoolMemberIdentifier(member_id=uid, member_type=MemberType.USER) for uid in to_add_ids
                    ]
                    await self._grant_resource_pool_members(api_user, resource_pool_id, to_add)
            return [usr.dump() for usr in rp.users]

    @staticmethod
    def _api_role_to_authz_role(role: str, member_type: MemberType) -> Role:
        """Map an API role string to an authorization Role."""
        match member_type:
            case MemberType.USER:
                if role == "prohibited":
                    return Role.PROHIBITED
                return Role.VIEWER
            case MemberType.GROUP | MemberType.PROJECT:
                if role == "prohibited":
                    raise errors.ValidationError(
                        message=f"Member type {member_type.value} cannot have a prohibited role"
                    )
                return Role.VIEWER

    def _build_pool_membership_changes(
        self,
        resource_pool_id: int,
        specs: Collection[tuple[str, ResourceType, Role]],
        change: Change,
    ) -> models.ResourcePoolMembershipChange:
        return models.ResourcePoolMembershipChange(
            changes=[
                MembershipChange(
                    Member(
                        role=role,
                        user_id=member_id,
                        resource_id=resource_pool_id,
                        resource_type=ResourceType.resource_pool,
                        subject_type=subject_type,
                    ),
                    change,
                )
                for member_id, subject_type, role in specs
            ]
        )

    async def _resolve_members(
        self,
        api_user: base_models.APIUser,
        members: Collection[ResourcePoolMemberIdentifier],
        skip_missing: bool = False,
    ) -> list[tuple[str, ResourceType, str, MemberType]]:
        """Resolve ResourcePoolMemberIdentifiers to (internal_id, subject_type, role, member_type) tuples."""
        resolved: list[tuple[str, ResourceType, str, MemberType]] = []
        for member in members:
            match member.member_type:
                case MemberType.USER:
                    kc_user = await self.kc_user_repo.get_user(id=member.member_id)
                    if kc_user is None:
                        if skip_missing:
                            logger.warning(f"Skipping auto-grant for missing user {member.member_id}")
                            continue
                        raise errors.MissingResourceError(message=f"User with ID {member.member_id} does not exist")
                    resolved.append((kc_user.id, ResourceType.user, member.role, member.member_type))

                case MemberType.GROUP:
                    group_id = ULID.from_str(member.member_id)
                    group = await self.group_repo.get_group_by_id(api_user, group_id)
                    resolved.append((str(group.id), ResourceType.group, member.role, member.member_type))

                case MemberType.PROJECT:
                    project_id = ULID.from_str(member.member_id)
                    project = await self.project_repo.get_project(api_user, project_id)
                    resolved.append((str(project.id), ResourceType.project, member.role, member.member_type))

        return resolved

    @with_db_transaction
    @Authz.authz_change(op=AuthzOperation.update_membership, resource=ResourceType.resource_pool)
    async def _unprohibit_resource_pool_users(
        self,
        api_user: base_models.APIUser,
        resource_pool_id: int,
        user_ids: Collection[str],
        session: AsyncSession | None = None,
    ) -> models.ResourcePoolMembershipChange | None:
        specs = [(uid, ResourceType.user, Role.PROHIBITED) for uid in user_ids]
        return self._build_pool_membership_changes(resource_pool_id, specs, Change.REMOVE)

    @with_db_transaction
    @Authz.authz_change(op=AuthzOperation.update_membership, resource=ResourceType.resource_pool)
    async def _prohibit_resource_pool_users(
        self,
        api_user: base_models.APIUser,
        resource_pool_id: int,
        user_ids: Collection[str],
        session: AsyncSession | None = None,
    ) -> models.ResourcePoolMembershipChange:
        specs = [(uid, ResourceType.user, Role.PROHIBITED) for uid in user_ids]
        return self._build_pool_membership_changes(resource_pool_id, specs, Change.ADD)

    @with_db_transaction
    @Authz.authz_change(op=AuthzOperation.update_membership, resource=ResourceType.resource_pool)
    async def _grant_resource_pool_members(
        self,
        api_user: base_models.APIUser,
        resource_pool_id: int,
        members: Collection[ResourcePoolMemberIdentifier],
        session: AsyncSession | None = None,
        skip_missing: bool = False,
    ) -> models.ResourcePoolMembershipChange | None:
        specs = await self._resolve_members(api_user, members, skip_missing=skip_missing)
        return self._build_pool_membership_changes(
            resource_pool_id,
            [
                (member_id, subject_type, self._api_role_to_authz_role(role, member_type))
                for (member_id, subject_type, role, member_type) in specs
            ],
            Change.ADD,
        )

    @with_db_transaction
    @Authz.authz_change(op=AuthzOperation.update_membership, resource=ResourceType.resource_pool)
    async def _revoke_resource_pool_members(
        self,
        api_user: base_models.APIUser,
        resource_pool_id: int,
        members: Collection[ResourcePoolMemberIdentifier],
        session: AsyncSession | None = None,
        skip_missing: bool = False,
    ) -> models.ResourcePoolMembershipChange | None:
        specs = await self._resolve_members(api_user, members, skip_missing=skip_missing)
        return self._build_pool_membership_changes(
            resource_pool_id,
            [
                (member_id, subject_type, self._api_role_to_authz_role(role, member_type))
                for (member_id, subject_type, role, member_type) in specs
            ],
            Change.REMOVE,
        )

    @_only_admins
    async def grant_resource_pool_members(
        self,
        api_user: base_models.APIUser,
        resource_pool_id: int,
        members: Collection[ResourcePoolMemberIdentifier],
        append: bool = True,
        skip_missing: bool = False,
    ) -> None:
        """Grant access to a resource pool for a collection of members (Users, Groups, Projects)."""
        async with self.session_maker() as session, session.begin():
            await self._grant_resource_pool_members(
                api_user, resource_pool_id, members, session=session, skip_missing=skip_missing
            )

    @_only_admins
    async def revoke_resource_pool_members(
        self,
        api_user: base_models.APIUser,
        resource_pool_id: int,
        members: Collection[ResourcePoolMemberIdentifier],
        skip_missing: bool = False,
    ) -> None:
        """Revoke access to a resource pool for a collection of members (Users, Groups, Projects)."""
        async with self.session_maker() as session, session.begin():
            await self._revoke_resource_pool_members(
                api_user, resource_pool_id, members, session=session, skip_missing=skip_missing
            )

    @_only_admins
    async def get_resource_pool_members(
        self,
        api_user: base_models.APIUser,
        resource_pool_id: int,
    ) -> list[ResourcePoolMemberResult]:
        """Get all members of a resource pool from Authzed, resolving IDs to human-readable identifiers."""
        async with self.session_maker() as session:
            rp = await session.scalar(
                select(schemas.ResourcePoolORM).where(schemas.ResourcePoolORM.id == resource_pool_id)
            )
            if rp is None:
                raise errors.MissingResourceError(message=f"Resource pool with id {resource_pool_id} does not exist")
        raw_members = await self.authz.get_resource_pool_members(api_user, resource_pool_id)
        results: list[ResourcePoolMemberResult] = []
        for subject_type, subject_id, authz_role in raw_members:
            match subject_type:
                case ResourceType.user.value:
                    user_info = await self.kc_user_repo.get_user(id=subject_id)
                    results.append(
                        ResourcePoolMemberResult(
                            member_type=MemberType.USER,
                            member_id=subject_id,
                            role=authz_role,
                            email=user_info.email or "" if user_info else "",
                        )
                    )
                case ResourceType.group.value:
                    try:
                        group = await self.group_repo.get_group_by_id(api_user, ULID.from_str(subject_id))
                        results.append(
                            ResourcePoolMemberResult(
                                member_type=MemberType.GROUP,
                                member_id=subject_id,
                                role=authz_role,
                                slug=group.slug,
                                name=group.name,
                            )
                        )
                    except (errors.MissingResourceError, ValueError):
                        logger.warning(
                            f"Skipping orphaned group relation for resource pool {resource_pool_id}: group {subject_id}"
                        )
                case ResourceType.project.value:
                    try:
                        project = await self.project_repo.get_project(api_user, ULID.from_str(subject_id))
                        results.append(
                            ResourcePoolMemberResult(
                                member_type=MemberType.PROJECT,
                                member_id=subject_id,
                                role=authz_role,
                                namespace=project.path.serialize(),
                                name=project.name,
                            )
                        )
                    except (errors.MissingResourceError, ValueError):
                        logger.warning(
                            f"Skipping orphaned project relation for resource pool {resource_pool_id}: "
                            f"project {subject_id}"
                        )
        return results

    @_only_admins
    async def update_resource_pool_members(
        self,
        api_user: base_models.APIUser,
        resource_pool_id: int,
        members: Collection[ResourcePoolMemberIdentifier],
        append: bool = True,
    ) -> list[ResourcePoolMemberResult]:
        """Update the members of a resource pool.

        POST (append=True) adds the given members. PUT (append=False) replaces all
        members with the given set.
        """
        async with self.session_maker() as session, session.begin():
            rp = await session.scalar(
                select(schemas.ResourcePoolORM).where(schemas.ResourcePoolORM.id == resource_pool_id)
            )
            if rp is None:
                raise errors.MissingResourceError(message=f"Resource pool with id {resource_pool_id} does not exist")

            if not append:
                current_members = await self.get_resource_pool_members(api_user, resource_pool_id)
                current_set = {(m.member_type, m.member_id, m.role) for m in current_members}
                desired_set = {(m.member_type, m.member_id, m.role) for m in members}

                to_remove = [
                    ResourcePoolMemberIdentifier(member_id=m.member_id, member_type=m.member_type, role=m.role)
                    for m in current_members
                    if (m.member_type, m.member_id, m.role) not in desired_set
                ]
                to_add = [m for m in members if (m.member_type, m.member_id, m.role) not in current_set]

                if to_remove:
                    await self._revoke_resource_pool_members(api_user, resource_pool_id, to_remove)
                if to_add:
                    await self._grant_resource_pool_members(api_user, resource_pool_id, to_add)
            else:
                await self._grant_resource_pool_members(api_user, resource_pool_id, members)

        return await self.get_resource_pool_members(api_user, resource_pool_id)

    @_only_admins
    async def update_user(self, api_user: base_models.APIUser, keycloak_id: str, **kwargs: Any) -> base_models.User:
        """Update a specific user."""
        async with self.session_maker() as session, session.begin():
            stmt = select(schemas.UserORM).where(schemas.UserORM.keycloak_id == keycloak_id)
            res = await session.execute(stmt)
            user: Optional[schemas.UserORM] = res.scalars().first()
            if not user:
                user = schemas.UserORM(keycloak_id=keycloak_id)
                session.add(user)
            allowed_updates = {"no_default_access"}
            if not set(kwargs.keys()).issubset(allowed_updates):
                raise errors.ValidationError(
                    message=f"Only the following fields {allowed_updates} can be updated for a resource pool user."
                )
            if (no_default_access := kwargs.get("no_default_access")) is not None:
                user.no_default_access = no_default_access
                default_rps_stmt = select(schemas.ResourcePoolORM.id).where(schemas.ResourcePoolORM.default == true())
                default_rps_res = await session.execute(default_rps_stmt)
                default_rp_ids = [row[0] for row in default_rps_res.all()]

                for rp_id in default_rp_ids:
                    if no_default_access:
                        await self._prohibit_resource_pool_users(api_user, rp_id, [keycloak_id], session=session)
                    else:
                        await self._unprohibit_resource_pool_users(api_user, rp_id, [keycloak_id], session=session)
            return user.dump()

    async def get_group_resource_pools(
        self, api_user: base_models.APIUser, group_slug: Slug
    ) -> list[models.ResourcePool]:
        """Get resource pools that a specific group has access to."""
        group = await self.group_repo.get_group(api_user, group_slug)
        authorized = await self.authz.has_permission(api_user, ResourceType.group, group.id, Scope.DIRECT_MEMBER)
        if not authorized:
            raise errors.MissingResourceError(
                message=f"The group with slug {group_slug} does not exist or you do not have access to it"
            )

        async with self.session_maker() as session, session.begin():
            allowed_ids = [int(rp) async for rp in self.authz.get_group_resource_pools(str(group.id))]
            stmt = (
                select(schemas.ResourcePoolORM)
                .options(selectinload(schemas.ResourcePoolORM.classes))
                .where(schemas.ResourcePoolORM.id.in_(allowed_ids))
            )
            res = await session.execute(stmt)
            rps: Sequence[schemas.ResourcePoolORM] = res.scalars().all()
            output: list[models.ResourcePool] = []
            for rp in rps:
                quota = await self.quotas_repo.get_quota(rp.quota, rp.get_cluster_id()) if rp.quota else None
                output.append(rp.dump(quota))
            return output


@dataclass
class ClusterConfigFinder:
    """Finds clusters for use with the k8s_clients."""

    session_maker: Callable[..., AsyncSession]

    async def select_all(self, cluster_id: ULID | None = None) -> AsyncGenerator[ClusterInfo, Any]:
        """Get cluster settings from the database."""

        async with self.session_maker() as session:
            query = select(ClusterORM)
            if cluster_id is not None:
                query = query.where(ClusterORM.id == cluster_id)

            clusters = await session.stream_scalars(query)
            async for cluster in clusters:
                yield ClusterInfo(id=ClusterId(cluster.id), config_name=cluster.config_name)


@dataclass
class ClusterRepository:
    """Repository for cluster configurations."""

    session_maker: Callable[..., AsyncSession]
    remote_ssh_setup: RemoteClusterSshSetup

    async def find_by_fingerprint(self, pk_fingerprint: str) -> SavedClusterSettings | None:
        """Looks up a cluster using the fingerprint of the public key used to authenticate at its ssh proxy."""
        async with self.session_maker() as session:
            stmt = (
                select(ClusterORM)
                .join(ClusterORM.ssh_settings)
                .where(ClusterSshSettingsORM.public_auth_key_fingerprint == pk_fingerprint)
                .options(contains_eager(ClusterORM.ssh_settings))
            )
            cluster = (await session.scalars(stmt)).one_or_none()
            return cluster.dump() if cluster else None

    async def select_all(self, cluster_id: ULID | None = None) -> AsyncGenerator[SavedClusterSettings, Any]:
        """Get cluster configurations from the database."""
        async with self.session_maker() as session:
            query = select(ClusterORM).options(joinedload(ClusterORM.ssh_settings))
            if cluster_id is not None:
                query = query.where(ClusterORM.id == cluster_id)

            clusters = await session.stream_scalars(query)
            async for cluster in clusters:
                yield cluster.dump()

    async def select(self, cluster_id: ULID) -> SavedClusterSettings:
        """Get cluster configurations from the database."""
        async for cluster in self.select_all(cluster_id):
            return cluster

        raise errors.MissingResourceError(message=f"Cluster definition id='{cluster_id}' does not exist.")

    @_only_admins
    async def insert(
        self, api_user: base_models.APIUser, cluster: ClusterSettings
    ) -> tuple[SavedClusterSettings, SshKeyPair | None]:
        """Creates a new cluster configuration."""

        cluster_orm = ClusterORM.load(cluster)
        async with self.session_maker() as session, session.begin():
            res = await session.scalar(select(ClusterORM).where(ClusterORM.name == cluster_orm.name))
            if res is not None:
                raise errors.ConflictError(
                    message="Cannot create a cluster because the name is already used, please try a different name.",
                    quiet=True,
                )
            res = await session.scalar(select(ClusterORM).where(ClusterORM.config_name == cluster_orm.config_name))
            if res is not None:
                raise errors.ConflictError(
                    message="Cannot create a cluster because the config_name is already used, "
                    "please try a different one.",
                    quiet=True,
                )

            session.add(cluster_orm)
            await session.flush()
            await session.refresh(cluster_orm)

            kpair: SshKeyPair | None = None
            if cluster.ssh_settings:
                cluster_id = ClusterId(cluster_orm.id)
                ssh_settings, kpair = await self.remote_ssh_setup.setup_remote_cluster(cluster_id, cluster.ssh_settings)
                cluster_orm.ssh_settings = ClusterSshSettingsORM.load(ssh_settings)

            return cluster_orm.dump(), kpair

    @_only_admins
    async def update(self, api_user: base_models.APIUser, cluster: ClusterPatch, cluster_id: ULID) -> ClusterSettings:
        """Updates a cluster configuration."""

        async with self.session_maker() as session, session.begin():
            saved_cluster = (
                await session.scalars(
                    select(ClusterORM).options(joinedload(ClusterORM.ssh_settings)).where(ClusterORM.id == cluster_id)
                )
            ).one_or_none()
            if saved_cluster is None:
                raise errors.MissingResourceError(message=f"Cluster definition id='{cluster_id}' does not exist.")

            if cluster.ssh_settings:
                patch = cluster.ssh_settings
                if saved_cluster.ssh_settings is None:
                    create_ssh = patch.to_create_model()
                    create_ssh, _ = await self.remote_ssh_setup.setup_remote_cluster(ClusterId(cluster_id), create_ssh)
                    saved_cluster.ssh_settings = ClusterSshSettingsORM.load(create_ssh)
                else:
                    if patch.target_host:
                        saved_cluster.ssh_settings.target_host = patch.target_host
                    if patch.target_port:
                        saved_cluster.ssh_settings.target_port = patch.target_port
                    if patch.username:
                        saved_cluster.ssh_settings.username = patch.username
                    if patch.public_host_key:
                        saved_cluster.ssh_settings.public_host_key = patch.public_host_key

            _new_session_protocol = cluster.session_protocol or saved_cluster.session_protocol
            if isinstance(_new_session_protocol, SessionProtocol):
                new_session_protocol = _new_session_protocol.value.lower()
            else:
                new_session_protocol = _new_session_protocol.lower()
            new_session_tls_secret_name = cluster.session_tls_secret_name or saved_cluster.session_tls_secret_name
            new_session_ingress_use_default_cluster_tls_cert = (
                cluster.session_ingress_use_default_cluster_tls_cert
                or saved_cluster.session_ingress_use_default_cluster_tls_cert
            )
            match (
                new_session_protocol,
                new_session_tls_secret_name,
                new_session_ingress_use_default_cluster_tls_cert,
            ):
                case ("https", str(), True) if new_session_tls_secret_name:
                    raise errors.ValidationError(
                        message=f"You are patching cluster {saved_cluster.id} which uses or will use https but"
                        "you are using or will use both the TLS secret name and the flag "
                        "that indicates that the cluster default TLS secret should be used.",
                        detail="Please use only one of the two configuration options.",
                    )
                case ("https", ResetType.Reset, False) | ("https", "", False):
                    raise errors.ValidationError(
                        message=f"You are patching cluster {saved_cluster.id} which uses or will use https but"
                        "you are also removing both the TLS secret name and the flag "
                        "that indicates that the cluster default TLS secret should be used.",
                        detail="Please use only one of the two configuration options.",
                    )

            for key, value in asdict(cluster).items():
                match key, value:
                    case "session_protocol", SessionProtocol():
                        setattr(saved_cluster, key, value.value)
                    case "session_storage_class", "":
                        # If we received an empty string in the storage class, reset it to the default storage class by
                        # setting it to None.
                        setattr(saved_cluster, key, None)
                    case "service_account_name", "":
                        # If we received an empty string in the service account name, set it back to None.
                        setattr(saved_cluster, key, None)
                    case "session_tls_secret_name", "":
                        setattr(saved_cluster, key, None)
                    case "session_tls_secret_name", ResetType.Reset:
                        setattr(saved_cluster, key, None)
                    case "ssh_settings", _:
                        pass
                    case _, None:
                        # Do not modify a value which has not been set in the patch
                        pass
                    case _, _:
                        setattr(saved_cluster, key, value)

            await session.flush()
            await session.refresh(saved_cluster)

            return saved_cluster.dump()

    async def get_cluster_id_for_resource_class(self, class_id: int) -> ClusterId | None:
        """Return the cluster ID for the resource pool containing the given resource class.

        Returns None if the resource pool uses the default cluster.
        """
        async with self.session_maker() as session:
            stmt = (
                select(schemas.ResourcePoolORM.cluster_id)
                .join(schemas.ResourceClassORM, schemas.ResourceClassORM.resource_pool_id == schemas.ResourcePoolORM.id)
                .where(schemas.ResourceClassORM.id == class_id)
            )
            result = await session.scalar(stmt)
            if result is None:
                return None
            return ClusterId(result)

    @_only_admins
    async def get_resource_class_by_id(
        self, api_user: base_models.APIUser, class_id: int
    ) -> models.ResourceClass | None:
        """Return the resource class with the given ID, including quota from the parent resource pool."""
        async with self.session_maker() as session:
            stmt = select(schemas.ResourceClassORM).where(schemas.ResourceClassORM.id == class_id)
            result = await session.scalar(stmt)
            if result is None:
                return None
            return result.dump()

    @_only_admins
    async def delete(self, api_user: base_models.APIUser, cluster_id: ULID) -> None:
        """Get cluster configurations from the database."""

        async with self.session_maker() as session, session.begin():
            r = await session.scalars(select(ClusterORM).where(ClusterORM.id == cluster_id))
            cluster = r.one_or_none()
            if cluster is not None:
                if cluster.ssh_settings:
                    await self.remote_ssh_setup.delete_remote_cluster_key(api_user, ClusterId(cluster_id))
                await session.delete(cluster)


@dataclass
class ResourceFlavorRepository:
    """Repository for resource flavors."""

    session_maker: Callable[..., AsyncSession]
    quotas_repo: QuotaRepository

    async def get_flavors(self, name: str | None = None) -> list[models.ResourceFlavor]:
        """Get all resource flavors from the database."""
        async with self.session_maker() as session:
            stmt = select(schemas.ResourceFlavorORM).order_by(schemas.ResourceFlavorORM.name)
            if name is not None:
                stmt = stmt.where(schemas.ResourceFlavorORM.name == name)
            res = await session.scalars(stmt)
            return [flavor.dump() for flavor in res]

    async def get_flavor(self, flavor_id: ULID) -> models.ResourceFlavor:
        """Get a specific resource flavor from the database."""
        async with self.session_maker() as session:
            flavor = await _get_flavor_orm(session, flavor_id)
            return flavor.dump()

    async def get_flavor_resource_classes(self, flavor_id: ULID) -> list[models.LinkedResourceClass]:
        """Get every resource class linked to a resource flavor, with the pool it belongs to."""
        async with self.session_maker() as session:
            await _get_flavor_orm(session, flavor_id)
            return [
                models.LinkedResourceClass(
                    id=cls.id,
                    name=cls.name,
                    resource_pool_id=cls.resource_pool_id,
                    resource_pool_name=cls.resource_pool.name if cls.resource_pool is not None else None,
                )
                for cls in await _get_linked_classes(session, flavor_id)
            ]

    @_only_admins
    async def insert_flavor(
        self, api_user: base_models.APIUser, new_flavor: models.UnsavedResourceFlavor
    ) -> models.ResourceFlavor:
        """Insert a new resource flavor in the database."""
        async with self.session_maker() as session, session.begin():
            existing = await session.scalar(
                select(schemas.ResourceFlavorORM).where(schemas.ResourceFlavorORM.name == new_flavor.name)
            )
            if existing is not None:
                raise errors.ConflictError(
                    message=f"A resource flavor with the name {new_flavor.name} already exists.", quiet=True
                )
            flavor = schemas.ResourceFlavorORM.from_unsaved_model(new_flavor)
            session.add(flavor)
            await session.flush()
            await session.refresh(flavor)
            return flavor.dump()

    @_only_admins
    async def update_flavor(
        self, api_user: base_models.APIUser, flavor_id: ULID, update: models.ResourceFlavorPatch
    ) -> models.ResourceFlavor:
        """Update a resource flavor in the database."""
        async with self.session_maker() as session, session.begin():
            flavor = await _get_flavor_orm(session, flavor_id)
            if update.name is not None and update.name != flavor.name:
                existing = await session.scalar(
                    select(schemas.ResourceFlavorORM).where(schemas.ResourceFlavorORM.name == update.name)
                )
                if existing is not None:
                    raise errors.ConflictError(
                        message=f"A resource flavor with the name {update.name} already exists.", quiet=True
                    )
                flavor.name = update.name
            if update.cpu is not None:
                flavor.cpu = update.cpu
            if update.memory is not None:
                flavor.memory = update.memory
            if update.max_storage is not None:
                flavor.max_storage = update.max_storage
            if update.default_storage is not None:
                flavor.default_storage = update.default_storage
            if update.gpu is not None:
                flavor.gpu = update.gpu
            if update.description is RESET:
                flavor.description = None
            elif isinstance(update.description, str):
                flavor.description = update.description
            if flavor.default_storage > flavor.max_storage:
                raise errors.ValidationError(
                    message="The default storage cannot be larger than the max allowable storage."
                )
            if any(value is not None for value in (update.cpu, update.memory, update.gpu)):
                await _reject_classes_over_quota(session, self.quotas_repo, flavor)
            await session.flush()
            await session.refresh(flavor)
            return flavor.dump()

    @_only_admins
    async def delete_flavor(self, api_user: base_models.APIUser, flavor_id: ULID) -> None:
        """Delete a resource flavor, unless a resource class is still linked to it."""
        async with self.session_maker() as session, session.begin():
            flavor = await session.scalar(
                select(schemas.ResourceFlavorORM).where(schemas.ResourceFlavorORM.id == flavor_id)
            )
            if flavor is None:
                return
            names = [cls.name for cls in await _get_linked_classes(session, flavor_id)]
            if names:
                raise errors.ConflictError(
                    message=(
                        f"The resource flavor {flavor.name} cannot be deleted because it is still linked to the "
                        f"resource classes: {', '.join(names)}."
                    )
                )
            await session.delete(flavor)


def _default_priority_class_enabled_from_env() -> bool:
    """Whether sessions in pools without a quota use the default priority class.

    Turn it off with NB_SESSIONS__DEFAULT_PRIORITY_CLASS_ENABLED=false when the data service cannot manage
    priority classes (they are cluster scoped), so session pods do not reference a class that does not exist.
    """
    return os.environ.get("NB_SESSIONS__DEFAULT_PRIORITY_CLASS_ENABLED", "true").lower() == "true"


@dataclass
class QuotaRepository:
    """Adapter for CRUD operations on resource quotas and priority classes in k8s."""

    rq_client: ResourceQuotaClient
    pc_client: PriorityClassClient
    default_priority_class_enabled: bool = field(default_factory=_default_priority_class_enabled_from_env)
    _label_name: str = field(init=False, default="app")
    _label_value: str = field(init=False, default="renku")

    async def get_quota(self, name: str | None, cluster_id: ClusterId) -> models.Quota | None:
        """Get a specific quota by name."""
        if not name:
            return None
        try:
            res_quota = await self.rq_client.read_resource_quota(name=name, cluster_id=cluster_id)
        except errors.MissingResourceError:
            return None
        return models.Quota.from_k8s_resource_quota(res_quota)

    async def create_quota(self, new_quota: models.UnsavedQuota, cluster_id: ClusterId) -> models.Quota:
        """Create a resource quota and priority class."""
        quota = models.Quota(
            cpu=new_quota.cpu,
            memory=new_quota.memory,
            gpu=new_quota.gpu,
            gpu_kind=new_quota.gpu_kind,
            id=new_quota.id if isinstance(new_quota, models.Quota) else str(uuid4()),
        )
        labels = {self._label_name: self._label_value}
        await self._ensure_priority_class(self._quota_priority_class(quota.id, cluster_id))
        res = await self.rq_client.create_resource_quota(quota.to_patch(labels), cluster_id)
        return models.Quota.from_k8s_resource_quota(res)

    async def delete_quota(self, name: str, cluster_id: ClusterId) -> None:
        """Delete a resource quota and its priority classes."""
        for pc_name in [name, models.preemptible_priority_class_name(name)]:
            await self.pc_client.delete_priority_class(
                meta=K8sPriorityClass.meta(pc_name, cluster_id), propagation_policy=DeletePropagationPolicy.foreground
            )
        await self.rq_client.delete_resource_quota(name=name, cluster_id=cluster_id)

    async def migrate_quota(self, quota_id: str, cluster_id: ClusterId) -> None:
        """Bring the priority class and scope of an existing quota up to date."""
        await self._ensure_priority_class(self._quota_priority_class(quota_id, cluster_id))
        res_quota = await self.rq_client.read_resource_quota(name=quota_id, cluster_id=cluster_id)
        scope_selector = models.quota_scope_selector(quota_id)
        if res_quota.manifest.to_dict().get("spec", {}).get("scopeSelector") != scope_selector:
            await self.rq_client.patch_resource_quota(quota_id, {"spec": {"scopeSelector": scope_selector}}, cluster_id)

    def priority_class_name(self, resource_class: models.ResourceClass) -> str | None:
        """Return the priority class for a session or a job in the resource class, None for no priority class."""
        if not resource_class.quota:
            return DEFAULT_SESSION_PRIORITY_CLASS if self.default_priority_class_enabled else None
        if resource_class.preemptible:
            return models.preemptible_priority_class_name(resource_class.quota)
        return resource_class.quota

    async def ensure_preemptible_priority_class(self, quota_id: str, cluster_id: ClusterId) -> None:
        """Create the preemptible priority class of a quota if it is missing."""
        await self._ensure_priority_class(
            K8sPriorityClass.new(
                name=models.preemptible_priority_class_name(quota_id),
                cluster=cluster_id,
                global_default=False,
                value=PREEMPTIBLE_PRIORITY_VALUE,
                preemption_policy="Never",
                description="Renku resource quota priority class for preemptible resource classes",
                labels={self._label_name: self._label_value},
            )
        )

    async def ensure_default_priority_class(self, cluster_id: ClusterId) -> None:
        """Create the priority class of resource pools without a quota if it is missing and enabled."""
        if not self.default_priority_class_enabled:
            return
        await self._ensure_priority_class(
            K8sPriorityClass.new(
                name=DEFAULT_SESSION_PRIORITY_CLASS,
                cluster=cluster_id,
                global_default=False,
                value=SESSION_PRIORITY_VALUE,
                preemption_policy="PreemptLowerPriority",
                description="Renku priority class for resource pools without a quota",
                labels={self._label_name: self._label_value},
            )
        )

    def _quota_priority_class(self, quota_id: str, cluster_id: ClusterId) -> K8sPriorityClass:
        return K8sPriorityClass.new(
            name=quota_id,
            cluster=cluster_id,
            global_default=False,
            value=SESSION_PRIORITY_VALUE,
            preemption_policy="PreemptLowerPriority",
            description="Renku resource quota priority class",
            labels={self._label_name: self._label_value},
        )

    async def _ensure_priority_class(self, desired: K8sPriorityClass) -> None:
        meta = K8sPriorityClass.meta(desired.name, desired.cluster)
        current = await self.pc_client.read_priority_class(meta)
        if current is None:
            await self.pc_client.create_priority_class(desired)
        elif current.manifest.get("preemptionPolicy") != desired.manifest.preemptionPolicy:
            await self.pc_client.delete_priority_class(meta=meta, propagation_policy=DeletePropagationPolicy.foreground)
            await self.pc_client.create_priority_class(desired)

    async def update_quota(self, quota: models.Quota, cluster_id: ClusterId) -> models.Quota:
        """Update a specific resource quota."""
        patch = quota.to_patch({self._label_name: self._label_value})
        patched_quota = await self.rq_client.patch_resource_quota(quota.id, patch, cluster_id)
        return models.Quota.from_k8s_resource_quota(patched_quota)


class StorageFlavorRepository:
    """Repository for storage flavors."""

    async def get_all_storage_flavors(
        self, session: AsyncSession, user: base_models.APIUser
    ) -> AsyncIterator[models.StorageFlavor]:
        """Get all storage flavors from the database."""
        stream = await self._get_all_storage_flavors_orm(session=session, user=user)
        async for sf_orm in stream:
            yield sf_orm.dump()

    async def _get_all_storage_flavors_orm(
        self, session: AsyncSession, user: base_models.APIUser
    ) -> AsyncScalarResult[schemas.StorageFlavorORM]:
        if user.id is None or not user.is_admin:
            raise errors.ForbiddenError(message="You do not have the required permissions for this operation.")
        stmt = select(schemas.StorageFlavorORM).order_by(schemas.StorageFlavorORM.id.asc())
        return await session.stream_scalars(stmt)

    async def get_storage_flavor_or_none(
        self, session: AsyncSession, user: base_models.APIUser, storage_flavor_id: ULID
    ) -> models.StorageFlavor | None:
        """Get a storage flavor from the database."""
        sf_orm = await self._get_storage_flavor_or_none_orm(
            session=session, user=user, storage_flavor_id=storage_flavor_id
        )
        return sf_orm.dump() if sf_orm is not None else None

    async def get_storage_flavor(
        self, session: AsyncSession, user: base_models.APIUser, storage_flavor_id: ULID
    ) -> models.StorageFlavor:
        """Get a storage flavor from the database."""
        storage_flavor = await self.get_storage_flavor_or_none(
            session=session, user=user, storage_flavor_id=storage_flavor_id
        )
        if storage_flavor is None:
            raise errors.MissingResourceError(message=f"Storage flavor '{str(storage_flavor_id)}' does not exist.")
        return storage_flavor

    async def _get_storage_flavor_or_none_orm(
        self, session: AsyncSession, user: base_models.APIUser, storage_flavor_id: ULID
    ) -> schemas.StorageFlavorORM | None:
        if user.id is None or not user.is_admin:
            raise errors.ForbiddenError(message="You do not have the required permissions for this operation.")
        stmt = select(schemas.StorageFlavorORM).where(schemas.StorageFlavorORM.id == storage_flavor_id)
        res = await session.scalars(stmt)
        return res.one_or_none()

    async def insert_storage_flavor(
        self, session: AsyncSession, user: base_models.APIUser, storage_flavor: models.UnsavedStorageFlavor
    ) -> models.StorageFlavor:
        """Insert a new storage flavor into the database."""
        if user.id is None or not user.is_admin:
            raise errors.ForbiddenError(message="You do not have the required permissions for this operation.")

        sf_orm = schemas.StorageFlavorORM(
            k8s_storage_class_name=storage_flavor.k8s_storage_class_name,
            display_name=storage_flavor.display_name,
            min_size=storage_flavor.min_size_bytes,
            admin_documentation=storage_flavor.admin_documentation,
            documentation=storage_flavor.documentation,
        )

        session.add(sf_orm)
        await session.flush()
        return sf_orm.dump()

    async def update_storage_flavor(
        self,
        session: AsyncSession,
        user: base_models.APIUser,
        storage_flavor_id: ULID,
        patch: models.StorageFlavorPatch,
        etag: str,
    ) -> models.StorageFlavor:
        """Update a storage flavor in the database."""
        sf_orm = await self._get_storage_flavor_or_none_orm(
            session=session, user=user, storage_flavor_id=storage_flavor_id
        )
        if sf_orm is None:
            raise errors.MissingResourceError(message=f"Storage flavor '{str(storage_flavor_id)}' does not exist.")

        current_etag = sf_orm.dump().etag
        if current_etag != etag:
            raise errors.ConflictError(message=f"Current ETag is {current_etag}, not {etag}.")

        if patch.display_name is not None:
            sf_orm.display_name = patch.display_name
        if patch.min_size_bytes is not None:
            sf_orm.min_size = patch.min_size_bytes
        if patch.admin_documentation == "":
            sf_orm.admin_documentation = None
        elif patch.admin_documentation is not None:
            sf_orm.admin_documentation = patch.admin_documentation
        if patch.documentation == "":
            sf_orm.documentation = None
        elif patch.documentation is not None:
            sf_orm.documentation = patch.documentation

        await session.flush()
        await session.refresh(sf_orm)
        return sf_orm.dump()

    async def delete_storage_flavor(
        self,
        session: AsyncSession,
        user: base_models.APIUser,
        storage_flavor_id: ULID,
    ) -> None:
        """Delete a storage flavor from the database."""
        sf_orm = await self._get_storage_flavor_or_none_orm(
            session=session, user=user, storage_flavor_id=storage_flavor_id
        )
        if sf_orm is None:
            return None
        await session.delete(sf_orm)
        await session.flush()
        return None


class StorageQuotaRepository:
    """Repository for storage quotas."""

    def __init__(self, storage_flavor_repo: StorageFlavorRepository, authz: Authz) -> None:
        self.storage_flavor_repo = storage_flavor_repo
        self.authz: Authz = authz

    async def get_all_storage_quotas(
        self, session: AsyncSession, user: base_models.APIUser
    ) -> AsyncIterator[models.StorageQuota]:
        """Get all storage quotas from the database."""
        stream = await self._get_all_storage_quotas_orm(session=session, user=user)
        async for sq_orm in stream:
            yield sq_orm.dump()

    async def _get_all_storage_quotas_orm(
        self, session: AsyncSession, user: base_models.APIUser
    ) -> AsyncScalarResult[schemas.StorageQuotaORM]:
        stmt = (
            select(schemas.StorageQuotaORM)
            .join(schemas.StorageQuotaORM.resource_pool)
            .order_by(schemas.StorageQuotaORM.id.asc())
        )
        # NOTE: The line below ensures that the right users can access the right resources, do not remove.
        stmt = await _filter_by_authz(user, stmt, self.authz)
        return await session.stream_scalars(stmt)

    async def get_storage_quota_or_none(
        self, session: AsyncSession, user: base_models.APIUser, storage_quota_id: ULID
    ) -> models.StorageQuota | None:
        """Get a storage quota from the database."""
        sq_orm = await self._get_storage_quota_or_none_orm(
            session=session, user=user, storage_quota_id=storage_quota_id
        )
        return sq_orm.dump() if sq_orm is not None else None

    async def get_storage_quota(
        self, session: AsyncSession, user: base_models.APIUser, storage_quota_id: ULID
    ) -> models.StorageQuota:
        """Get a storage quota from the database."""
        storage_quota = await self.get_storage_quota_or_none(
            session=session, user=user, storage_quota_id=storage_quota_id
        )
        if storage_quota is None:
            raise errors.MissingResourceError(
                message=f"Storage quota with ID '{str(storage_quota_id)}' does not exist "
                "or you do not have access to it."
            )
        return storage_quota

    async def _get_storage_quota_or_none_orm(
        self, session: AsyncSession, user: base_models.APIUser, storage_quota_id: ULID
    ) -> schemas.StorageQuotaORM | None:
        stmt = select(schemas.StorageQuotaORM).where(schemas.StorageQuotaORM.id == storage_quota_id)
        res = await session.scalars(stmt)
        sq_orm = res.one_or_none()
        if sq_orm is None:
            return None
        authorized = user.is_admin or await self.authz.has_permission(
            user, ResourceType.resource_pool, sq_orm.resource_pool_id, Scope.READ
        )
        return sq_orm if authorized else None

    async def insert_storage_quota(
        self, session: AsyncSession, user: base_models.APIUser, storage_quota: models.UnsavedStorageQuota
    ) -> models.StorageQuota:
        """Insert a new storage quota into the database."""
        if user.id is None or not user.is_admin:
            raise errors.ForbiddenError(message="You do not have the required permissions for this operation.")

        resource_pool_id = storage_quota.resource_pool_id
        rp_stmt = select(schemas.ResourcePoolORM).where(schemas.ResourcePoolORM.id == resource_pool_id)
        rp_res = await session.scalars(rp_stmt)
        rp_orm = rp_res.one_or_none()
        if rp_orm is None:
            raise errors.MissingResourceError(message=f"The resource pool with ID {resource_pool_id} does not exist.")

        storage_flavor_id = storage_quota.storage_flavor_id
        await self.storage_flavor_repo.get_storage_flavor(
            session=session, user=user, storage_flavor_id=storage_flavor_id
        )

        sq_orm = schemas.StorageQuotaORM(
            resource_pool_id=resource_pool_id,
            storage_flavor_id=storage_flavor_id,
            total_size=storage_quota.total_size_bytes,
            max_size=storage_quota.max_size_bytes,
        )

        session.add(sq_orm)
        await session.flush()
        await session.refresh(sq_orm)
        return sq_orm.dump()

    async def update_storage_quota(
        self,
        session: AsyncSession,
        user: base_models.APIUser,
        storage_quota_id: ULID,
        patch: models.StorageQuotaPatch,
        etag: str,
    ) -> models.StorageQuota:
        """Update a storage quota in the database."""
        if user.id is None or not user.is_admin:
            raise errors.ForbiddenError(message="You do not have the required permissions for this operation.")
        sq_orm = await self._get_storage_quota_or_none_orm(
            session=session, user=user, storage_quota_id=storage_quota_id
        )
        if sq_orm is None:
            raise errors.MissingResourceError(
                message=f"Storage quota with ID '{str(storage_quota_id)}' does not exist."
            )

        current_etag = sq_orm.dump().etag
        if current_etag != etag:
            raise errors.ConflictError(message=f"Current ETag is {current_etag}, not {etag}.")

        if patch.total_size_bytes is not None:
            sq_orm.total_size = patch.total_size_bytes
        if patch.max_size_bytes is not None:
            sq_orm.max_size = patch.max_size_bytes

        await session.flush()
        await session.refresh(sq_orm)
        return sq_orm.dump()

    async def delete_storage_quota(
        self,
        session: AsyncSession,
        user: base_models.APIUser,
        storage_quota_id: ULID,
    ) -> None:
        """Delete a storage quota from the database."""
        if user.id is None or not user.is_admin:
            raise errors.ForbiddenError(message="You do not have the required permissions for this operation.")
        sq_orm = await self._get_storage_quota_or_none_orm(
            session=session, user=user, storage_quota_id=storage_quota_id
        )
        if sq_orm is None:
            return None
        await session.delete(sq_orm)
        await session.flush()
        return None

    async def get_storage_quota_resources(
        self, session: AsyncSession, user: base_models.APIUser, storage_quota_id: ULID
    ) -> models.StorageQuotaResources:
        """Get a report of consumed resources of a storage quota from the database."""
        sq_orm = await self._get_storage_quota_or_none_orm(
            session=session, user=user, storage_quota_id=storage_quota_id
        )
        if sq_orm is None:
            raise errors.MissingResourceError(
                message=f"Storage quota with ID '{str(storage_quota_id)}' does not exist "
                "or you do not have access to it."
            )

        stmt = (
            select(storage_schemas.ProjectStorageV2ORM)
            .where(storage_schemas.ProjectStorageV2ORM.storage_quota_id == storage_quota_id)
            .order_by(storage_schemas.ProjectStorageV2ORM.id.asc())
        )
        stream = await session.stream_scalars(stmt)

        allocated_size = ByteSize(0)
        requested_size = ByteSize(0)
        async for storage_orm in stream:
            if (
                storage_orm.k8s_pvc_name
                and storage_orm.actual_size is not None
                and storage_orm.actual_size > storage_orm.requested_size
            ):
                allocated_size += storage_orm.actual_size
            elif storage_orm.k8s_pvc_name:
                allocated_size += storage_orm.requested_size
            else:
                requested_size += storage_orm.requested_size

        free_size: ByteSize
        if allocated_size + requested_size >= sq_orm.total_size:
            free_size = ByteSize(0)
        else:
            free_size = sq_orm.total_size - allocated_size - requested_size

        return models.StorageQuotaResources(
            id=storage_quota_id,
            allocated_size_bytes=allocated_size,
            requested_size_bytes=requested_size,
            free_size_bytes=free_size,
        )
