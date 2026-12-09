"""Tests for resource data."""

from datetime import UTC, datetime

import pytest
import sqlalchemy as sa

from renku_data_services.data_api.dependencies import DependencyManager
from renku_data_services.migrations.core import run_migrations_for_app
from renku_data_services.resource_usage.db import ResourceRequestsRepo
from renku_data_services.resource_usage.model import Credit, Interval, next_week_start, week_start


async def create_resource_class(app_manager_instance: DependencyManager) -> tuple[int, int]:
    """Create a resource pool and class."""
    async with app_manager_instance.config.db.async_session_maker() as session, session.begin():
        stmt = sa.text("""
        insert into resource_pools.resource_pools (name,quota,"default","public")
        values ('test', '1',true,true)
        returning id""")
        res = await session.execute(stmt)
        pool_id = res.scalar_one()
        stmt = sa.text("""
        insert into resource_pools.resource_classes
          (name,cpu,gpu,memory,max_storage,default_storage,"default",resource_pool_id)
        values ('test',5,0,1000,1000,500,true,:pool)
        returning id""")
        res = await session.execute(stmt, {"pool": pool_id})
        class_id = res.scalar_one()
        return (pool_id, class_id)


@pytest.mark.asyncio
async def test_resource_requests_limits(app_manager_instance: DependencyManager) -> None:
    run_migrations_for_app("common")
    repo = ResourceRequestsRepo(app_manager_instance.config.db.async_session_maker)

    (pool_id, _) = await create_resource_class(app_manager_instance)

    # An existing pool without limits has an unlimited user limit
    user_limit = await repo.find_user_limits(pool_id)
    assert user_limit is not None
    assert user_limit.value == Credit.unlimited()

    await repo.set_user_limits(pool_id, Credit.from_int(25))
    user_limit = await repo.find_user_limits(pool_id)
    assert user_limit is not None
    assert user_limit.value == Credit.from_int(25)
    # The weekly user limit applies from the start of this week until the start of next week
    assert user_limit.period == Interval(week_start(), next_week_start())

    await repo.delete_user_limits(pool_id)
    user_limit = await repo.find_user_limits(pool_id)
    assert user_limit is not None
    assert user_limit.value == Credit.unlimited()

    user_limit = await repo.find_user_limits(-1)
    assert user_limit is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "current_time,expected_start,expected_end",
    [
        # Wednesday afternoon belongs to the week starting on Monday
        (
            datetime(2026, 11, 18, 15, 30, tzinfo=UTC),
            datetime(2026, 11, 16, tzinfo=UTC),
            datetime(2026, 11, 23, tzinfo=UTC),
        ),
        # Monday at midnight starts a new week
        (datetime(2026, 11, 23, tzinfo=UTC), datetime(2026, 11, 23, tzinfo=UTC), datetime(2026, 11, 30, tzinfo=UTC)),
        # Times in other time zones are converted to UTC first: this is Sunday 23:00 UTC
        (
            datetime.fromisoformat("2026-11-23T01:00:00+02:00"),
            datetime(2026, 11, 16, tzinfo=UTC),
            datetime(2026, 11, 23, tzinfo=UTC),
        ),
    ],
)
async def test_resource_requests_limits_period(
    app_manager_instance: DependencyManager, current_time: datetime, expected_start: datetime, expected_end: datetime
) -> None:
    """The weekly user limit applies to the calendar week (Monday 00:00 UTC) that contains the given time."""
    run_migrations_for_app("common")
    repo = ResourceRequestsRepo(app_manager_instance.config.db.async_session_maker)
    (pool_id, _) = await create_resource_class(app_manager_instance)
    await repo.set_user_limits(pool_id, Credit.from_int(25))

    user_limit = await repo.find_user_limits(pool_id, current_time)

    assert user_limit is not None
    assert user_limit.period == Interval(expected_start, expected_end)
