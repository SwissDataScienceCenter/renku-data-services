"""crc modules converters and validators."""

from collections.abc import Mapping
from typing import Literal, overload
from urllib.parse import urlparse

from ulid import ULID

from renku_data_services.base_models import RESET, ResetType
from renku_data_services.base_models.bytesize import ByteSize
from renku_data_services.crc import apispec, models
from renku_data_services.errors import errors
from renku_data_services.resource_usage.db import ResourceRequestsRepo
from renku_data_services.utils.core import get_effective_quota


def validate_quota(body: apispec.QuotaWithOptionalId) -> models.UnsavedQuota:
    """Validate a quota object."""
    if body.id is None:
        return models.UnsavedQuota(
            cpu=body.cpu,
            memory=body.memory,
            gpu=body.gpu,
        )
    else:
        return models.Quota(
            cpu=body.cpu,
            memory=body.memory,
            gpu=body.gpu,
            id=body.id,
        )


def validate_quota_put_patch(body: apispec.QuotaWithId | apispec.QuotaPatch) -> models.QuotaPatch:
    """Validate the put request for a quota."""
    return models.QuotaPatch(
        cpu=body.cpu,
        memory=body.memory,
        gpu=body.gpu,
    )


def _link_or_values(body: apispec.ResourceClass) -> tuple[float, int, int, int, int] | None:
    """Return the resource values of a class body, or None when the body links to a resource flavor."""
    values = (body.cpu, body.memory, body.gpu, body.max_storage, body.default_storage)
    if body.resource_flavor_id is not None:
        if any(value is not None for value in values):
            raise errors.ValidationError(
                message="cpu, memory, gpu, max_storage and default_storage cannot be set together with "
                "resource_flavor_id."
            )
        return None
    cpu, memory, gpu, max_storage, default_storage = values
    if cpu is None or memory is None or gpu is None or max_storage is None or default_storage is None:
        raise errors.ValidationError(
            message="A resource class needs either resource_flavor_id or all of cpu, memory, gpu, max_storage "
            "and default_storage."
        )
    return cpu, memory, gpu, max_storage, default_storage


def validate_resource_class(
    body: apispec.ResourceClass,
    pool_kind: models.RemoteConfigurationKind | None = None,
    flavor: models.ResourceFlavor | None = None,
) -> models.UnsavedResourceClass:
    """Validate a resource class object."""
    values = _link_or_values(body)
    if values is None:
        if flavor is None:
            raise errors.ProgrammingError(message="A resource class linked to a flavor needs the flavor resolved.")
        values = (flavor.cpu, flavor.memory, flavor.gpu, flavor.max_storage, flavor.default_storage)
    cpu, memory, gpu, max_storage, default_storage = values

    if len(body.name) > 40:
        # TODO: Should this be added to the API spec instead?
        raise errors.ValidationError(message="'name' cannot be longer than 40 characters.")
    if default_storage > max_storage:
        raise errors.ValidationError(message="The default storage cannot be larger than the max allowable storage.")
    # We need to sort node affinities and tolerations to make '__eq__' reliable
    node_affinities = sorted(
        (
            models.NodeAffinity(key=na.key, required_during_scheduling=na.required_during_scheduling)
            for na in body.node_affinities or []
        ),
        key=lambda x: (x.key, x.required_during_scheduling),
    )
    tolerations = sorted(t.root for t in body.tolerations or [])

    if pool_kind != models.RemoteConfigurationKind.firecrest and body.remote is not None:
        raise errors.ValidationError(
            message="Resource class remote configuration is only allowed for FirecREST classes."
        )
    remote: models.FirecrestClassRemote | None = None
    if pool_kind == models.RemoteConfigurationKind.firecrest and body.remote is not None:
        remote = models.FirecrestClassRemote(
            system_name=body.remote.system_name,
            partition=body.remote.partition,
            forward_resource_values=body.remote.forward_resource_values,
        )

    if pool_kind == models.RemoteConfigurationKind.firecrest and not cpu.is_integer():
        raise errors.ValidationError(message="FirecREST resource classes require an integer value for cpu.")

    return models.UnsavedResourceClass(
        name=body.name,
        cpu=cpu,
        memory=memory,
        max_storage=max_storage,
        gpu=gpu,
        default=body.default,
        default_storage=default_storage,
        node_affinities=node_affinities,
        tolerations=tolerations,
        quota_enforced=body.quota_enforced,
        preemptible=body.preemptible,
        remote=remote,
        resource_flavor_id=flavor.id if flavor is not None else None,
    )


@overload
def validate_resource_class_patch_or_put(
    body: apispec.ResourceClassPatchWithId | apispec.ResourceClassWithId,
    method: Literal["PATCH", "PUT"],
    *,
    existing_kind: models.RemoteConfigurationKind | None = None,
) -> models.ResourceClassPatchWithId: ...


@overload
def validate_resource_class_patch_or_put(
    body: apispec.ResourceClassPatch | apispec.ResourceClass,
    method: Literal["PATCH", "PUT"],
    *,
    existing_kind: models.RemoteConfigurationKind | None = None,
) -> models.ResourceClassPatch: ...


