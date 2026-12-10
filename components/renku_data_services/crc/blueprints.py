"""Compute resource control (CRC) app."""

import asyncio
from collections.abc import Callable, Sequence
from contextlib import suppress
from dataclasses import dataclass
from typing import Any

from sanic import HTTPResponse, Request, empty, json
from sanic.response import JSONResponse
from sanic_ext import validate
from sqlalchemy.ext.asyncio import AsyncSession
from ulid import ULID

import renku_data_services.base_models as base_models
from renku_data_services import errors
from renku_data_services.base_api.auth import authenticate, only_admins, only_authenticated
from renku_data_services.base_api.blueprint import BlueprintFactoryResponse, CustomBlueprint
from renku_data_services.base_api.etag import extract_if_none_match, if_match_required
from renku_data_services.base_api.misc import validate_db_ids, validate_query
from renku_data_services.base_models.core import Slug
from renku_data_services.base_models.validation import validated_json
from renku_data_services.crc import apispec
from renku_data_services.crc.core import (
    validate_cluster,
    validate_cluster_patch,
    validate_quota_put_patch,
    validate_resource_class,
    validate_resource_class_patch_or_put,
    validate_resource_flavor,
    validate_resource_flavor_patch,
    validate_resource_pool_post,
    validate_resource_pool_put_or_patch,
    validate_storage_flavor_patch,
    validate_storage_quota_patch,
    validate_unsaved_storage_flavor,
    validate_unsaved_storage_quota,
)
from renku_data_services.crc.db import (
    ClusterRepository,
    MemberRepository,
    ResourceFlavorRepository,
    ResourcePoolMemberResult,
    ResourcePoolRepository,
    StorageFlavorRepository,
    StorageQuotaRepository,
)
from renku_data_services.crc.models import (
    MemberType,
    ResourceFlavor,
    ResourcePool,
    ResourcePoolMemberIdentifier,
)
from renku_data_services.k8s.constants import ClusterId
from renku_data_services.users.db import UserRepo as KcUserRepo
from renku_data_services.users.models import UserInfo


@dataclass(kw_only=True)
class ResourcePoolsBP(CustomBlueprint):
    """Handlers for manipulating resource pools."""

    rp_repo: ResourcePoolRepository
    member_repo: MemberRepository
    cluster_repo: ClusterRepository
    flavor_repo: ResourceFlavorRepository
    authenticator: base_models.Authenticator

    async def _resolve_flavors(self, classes: Sequence[apispec.ResourceClass]) -> dict[str, ResourceFlavor]:
        """Load every resource flavor that the given resource class bodies link to."""
        ids = {cls.resource_flavor_id for cls in classes if cls.resource_flavor_id is not None}
        return {i: await self.flavor_repo.get_flavor(ULID.from_str(i)) for i in ids}

    def get_all(self) -> BlueprintFactoryResponse:
        """List all resource pools."""

        @authenticate(self.authenticator)
        @validate_query(query=apispec.ResourcePoolsParams)
        async def _get_all(
            request: Request, user: base_models.APIUser, query: apispec.ResourcePoolsParams
        ) -> HTTPResponse:
            rps = await self.rp_repo.filter_resource_pools(api_user=user, **query.model_dump())
            return validated_json(apispec.ResourcePoolsWithIdFiltered, [self._dump_resource_pool(rp) for rp in rps])

        return "/resource_pools", ["GET"], _get_all

    def post(self) -> BlueprintFactoryResponse:
        """Add a new resource pool."""

        @authenticate(self.authenticator)
        @only_admins
        @validate(json=apispec.ResourcePool)
        async def _post(_: Request, user: base_models.APIUser, body: apispec.ResourcePool) -> HTTPResponse:
            flavors = await self._resolve_flavors(body.classes)
            new_resource_pool = validate_resource_pool_post(body=body, flavors=flavors)
            res = await self.rp_repo.insert_resource_pool(api_user=user, new_resource_pool=new_resource_pool)
            return validated_json(apispec.ResourcePoolWithId, res, status=201)

        return "/resource_pools", ["POST"], _post

    def get_one(self) -> BlueprintFactoryResponse:
        """Get a specific resource pool."""

        @authenticate(self.authenticator)
        @validate_query(query=apispec.UserResourceParams)
        @validate_db_ids
        async def _get_one(
            request: Request, user: base_models.APIUser, resource_pool_id: int, query: apispec.UserResourceParams
        ) -> HTTPResponse:
            rp = await self.rp_repo.get_resource_pool(api_user=user, resource_pool_id=resource_pool_id, name=query.name)
            return validated_json(apispec.ResourcePoolWithId, rp)

        return "/resource_pools/<resource_pool_id>", ["GET"], _get_one

    def delete(self) -> BlueprintFactoryResponse:
        """Delete a specific resource pool."""

        @authenticate(self.authenticator)
        @only_admins
        @validate_db_ids
        async def _delete(_: Request, user: base_models.APIUser, resource_pool_id: int) -> HTTPResponse:
            await self.rp_repo.delete_resource_pool(api_user=user, id=resource_pool_id)
            return HTTPResponse(status=204)

        return "/resource_pools/<resource_pool_id>", ["DELETE"], _delete

    def put(self) -> BlueprintFactoryResponse:
        """Update all fields of a specific resource pool."""

        @authenticate(self.authenticator)
        @only_admins
        @validate_db_ids
        @validate(json=apispec.ResourcePoolPut)
        async def _put(
            _: Request, user: base_models.APIUser, resource_pool_id: int, body: apispec.ResourcePoolPut
        ) -> HTTPResponse:
            existing = await self.rp_repo.get_resource_pool(api_user=user, resource_pool_id=resource_pool_id)
            put = validate_resource_pool_put_or_patch(
                body=body,
                method="PUT",
                existing_pool_kind=existing.remote.kind if existing.remote else None,
                existing_classes=existing.classes,
            )
            rp = await self.rp_repo.update_resource_pool(api_user=user, resource_pool_id=resource_pool_id, update=put)
            return validated_json(apispec.ResourcePoolWithId, rp)

        return "/resource_pools/<resource_pool_id>", ["PUT"], _put

    def patch(self) -> BlueprintFactoryResponse:
        """Partially update a specific resource pool."""

        @authenticate(self.authenticator)
        @only_admins
        @validate_db_ids
        @validate(json=apispec.ResourcePoolPatch)
        async def _patch(
            _: Request, user: base_models.APIUser, resource_pool_id: int, body: apispec.ResourcePoolPatch
        ) -> HTTPResponse:
            existing = await self.rp_repo.get_resource_pool(api_user=user, resource_pool_id=resource_pool_id)
            patch = validate_resource_pool_put_or_patch(
                body=body,
                method="PATCH",
                existing_pool_kind=existing.remote.kind if existing.remote else None,
                existing_classes=existing.classes,
            )
            rp = await self.rp_repo.update_resource_pool(api_user=user, resource_pool_id=resource_pool_id, update=patch)
            return validated_json(apispec.ResourcePoolWithId, rp)

        return "/resource_pools/<resource_pool_id>", ["PATCH"], _patch

    def get_group_rp(self) -> BlueprintFactoryResponse:
        """Get all resource pools that a specific group has access to."""

        @authenticate(self.authenticator)
        async def _get(_: Request, user: base_models.APIUser, group_slug: Slug) -> HTTPResponse:
            rps = await self.member_repo.get_group_resource_pools(user, group_slug)
            return validated_json(apispec.ResourcePoolsWithIdFiltered, [self._dump_resource_pool(rp) for rp in rps])

        return "/groups/<group_slug:renku_slug>/resource_pools", ["GET"], _get

    @staticmethod
    def _dump_resource_pool(rp: ResourcePool) -> dict[str, Any]:
        """Dumps a resource pool for filtered (non-admin) API responses."""
        return dict(
            quota=rp.quota,
            classes=rp.classes,
            name=rp.name,
            id=rp.id,
            public=rp.public,
            default=rp.default,
            remote=rp.remote,
            idle_threshold=rp.idle_threshold,
            hibernation_threshold=rp.hibernation_threshold,
            hibernation_warning_period=rp.hibernation_warning_period,
            cluster_id=rp.cluster.id if rp.cluster is not None else None,
            platform=rp.platform,
            credits_used=rp.credits_used,
            cpu_limit_factor=rp.cpu_limit_factor,
        )


