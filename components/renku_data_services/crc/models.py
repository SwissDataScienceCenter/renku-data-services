"""Domain models for the application."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import asdict, dataclass, field, fields, replace
from datetime import datetime
from enum import StrEnum
from math import ceil
from typing import Any, Final, Optional, Protocol, Self

from kubernetes.utils import parse_quantity
from ulid import ULID

from renku_data_services import errors
from renku_data_services.authz.models import MembershipChange
from renku_data_services.base_models import ResetType
from renku_data_services.base_models.bytesize import ByteSize
from renku_data_services.base_models.core import ResourceType
from renku_data_services.k8s.constants import DEFAULT_K8S_CLUSTER, ClusterId
from renku_data_services.k8s.models import K8sPatch, K8sResourceQuota
from renku_data_services.users.core import fingerprint_ssh_public_key
from renku_data_services.utils.etag import compute_etag_from_fields, compute_etag_from_timestamp


class ResourcesProtocol(Protocol):
    """Used to represent resource values present in a resource class or quota."""

    @property
    def cpu(self) -> float:
        """Cpu in fractional cores."""
        ...

    @property
    def gpu(self) -> int:
        """Number of GPUs."""
        ...

    @property
    def memory(self) -> int:
        """Memory in gigabytes."""
        ...

    @property
    def max_storage(self) -> Optional[int]:
        """Maximum allowable storage in gigabytes."""
        ...


class ResourcesCompareMixin:
    """A mixin that adds comparison operator support on ResourceClasses and Quotas."""

    def __compare(
        self,
        other: ResourcesProtocol,
        compare_func: Callable[[int | float, int | float], bool],
    ) -> bool:
        results = [
            compare_func(self.cpu, other.cpu),  # type: ignore[attr-defined]
            compare_func(self.memory, other.memory),  # type: ignore[attr-defined]
            compare_func(self.gpu, other.gpu),  # type: ignore[attr-defined]
        ]
        self_storage = getattr(self, "max_storage", 99999999999999999999999)
        other_storage = getattr(other, "max_storage", 99999999999999999999999)
        results.append(compare_func(self_storage, other_storage))
        return all(results)

    def __ge__(self, other: ResourcesProtocol) -> bool:
        return self.__compare(other, lambda x, y: x >= y)

    def __gt__(self, other: ResourcesProtocol) -> bool:
        return self.__compare(other, lambda x, y: x > y)

    def __lt__(self, other: ResourcesProtocol) -> bool:
        return self.__compare(other, lambda x, y: x < y)

    def __le__(self, other: ResourcesProtocol) -> bool:
        return self.__compare(other, lambda x, y: x <= y)


@dataclass(frozen=True, eq=True, kw_only=True)
class NodeAffinity:
    """Used to set the node affinity when scheduling sessions."""

    key: str
    required_during_scheduling: bool = False


@dataclass(frozen=True, eq=True, kw_only=True)
class FirecrestClassRemote:
    """FirecREST-only overrides that can be set per resource class."""

    system_name: str | None = None
    partition: str | None = None
    forward_resource_values: bool = False

    def to_dict(self) -> dict[str, Any]:
        """Convert this instance into a dictionary."""
        result: dict[str, Any] = {
            "forward_resource_values": self.forward_resource_values,
        }
        if self.system_name is not None:
            result["system_name"] = self.system_name
        if self.partition is not None:
            result["partition"] = self.partition
        return result


@dataclass(frozen=True, eq=True, kw_only=True)
class ResourceShape:
    """The resource values of a resource class."""

    cpu: float
    """Number of cores."""
    memory: int
    """RAM in gigabytes."""
    gpu: int
    """Number of gpus."""
    max_storage: int
    """Maximum allowed disk storage in gigabytes."""
    default_storage: int
    """The default disk storage used when launching a session (in gigabytes)."""


@dataclass(frozen=True, eq=True, kw_only=True)
class UnsavedResourceFlavor(ResourcesCompareMixin):
    """A named shape that resource classes can link to instead of setting their own values."""

    name: str
    cpu: float
    """Number of cores."""
    memory: int
    """RAM in gigabytes."""
    max_storage: int
    """Maximum allowed disk storage in gigabytes."""
    gpu: int = 0
    """Number of gpus."""
    default_storage: int = 1
    """The default disk storage used when launching a session (in gigabytes)."""
    description: str | None = None


@dataclass(frozen=True, eq=True, kw_only=True)
class ResourceFlavor(UnsavedResourceFlavor):
    """Resource flavor model."""

    id: ULID


@dataclass(frozen=True, eq=True, kw_only=True)
class ResourceFlavorPatch:
    """Model for changes requested on a resource flavor."""

    name: str | None = None
    cpu: float | None = None
    """Number of cores."""
    memory: int | None = None
    """RAM in gigabytes."""
    max_storage: int | None = None
    """Maximum allowed disk storage in gigabytes."""
    gpu: int | None = None
    """Number of gpus."""
    default_storage: int | None = None
    """The default disk storage used when launching a session (in gigabytes)."""
    description: str | None | ResetType = None


@dataclass(frozen=True, eq=True, kw_only=True)
class LinkedResourceClass:
    """A resource class linked to a resource flavor, with the pool it belongs to."""

    id: int
    name: str
    resource_pool_id: int | None = None
    resource_pool_name: str | None = None


@dataclass(frozen=True, eq=True, kw_only=True)
class UnsavedResourceClass(ResourcesCompareMixin):
    """Model for a resource class yet to be saved."""

    name: str
    cpu: float
    memory: int
    max_storage: int
    gpu: int
    default: bool = False
    default_storage: int = 1
    node_affinities: list[NodeAffinity] = field(default_factory=list)
    tolerations: list[str] = field(default_factory=list)
    quota_enforced: bool = False
    preemptible: bool = False
    remote: FirecrestClassRemote | None = None
    resource_flavor_id: ULID | None = None


@dataclass(frozen=True, eq=True, kw_only=True)
class ResourceClass(ResourcesCompareMixin):
    """Resource class model."""

    name: str
    cpu: float
    memory: int
    max_storage: int
    gpu: int
    id: int
    default: bool = False
    default_storage: int = 1
    matching: Optional[bool] = None
    node_affinities: list[NodeAffinity] = field(default_factory=list)
    tolerations: list[str] = field(default_factory=list)
    quota: str | None = None
    usage_hours_remaining: float | None = None
    usage_hours_total: float | None = None
    quota_enforced: bool = False
    preemptible: bool = False
    remote: FirecrestClassRemote | None = None
    resource_flavor_id: ULID | None = None


@dataclass(frozen=True, eq=True, kw_only=True)
class ResourceClassPatch:
    """Model for changes requested on a resource class."""

    name: str | None = None
    cpu: float | None = None
    memory: int | None = None
    max_storage: int | None = None
    gpu: int | None = None
    default: bool | None = None
    default_storage: int | None = None
    node_affinities: list[NodeAffinity] | None = None
    tolerations: list[str] | None = None
    quota_enforced: bool | None = None
    preemptible: bool | None = None
    remote: FirecrestClassRemote | None = None
    resource_flavor_id: ULID | ResetType | None = None


@dataclass(frozen=True, eq=True, kw_only=True)
class ResourceClassPatchWithId(ResourceClassPatch):
    """Model for changes requested on a resource class from patching/putting a resource pool."""

    id: int


class GpuKind(StrEnum):
    """GPU kinds for k8s."""

    NVIDIA = "nvidia.com"
    AMD = "amd.com"


def preemptible_priority_class_name(quota_id: str) -> str:
    """Return the name of the priority class for the preemptible resource classes of a quota."""
    return f"{quota_id}-preemptible"


def quota_scope_selector(quota_id: str) -> dict[str, Any]:
    """Return the resource quota scope selector that matches the normal and preemptible priority classes."""
    return {
        "matchExpressions": [
            {
                "operator": "In",
                "scopeName": "PriorityClass",
                "values": [quota_id, preemptible_priority_class_name(quota_id)],
            }
        ]
    }


@dataclass(frozen=True, eq=True, kw_only=True)
class UnsavedQuota(ResourcesCompareMixin):
    """Model for a quota yet to be saved."""

    cpu: float
    memory: int
    gpu: int
    gpu_kind: GpuKind = GpuKind.NVIDIA

    def is_resource_class_compatible(self, rc: ResourceClass | UnsavedResourceClass) -> bool:
        """Determine if a resource class is compatible with the quota."""
        return rc <= self


@dataclass(frozen=True, eq=True, kw_only=True)
class Quota(UnsavedQuota):
    """Quota model."""

    id: str

    @classmethod
    def from_k8s_resource_quota(cls, quota: K8sResourceQuota) -> Quota:
        """Convert a K8s Resource Quota."""

        def require_key(manifest: dict, key: str, prefix: str = "") -> Any:
            try:
                return manifest.get(key)
            except Exception:
                raise errors.ValidationError(
                    message=f"Kubernetes resource quota with missing {prefix}{key} is not supported"
                ) from None

        spec = require_key(quota.manifest.to_dict(), "spec", "")
        hard = require_key(spec, "hard", "spec.")

        gpu = 0
        gpu_kind = GpuKind.NVIDIA
        for igpu_kind in GpuKind:
            key = f"requests.{igpu_kind}/gpu"
            if key in hard:
                gpu = int(parse_quantity(hard.get(key)))
                gpu_kind = igpu_kind
                break

        memory_raw = require_key(hard, "requests.memory", "hard.")
        cpu_raw = require_key(hard, "requests.cpu", "hard.")
        return cls(
            cpu=float(parse_quantity(cpu_raw)),
            memory=round(parse_quantity(memory_raw) / 1_000_000_000),
            gpu=gpu,
            gpu_kind=gpu_kind,
            id=quota.name,
        )

    def to_patch(self, labels: dict[str, str]) -> K8sPatch:
        """Convert to a manifest."""

        return {
            "metadata": {
                "name": self.id,
                "labels": labels,
            },
            "spec": {
                "hard": {
                    "requests.cpu": str(ceil(self.cpu)),
                    "requests.memory": str(self.memory * 1_000_000_000),
                    f"requests.{self.gpu_kind}/gpu": self.gpu,
                },
                "scopeSelector": quota_scope_selector(self.id),
            },
        }

    def is_resource_class_compatible(self, rc: ResourceClass | UnsavedResourceClass) -> bool:
        """Determine if a resource class is compatible with the quota."""
        return rc <= self


@dataclass(frozen=True, eq=True, kw_only=True)
class QuotaPatch:
    """Model for changes requested on a quota."""

    cpu: float | None = None
    memory: int | None = None
    gpu: int | None = None
    gpu_kind: GpuKind | None = None


class SessionProtocol(StrEnum):
    """Valid Session protocol values."""

    HTTP = "http"
    HTTPS = "https"


@dataclass(frozen=True, eq=True, kw_only=True)
class SshSettingsPatch:
    """Model for patching ssh settings of a cluster."""

    target_host: str | None
    target_port: int | None
    username: str | None
    public_host_key: str | None

    def to_create_model(self) -> SshSettings:
        """Create a model for creating new settings."""
        missing = [f.name for f in fields(self) if getattr(self, f.name) is None]
        if missing:
            raise errors.ValidationError(message=f"Required settings for ssh are missing: {missing}")
        else:
            return SshSettings.create(
                target_host=self.target_host or "",
                target_port=self.target_port or 0,
                username=self.username or "",
                public_host_key=self.public_host_key or "",
                public_auth_key_fingerprint="",
            )


@dataclass(frozen=True, eq=True, kw_only=True)
class ClusterPatch:
    """K8s Cluster settings patch."""

    name: str | None
    config_name: str | None
    session_protocol: SessionProtocol | None
    session_host: str | None
    session_port: int | None
    session_path: str | None
    session_ingress_class_name: str | None
    session_ingress_annotations: dict[str, Any] | None
    session_tls_secret_name: str | None | ResetType
    session_storage_class: str | None
    service_account_name: str | None
    session_ingress_use_default_cluster_tls_cert: bool | None = False
    ssh_settings: SshSettingsPatch | None = None


@dataclass(frozen=True, eq=True, kw_only=True)
class SshSettings:
    """Settings for SSH access to the cluster."""

    target_host: str
    target_port: int
    username: str
    public_host_key: str
    """The literal public key part of the host key the remote ssh proxy identifies itself with."""
    public_host_key_fingerprint: str
    public_auth_key_fingerprint: str
    """The public part of the key used to authenticate at the remote proxy."""

    @classmethod
    def create(
        cls, target_host: str, target_port: int, username: str, public_host_key: str, public_auth_key_fingerprint: str
    ) -> Self:
        """Create ssh settings, deriving the fingerprint from the given public host key."""
        fp = fingerprint_ssh_public_key(public_host_key)
        if fp is None:
            raise errors.ValidationError(message=f"fingerprint could not be derived from pub key: {public_host_key}")
        return cls(
            target_host=target_host,
            target_port=target_port,
            username=username,
            public_host_key=public_host_key,
            public_host_key_fingerprint=fp,
            public_auth_key_fingerprint=public_auth_key_fingerprint,
        )

    def to_settings_patch(self) -> SshSettingsPatch:
        """Convert it into a patch instance."""
        return SshSettingsPatch(
            target_host=self.target_host,
            target_port=self.target_port,
            username=self.username,
            public_host_key=self.public_host_key,
        )

    def with_auth_key_fingerprint(self, fp: str) -> Self:
        """Return a new instance with the ssh auth key fingerprint set."""
        return replace(self, public_auth_key_fingerprint=fp)


@dataclass(frozen=True, eq=True, kw_only=True)
class SessionHTTPProxy:
    """Outgoing HTTP proxy for the sessions of a cluster.

    Amalthea adds it as HTTP_PROXY, HTTPS_PROXY and NO_PROXY to every container of the session pod.
    """

    http_proxy: str
    https_proxy: str
    no_proxy: str = ""


@dataclass(frozen=True, eq=True, kw_only=True)
class ClusterSettings:
    """K8s Cluster settings."""

    name: str
    config_name: str
    session_protocol: SessionProtocol
    session_host: str
    session_port: int
    session_path: str
    session_ingress_class_name: str | None = None
    session_ingress_annotations: dict[str, str]
    session_tls_secret_name: str | None
    session_storage_class: str | None
    service_account_name: str | None = None
    session_ingress_use_default_cluster_tls_cert: bool = False
    ssh_settings: SshSettings | None = None
    session_http_proxy: SessionHTTPProxy | None = None
    """Outgoing HTTP proxy for sessions. Only set for the local cluster for now, it is not saved in the database."""

    def to_cluster_patch(self) -> ClusterPatch:
        """Convert to ClusterPatch."""

        return ClusterPatch(
            name=self.name,
            config_name=self.config_name,
            session_protocol=self.session_protocol,
            session_host=self.session_host,
            session_port=self.session_port,
            session_path=self.session_path,
            session_ingress_class_name=self.session_ingress_class_name,
            session_ingress_annotations=self.session_ingress_annotations,
            session_tls_secret_name=self.session_tls_secret_name,
            session_storage_class=self.session_storage_class,
            service_account_name=self.service_account_name,
            session_ingress_use_default_cluster_tls_cert=self.session_ingress_use_default_cluster_tls_cert,
            ssh_settings=self.ssh_settings.to_settings_patch() if self.ssh_settings else None,
        )

    def get_storage_class(self) -> str | None:
        """Get the default storage class for the cluster."""

        return self.session_storage_class


@dataclass(frozen=True, eq=True, kw_only=True)
class SavedClusterSettings(ClusterSettings):
    """Saved K8s Cluster settings."""

    id: ClusterId


class RuntimePlatform(StrEnum):
    """Represents a runtime platform."""

    linux_amd64 = "linux/amd64"
    linux_arm64 = "linux/arm64"


@dataclass(frozen=True, eq=True, kw_only=True)
class UnsavedResourcePool:
    """Model for a resource pool yet to be saved."""

    name: str
    classes: list[UnsavedResourceClass]
    quota: UnsavedQuota | None = None

    idle_threshold: int | None = None
    """How long (in seconds) the session is idle for before it is hibernated."""

    hibernation_threshold: int | None = None
    """How long (in seconds) the session is hibernated for before it is fully removed."""

    hibernation_warning_period: int | None = None
    """How long (in seconds) before the session is hibernated for idleness we warn the user about it."""

    default: bool = False
    public: bool = False
    remote: RemoteConfigurationFirecrest | RemoteConfigurationRunai | None = None
    cluster_id: ClusterId | None = None
    platform: RuntimePlatform
    cpu_limit_factor: float | None = None
    """Used to assign cpu limits based on the cpu value in the resource classes in the pool.
    If the value is zero or unset then cpu limits are not set.
    """


@dataclass(frozen=True, eq=True, kw_only=True)
class ResourcePool:
    """Resource pool model."""

    name: str
    classes: list[ResourceClass]
    quota: Quota | None = None
    id: int

    idle_threshold: int | None = None
    """How long (in seconds) the session is idle for before it is hibernated."""

    hibernation_threshold: int | None = None
    """How long (in seconds) the session is hibernated for before it is fully removed."""

    hibernation_warning_period: int | None = None
    """How long (in seconds) before the session is hibernated for idleness we warn the user about it."""

    default: bool = False
    public: bool = False
    remote: RemoteConfigurationFirecrest | RemoteConfigurationRunai | None = None
    cluster: SavedClusterSettings | None = None
    platform: RuntimePlatform
    credits_used: int | None = None
    cpu_limit_factor: float | None = None
    """Used to assign cpu limits based on the cpu value in the resource classes in the pool.
    If the value is zero or unset then cpu limits are not set.
    """

    def get_resource_class(self, resource_class_id: int) -> ResourceClass | None:
        """Find a specific resource class in the resource pool by the resource class id."""
        for rc in self.classes:
            if rc.id == resource_class_id:
                return rc
        return None

    def get_default_resource_class(self) -> ResourceClass | None:
        """Find the default resource class in the pool."""
        for rc in self.classes:
            if rc.default:
                return rc
        return None

    def get_cluster_id(self) -> ClusterId:
        """Get the ID of the cluster the resource pool refers to."""
        if self.cluster is None:
            return DEFAULT_K8S_CLUSTER
        return self.cluster.id


@dataclass(frozen=True, eq=True, kw_only=True)
class ResourcePoolPatch:
    """Model for changes requested on a resource pool."""

    name: str | None = None
    classes: list[ResourceClassPatchWithId] | None = None
    quota: QuotaPatch | ResetType | None = None
    idle_threshold: int | None | ResetType = None
    hibernation_threshold: int | None | ResetType = None
    hibernation_warning_period: int | None | ResetType = None
    default: bool | None = None
    public: bool | None = None
    remote: RemoteConfigurationPatch | None = None
    cluster_id: ClusterId | ResetType | None = None
    platform: RuntimePlatform | None = None
    cpu_limit_factor: float | None | ResetType = None


class RemoteConfigurationKind(StrEnum):
    """Remote resource pool kinds."""

    firecrest = "firecrest"
    runai = "runai"


@dataclass(frozen=True, eq=True, kw_only=True)
class RemoteConfigurationFirecrest:
    """Model for remote configurations using the FirecREST API."""

    kind: Final[RemoteConfigurationKind] = field(init=False, default=RemoteConfigurationKind.firecrest)
    provider_id: str | None = None
    api_url: str
    system_name: str
    partition: str | None = None

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Self:
        """Convert a dict object into a RemoteConfiguration instance."""
        return cls(
            provider_id=data.get("provider_id") or None,
            api_url=data["api_url"],
            system_name=data["system_name"],
            partition=data.get("partition") or None,
        )

    def to_dict(self) -> dict[str, Any]:
        """Convert this instance of RemoteConfiguration into a dictionary."""
        res = asdict(self)
        res["kind"] = self.kind.value
        return res


@dataclass(frozen=True, eq=True, kw_only=True)
class RemoteConfigurationRunai:
    """Model for remote configurations using the Run:AI API."""

    kind: Final[RemoteConfigurationKind] = field(init=False, default=RemoteConfigurationKind.runai)
    base_url: str
    provider_id: str | None = None

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Self:
        """Convert a dict object into a RemoteConfiguration instance."""
        return cls(
            base_url=data["base_url"],
            provider_id=data.get("provider_id") or None,
        )

    def to_dict(self) -> dict[str, Any]:
        """Convert this instance of RemoteConfiguration into a dictionary."""
        res = asdict(self)
        res["kind"] = self.kind.value
        return res


@dataclass(frozen=True, eq=True, kw_only=True)
class RemoteConfigurationFirecrestPatch:
    """Model for remote configurations using the FirecREST API."""

    kind: Final[RemoteConfigurationKind] = field(init=False, default=RemoteConfigurationKind.firecrest)
    provider_id: str | None = None
    api_url: str | None = None
    system_name: str | None = None
    partition: str | None = None

    def to_dict(self) -> dict[str, Any]:
        """Convert this instance of RemoteConfigurationPatch into a dictionary."""
        res = asdict(self)
        res["kind"] = self.kind.value
        return res


@dataclass(frozen=True, eq=True, kw_only=True)
class RemoteConfigurationRunaiPatch:
    """Model for remote configurations using the Run:AI API."""

    kind: Final[RemoteConfigurationKind] = field(init=False, default=RemoteConfigurationKind.runai)
    base_url: str | None = None
    provider_id: str | None = None

    def to_dict(self) -> dict[str, Any]:
        """Convert this instance of RemoteConfigurationPatch into a dictionary."""
        res = asdict(self)
        res["kind"] = self.kind.value
        return res


RemoteConfigurationPatch = ResetType | RemoteConfigurationFirecrestPatch | RemoteConfigurationRunaiPatch


@dataclass(frozen=True, eq=True, kw_only=True)
class DeletedResourcePool:
    """A resource pool that has been deleted."""

    id: int


@dataclass(frozen=True, eq=True, kw_only=True)
class ResourcePoolMembershipChange:
    """Returned by user-management methods so the authz_change decorator knows what to sync to SpiceDB."""

    changes: list[MembershipChange]


class MemberType(StrEnum):
    """Types of members for resource pool."""

    USER = "user"
    GROUP = "group"
    PROJECT = "project"


@dataclass(frozen=True, eq=True, kw_only=True)
class ResourcePoolMemberIdentifier:
    """Identifier for a member in a resource pool.

    Identifier semantics by member_type:
      - USER    : Keycloak user id (string)
      - GROUP   : group id (ULID)
      - PROJECT : project id (ULID)
    """

    member_id: str
    member_type: MemberType
    role: str = ""

    def __post_init__(self) -> None:
        if not self.member_id or not self.member_id.strip():
            raise errors.ValidationError(message="member_id must be a non-empty string")
        match self.member_type:
            case MemberType.GROUP | MemberType.PROJECT:
                try:
                    ULID.from_str(self.member_id)
                except ValueError as e:
                    raise errors.ValidationError(
                        message=f"Member identifier {self.member_id!r} must be a valid ULID"
                    ) from e
            case MemberType.USER:
                pass
        # Apply defaults if role is empty
        object.__setattr__(
            self,
            "role",
            self.role
            or {
                MemberType.USER: "viewer",
                MemberType.GROUP: "group_viewer",
                MemberType.PROJECT: "project_viewer",
            }.get(self.member_type, "viewer"),
        )

    @classmethod
    def from_resource(cls, resource_type: ResourceType, resource_id: ULID) -> ResourcePoolMemberIdentifier:
        """Create a member identifier from an authz-backed resource reference."""
        if resource_type == ResourceType.group:
            return cls(member_id=str(resource_id), member_type=MemberType.GROUP)
        if resource_type == ResourceType.project:
            return cls(member_id=str(resource_id), member_type=MemberType.PROJECT)
        return cls(member_id=str(resource_id), member_type=MemberType.USER)


@dataclass(frozen=True, eq=True, kw_only=True)
class SshKeyPair:
    """A keypair to use wit ssh."""

    public_part: str
    private_part: str

    def public_key_fingerprint(self) -> str | None:
        """Returnt the fingerprint (sha256) of the public key."""
        return fingerprint_ssh_public_key(self.public_part)


@dataclass(frozen=True, eq=True, kw_only=True)
class UnsavedStorageFlavor:
    """Unsaved storage flavor."""

    k8s_storage_class_name: str
    display_name: str
    min_size_bytes: ByteSize
    admin_documentation: str | None
    documentation: str | None


@dataclass(frozen=True, eq=True, kw_only=True)
class StorageFlavor(UnsavedStorageFlavor):
    """Storage flavor.

    Storage flavors represent configurations for self-provisioned storage.
    """

    id: ULID
    creation_date: datetime
    updated_at: datetime

    @property
    def min_size(self) -> int:
        """Minimum size (GiB)."""
        return int(self.min_size_bytes.to_gibi())

    @property
    def etag(self) -> str:
        """Entity tag value for this storage class instance."""
        return compute_etag_from_timestamp(self.updated_at)


@dataclass(frozen=True, eq=True, kw_only=True)
class StorageFlavorPatch:
    """Model for changes requested on a storage flavor."""

    display_name: str | None
    min_size_bytes: ByteSize | None
    admin_documentation: str | None
    documentation: str | None


@dataclass(frozen=True, eq=True, kw_only=True)
class UnsavedStorageQuota:
    """Unsaved storage quota."""

    resource_pool_id: int
    storage_flavor_id: ULID
    total_size_bytes: ByteSize
    max_size_bytes: ByteSize


@dataclass(frozen=True, eq=True, kw_only=True)
class StorageQuota(UnsavedStorageQuota):
    """Storage quota.

    Storage quota represents allocated resources for self-provisioned storage.
    """

    id: ULID
    storage_flavor: StorageFlavor
    creation_date: datetime
    updated_at: datetime

    @property
    def storage_flavor_display_name(self) -> str:
        """Display name of the used storage flavor.

        Note: this method allows converting `self` to an instance of apispec.StorageQuota.
        """
        return self.storage_flavor.display_name

    @property
    def storage_flavor_min_size(self) -> int:
        """Minimum size from the used storage flavor.

        Note: this method allows converting `self` to an instance of apispec.StorageQuota.
        """
        return self.storage_flavor.min_size

    @property
    def storage_flavor_documentation(self) -> str | None:
        """Minimum size from the used storage flavor.

        Note: this method allows converting `self` to an instance of apispec.StorageQuota.
        """
        return self.storage_flavor.documentation

    @property
    def total_size(self) -> int:
        """Total size (GiB) of the quota."""
        return int(self.total_size_bytes.to_gibi())

    @property
    def max_size(self) -> int:
        """Maximum size (GiB) per storage in the quota."""
        return int(self.max_size_bytes.to_gibi())

    @property
    def etag(self) -> str:
        """Entity tag value for this storage class instance."""
        return compute_etag_from_fields(self.updated_at, self.storage_flavor.etag)


@dataclass(frozen=True, eq=True, kw_only=True)
class StorageQuotaPatch:
    """Model for changes requested on a storage quota."""

    total_size_bytes: ByteSize | None
    max_size_bytes: ByteSize | None


@dataclass(frozen=True, eq=True, kw_only=True)
class StorageQuotaResources:
    """Model for reporting resource consumption of a storage quota."""

    id: ULID
    """The ID of the storage quota."""

    allocated_size_bytes: ByteSize
    requested_size_bytes: ByteSize
    free_size_bytes: ByteSize

    @property
    def allocated_size(self) -> int:
        """Allocated size (GiB) of the quota."""
        return int(self.allocated_size_bytes.to_gibi())

    @property
    def requested_size(self) -> int:
        """Requested size (GiB) of the quota."""
        return int(self.requested_size_bytes.to_gibi())

    @property
    def free_size(self) -> int:
        """Free size (GiB) of the quota."""
        return int(self.free_size_bytes.to_gibi())