def validate_resource_class_patch_or_put(
    body: apispec.ResourceClassPatch
    | apispec.ResourceClassPatchWithId
    | apispec.ResourceClass
    | apispec.ResourceClassWithId,
    method: Literal["PATCH", "PUT"],
    *,
    existing_kind: models.RemoteConfigurationKind | None = None,
) -> models.ResourceClassPatch | models.ResourceClassPatchWithId:
    """Validate the patch/put of a resource class."""
    rc_id = body.id if isinstance(body, (apispec.ResourceClassPatchWithId, apispec.ResourceClassWithId)) else None
    kind = existing_kind

    if body.name is not None and len(body.name) > 40:
        raise errors.ValidationError(message="'name' cannot be longer than 40 characters.")

    node_affinities: list[models.NodeAffinity] | None = [] if method == "PUT" else None
    if body.node_affinities:
        node_affinities = sorted(
            (
                models.NodeAffinity(key=na.key, required_during_scheduling=na.required_during_scheduling)
                for na in body.node_affinities or []
            ),
            key=lambda x: (x.key, x.required_during_scheduling),
        )
    tolerations: list[str] | None = [] if method == "PUT" else None
    if body.tolerations:
        tolerations = sorted(t.root for t in body.tolerations or [])
    remote: models.FirecrestClassRemote | None = None
    if body.remote is not None:
        if kind != models.RemoteConfigurationKind.firecrest:
            raise errors.ValidationError(
                message="Resource class remote configuration is only allowed for FirecREST classes."
            )
        remote = models.FirecrestClassRemote(
            system_name=body.remote.system_name,
            partition=body.remote.partition,
            forward_resource_values=body.remote.forward_resource_values,
        )
    if isinstance(body, apispec.ResourceClass):
        _link_or_values(body)
    flavor_id: ULID | ResetType | None = None
    if body.resource_flavor_id == "":
        flavor_id = RESET
    elif body.resource_flavor_id is not None:
        flavor_id = ULID.from_str(body.resource_flavor_id)
    if kind == models.RemoteConfigurationKind.firecrest and body.cpu is not None and not body.cpu.is_integer():
        raise errors.ValidationError(message="FirecREST resource classes require an integer value for cpu.")
    if rc_id:
        return models.ResourceClassPatchWithId(
            id=rc_id,
            name=body.name,
            cpu=body.cpu,
            memory=body.memory,
            max_storage=body.max_storage,
            gpu=body.gpu,
            default=body.default,
            default_storage=body.default_storage,
            node_affinities=node_affinities,
            tolerations=tolerations,
            quota_enforced=body.quota_enforced,
            preemptible=body.preemptible,
            remote=remote,
            resource_flavor_id=flavor_id,
        )
    return models.ResourceClassPatch(
        name=body.name,
        cpu=body.cpu,
        memory=body.memory,
        max_storage=body.max_storage,
        gpu=body.gpu,
        default=body.default,
        default_storage=body.default_storage,
        node_affinities=node_affinities,
        tolerations=tolerations,
        quota_enforced=body.quota_enforced,
        preemptible=body.preemptible,
        remote=remote,
        resource_flavor_id=flavor_id,
    )


def validate_resource_flavor(body: apispec.ResourceFlavorPost) -> models.UnsavedResourceFlavor:
    """Validate a resource flavor object."""
    if body.default_storage > body.max_storage:
        raise errors.ValidationError(message="The default storage cannot be larger than the max allowable storage.")
    return models.UnsavedResourceFlavor(
        name=body.name,
        cpu=body.cpu,
        memory=body.memory,
        max_storage=body.max_storage,
        default_storage=body.default_storage,
        gpu=body.gpu,
        description=body.description,
    )


def validate_resource_flavor_patch(body: apispec.ResourceFlavorPatch) -> models.ResourceFlavorPatch:
    """Validate the patch of a resource flavor."""
    return models.ResourceFlavorPatch(
        name=body.name,
        cpu=body.cpu,
        memory=body.memory,
        max_storage=body.max_storage,
        default_storage=body.default_storage,
        gpu=body.gpu,
        description=RESET if body.description == "" else body.description,
    )


def validate_resource_class_update(
    existing: models.ResourceClass,
    update: models.ResourceClassPatch,
) -> None:
    """Validate the update to a resource class."""
    name = update.name if update.name is not None else existing.name
    max_storage = update.max_storage if update.max_storage is not None else existing.max_storage
    default_storage = update.default_storage if update.default_storage is not None else existing.default_storage

    if update.default is not None and existing.default != update.default:
        raise errors.ValidationError(message="Changing the default class in a resource pool is not supported.")

    if len(name) > 40:
        # TODO: Should this be added to the API spec instead?
        raise errors.ValidationError(message="'name' cannot be longer than 40 characters.")
    if default_storage > max_storage:
        raise errors.ValidationError(message="The default storage cannot be larger than the max allowable storage.")


def _flavor_for(
    body: apispec.ResourceClass, flavors: Mapping[str, models.ResourceFlavor] | None
) -> models.ResourceFlavor | None:
    """Find the resource flavor that a resource class body links to."""
    if body.resource_flavor_id is None:
        return None
    flavor = (flavors or {}).get(body.resource_flavor_id)
    if flavor is None:
        raise errors.MissingResourceError(message=f"Resource flavor with id {body.resource_flavor_id} does not exist.")
    return flavor