@dataclass(kw_only=True)
class ResourcePoolUsersBP(CustomBlueprint):
    """Handlers for dealing with the users of individual resource pools."""

    repo: MemberRepository
    kc_user_repo: KcUserRepo
    authenticator: base_models.Authenticator

    def get_all(self) -> BlueprintFactoryResponse:
        """Get all users of a specific resource pool."""

        @authenticate(self.authenticator)
        @only_admins
        @validate_db_ids
        async def _get_all(_: Request, user: base_models.APIUser, resource_pool_id: int) -> HTTPResponse:
            res = await self.repo.get_resource_pool_users(api_user=user, resource_pool_id=resource_pool_id)
            return validated_json(
                apispec.PoolUsersWithId,
                [dict(id=r.keycloak_id, no_default_access=r.no_default_access) for r in res.allowed],
            )

        return "/resource_pools/<resource_pool_id>/users", ["GET"], _get_all

    def post(self) -> BlueprintFactoryResponse:
        """Add users to a specific resource pool."""

        @authenticate(self.authenticator)
        @only_admins
        @validate_db_ids
        @validate(json=apispec.PoolUsersWithId)
        async def _post(
            _: Request, user: base_models.APIUser, resource_pool_id: int, body: apispec.PoolUsersWithId
        ) -> HTTPResponse:
            return await self._put_post(api_user=user, resource_pool_id=resource_pool_id, body=body, post=True)

        return "/resource_pools/<resource_pool_id>/users", ["POST"], _post

    def put(self) -> BlueprintFactoryResponse:
        """Set the users for a specific resource pool."""

        @authenticate(self.authenticator)
        @only_admins
        @validate_db_ids
        @validate(json=apispec.PoolUsersWithId)
        async def _put(
            _: Request, user: base_models.APIUser, resource_pool_id: int, body: apispec.PoolUsersWithId
        ) -> HTTPResponse:
            return await self._put_post(api_user=user, resource_pool_id=resource_pool_id, body=body, post=False)

        return "/resource_pools/<resource_pool_id>/users", ["PUT"], _put

    async def _put_post(
        self, api_user: base_models.APIUser, resource_pool_id: int, body: apispec.PoolUsersWithId, post: bool = True
    ) -> HTTPResponse:
        user_ids_to_add = set([user.id for user in body.root])
        users_checks: list[UserInfo | None] = await asyncio.gather(
            *[self.kc_user_repo.get_user(id=id) for id in user_ids_to_add]
        )
        existing_user_ids = set([user.id for user in users_checks if user is not None])
        if existing_user_ids != user_ids_to_add:
            missing_ids = user_ids_to_add.difference(existing_user_ids)
            raise errors.MissingResourceError(message=f"The users with IDs {missing_ids} cannot be found")
        updated_users = await self.repo.update_resource_pool_users(
            api_user=api_user,
            resource_pool_id=resource_pool_id,
            user_ids=user_ids_to_add,
            append=post,
        )
        return validated_json(
            apispec.PoolUsersWithId,
            [dict(id=r.keycloak_id, no_default_access=r.no_default_access) for r in updated_users],
            status=201 if post else 200,
        )

    def get(self) -> BlueprintFactoryResponse:
        """Check if a specific user has access to a resource pool."""

        @authenticate(self.authenticator)
        @validate_db_ids
        async def _get(_: Request, user: base_models.APIUser, resource_pool_id: int, user_id: str) -> HTTPResponse:
            res = await self.repo.get_resource_pool_users(
                keycloak_id=user_id, resource_pool_id=resource_pool_id, api_user=user
            )
            if len(res.allowed) > 0:
                return validated_json(
                    apispec.PoolUserWithId,
                    dict(id=res.allowed[0].keycloak_id, no_default_access=res.allowed[0].no_default_access),
                )
            raise errors.MissingResourceError(
                message=f"The user with id {user_id} or resource pool with id {resource_pool_id} cannot be found."
            )

        return "/resource_pools/<resource_pool_id>/users/<user_id>", ["GET"], _get

    def delete(self) -> BlueprintFactoryResponse:
        """Remove access for a specific user to a specific resource pool."""

        @authenticate(self.authenticator)
        @only_admins
        @validate_db_ids
        async def _delete(
            _: Request, user: base_models.APIUser, resource_pool_id: int, user_id: str
        ) -> HTTPResponse | HTTPResponse:
            user_exists = await self.kc_user_repo.get_user(id=user_id)
            if not user_exists:
                raise errors.MissingResourceError(message=f"The user with id {user_id} cannot be found.")
            resource_pools = await self.repo.get_user_resource_pools(
                api_user=user, keycloak_id=user_id, resource_pool_id=resource_pool_id
            )
            if len(resource_pools) == 0:
                return HTTPResponse(status=204)
            resource_pool = resource_pools[0]
            if resource_pool.default:
                await self.repo.update_user(api_user=user, keycloak_id=user_id, no_default_access=True)
            else:
                await self.repo.delete_resource_pool_user(
                    resource_pool_id=resource_pool_id, keycloak_id=user_id, api_user=user
                )
            return HTTPResponse(status=204)

        return "/resource_pools/<resource_pool_id>/users/<user_id>", ["DELETE"], _delete


