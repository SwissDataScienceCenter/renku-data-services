"""Some helper functions for testing."""

from datetime import UTC, datetime

from renku_data_services.resource_usage.model import (
    Credit,
    CreditPeriod,
    Interval,
    to_utc,
    week_start,
)


class FakeMetering:
    """In-memory stand-in for the OpenMeter metering client (see ResourceUsageMetering).

    Usage is recorded per resource pool and user and is not time dependent, i.e. it is treated as if
    all of it happened in the current week and in the current pool usage period.
    """

    def __init__(self) -> None:
        self.usage: dict[tuple[int, str], Credit] = {}
        self.pool_limits: dict[int, Credit] = {}
        self.class_rates: dict[tuple[int, int], Credit] = {}
        """Credits per hour per (resource pool, resource class)."""
        self.period = Interval(datetime(2000, 1, 1, tzinfo=UTC), datetime(2100, 1, 1, tzinfo=UTC))
        """The current usage period of the pool limits."""

    def add_usage(self, resource_pool_id: int, user_id: str, credits: float) -> None:
        """Record usage of a user in a resource pool."""
        key = (resource_pool_id, user_id)
        self.usage[key] = self.usage.get(key, Credit.zero()) + Credit.from_float(credits)

    def _pool_usage(self, resource_pool_id: int) -> Credit:
        return sum(
            (v for (pool, _), v in self.usage.items() if pool == resource_pool_id),
            start=Credit.zero(),
        )

    async def get_usage(
        self,
        resource_pool_id: int,
        user_id: str | None,
        start_date: datetime | None = None,
        end_date: datetime | None = None,
    ) -> CreditPeriod:
        """Get the recorded usage of a pool or of a user in a pool."""
        value = (
            self._pool_usage(resource_pool_id)
            if user_id is None
            else self.usage.get((resource_pool_id, user_id), Credit.zero())
        )
        return CreditPeriod(value, Interval(start_date, end_date))

    async def get_usage_of_week(
        self, resource_pool_id: int, user_id: str | None, current_time: datetime | None = None
    ) -> CreditPeriod:
        """Get the recorded usage, as if it all happened this week."""
        now = to_utc(current_time) or datetime.now(UTC)
        return await self.get_usage(resource_pool_id, user_id, week_start(now), now)

    async def get_balance(self, resource_pool_id: int) -> CreditPeriod | None:
        """Get what is left of the pool limit, None if the pool has no limit."""
        limit = self.pool_limits.get(resource_pool_id)
        if limit is None:
            return None
        return CreditPeriod(limit - self._pool_usage(resource_pool_id), self.period)

    async def get_limit(self, resource_pool_id: int) -> CreditPeriod | None:
        """Get the pool limit, None if the pool has no limit."""
        limit = self.pool_limits.get(resource_pool_id)
        if limit is None:
            return None
        return CreditPeriod(limit, self.period)

    async def get_class_rates(self, resource_pool_id: int) -> dict[int, Credit]:
        """Get the recorded credits per hour of the classes in a pool."""
        return {cls: rate for (pool, cls), rate in self.class_rates.items() if pool == resource_pool_id}