def validate_resource_pool_post(
    body: apispec.ResourcePool, flavors: Mapping[str, models.ResourceFlavor] | None = None
) -> models.UnsavedResourcePool:
    """Validate a resource pool object.

    Classes that link to a resource flavor need that flavor in ``flavors``, keyed on its id.
    """
    if len(body.name) > 40:
        # TODO: Should this be added to the API spec instead?
        raise errors.ValidationError(message="'name' cannot be longer than 40 characters.")
    if body.default and not body.public:
        raise errors.ValidationError(message="The default resource pool has to be public.")
    if body.default and body.quota is not None:
        raise errors.ValidationError(message="A default resource pool cannot have a quota.")
    if body.remote and body.default:
        raise errors.ValidationError(message="The default resource pool cannot start remote sessions.")
    if body.remote and body.public:
        raise errors.ValidationError(message="A resource pool which starts remote sessions cannot be public.")
    if (body.idle_threshold and body.idle_threshold < 0) or (
        body.hibernation_threshold and body.hibernation_threshold < 0
    ):
        raise errors.ValidationError(message="Idle threshold and hibernation threshold need to be larger than 0.")

    idle_threshold = body.idle_threshold
    if idle_threshold == 0:
        idle_threshold = None
    hibernation_threshold = body.hibernation_threshold
    if hibernation_threshold == 0:
        hibernation_threshold = None
    hibernation_warning_period = _validate_hibernation_warning_period_post(body)

    quota = validate_quota(body=body.quota) if body.quota else None
    remote = validate_remote(body=body.remote) if body.remote else None
    pool_kind = remote.kind if remote is not None else None
    classes = [
        validate_resource_class(body=new_cls, pool_kind=pool_kind, flavor=_flavor_for(new_cls, flavors))
        for new_cls in body.classes
    ]
    if quota is None and any(cls.preemptible for cls in classes):
        raise errors.ValidationError(
            message="A resource pool without a quota cannot have preemptible resource classes."
        )

    default_classes: list[models.UnsavedResourceClass] = []
    for cls in classes:
        if quota is not None and not quota.is_resource_class_compatible(cls):
            raise errors.ValidationError(
                message=f"The resource class with name {cls.name} is not compatible with the quota."
            )
        if cls.default:
            default_classes.append(cls)
    if len(default_classes) != 1:
        raise errors.ValidationError(message="One default class is required in each resource pool.")

    platform = __validate_runtime_platform(body=body.platform)

    return models.UnsavedResourcePool(
        name=body.name,
        classes=classes,
        quota=quota,
        idle_threshold=idle_threshold,
        hibernation_threshold=hibernation_threshold,
        hibernation_warning_period=hibernation_warning_period,
        default=body.default,
        public=body.public,
        remote=remote,
        cluster_id=ULID.from_str(body.cluster_id) if body.cluster_id else None,
        platform=platform,
    )


def _resolve_pool_kind_after_update(
    method: Literal["PATCH"] | Literal["PUT"],
    body: apispec.ResourcePoolPatch | apispec.ResourcePoolPut,
    existing_pool_kind: models.RemoteConfigurationKind | None,
) -> models.RemoteConfigurationKind | None:
    """Determine the pool kind that will apply after this patch/put is processed."""
    match body.remote:
        case apispec.RemoteConfigurationPatchReset():
            return None
        case apispec.RemoteConfigurationFirecrest() | apispec.RemoteConfigurationFirecrestPatch():
            return models.RemoteConfigurationKind.firecrest
        case apispec.RemoteConfigurationRunai() | apispec.RemoteConfigurationRunaiPatch():
            return models.RemoteConfigurationKind.runai
        case None:
            if method == "PUT":
                return None
            return existing_pool_kind


def _validate_classes_against_pool_kind(
    classes: list[models.ResourceClassPatchWithId],
    new_pool_kind: models.RemoteConfigurationKind | None,
    existing_classes: list[models.ResourceClass] | None = None,
) -> None:
    """Ensure existing classes can be converted to the new pool kind."""
    existing_by_id = {rc.id: rc for rc in (existing_classes or [])}
    for rc in classes:
        existing = existing_by_id.get(rc.id) if isinstance(rc, models.ResourceClassPatchWithId) else None
        # Reject class-level remote data when the new pool kind is not FirecREST.
        has_remote = rc.remote is not None or (existing is not None and existing.remote is not None)
        if new_pool_kind != models.RemoteConfigurationKind.firecrest and has_remote:
            raise errors.ValidationError(
                message="Remove class-level remote configuration before converting the pool away from FirecREST."
            )
        # FirecREST requires integer CPU.
        cpu = rc.cpu if rc.cpu is not None else (existing.cpu if existing is not None else None)
        if new_pool_kind == models.RemoteConfigurationKind.firecrest and cpu is not None and not cpu.is_integer():
            raise errors.ValidationError(message="FirecREST resource classes require an integer value for cpu.")


