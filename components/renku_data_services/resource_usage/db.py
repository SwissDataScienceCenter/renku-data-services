"""Repository implementation."""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime

import sqlalchemy.sql as sa
from sqlalchemy import bindparam, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from renku_data_services.app_config import logging
from renku_data_services.crc.orm import ResourcePoolORM
from renku_data_services.resource_usage.model import (
    Credit,
    CreditPeriod,
    Interval,
    next_week_start,
    week_start,
)
from renku_data_services.resource_usage.orm import (
    ResourceRequestsLimitsORM,
)
from renku_data_services.utils.sqlalchemy import CreditType, get_postgres_error_code

logger = logging.getLogger(__file__)


class ResourceRequestsRepo:
    """Repository for resource requests data."""

    def __init__(self, session_maker: Callable[..., AsyncSession]) -> None:
        self.session_maker = session_maker

    async def get_quota_enforced(self, resource_class_id: int) -> bool | None:
        """Return the quota_enforced flag for a resource class, or None if the resource class does not exist."""
        stmt = sa.text("""select quota_enforced from resource_pools.resource_classes where id = :class_id""")
        async with self.session_maker() as session:
            result = await session.execute(stmt, {"class_id": resource_class_id})
            row = result.one_or_none()
            return None if row is None else bool(row.quota_enforced)

    async def set_user_limits(self, pool: int, user_limit: Credit) -> bool:
        """Updates (insert or update) the user limit of the given pool.

        Return false if the resource pool doesn't exist.
        """
        stmt = sa.text("""
        insert into resource_pools.resource_requests_limits
          (resource_pool_id, user_limit)
        values
          (:pool_id, :user_limit)
        on conflict (resource_pool_id) do update
        set
          user_limit = EXCLUDED.user_limit
        """).bindparams(bindparam("user_limit", type_=CreditType()))
        async with self.session_maker() as session, session.begin():
            try:
                await session.execute(stmt, {"pool_id": pool, "user_limit": user_limit})
                return True
            except IntegrityError as ie:
                # impl note: if a resource pool doesn't exist, the sql statement results in a foreign key error
                # that is postgres error code 23503 (https://www.postgresql.org/docs/current/errcodes-appendix.html)
                ec = get_postgres_error_code(ie)
                if ec == "23503":
                    return False
                else:
                    raise

    async def delete_user_limits(self, pool: int) -> None:
        """Removes user limits from the resource pool."""
        stmt = sa.text("delete from resource_pools.resource_requests_limits where resource_pool_id = :pool")
        async with self.session_maker() as session, session.begin():
            await session.execute(stmt, {"pool": pool})

    async def find_user_limits(self, pool: int, current_time: datetime | None = None) -> CreditPeriod | None:
        """Finds the weekly per-user limit of the given resource pool.

        If the resource pool doesn't exist, None is returned. If the pool exists, but has no
        limits defined, the limit returned is unlimited. The expiry is the start of the next
        calendar week (Monday 00:00 UTC), when the weekly limit resets.
        """
        stmt = (
            select(ResourcePoolORM.id, ResourceRequestsLimitsORM.user_limit)
            .outerjoin(ResourceRequestsLimitsORM, ResourceRequestsLimitsORM.id == ResourcePoolORM.id)
            .where(ResourcePoolORM.id == pool)
        )
        async with self.session_maker() as session:
            result = await session.execute(stmt)
            row = result.one_or_none()
        if row is None:
            return None
        user_limit = row.user_limit if row.user_limit is not None else Credit.unlimited()
        return CreditPeriod(value=user_limit, period=Interval(week_start(current_time), next_week_start(current_time)))