@dataclass(kw_only=True)
class ResourcePoolMembersBP(CustomBlueprint):
    """Handlers for dealing with polymorphic members of individual resource pools."""

    repo: MemberRepository
    authenticator: base_models.Authenticator

    def get_all(self) -> BlueprintFactoryResponse:
        """Get all members of a specific resource pool."""

        @authenticate(self.authenticator)
        @only_admins
        @validate_db_ids
        async def _get_all(_: Request, user: base_models.APIUser, resource_pool_id: int) -> HTTPResponse:
            members = await self.repo.get_resource_pool_members(user, resource_pool_id)
            return validated_json(
                apispec.PoolMembersResponse,
                [self._dump_member_response(m) for m in members],
            )

        return "/resource_pools/<resource_pool_id>/members", ["GET"], _get_all

    def post(self) -> BlueprintFactoryResponse:
        """Add members to a specific resource pool."""

        @authenticate(self.authenticator)
        @only_admins
        @validate_db_ids
        @validate(json=apispec.PoolMembers)
        async def _post(
            _: Request, user: base_models.APIUser, resource_pool_id: int, body: apispec.PoolMembers
        ) -> HTTPResponse:
            return await self._put_post(user, resource_pool_id, body, post=True)

        return "/resource_pools/<resource_pool_id>/members", ["POST"], _post

    def put(self) -> BlueprintFactoryResponse:
        """Set the members of a specific resource pool."""

        @authenticate(self.authenticator)
        @only_admins
        @validate_db_ids
        @validate(json=apispec.PoolMembers)
        async def _put(
            _: Request, user: base_models.APIUser, resource_pool_id: int, body: apispec.PoolMembers
        ) -> HTTPResponse:
            return await self._put_post(user, resource_pool_id, body, post=False)

        return "/resource_pools/<resource_pool_id>/members", ["PUT"], _put

    async def _put_post(
        self, user: base_models.APIUser, resource_pool_id: int, body: apispec.PoolMembers, post: bool = True
    ) -> HTTPResponse:
        identifiers = self._to_identifiers(body)
        members = await self.repo.update_resource_pool_members(user, resource_pool_id, identifiers, append=post)
        return validated_json(
            apispec.PoolMembersResponse,
            [self._dump_member_response(m) for m in members],
            status=201 if post else 200,
        )

    def get(self) -> BlueprintFactoryResponse:
        """Check if a specific member belongs to a resource pool."""

        @authenticate(self.authenticator)
        @only_admins
        @validate_db_ids
        async def _get(
            _: Request, user: base_models.APIUser, resource_pool_id: int, member_type: str, member_id: str
        ) -> HTTPResponse:
            members = await self.repo.get_resource_pool_members(user, resource_pool_id)
            for m in members:
                if m.member_type.value == member_type and m.member_id == member_id:
                    payload = self._dump_member_response(m)
                    match member_type:
                        case "user":
                            return validated_json(apispec.PoolMemberUserResponse, payload)
                        case "group":
                            return validated_json(apispec.PoolMemberGroupResponse, payload)
                        case "project":
                            return validated_json(apispec.PoolMemberProjectResponse, payload)
                        case _:
                            raise errors.ValidationError(message=f"Invalid member type: {member_type}")
            raise errors.MissingResourceError(
                message=f"The member with type {member_type} and id {member_id} does not belong to the resource pool."
            )

        return "/resource_pools/<resource_pool_id>/members/<member_type>/<member_id>", ["GET"], _get

    def delete(self) -> BlueprintFactoryResponse:
        """Remove a specific member from a resource pool."""

        @authenticate(self.authenticator)
        @only_admins
        @validate_db_ids
        async def _delete(
            _: Request, user: base_models.APIUser, resource_pool_id: int, member_type: str, member_id: str
        ) -> HTTPResponse:
            try:
                mt = MemberType(member_type)
            except ValueError as e:
                raise errors.ValidationError(
                    message=f"Invalid member_type {member_type!r}; expected one of {[m.value for m in MemberType]}"
                ) from e
            identifier = ResourcePoolMemberIdentifier(
                member_id=member_id,
                member_type=mt,
            )
            with suppress(errors.MissingResourceError):
                await self.repo.revoke_resource_pool_members(
                    api_user=user,
                    resource_pool_id=resource_pool_id,
                    members=[identifier],
                )
            return HTTPResponse(status=204)

        return "/resource_pools/<resource_pool_id>/members/<member_type>/<member_id>", ["DELETE"], _delete

    @staticmethod
    def _to_identifiers(body: apispec.PoolMembers) -> list[ResourcePoolMemberIdentifier]:
        identifiers: list[ResourcePoolMemberIdentifier] = []
        for item in body.root:
            match item:
                case apispec.PoolMemberUser():
                    identifiers.append(
                        ResourcePoolMemberIdentifier(
                            member_id=item.id,
                            member_type=MemberType.USER,
                            role=item.role.value,
                        )
                    )
                case apispec.PoolMemberGroup():
                    identifiers.append(
                        ResourcePoolMemberIdentifier(
                            member_id=item.id,
                            member_type=MemberType.GROUP,
                            role=item.role.value,
                        )
                    )
                case apispec.PoolMemberProject():
                    identifiers.append(
                        ResourcePoolMemberIdentifier(
                            member_id=item.id,
                            member_type=MemberType.PROJECT,
                            role=item.role.value,
                        )
                    )
        return identifiers

    @staticmethod
    def _dump_member_response(m: ResourcePoolMemberResult) -> dict[str, Any]:
        """Serialize a member result for GET responses."""
        result: dict[str, Any] = {
            "member_type": m.member_type.value,
            "id": m.member_id,
            "role": m.role,
        }
        match m.member_type:
            case MemberType.USER:
                result["email"] = m.email or ""
            case MemberType.PROJECT:
                result["namespace"] = m.namespace or ""
                result["name"] = m.name or ""
            case MemberType.GROUP:
                result["slug"] = m.slug or ""
                result["name"] = m.name or ""
        return result