def validate_resource_pool_put_or_patch(
    method: Literal["PATCH"] | Literal["PUT"],
    body: apispec.ResourcePoolPatch | apispec.ResourcePoolPut,
    *,
    existing_pool_kind: models.RemoteConfigurationKind | None = None,
    existing_classes: list[models.ResourceClass] | None = None,
) -> models.ResourcePoolPatch:
    """Validate the patch to a resource pool."""
    new_pool_kind = _resolve_pool_kind_after_update(method=method, body=body, existing_pool_kind=existing_pool_kind)

    classes = (
        [
            validate_resource_class_patch_or_put(body=rc, method=method, existing_kind=new_pool_kind)
            for rc in body.classes
        ]
        if body.classes
        else None
    )
    if classes is not None:
        _validate_classes_against_pool_kind(
            classes=classes, new_pool_kind=new_pool_kind, existing_classes=existing_classes
        )

    quota = validate_quota_put_patch(body=body.quota) if body.quota else RESET if method == "PUT" else None
    remote = None
    match body.remote:
        case apispec.RemoteConfigurationPatchReset() as r:
            remote = validate_remote_patch(body=r)
        case apispec.RemoteConfigurationFirecrestPatch() as r:
            remote = validate_remote_patch(body=r)
        case apispec.RemoteConfigurationRunaiPatch() as r:
            remote = validate_remote_patch(body=r)
        case apispec.RemoteConfigurationFirecrest() as r:
            remote = validate_remote_put(r)
        case apispec.RemoteConfigurationRunai() as r:
            remote = validate_remote_put(r)

    platform = __validate_runtime_platform(body=body.platform) if body.platform else None
    match body:
        case apispec.ResourcePoolPut():
            hibernation_warning_period = _validate_hibernation_warning_period_put(body)
        case apispec.ResourcePoolPatch():
            hibernation_warning_period = _validate_hibernation_warning_period_patch(body)
        case _:
            raise errors.ProgrammingError(
                message=f"Got unexpected body type {type(body)} when validating resource pool put or patch."
            )

    cpu_limit_factorrr: None | ResetType | float = None
    match method, body.cpu_limit_factor:
        case _, apispec.RemoveCpuLimitFactor():
            cpu_limit_factorrr = RESET
        case "PUT", None:
            cpu_limit_factorrr = RESET
        case _, apispec.CpuLimitFactor():
            cpu_limit_factorrr = body.cpu_limit_factor.root

    return models.ResourcePoolPatch(
        name=body.name,
        classes=classes,
        quota=quota,
        idle_threshold=RESET if body.idle_threshold == 0 else body.idle_threshold,
        hibernation_threshold=RESET if body.hibernation_threshold == 0 else body.hibernation_threshold,
        hibernation_warning_period=hibernation_warning_period,
        default=body.default,
        public=body.public,
        remote=remote,
        cluster_id=ULID.from_str(body.cluster_id) if body.cluster_id else None,
        platform=platform,
        cpu_limit_factor=cpu_limit_factorrr,
    )


def _validate_hibernation_warning_period_patch(rp: apispec.ResourcePoolPatch) -> int | ResetType | None:
    """Validate hibernation_warning_period against the idle threshold, which determines when a session hibernates."""
    match rp.idle_threshold, rp.hibernation_warning_period:
        case _, None:
            return None
        case 0, int() as warning if warning > 0:
            raise errors.ValidationError(
                message="The hibernation warning cannot be set when the idle threshold is not set."
            )
        case _, 0 | ResetType():
            return RESET
        case int() as idle, int() as warning if warning >= idle:
            raise errors.ValidationError(
                message=f"The hibernation_warning_period {warning} must be lower than the idle_threshold ({idle})"
            )
        case _:
            return rp.hibernation_warning_period


def _validate_hibernation_warning_period_put(rp: apispec.ResourcePoolPut) -> int | ResetType | None:
    """Validate hibernation_warning_period against the idle threshold, which determines when a session hibernates."""
    match rp.idle_threshold, rp.hibernation_warning_period:
        case _, None | 0:
            return RESET
        case 0 | None, int() as warning if warning > 0:
            raise errors.ValidationError(
                message="The hibernation warning cannot be set when the idle threshold is not set."
            )
        case int() as idle, int() as warning if warning >= idle:
            raise errors.ValidationError(
                message=f"The hibernation_warning_period {warning} must be lower than the idle_threshold ({idle})"
            )
        case _:
            return rp.hibernation_warning_period


def _validate_hibernation_warning_period_post(rp: apispec.ResourcePool) -> int | None:
    """Validate hibernation_warning_period against the idle threshold, which determines when a session hibernates."""
    match rp.idle_threshold, rp.hibernation_warning_period:
        case _, None | 0:
            return None
        case 0 | None, int() as warning if warning > 0:
            raise errors.ValidationError(
                message="The hibernation warning cannot be set when the idle threshold is not set."
            )
        case int() as idle, int() as warning if warning >= idle:
            raise errors.ValidationError(
                message=f"The hibernation_warning_period {warning} must be lower than the idle_threshold ({idle})"
            )
        case _:
            return rp.hibernation_warning_period


def _validate_hibernation_warning_period_after_update(
    existing: models.ResourcePool,
    update: models.ResourcePoolPatch,
    idle_threshold_after_update: int | ResetType | None,
) -> None:
    """Validate the hibernation_warning_period the pool will have after the update against its idle threshold."""
    warning_period_after_update = (
        update.hibernation_warning_period
        if update.hibernation_warning_period is not None
        else existing.hibernation_warning_period
    )
    match idle_threshold_after_update, warning_period_after_update:
        case _, None | 0 | ResetType():
            return
        case 0 | ResetType(), _ if update.hibernation_warning_period is None:
            # Clearing the idle threshold also removes the stored warning period
            return
        case None | 0 | ResetType(), int():
            raise errors.ValidationError(
                message="The hibernation warning cannot be set when the idle threshold is not set."
            )
        case int() as idle, int() as warning if warning >= idle:
            raise errors.ValidationError(
                message=f"The hibernation_warning_period {warning} must be lower than the idle_threshold ({idle})"
            )
        case _:
            return


