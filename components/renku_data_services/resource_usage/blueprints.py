"""Blueprint for resource usage."""

from dataclasses import dataclass

from sanic import HTTPResponse, Request, empty
from sanic.response import JSONResponse
from sanic_ext import validate

from renku_data_services import base_models, errors
from renku_data_services.base_api.auth import authenticate, only_admins, only_authenticated
from renku_data_services.base_api.blueprint import CustomBlueprint
from renku_data_services.base_api.misc import BlueprintFactoryResponse, validate_db_ids
from renku_data_services.base_models.validation import validated_json
from renku_data_services.crc.db import ResourcePoolRepository
from renku_data_services.resource_usage import apispec
from renku_data_services.resource_usage.core import ResourceUsageService
from renku_data_services.resource_usage.db import ResourceRequestsRepo
from renku_data_services.resource_usage.model import Credit, ResourcePoolLimitsWithUsage


@dataclass(kw_only=True)
class ResourceUsageBP(CustomBlueprint):
    """Handlers for manipulating resource pools."""

    rr_repo: ResourceRequestsRepo
    rr_svc: ResourceUsageService
    rp_repo: ResourcePoolRepository
    authenticator: base_models.Authenticator

    def put_pool_limits(self) -> BlueprintFactoryResponse:
        """Set resource pool limits."""

        @authenticate(self.authenticator)
        @only_admins
        @validate_db_ids
        @validate(json=apispec.ResourcePoolLimitPut)
        async def _put(
            _: Request, user: base_models.APIUser, resource_pool_id: int, body: apispec.ResourcePoolLimitPut
        ) -> HTTPResponse:
            result = await self.rr_repo.set_user_limits(resource_pool_id, Credit.from_int(body.user_limit))
            if not result:
                raise errors.MissingResourceError()
            else:
                return validated_json(apispec.ResourcePoolLimitPut, body)

        return "/resource_pools/<resource_pool_id>/limits", ["PUT"], _put

    def get_pool_limits(self) -> BlueprintFactoryResponse:
        """Get resource pool limits."""

        @authenticate(self.authenticator)
        @only_authenticated
        @validate_db_ids
        @validate(query=apispec.ResourcePoolsResourcePoolIdLimitsGetParametersQuery)
        async def _get(
            _: Request,
            user: base_models.AuthenticatedAPIUser,
            resource_pool_id: int,
            query: apispec.ResourcePoolsResourcePoolIdLimitsGetParametersQuery,
        ) -> JSONResponse:
            # Validate that the resource pool exists and the user has access to it
            await self.rp_repo.get_resource_pool(api_user=user, resource_pool_id=resource_pool_id)

            user_id_limits = query.user_id or user.id
            if not user.is_admin and user_id_limits != user.id:
                raise errors.UnauthorizedError(
                    message="Users can only see their own resource limits.",
                    detail="Leave the user_id query blank or use your own user ID in it.",
                )

            result = await self.rr_svc.get_limits_with_usage(resource_pool_id, query.user_id)
            if result:
                return validated_json(
                    apispec.ResourcePoolLimitsWithUsage,
                    _pool_limits_to_apispec(result),
                )
            else:
                raise errors.MissingResourceError()

        return "/resource_pools/<resource_pool_id>/limits", ["GET"], _get

    def delete_pool_limits(self) -> BlueprintFactoryResponse:
        """Delete defined pool limits."""

        @authenticate(self.authenticator)
        @only_admins
        @validate_db_ids
        async def _delete(_: Request, user: base_models.APIUser, resource_pool_id: int) -> HTTPResponse:
            await self.rr_repo.delete_user_limits(resource_pool_id)
            return empty()

        return "/resource_pools/<resource_pool_id>/limits", ["DELETE"], _delete

    def get_pool_usage(self) -> BlueprintFactoryResponse:
        """Get usage of a pool."""

        @authenticate(self.authenticator)
        @only_authenticated
        @validate_db_ids
        @validate(query=apispec.ResourcePoolsResourcePoolIdUsageGetParametersQuery)
        async def _get(
            req: Request,
            user: base_models.APIUser,
            resource_pool_id: int,
            query: apispec.ResourcePoolsResourcePoolIdUsageGetParametersQuery,
        ) -> HTTPResponse:
            # Validate that the resource pool exists and the user has access to it
            await self.rp_repo.get_resource_pool(api_user=user, resource_pool_id=resource_pool_id)

            user_id_usage = query.user_id or user.id
            if not user.is_admin and user_id_usage != user.id:
                raise errors.UnauthorizedError(
                    message="Users can only see their own resource usage.",
                    detail="Leave the user_id query blank or use your own user ID in it.",
                )

            result = await self.rr_svc.get_usage(resource_pool_id, user_id_usage, query.start_date, query.end_date)
            if result:
                output = apispec.ResourcePoolUsage(
                    total_usage=result.total_usage.value.value,
                    user_usage=result.user_usage.value.value if result.user_usage is not None else None,
                    start_date=result.total_usage.period.start,
                    end_date=result.total_usage.period.end,
                )
                return validated_json(
                    apispec.ResourcePoolUsage,
                    output,
                )
            else:
                raise errors.MissingResourceError(
                    message=f"Usage tracking for resource pool ID {resource_pool_id} is not available"
                )

        return "/resource_pools/<resource_pool_id>/usage", ["GET"], _get


def _pool_limits_to_apispec(limits: ResourcePoolLimitsWithUsage) -> apispec.ResourcePoolLimitsWithUsage:
    return apispec.ResourcePoolLimitsWithUsage(
        pool_id=limits.pool_id,
        total_limit=apispec.ResourceLimitWithUsage(
            limit=limits.total.limit.value,
            start_date=limits.total.period.start,
            end_date=limits.total.period.end,
            usage=limits.total.usage.value if limits.total.usage is not None else None,
        ),
        user_limit=apispec.ResourceLimitWithUsage(
            limit=limits.user.limit.value,
            start_date=limits.user.period.start,
            end_date=limits.user.period.end,
            usage=limits.user.usage.value if limits.user.usage is not None else None,
        ),
    )