@dataclass(kw_only=True)
class ResourceFlavorsBP(CustomBlueprint):
    """Handlers for dealing with resource flavors."""

    repo: ResourceFlavorRepository
    authenticator: base_models.Authenticator

    def get_all(self) -> BlueprintFactoryResponse:
        """Get all resource flavors."""

        @authenticate(self.authenticator)
        @only_admins
        @validate_query(query=apispec.ResourceFlavorParams)
        async def _get_all(_: Request, user: base_models.APIUser, query: apispec.ResourceFlavorParams) -> HTTPResponse:
            res = await self.repo.get_flavors(name=query.name)
            return validated_json(apispec.ResourceFlavorsList, res)

        return "/resource_flavors", ["GET"], _get_all

    def post(self) -> BlueprintFactoryResponse:
        """Create a new resource flavor."""

        @authenticate(self.authenticator)
        @only_admins
        @validate(json=apispec.ResourceFlavorPost)
        async def _post(_: Request, user: base_models.APIUser, body: apispec.ResourceFlavorPost) -> HTTPResponse:
            flavor = validate_resource_flavor(body)
            res = await self.repo.insert_flavor(api_user=user, new_flavor=flavor)
            return validated_json(apispec.ResourceFlavor, res, 201)

        return "/resource_flavors", ["POST"], _post

    def get(self) -> BlueprintFactoryResponse:
        """Get a specific resource flavor."""

        @authenticate(self.authenticator)
        @only_admins
        async def _get(_: Request, user: base_models.APIUser, resource_flavor_id: ULID) -> HTTPResponse:
            res = await self.repo.get_flavor(resource_flavor_id)
            return validated_json(apispec.ResourceFlavor, res)

        return "/resource_flavors/<resource_flavor_id:ulid>", ["GET"], _get

    def get_resource_classes(self) -> BlueprintFactoryResponse:
        """Get the resource classes linked to a resource flavor."""

        @authenticate(self.authenticator)
        @only_admins
        async def _get_resource_classes(
            _: Request, user: base_models.APIUser, resource_flavor_id: ULID
        ) -> HTTPResponse:
            res = await self.repo.get_flavor_resource_classes(resource_flavor_id)
            return validated_json(apispec.LinkedResourceClassesList, res)

        return (
            "/resource_flavors/<resource_flavor_id:ulid>/resource_classes",
            ["GET"],
            _get_resource_classes,
        )

    def patch(self) -> BlueprintFactoryResponse:
        """Partially update a resource flavor."""

        @authenticate(self.authenticator)
        @only_admins
        @validate(json=apispec.ResourceFlavorPatch)
        async def _patch(
            _: Request, user: base_models.APIUser, body: apispec.ResourceFlavorPatch, resource_flavor_id: ULID
        ) -> HTTPResponse:
            patch = validate_resource_flavor_patch(body)
            res = await self.repo.update_flavor(api_user=user, flavor_id=resource_flavor_id, update=patch)
            return validated_json(apispec.ResourceFlavor, res)

        return "/resource_flavors/<resource_flavor_id:ulid>", ["PATCH"], _patch

    def delete(self) -> BlueprintFactoryResponse:
        """Remove a resource flavor."""

        @authenticate(self.authenticator)
        @only_admins
        async def _delete(_: Request, user: base_models.APIUser, resource_flavor_id: ULID) -> HTTPResponse:
            await self.repo.delete_flavor(api_user=user, flavor_id=resource_flavor_id)
            return HTTPResponse(status=204)

        return "/resource_flavors/<resource_flavor_id:ulid>", ["DELETE"], _delete