def validate_resource_pool_update(existing: models.ResourcePool, update: models.ResourcePoolPatch) -> None:
    """Validate the update to a resource pool."""
    name = update.name if update.name is not None else existing.name
    classes = existing.classes
    for rc in update.classes or []:
        found = next(filter(lambda tup: tup[1].id == rc.id, enumerate(classes)), None)
        if found is None:
            raise errors.ValidationError(
                message=f"Resource class '{rc.id}' does not exist in resource pool '{existing.id}'."
            )
        idx, existing_rc = found
        class_remote = existing_rc.remote
        if rc.remote is not None:
            class_remote = rc.remote
        classes[idx] = models.ResourceClass(
            name=rc.name if rc.name is not None else existing_rc.name,
            cpu=rc.cpu if rc.cpu is not None else existing_rc.cpu,
            memory=rc.memory if rc.memory is not None else existing_rc.memory,
            max_storage=rc.max_storage if rc.max_storage is not None else existing_rc.max_storage,
            gpu=rc.gpu if rc.gpu is not None else existing_rc.gpu,
            id=existing_rc.id,
            default=rc.default if rc.default is not None else existing_rc.default,
            default_storage=rc.default_storage if rc.default_storage is not None else existing_rc.default_storage,
            node_affinities=rc.node_affinities if rc.node_affinities is not None else existing_rc.node_affinities,
            tolerations=rc.tolerations if rc.tolerations is not None else existing_rc.tolerations,
            preemptible=rc.preemptible if rc.preemptible is not None else existing_rc.preemptible,
            remote=class_remote,
        )
    quota: models.Quota | models.UnsavedQuota | ResetType = existing.quota if existing.quota else RESET
    if update.quota is RESET:
        quota = RESET
    elif update.quota is not None and existing.quota is None:
        # The quota patch needs to contain all required fields
        cpu = update.quota.cpu
        if cpu is None:
            raise errors.ValidationError(message="The 'quota.cpu' field is required when creating a new quota.")
        memory = update.quota.memory
        if memory is None:
            raise errors.ValidationError(message="The 'quota.memory' field is required when creating a new quota.")
        gpu = update.quota.gpu
        if gpu is None:
            raise errors.ValidationError(message="The 'quota.gpu' field is required when creating a new quota.")
        quota = models.UnsavedQuota(
            cpu=cpu,
            memory=memory,
            gpu=gpu,
        )
    elif isinstance(update.quota, models.QuotaPatch):
        assert existing.quota is not None
        quota = models.Quota(
            cpu=update.quota.cpu if update.quota.cpu is not None else existing.quota.cpu,
            memory=update.quota.memory if update.quota.memory is not None else existing.quota.memory,
            gpu=update.quota.gpu if update.quota.gpu is not None else existing.quota.gpu,
            gpu_kind=update.quota.gpu_kind if update.quota.gpu_kind is not None else existing.quota.gpu_kind,
            id=existing.quota.id,
        )
    idle_threshold = update.idle_threshold if update.idle_threshold is not None else existing.idle_threshold
    hibernation_threshold = (
        update.hibernation_threshold if update.hibernation_threshold is not None else existing.hibernation_threshold
    )

    default = update.default if update.default is not None else existing.default
    public = update.public if update.public is not None else existing.public
    remote: models.RemoteConfigurationFirecrest | models.RemoteConfigurationRunai | ResetType
    match (existing.remote, update.remote):
        case (_, ResetType.Reset):
            remote = RESET
        case (None, models.RemoteConfigurationFirecrestPatch()):
            api_url = update.remote.api_url
            if api_url is None:
                raise errors.ValidationError(
                    message="The 'remote.api_url' field is required when creating a new remote."
                )
            system_name = update.remote.system_name
            if system_name is None:
                raise errors.ValidationError(
                    message="The 'remote.system_name' field is required when creating a new remote."
                )
            remote = models.RemoteConfigurationFirecrest(
                provider_id=update.remote.provider_id,
                api_url=api_url,
                system_name=system_name,
                partition=update.remote.partition,
            )
        case (None, models.RemoteConfigurationRunaiPatch()):
            base_url = update.remote.base_url
            if base_url is None:
                raise errors.ValidationError(
                    message="The 'remote.base_url' field is required when creating a new Run:AI remote."
                )
            validate_runai_base_url(base_url)
            remote = models.RemoteConfigurationRunai(
                base_url=base_url,
                provider_id=update.remote.provider_id,
            )
        case (models.RemoteConfigurationFirecrest(), models.RemoteConfigurationFirecrestPatch()):
            remote = models.RemoteConfigurationFirecrest(
                provider_id=update.remote.provider_id
                if update.remote.provider_id is not None
                else existing.remote.provider_id,
                api_url=update.remote.api_url if update.remote.api_url is not None else existing.remote.api_url,
                system_name=update.remote.system_name
                if update.remote.system_name is not None
                else existing.remote.system_name,
                partition=update.remote.partition if update.remote.partition is not None else existing.remote.partition,
            )
        case (models.RemoteConfigurationRunai(), models.RemoteConfigurationRunaiPatch()):
            remote = models.RemoteConfigurationRunai(
                base_url=update.remote.base_url if update.remote.base_url is not None else existing.remote.base_url,
                provider_id=update.remote.provider_id
                if update.remote.provider_id is not None
                else existing.remote.provider_id,
            )
        case (models.RemoteConfigurationRunai(), models.RemoteConfigurationFirecrestPatch()):
            raise errors.ValidationError(
                message="Cannot convert a RunAI remote into a Firecrest one. Please create a brand-new pool."
            )
        case (models.RemoteConfigurationFirecrest(), models.RemoteConfigurationRunaiPatch()):
            raise errors.ValidationError(
                message="Cannot convert a Firecrest remote into a RunAI one. Please create a brand-new pool."
            )
        case (None, None):
            remote = RESET
        case _:
            raise errors.ValidationError(
                message="Received an unexpected patch for the remove configuration of the resource pool. "
                f"Current state: '{existing.remote}', patch: '{update.remote}'",
            )

    if len(name) > 40:
        # TODO: Should this be added to the API spec instead?
        raise errors.ValidationError(message="'name' cannot be longer than 40 characters.")
    if default and not public:
        raise errors.ValidationError(message="The default resource pool has to be public.")
    if default and quota is not RESET:
        raise errors.ValidationError(message="A default resource pool cannot have a quota.")
    if quota is RESET and any(cls.preemptible for cls in classes):
        raise errors.ValidationError(
            message="A resource pool without a quota cannot have preemptible resource classes."
        )
    if isinstance(remote, models.RemoteConfigurationFirecrest) and default:
        raise errors.ValidationError(message="The default resource pool cannot start remote sessions.")
    if isinstance(remote, models.RemoteConfigurationFirecrest) and public:
        raise errors.ValidationError(message="A resource pool which starts remote sessions cannot be public.")
    if (isinstance(idle_threshold, int) and idle_threshold < 0) or (
        isinstance(hibernation_threshold, int) and hibernation_threshold < 0
    ):
        raise errors.ValidationError(message="Idle threshold and hibernation threshold need to be larger than 0.")

    if update.idle_threshold is not None or update.hibernation_warning_period is not None:
        # Only validate when the update touches one of these fields, otherwise pre-existing
        # invalid data would make unrelated updates fail.
        _validate_hibernation_warning_period_after_update(existing, update, idle_threshold)

    default_classes: list[models.ResourceClass] = []
    for cls in classes:
        if (isinstance(quota, (models.Quota, models.UnsavedQuota))) and not quota.is_resource_class_compatible(cls):
            raise errors.ValidationError(
                message=f"The resource class with name {cls.name} is not compatible with the quota."
            )
        if cls.default:
            default_classes.append(cls)
    if len(default_classes) != 1:
        raise errors.ValidationError(message="One default class is required in each resource pool.")