@dataclass(kw_only=True)
class ClassesBP(CustomBlueprint):
    """Handlers for dealing with resource classes of an individual resource pool."""

    repo: ResourcePoolRepository
    flavor_repo: ResourceFlavorRepository
    authenticator: base_models.Authenticator

    async def _resolve_flavor(self, body: apispec.ResourceClass) -> ResourceFlavor | None:
        """Load the flavor a resource class body links to, if it links to one."""
        if body.resource_flavor_id is None:
            return None
        return await self.flavor_repo.get_flavor(ULID.from_str(body.resource_flavor_id))

    def get_all(self) -> BlueprintFactoryResponse:
        """Get the classes of a specific resource pool."""

        @authenticate(self.authenticator)
        @validate_query(query=apispec.ResourceClassParams)
        @validate_db_ids
        async def _get_all(
            request: Request, user: base_models.APIUser, resource_pool_id: int, query: apispec.ResourceClassParams
        ) -> HTTPResponse:
            res = await self.repo.get_classes(api_user=user, resource_pool_id=resource_pool_id, name=query.name)
            return validated_json(apispec.ResourceClassesWithIdResponse, res)

        return "/resource_pools/<resource_pool_id>/classes", ["GET"], _get_all

    def post(self) -> BlueprintFactoryResponse:
        """Add a class to a specific resource pool."""

        @authenticate(self.authenticator)
        @only_admins
        @validate_db_ids
        @validate(json=apispec.ResourceClass)
        async def _post(
            _: Request, user: base_models.APIUser, body: apispec.ResourceClass, resource_pool_id: int
        ) -> HTTPResponse:
            pool = await self.repo.get_resource_pool(api_user=user, resource_pool_id=resource_pool_id)
            pool_kind = pool.remote.kind if pool.remote else None
            flavor = await self._resolve_flavor(body)
            cls = validate_resource_class(body=body, pool_kind=pool_kind, flavor=flavor)
            res = await self.repo.insert_resource_class(
                api_user=user, new_resource_class=cls, resource_pool_id=resource_pool_id
            )
            return validated_json(apispec.ResourceClassWithId, res, 201)

        return "/resource_pools/<resource_pool_id>/classes", ["POST"], _post

    def get(self) -> BlueprintFactoryResponse:
        """Get a specific class of a specific resource pool."""

        @authenticate(self.authenticator)
        @validate_db_ids
        async def _get(_: Request, user: base_models.APIUser, resource_pool_id: int, class_id: int) -> HTTPResponse:
            res = await self.repo.get_classes(api_user=user, resource_pool_id=resource_pool_id, id=class_id)
            if len(res) < 1:
                raise errors.MissingResourceError(
                    message=f"The class with id {class_id} or resource pool with id {resource_pool_id} cannot be found."
                )
            return validated_json(apispec.ResourceClassWithId, res[0])

        return "/resource_pools/<resource_pool_id>/classes/<class_id>", ["GET"], _get

    def get_no_pool(self) -> BlueprintFactoryResponse:
        """Get a specific class."""

        @validate_db_ids
        async def _get_no_pool(_: Request, class_id: int) -> HTTPResponse:
            res = await self.repo.get_classes(api_user=None, id=class_id)
            if len(res) < 1:
                raise errors.MissingResourceError(message=f"The class with id {class_id} cannot be found.")
            return validated_json(apispec.ResourceClassWithId, res[0])

        return "/classes/<class_id>", ["GET"], _get_no_pool

    def delete(self) -> BlueprintFactoryResponse:
        """Delete a specific class from a specific resource pool."""

        @authenticate(self.authenticator)
        @only_admins
        @validate_db_ids
        async def _delete(_: Request, user: base_models.APIUser, resource_pool_id: int, class_id: int) -> HTTPResponse:
            await self.repo.delete_resource_class(
                api_user=user, resource_pool_id=resource_pool_id, resource_class_id=class_id
            )
            return HTTPResponse(status=204)

        return "/resource_pools/<resource_pool_id>/classes/<class_id>", ["DELETE"], _delete

    def put(self) -> BlueprintFactoryResponse:
        """Update all fields of a specific resource class for a specific resource pool."""

        @authenticate(self.authenticator)
        @only_admins
        @validate_db_ids
        @validate(json=apispec.ResourceClass)
        async def _put(
            _: Request,
            user: base_models.APIUser,
            body: apispec.ResourceClass,
            resource_pool_id: int,
            class_id: int,
        ) -> HTTPResponse:
            pool = await self.repo.get_resource_pool(api_user=user, resource_pool_id=resource_pool_id)
            pool_kind = pool.remote.kind if pool.remote else None
            put = validate_resource_class_patch_or_put(body=body, method="PUT", existing_kind=pool_kind)
            rc = await self.repo.update_resource_class(
                api_user=user,
                resource_pool_id=resource_pool_id,
                resource_class_id=class_id,
                update=put,
                pool_kind=pool_kind,
            )
            return validated_json(apispec.ResourceClassWithId, rc)

        return "/resource_pools/<resource_pool_id>/classes/<class_id>", ["PUT"], _put

    def patch(self) -> BlueprintFactoryResponse:
        """Partially update a specific resource class for a specific resource pool."""

        @authenticate(self.authenticator)
        @only_admins
        @validate_db_ids
        @validate(json=apispec.ResourceClassPatch)
        async def _patch(
            _: Request,
            user: base_models.APIUser,
            body: apispec.ResourceClassPatch,
            resource_pool_id: int,
            class_id: int,
        ) -> HTTPResponse:
            pool = await self.repo.get_resource_pool(api_user=user, resource_pool_id=resource_pool_id)
            pool_kind = pool.remote.kind if pool.remote else None
            patch = validate_resource_class_patch_or_put(body=body, method="PATCH", existing_kind=pool_kind)
            rc = await self.repo.update_resource_class(
                api_user=user,
                resource_pool_id=resource_pool_id,
                resource_class_id=class_id,
                update=patch,
                pool_kind=pool_kind,
            )
            return validated_json(apispec.ResourceClassWithId, rc)

        return "/resource_pools/<resource_pool_id>/classes/<class_id>", ["PATCH"], _patch

    def get_tolerations(self) -> BlueprintFactoryResponse:
        """Get all tolerations of a resource class."""

        @authenticate(self.authenticator)
        @only_admins
        @validate_db_ids
        async def _get_tolerations(
            _: Request, user: base_models.APIUser, resource_pool_id: int, class_id: int
        ) -> HTTPResponse:
            res = await self.repo.get_tolerations(user, resource_pool_id, class_id)
            return json(list(res))

        return "/resource_pools/<resource_pool_id>/classes/<class_id>/tolerations", ["GET"], _get_tolerations

    def delete_tolerations(self) -> BlueprintFactoryResponse:
        """Delete all tolerations of a resource class."""

        @authenticate(self.authenticator)
        @only_admins
        @validate_db_ids
        async def _delete_tolerations(
            _: Request, user: base_models.APIUser, resource_pool_id: int, class_id: int
        ) -> HTTPResponse:
            await self.repo.delete_tolerations(user, resource_pool_id, class_id)
            return empty()

        return "/resource_pools/<resource_pool_id>/classes/<class_id>/tolerations", ["DELETE"], _delete_tolerations

    def get_affinities(self) -> BlueprintFactoryResponse:
        """Get all affinities of a resource class."""

        @authenticate(self.authenticator)
        @only_admins
        @validate_db_ids
        async def _get_affinities(
            _: Request, user: base_models.APIUser, resource_pool_id: int, class_id: int
        ) -> HTTPResponse:
            res = await self.repo.get_affinities(user, resource_pool_id, class_id)
            return validated_json(apispec.NodeAffinityListResponse, res)

        return "/resource_pools/<resource_pool_id>/classes/<class_id>/node_affinities", ["GET"], _get_affinities

    def delete_affinities(self) -> BlueprintFactoryResponse:
        """Delete all affinities of a resource class."""

        @authenticate(self.authenticator)
        @only_admins
        @validate_db_ids
        async def _delete_affinities(
            _: Request, user: base_models.APIUser, resource_pool_id: int, class_id: int
        ) -> HTTPResponse:
            await self.repo.delete_affinities(user, resource_pool_id, class_id)
            return empty()

        return "/resource_pools/<resource_pool_id>/classes/<class_id>/node_affinities", ["DELETE"], _delete_affinities


@dataclass(kw_only=True)
class QuotaBP(CustomBlueprint):
    """Handlers for dealing with a quota."""

    rp_repo: ResourcePoolRepository
    authenticator: base_models.Authenticator

    def get(self) -> BlueprintFactoryResponse:
        """Get the quota for a specific resource pool."""

        @authenticate(self.authenticator)
        @validate_db_ids
        async def _get(_: Request, user: base_models.APIUser, resource_pool_id: int) -> HTTPResponse:
            quota = await self.rp_repo.get_quota(api_user=user, resource_pool_id=resource_pool_id)
            return validated_json(apispec.QuotaWithId, quota)

        return "/resource_pools/<resource_pool_id>/quota", ["GET"], _get

    def put(self) -> BlueprintFactoryResponse:
        """Update all fields of a quota of a specific resource pool."""

        @authenticate(self.authenticator)
        @only_admins
        @validate_db_ids
        @validate(json=apispec.QuotaWithId)
        async def _put(
            _: Request, user: base_models.APIUser, resource_pool_id: int, body: apispec.QuotaWithId
        ) -> HTTPResponse:
            put = validate_quota_put_patch(body=body)
            quota = await self.rp_repo.update_quota(
                api_user=user, resource_pool_id=resource_pool_id, update=put, quota_put_id=body.id
            )
            return validated_json(apispec.QuotaWithId, quota)

        return "/resource_pools/<resource_pool_id>/quota", ["PUT"], _put

    def patch(self) -> BlueprintFactoryResponse:
        """Partially update the quota of a specific resource pool."""

        @authenticate(self.authenticator)
        @only_admins
        @validate_db_ids
        @validate(json=apispec.QuotaPatch)
        async def _patch(
            _: Request, user: base_models.APIUser, resource_pool_id: int, body: apispec.QuotaPatch
        ) -> HTTPResponse:
            patch = validate_quota_put_patch(body=body)
            quota = await self.rp_repo.update_quota(api_user=user, resource_pool_id=resource_pool_id, update=patch)
            return validated_json(apispec.QuotaWithId, quota)

        return "/resource_pools/<resource_pool_id>/quota", ["PATCH"], _patch


@dataclass(kw_only=True)
class UserResourcePoolsBP(CustomBlueprint):
    """Handlers for dealing with the resource pools of a specific user."""

    repo: MemberRepository
    kc_user_repo: KcUserRepo
    authenticator: base_models.Authenticator

    def get(self) -> BlueprintFactoryResponse:
        """Get all resource pools that a specific user has access to."""

        @authenticate(self.authenticator)
        @only_admins
        async def _get(_: Request, user: base_models.APIUser, user_id: str) -> HTTPResponse:
            rps = await self.repo.get_user_resource_pools(keycloak_id=user_id, api_user=user)
            return validated_json(apispec.ResourcePoolsWithId, rps)

        return "/users/<user_id>/resource_pools", ["GET"], _get

    def post(self) -> BlueprintFactoryResponse:
        """Give a specific user access to a specific resource pool."""

        @authenticate(self.authenticator)
        @only_admins
        @validate(json=apispec.IntegerIds)
        async def _post(_: Request, user: base_models.APIUser, user_id: str, body: apispec.IntegerIds) -> HTTPResponse:
            return await self._post_put(user_id=user_id, post=True, resource_pool_ids=body, api_user=user)

        return "/users/<user_id>/resource_pools", ["POST"], _post

    def put(self) -> BlueprintFactoryResponse:
        """Set the list of resource pools that a specific user has access to."""

        @authenticate(self.authenticator)
        @only_admins
        @validate(json=apispec.IntegerIds)
        async def _put(_: Request, user: base_models.APIUser, user_id: str, body: apispec.IntegerIds) -> HTTPResponse:
            return await self._post_put(user_id=user_id, post=False, resource_pool_ids=body, api_user=user)

        return "/users/<user_id>/resource_pools", ["PUT"], _put

    async def _post_put(
        self, user_id: str, resource_pool_ids: apispec.IntegerIds, api_user: base_models.APIUser, post: bool = True
    ) -> HTTPResponse:
        user_check = await self.kc_user_repo.get_user(id=user_id)
        if not user_check:
            raise errors.MissingResourceError(message=f"User with user ID {user_id} cannot be found")
        rps = await self.repo.update_user_resource_pools(
            keycloak_id=user_id,
            resource_pool_ids=[i.root for i in resource_pool_ids.root],
            append=post,
            api_user=api_user,
        )
        return validated_json(
            apispec.ResourcePoolsWithId,
            rps,
            status=201 if post else 200,
        )