def validate_cluster(body: apispec.Cluster) -> models.ClusterSettings:
    """Convert a REST API Cluster object to a model Cluster object."""
    match (
        body.session_protocol,
        body.session_tls_secret_name,
        body.session_ingress_use_default_cluster_tls_cert,
    ):
        case (apispec.Protocol.https, None, False) | (apispec.Protocol.https, "", False):
            raise errors.ValidationError(
                message=f"You have indicated that cluster {body.name} should use HTTPS for the ingress "
                "but neither the TLS secret name nor the flag that indicates that the default cluster TLS secret "
                "should be used are set. Please set only one of these two options."
            )
        case (apispec.Protocol.https, str(), True) if len(body.session_tls_secret_name) > 0:
            raise errors.ValidationError(
                message=f"You have indicated that cluster {body.name} should use HTTPS for the ingress "
                "but you have set both the TLS secret name and the flag that indicates that the default "
                "cluster TLS secret should be used. "
                "Please set only one of these two options."
            )
    return models.ClusterSettings(
        name=body.name,
        config_name=body.config_name,
        session_protocol=models.SessionProtocol(body.session_protocol.value),
        session_host=body.session_host,
        session_port=body.session_port,
        session_path=body.session_path,
        session_ingress_class_name=body.session_ingress_class_name,
        session_ingress_annotations=body.session_ingress_annotations.model_dump(),
        session_tls_secret_name=body.session_tls_secret_name,
        session_storage_class=body.session_storage_class,
        service_account_name=body.service_account_name,
        ssh_settings=models.SshSettings.create(
            target_host=body.ssh_settings.target_host,
            target_port=body.ssh_settings.target_port,
            username=body.ssh_settings.username,
            public_host_key=body.ssh_settings.public_host_key,
            public_auth_key_fingerprint="",
        )
        if body.ssh_settings
        else None,
    )