@dataclass(kw_only=True)
class ClustersBP(CustomBlueprint):
    """Handlers for dealing with the cluster definitions."""

    repo: ClusterRepository
    authenticator: base_models.Authenticator

    def get_all(self) -> BlueprintFactoryResponse:
        """Get the cluster descriptions."""

        @authenticate(self.authenticator)
        @only_admins
        async def _handler(_request: Request, user: base_models.APIUser) -> HTTPResponse:
            clusters = [c async for c in self.repo.select_all()]

            return validated_json(apispec.ClustersWithId, clusters)

        return "/clusters", ["GET"], _handler

    def post(self) -> BlueprintFactoryResponse:
        """Create a cluster description."""

        @authenticate(self.authenticator)
        @only_admins
        @validate(json=apispec.Cluster)
        async def _handler(_request: Request, user: base_models.APIUser, body: apispec.Cluster) -> HTTPResponse:
            cluster = validate_cluster(body)
            cluster, kpair = await self.repo.insert(user, cluster)
            response = apispec.ClusterWithId.model_validate(cluster).model_copy(
                update={"ssh_public_key": kpair.public_part if kpair else None}
            )

            return validated_json(apispec.ClusterWithId, response, status=201)

        return "/clusters", ["POST"], _handler

    def get(self) -> BlueprintFactoryResponse:
        """Get the cluster descriptions."""

        @authenticate(self.authenticator)
        @only_admins
        async def _handler(_request: Request, user: base_models.APIUser, cluster_id: ULID) -> HTTPResponse:
            cluster = await self.repo.select(cluster_id)

            return validated_json(apispec.ClusterWithId, cluster, status=200)

        return "/clusters/<cluster_id>", ["GET"], _handler

    def put(self) -> BlueprintFactoryResponse:
        """Update the cluster descriptions."""

        @authenticate(self.authenticator)
        @only_admins
        @validate(json=apispec.Cluster)
        async def _handler(
            _request: Request, user: base_models.APIUser, cluster_id: ULID, body: apispec.Cluster
        ) -> HTTPResponse:
            cluster = validate_cluster(body)
            cluster = await self.repo.update(user, cluster.to_cluster_patch(), cluster_id)

            return validated_json(apispec.ClusterWithId, cluster, status=201)

        return "/clusters/<cluster_id>", ["PUT"], _handler

    def patch(self) -> BlueprintFactoryResponse:
        """Patch the cluster descriptions."""

        @authenticate(self.authenticator)
        @only_admins
        @validate(json=apispec.ClusterPatch)
        async def _handler(
            _request: Request, user: base_models.APIUser, cluster_id: ULID, body: apispec.ClusterPatch
        ) -> HTTPResponse:
            patch = validate_cluster_patch(body)
            cluster = await self.repo.update(user, patch, cluster_id)

            return validated_json(apispec.ClusterWithId, cluster, status=201)

        return "/clusters/<cluster_id>", ["PATCH"], _handler

    def delete(self) -> BlueprintFactoryResponse:
        """Remove the cluster description."""

        @authenticate(self.authenticator)
        @only_admins
        async def _handler(_request: Request, user: base_models.APIUser, cluster_id: ULID) -> HTTPResponse:
            await self.repo.delete(user, ClusterId(cluster_id))

            return HTTPResponse(status=204)

        return "/clusters/<cluster_id>", ["DELETE"], _handler


@dataclass(kw_only=True)
class StorageFlavorsBP(CustomBlueprint):
    """Handlers for storage flavors."""

    storage_flavor_repo: StorageFlavorRepository
    authenticator: base_models.Authenticator
    session_maker: Callable[..., AsyncSession]

    def get_all(self) -> BlueprintFactoryResponse:
        """Get the available storage flavors."""

        @authenticate(self.authenticator)
        @only_admins
        async def _get_all(_: Request, user: base_models.APIUser) -> JSONResponse:
            async with self.session_maker() as session, session.begin():
                storage_flavors = self.storage_flavor_repo.get_all_storage_flavors(session=session, user=user)
                result = [item async for item in storage_flavors]
            return validated_json(apispec.StorageFlavors, result)

        return "/storage_flavors", ["GET"], _get_all

    def post(self) -> BlueprintFactoryResponse:
        """Create a storage flavor."""

        @authenticate(self.authenticator)
        @only_admins
        @validate(json=apispec.StorageFlavorPost)
        async def _post(_: Request, user: base_models.APIUser, body: apispec.StorageFlavorPost) -> JSONResponse:
            new_storage_flavor = validate_unsaved_storage_flavor(body=body)
            async with self.session_maker() as session, session.begin():
                storage_flavor = await self.storage_flavor_repo.insert_storage_flavor(
                    session=session, user=user, storage_flavor=new_storage_flavor
                )
            return validated_json(apispec.StorageFlavor, storage_flavor, status=201)

        return "/storage_flavors", ["POST"], _post

    def get_one(self) -> BlueprintFactoryResponse:
        """Get a storage flavor."""

        @authenticate(self.authenticator)
        @only_admins
        @extract_if_none_match
        async def _get_one(
            _: Request, user: base_models.APIUser, storage_flavor_id: ULID, etag: str | None
        ) -> JSONResponse | HTTPResponse:
            async with self.session_maker() as session, session.begin():
                storage_flavor = await self.storage_flavor_repo.get_storage_flavor(
                    session=session, user=user, storage_flavor_id=storage_flavor_id
                )
            if storage_flavor.etag == etag:
                return HTTPResponse(status=304)
            headers = {"ETag": storage_flavor.etag}
            return validated_json(apispec.StorageFlavor, storage_flavor, headers=headers)

        return "/storage_flavors/<storage_flavor_id:ulid>", ["GET"], _get_one

    def patch(self) -> BlueprintFactoryResponse:
        """Update a storage flavor."""

        @authenticate(self.authenticator)
        @only_admins
        @if_match_required
        @validate(json=apispec.StorageFlavorPatch)
        async def _patch(
            _: Request,
            user: base_models.APIUser,
            storage_flavor_id: ULID,
            body: apispec.StorageFlavorPatch,
            etag: str,
        ) -> JSONResponse:
            patch = validate_storage_flavor_patch(body=body)
            async with self.session_maker() as session, session.begin():
                storage_flavor = await self.storage_flavor_repo.update_storage_flavor(
                    session=session, user=user, storage_flavor_id=storage_flavor_id, patch=patch, etag=etag
                )
            return validated_json(
                apispec.StorageFlavor,
                storage_flavor,
            )

        return "/storage_flavors/<storage_flavor_id:ulid>", ["PATCH"], _patch

    def delete(self) -> BlueprintFactoryResponse:
        """Delete a storage flavor."""

        @authenticate(self.authenticator)
        @only_admins
        async def _delete(
            _: Request,
            user: base_models.APIUser,
            storage_flavor_id: ULID,
        ) -> HTTPResponse:
            async with self.session_maker() as session, session.begin():
                await self.storage_flavor_repo.delete_storage_flavor(
                    session=session, user=user, storage_flavor_id=storage_flavor_id
                )
            return HTTPResponse(status=204)

        return "/storage_flavors/<storage_flavor_id:ulid>", ["DELETE"], _delete