def validate_cluster_patch(patch: apispec.ClusterPatch) -> models.ClusterPatch:
    """Convert a REST API Cluster object patch to a model Cluster object."""

    if patch.session_ingress_use_default_cluster_tls_cert and patch.session_tls_secret_name:
        raise errors.ValidationError(
            message="Setting both the TLS secret name and indicating you want to use the default cluster TLS cert "
            "at the same time is not allowed."
        )

    session_tls_secret_name: None | ResetType | str = patch.session_tls_secret_name
    if isinstance(patch.session_tls_secret_name, str) and len(patch.session_tls_secret_name) == 0:
        session_tls_secret_name = RESET
    return models.ClusterPatch(
        name=patch.name,
        config_name=patch.config_name,
        session_protocol=models.SessionProtocol(patch.session_protocol.value)
        if patch.session_protocol is not None
        else None,
        session_host=patch.session_host,
        session_port=patch.session_port,
        session_path=patch.session_path,
        session_ingress_class_name=patch.session_ingress_class_name,
        session_ingress_annotations=patch.session_ingress_annotations.model_dump()
        if patch.session_ingress_annotations is not None
        else None,
        session_tls_secret_name=session_tls_secret_name,
        session_storage_class=patch.session_storage_class,
        service_account_name=patch.service_account_name,
        session_ingress_use_default_cluster_tls_cert=patch.session_ingress_use_default_cluster_tls_cert,
        ssh_settings=models.SshSettingsPatch(
            target_host=patch.ssh_settings.target_host,
            target_port=patch.ssh_settings.target_port,
            username=patch.ssh_settings.username,
            public_host_key=patch.ssh_settings.public_host_key,
        )
        if patch.ssh_settings
        else None,
    )


def validate_remote(
    body: apispec.RemoteConfigurationFirecrest | apispec.RemoteConfigurationRunai,
) -> models.RemoteConfigurationFirecrest | models.RemoteConfigurationRunai:
    """Validate a remote configuration object."""
    kind = models.RemoteConfigurationKind(body.kind.value)
    match (body, kind):
        case (apispec.RemoteConfigurationFirecrest(), models.RemoteConfigurationKind.firecrest):
            validate_firecrest_api_url(body.api_url)
            return models.RemoteConfigurationFirecrest(
                provider_id=body.provider_id,
                api_url=body.api_url,
                system_name=body.system_name,
                partition=body.partition,
            )
        case (apispec.RemoteConfigurationRunai(), models.RemoteConfigurationKind.runai):
            validate_runai_base_url(body.base_url)
            return models.RemoteConfigurationRunai(
                base_url=body.base_url,
                provider_id=body.provider_id,
            )
        case _:
            raise errors.ValidationError(
                message=f"The kind '{kind}' of remote configuration is not supported.", quiet=True
            )


def validate_remote_put(
    body: apispec.RemoteConfigurationFirecrest | apispec.RemoteConfigurationRunai | None,
) -> models.RemoteConfigurationPatch:
    """Validate the PUT update to a remote configuration object."""
    match body:
        case None:
            return RESET
        case apispec.RemoteConfigurationFirecrest():
            remote = validate_remote(body=body)
            return models.RemoteConfigurationFirecrestPatch(
                provider_id=remote.provider_id,
                api_url=body.api_url,
                system_name=body.system_name,
                partition=body.partition,
            )
        case apispec.RemoteConfigurationRunai():
            remote = validate_remote(body=body)
            return models.RemoteConfigurationRunaiPatch(
                base_url=body.base_url,
                provider_id=remote.provider_id,
            )
        case _:
            raise errors.ValidationError(message=f"Received an unexpected remote put request: {body}")


def validate_remote_patch(
    body: apispec.RemoteConfigurationPatchReset
    | apispec.RemoteConfigurationFirecrestPatch
    | apispec.RemoteConfigurationRunaiPatch,
) -> models.RemoteConfigurationPatch:
    """Validate the patch to a remote configuration object."""
    if isinstance(body, apispec.RemoteConfigurationPatchReset):
        return RESET

    kind = models.RemoteConfigurationKind(body.kind.value) if body.kind else None
    match (body, kind):
        case (apispec.RemoteConfigurationFirecrestPatch(), models.RemoteConfigurationKind.firecrest):
            validate_firecrest_api_url(body.api_url)
            return models.RemoteConfigurationFirecrestPatch(
                provider_id=body.provider_id,
                api_url=body.api_url,
                system_name=body.system_name,
                partition=body.partition,
            )
        case (apispec.RemoteConfigurationRunaiPatch(), models.RemoteConfigurationKind.runai):
            validate_runai_base_url(body.base_url)
            return models.RemoteConfigurationRunaiPatch(
                base_url=body.base_url,
                provider_id=body.provider_id,
            )
        case _:
            raise errors.ValidationError(
                message=f"The kind '{kind}' of remote configuration is not supported.", quiet=True
            )


def validate_firecrest_api_url(url: str | None) -> None:
    """Validate the URL to the FirecREST API."""
    if url is None:
        raise errors.ValidationError(
            message="The firecrest api url must be provided.",
            quiet=True,
        )
    parsed = urlparse(url)
    if not parsed.netloc:
        raise errors.ValidationError(
            message=f"The host for the firecrest api url {url} is not valid, expected a non-empty value.",
            quiet=True,
        )
    accepted_schemes = ["https"]
    if parsed.scheme not in accepted_schemes:
        raise errors.ValidationError(
            message=f"The scheme for the firecrest api url {url} is not valid, expected one of {accepted_schemes}",
            quiet=True,
        )


def validate_runai_base_url(url: str | None) -> None:
    """Validate the URL to the Run:AI API."""
    if url is None:
        raise errors.ValidationError(
            message="The runai base url must be provided.",
            quiet=True,
        )
    parsed = urlparse(url)
    if not parsed.netloc:
        raise errors.ValidationError(
            message=f"The host for the runai base url {url} is not valid, expected a non-empty value.",
            quiet=True,
        )
    accepted_schemes = ["https"]
    if parsed.scheme not in accepted_schemes:
        raise errors.ValidationError(
            message=f"The scheme for the runai base url {url} is not valid, expected one of {accepted_schemes}",
            quiet=True,
        )


def __validate_runtime_platform(body: apispec.RuntimePlatform | None) -> models.RuntimePlatform:
    """Validate the platform field for resource pools."""
    platform_str: str = models.RuntimePlatform.linux_amd64
    if body:
        platform_str = body.value
    if platform_str not in models.RuntimePlatform:
        raise errors.ValidationError(
            message=(
                f"Invalid value for the field 'platform': {body}: "
                f"Valid values are {[e.value for e in models.RuntimePlatform]}"
            )
        )
    return models.RuntimePlatform(platform_str)


async def calculate_usage_hours(
    resource_requests_repo: ResourceRequestsRepo,
    resource_pool_id: int,
    resource_class_id: int,
    credits_used: int,
) -> tuple[float | None, float | None]:
    """Return remaining and total hours for a resource class, or (None, None) if no limits are set."""
    limits = await resource_requests_repo.find_resource_pool_limits(resource_pool_id)
    if not limits:
        return None, None

    # NOTE: Calculate quota based on the minimum of user and total limits that is set. User and total limits can be set
    # independent of each other.
    total_quota = get_effective_quota(limits.user_limit.value, limits.total_limit.value)
    # NOTE: A value of 0 for the limit means that there is no limit, so we return None (instead of 0) to inform the
    # caller that there is no limit.
    if total_quota <= 0:
        return None, None

    resource_class_cost = await resource_requests_repo.find_resource_class_costs(resource_pool_id, resource_class_id)
    if not resource_class_cost or resource_class_cost.cost.value == 0:
        # NOTE: No cost is defined, so we cannot calculate remaining hours
        return None, None

    total_hours = total_quota / resource_class_cost.cost.value
    remaining_quota = total_quota - credits_used

    if remaining_quota <= 0:
        return 0.0, total_hours

    remaining_hours = remaining_quota / resource_class_cost.cost.value
    return remaining_hours, total_hours


def validate_unsaved_storage_flavor(body: apispec.StorageFlavorPost) -> models.UnsavedStorageFlavor:
    """Validate a new storage flavor."""
    min_size = ByteSize.from_gibi(body.min_size)
    if min_size < ByteSize.from_gibi(1):
        raise errors.ValidationError(message="The minimum size must be at least 1GiB.")
    return models.UnsavedStorageFlavor(
        k8s_storage_class_name=body.k8s_storage_class_name,
        display_name=body.display_name,
        min_size_bytes=min_size,
        admin_documentation=body.admin_documentation,
        documentation=body.documentation,
    )


def validate_storage_flavor_patch(body: apispec.StorageFlavorPatch) -> models.StorageFlavorPatch:
    """Validate a patch of a storage flavor."""
    min_size = ByteSize.from_gibi(body.min_size) if body.min_size is not None else None
    if min_size is not None and min_size < ByteSize.from_gibi(1):
        raise errors.ValidationError(message="The minimum size must be at least 1GiB.")
    return models.StorageFlavorPatch(
        display_name=body.display_name,
        min_size_bytes=min_size,
        admin_documentation=body.admin_documentation,
        documentation=body.documentation,
    )


def validate_unsaved_storage_quota(body: apispec.StorageQuotaPost) -> models.UnsavedStorageQuota:
    """Validate a new storage quota."""
    total_size = ByteSize.from_gibi(body.total_size)
    if total_size < ByteSize.from_gibi(1):
        raise errors.ValidationError(message="The total size must be at least 1GiB.")
    max_size = ByteSize.from_gibi(body.max_size)
    if max_size < ByteSize.from_gibi(1):
        raise errors.ValidationError(message="The maximum size must be at least 1GiB.")
    return models.UnsavedStorageQuota(
        resource_pool_id=body.resource_pool_id,
        storage_flavor_id=ULID.from_str(body.storage_flavor_id),
        total_size_bytes=total_size,
        max_size_bytes=max_size,
    )


def validate_storage_quota_patch(body: apispec.StorageQuotaPatch) -> models.StorageQuotaPatch:
    """Validate a patch of a storage quota."""
    total_size = ByteSize.from_gibi(body.total_size) if body.total_size is not None else None
    if total_size is not None and total_size < ByteSize.from_gibi(1):
        raise errors.ValidationError(message="The total size must be at least 1GiB.")
    max_size = ByteSize.from_gibi(body.max_size) if body.max_size is not None else None
    if max_size is not None and max_size < ByteSize.from_gibi(1):
        raise errors.ValidationError(message="The maximum size must be at least 1GiB.")
    return models.StorageQuotaPatch(
        total_size_bytes=total_size,
        max_size_bytes=max_size,
    )