@dataclass(kw_only=True)
class StorageQuotasBP(CustomBlueprint):
    """Handlers for storage quotas."""

    storage_quota_repo: StorageQuotaRepository
    authenticator: base_models.Authenticator
    session_maker: Callable[..., AsyncSession]

    def get_all(self) -> BlueprintFactoryResponse:
        """Get all visible storage quotas."""

        @authenticate(self.authenticator)
        @only_authenticated
        async def _get_all(_: Request, user: base_models.APIUser) -> JSONResponse:
            async with self.session_maker() as session, session.begin():
                storage_quotas = self.storage_quota_repo.get_all_storage_quotas(session=session, user=user)
                result = [item async for item in storage_quotas]
            return validated_json(apispec.StorageQuotas, result)

        return "/storage_quotas", ["GET"], _get_all

    def post(self) -> BlueprintFactoryResponse:
        """Create a storage quota."""

        @authenticate(self.authenticator)
        @only_admins
        @validate(json=apispec.StorageQuotaPost)
        async def _post(_: Request, user: base_models.APIUser, body: apispec.StorageQuotaPost) -> JSONResponse:
            new_storage_quota = validate_unsaved_storage_quota(body=body)
            async with self.session_maker() as session, session.begin():
                storage_quota = await self.storage_quota_repo.insert_storage_quota(
                    session=session, user=user, storage_quota=new_storage_quota
                )
            return validated_json(apispec.StorageQuota, storage_quota, status=201)

        return "/storage_quotas", ["POST"], _post

    def get_one(self) -> BlueprintFactoryResponse:
        """Get a storage quota."""

        @authenticate(self.authenticator)
        @only_authenticated
        @extract_if_none_match
        async def _get_one(
            _: Request, user: base_models.APIUser, storage_quota_id: ULID, etag: str | None
        ) -> JSONResponse | HTTPResponse:
            async with self.session_maker() as session, session.begin():
                storage_quota = await self.storage_quota_repo.get_storage_quota(
                    session=session, user=user, storage_quota_id=storage_quota_id
                )
            if storage_quota.etag == etag:
                return HTTPResponse(status=304)
            headers = {"ETag": storage_quota.etag}
            return validated_json(apispec.StorageQuota, storage_quota, headers=headers)

        return "/storage_quotas/<storage_quota_id:ulid>", ["GET"], _get_one

    def patch(self) -> BlueprintFactoryResponse:
        """Update a storage quota."""

        @authenticate(self.authenticator)
        @only_admins
        @if_match_required
        @validate(json=apispec.StorageQuotaPatch)
        async def _patch(
            _: Request,
            user: base_models.APIUser,
            storage_quota_id: ULID,
            body: apispec.StorageQuotaPatch,
            etag: str,
        ) -> JSONResponse:
            patch = validate_storage_quota_patch(body=body)
            async with self.session_maker() as session, session.begin():
                storage_quota = await self.storage_quota_repo.update_storage_quota(
                    session=session,
                    user=user,
                    storage_quota_id=storage_quota_id,
                    patch=patch,
                    etag=etag,
                )
            return validated_json(apispec.StorageQuota, storage_quota)

        return "/storage_quotas/<storage_quota_id:ulid>", ["PATCH"], _patch

    def delete(self) -> BlueprintFactoryResponse:
        """Delete a storage quota."""

        @authenticate(self.authenticator)
        @only_admins
        async def _delete(
            _: Request,
            user: base_models.APIUser,
            storage_quota_id: ULID,
        ) -> HTTPResponse:
            async with self.session_maker() as session, session.begin():
                await self.storage_quota_repo.delete_storage_quota(
                    session=session, user=user, storage_quota_id=storage_quota_id
                )
            return HTTPResponse(status=204)

        return "/storage_quotas/<storage_quota_id:ulid>", ["DELETE"], _delete

    def get_one_resources(self) -> BlueprintFactoryResponse:
        """Get a report of free and used resources of a storage quota."""

        @authenticate(self.authenticator)
        @only_authenticated
        async def _get_one_resources(_: Request, user: base_models.APIUser, storage_quota_id: ULID) -> JSONResponse:
            async with self.session_maker() as session, session.begin():
                resources = await self.storage_quota_repo.get_storage_quota_resources(
                    session=session, user=user, storage_quota_id=storage_quota_id
                )
            return validated_json(apispec.StorageQuotaResources, resources)

        return "/storage_quotas/<storage_quota_id:ulid>/resources", ["GET"], _get_one_resources
