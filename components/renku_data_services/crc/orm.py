"""SQLAlchemy schemas for the CRC database."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import (
    JSON,
    BigInteger,
    CheckConstraint,
    Column,
    DateTime,
    Enum,
    Float,
    Identity,
    Integer,
    MetaData,
    String,
    Table,
    false,
    func,
    literal,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.mutable import MutableComposite
from sqlalchemy.orm import DeclarativeBase, Mapped, MappedAsDataclass, mapped_column, relationship
from sqlalchemy.schema import ForeignKey
from sqlalchemy.sql import expression
from ulid import ULID

import renku_data_services.base_models as base_models
from renku_data_services.app_config import logging
from renku_data_services.base_models.bytesize import ByteSize
from renku_data_services.connected_services import orm as cs_schemas
from renku_data_services.crc import models
from renku_data_services.crc.models import ClusterSettings, SavedClusterSettings, SessionProtocol, SshSettings
from renku_data_services.errors import errors
from renku_data_services.k8s.constants import DEFAULT_K8S_CLUSTER, ClusterId
from renku_data_services.resource_usage.model import Credit
from renku_data_services.utils.sqlalchemy import ByteSizeType, ULIDType

logger = logging.getLogger(__name__)

JSONVariant = JSON().with_variant(JSONB(), "postgresql")
metadata_obj = MetaData(schema="resource_pools")  # Has to match alembic ini section name


class BaseORM(MappedAsDataclass, DeclarativeBase):
    """Base class for all ORM classes."""

    metadata = metadata_obj


# This table indicates which users have access to which resource pools
# An entry in the table indicates that the user can access that resource pool.
resource_pools_users = Table(
    "resource_pools_users",
    BaseORM.metadata,
    Column("user_id", ForeignKey("users.id", ondelete="CASCADE"), primary_key=True, index=True),
    Column("resource_pool_id", ForeignKey("resource_pools.id", ondelete="CASCADE"), primary_key=True, index=True),
)


class UserORM(BaseORM):
    """Stores the Keycloak user ID for controlling user access to resource pools.

    Used in combination with the `resource_pool_users` table this table provides information
    about which user ID (based on Keycloak IDs) has access to which resource pools.
    In addition, this table stores the indication of whether a specific user is expressly
    prohibited from accessing the default resource pool. If a user cannot access the default
    resource pool, the no_default_access field in this table for the specific user is set to true.
    """

    __tablename__ = "users"
    keycloak_id: Mapped[str] = mapped_column(String(50), unique=True, index=True)
    no_default_access: Mapped[bool] = mapped_column(default=False, insert_default=False)
    resource_pools: Mapped[list[ResourcePoolORM]] = relationship(
        secondary=resource_pools_users,
        back_populates="users",
        default_factory=list,
        cascade="save-update, merge, delete",
    )
    id: Mapped[int] = mapped_column(Integer, Identity(always=True), primary_key=True, init=False)

    @classmethod
    def load(cls, user: base_models.User) -> UserORM:
        """Create an ORM object from a user model."""
        return cls(keycloak_id=user.keycloak_id, no_default_access=user.no_default_access)

    def dump(self) -> base_models.User:
        """Create a user model from the ORM object."""
        return base_models.User(id=self.id, keycloak_id=self.keycloak_id, no_default_access=self.no_default_access)


class ResourceFlavorORM(BaseORM):
    """A named shape that resource classes can link to instead of setting their own values."""

    __tablename__ = "resource_flavors"
    id: Mapped[ULID] = mapped_column("id", ULIDType, primary_key=True, default_factory=lambda: str(ULID()), init=False)
    name: Mapped[str] = mapped_column(String(40), unique=True, index=True)
    cpu: Mapped[float] = mapped_column()
    memory: Mapped[int] = mapped_column(BigInteger)
    max_storage: Mapped[int] = mapped_column(BigInteger)
    default_storage: Mapped[int] = mapped_column(BigInteger)
    gpu: Mapped[int] = mapped_column(BigInteger, default=0)
    description: Mapped[str | None] = mapped_column(String(500), default=None, nullable=True)

    @classmethod
    def from_unsaved_model(cls, new_flavor: models.UnsavedResourceFlavor) -> ResourceFlavorORM:
        """Create a new ORM object from an unsaved resource flavor model."""
        return cls(
            name=new_flavor.name,
            cpu=new_flavor.cpu,
            memory=new_flavor.memory,
            max_storage=new_flavor.max_storage,
            default_storage=new_flavor.default_storage,
            gpu=new_flavor.gpu,
            description=new_flavor.description,
        )

    @property
    def shape(self) -> models.ResourceShape:
        """The resource values of the flavor."""
        return models.ResourceShape(
            cpu=self.cpu,
            memory=self.memory,
            gpu=self.gpu,
            max_storage=self.max_storage,
            default_storage=self.default_storage,
        )

    def dump(self) -> models.ResourceFlavor:
        """Create a resource flavor model from the ORM object."""
        return models.ResourceFlavor(
            id=self.id,
            name=self.name,
            cpu=self.cpu,
            memory=self.memory,
            max_storage=self.max_storage,
            default_storage=self.default_storage,
            gpu=self.gpu,
            description=self.description,
        )


class ResourceClassORM(BaseORM):
    """Resource class specifies a set of resources that can be used in a session."""

    __tablename__ = "resource_classes"
    __table_args__ = (
        CheckConstraint(
            "(resource_flavor_id IS NULL AND cpu IS NOT NULL AND memory IS NOT NULL AND max_storage IS NOT NULL "
            "AND default_storage IS NOT NULL AND gpu IS NOT NULL) "
            "OR (resource_flavor_id IS NOT NULL AND cpu IS NULL AND memory IS NULL AND max_storage IS NULL "
            "AND default_storage IS NULL AND gpu IS NULL)",
            name="chk_resource_flavor_or_values",
        ),
    )
    name: Mapped[str] = mapped_column("name", String(40), index=True)
    cpu: Mapped[float | None] = mapped_column()
    memory: Mapped[int | None] = mapped_column(BigInteger)
    max_storage: Mapped[int | None] = mapped_column(BigInteger)
    default_storage: Mapped[int | None] = mapped_column(BigInteger)
    default: Mapped[bool] = mapped_column(default=False)
    gpu: Mapped[int | None] = mapped_column(BigInteger, default=None)
    quota_enforced: Mapped[bool] = mapped_column(default=False, server_default=false())
    preemptible: Mapped[bool] = mapped_column(default=False, server_default=false())
    resource_pool_id: Mapped[int | None] = mapped_column(
        ForeignKey("resource_pools.id", ondelete="CASCADE"), default=None, index=True
    )
    resource_pool: Mapped[ResourcePoolORM | None] = relationship(back_populates="classes", default=None, lazy="joined")
    resource_flavor_id: Mapped[ULID | None] = mapped_column(
        ForeignKey("resource_flavors.id", ondelete="RESTRICT"), default=None, index=True, nullable=True
    )
    resource_flavor: Mapped[ResourceFlavorORM | None] = relationship(default=None, lazy="joined")
    id: Mapped[int] = mapped_column(Integer, Identity(always=True), primary_key=True, default=None, init=False)
    remote_json: Mapped[dict[str, Any] | None] = mapped_column(
        JSONVariant, default=None, server_default=None, nullable=True
    )
    tolerations: Mapped[list[TolerationORM]] = relationship(
        back_populates="resource_class",
        default_factory=list,
        cascade="save-update, merge, delete",
        lazy="selectin",
    )
    node_affinities: Mapped[list[NodeAffinityORM]] = relationship(
        back_populates="resource_class",
        default_factory=list,
        cascade="save-update, merge, delete",
        lazy="selectin",
    )

    @classmethod
    def from_unsaved_model(
        cls, new_resource_class: models.UnsavedResourceClass, resource_pool_id: int | None
    ) -> ResourceClassORM:
        """Create a new ORM object from an unsaved resource class model."""
        node_affinities = [
            NodeAffinityORM(
                key=affinity.key,
                required_during_scheduling=affinity.required_during_scheduling,
            )
            for affinity in new_resource_class.node_affinities
        ]
        tolerations = [TolerationORM(key=toleration) for toleration in new_resource_class.tolerations]
        remote_json = new_resource_class.remote.to_dict() if new_resource_class.remote is not None else None
        return cls(
            name=new_resource_class.name,
            cpu=new_resource_class.cpu,
            memory=new_resource_class.memory,
            max_storage=new_resource_class.max_storage,
            default=new_resource_class.default,
            default_storage=new_resource_class.default_storage,
            gpu=new_resource_class.gpu,
            quota_enforced=new_resource_class.quota_enforced,
            preemptible=new_resource_class.preemptible,
            resource_pool_id=resource_pool_id,
            resource_flavor_id=new_resource_class.resource_flavor_id,
            tolerations=tolerations,
            node_affinities=node_affinities,
            remote_json=remote_json,
        )

    @property
    def shape(self) -> models.ResourceShape:
        """The resource values of the class, from its flavor when linked."""
        flavor = self.resource_flavor
        if flavor is not None:
            return flavor.shape
        if (
            self.cpu is None
            or self.memory is None
            or self.gpu is None
            or self.max_storage is None
            or self.default_storage is None
        ):
            raise errors.ProgrammingError(
                message=f"The resource class {self.id} has neither a resource flavor nor resource values."
            )
        return models.ResourceShape(
            cpu=self.cpu,
            memory=self.memory,
            gpu=self.gpu,
            max_storage=self.max_storage,
            default_storage=self.default_storage,
        )

    def dump(
        self, matching_criteria: models.ResourceClass | models.UnsavedResourceClass | None = None
    ) -> models.ResourceClass:
        """Create a resource class model from the ORM object."""
        shape = self.shape
        matching: bool | None = None
        if matching_criteria:
            matching = (
                shape.cpu >= matching_criteria.cpu
                and shape.memory >= matching_criteria.memory
                and shape.gpu >= matching_criteria.gpu
                and shape.max_storage >= matching_criteria.max_storage
            )
        remote: models.FirecrestClassRemote | None = None
        if self.remote_json is not None:
            remote = models.FirecrestClassRemote(**{k: v for k, v in self.remote_json.items() if k != "kind"})
        quota = self.resource_pool.quota if self.resource_pool else None
        return models.ResourceClass(
            id=self.id,
            name=self.name,
            cpu=shape.cpu,
            memory=shape.memory,
            max_storage=shape.max_storage,
            gpu=shape.gpu,
            default=self.default,
            default_storage=shape.default_storage,
            node_affinities=[affinity.dump() for affinity in self.node_affinities],
            tolerations=[toleration.key for toleration in self.tolerations],
            matching=matching,
            quota=quota,
            quota_enforced=self.quota_enforced,
            preemptible=self.preemptible,
            remote=remote,
            resource_flavor_id=self.resource_flavor_id,
        )


class ClusterSshSettingsORM(BaseORM):
    """SSH proxy settings for a remote cluster."""

    __tablename__ = "cluster_ssh_settings"
    __table_args__ = (
        CheckConstraint("target_port > 0 and target_port < 65535", name="cluster_ssh_settings_target_port_ck"),
        CheckConstraint(
            "btrim(public_host_key_fingerprint) <> ''", name="cluster_ssh_settings_public_host_key_fingerprint_ck"
        ),
        CheckConstraint("btrim(public_host_key) <> ''", name="cluster_ssh_settings_public_host_key_ck"),
        CheckConstraint(
            "btrim(public_auth_key_fingerprint) <> ''", name="cluster_ssh_settings_public_auth_key_fingerprint_ck"
        ),
        CheckConstraint("btrim(target_host) <> ''", name="cluster_ssh_settings_target_host_ck"),
        CheckConstraint("btrim(username) <> ''", name="cluster_ssh_settings_username_ck"),
    )

    id: Mapped[ULID] = mapped_column(ForeignKey("clusters.id", ondelete="CASCADE"), primary_key=True, init=False)
    target_host: Mapped[str] = mapped_column(String())
    """The target host to direct the ssh proxy to."""

    target_port: Mapped[int] = mapped_column(Integer)

    public_host_key: Mapped[str] = mapped_column(String())
    """The public part of the host key the remote target uses to identify itself."""

    public_host_key_fingerprint: Mapped[str] = mapped_column(String(), index=True, unique=True)

    username: Mapped[str] = mapped_column(String())

    public_auth_key_fingerprint: Mapped[str] = mapped_column(String(), index=True, unique=True)
    """The public part of the key used to authenticate to the remote proxy."""

    def dump(self) -> SshSettings:
        """Dumps the orm data into a model class."""
        return SshSettings(
            target_host=self.target_host,
            target_port=self.target_port,
            username=self.username,
            public_host_key=self.public_host_key,
            public_host_key_fingerprint=self.public_host_key_fingerprint,
            public_auth_key_fingerprint=self.public_auth_key_fingerprint,
        )

    @classmethod
    def load(cls, m: models.SshSettings) -> ClusterSshSettingsORM:
        """Loads the model data into the ORM class."""
        return ClusterSshSettingsORM(
            target_host=m.target_host,
            target_port=m.target_port,
            username=m.username,
            public_host_key=m.public_host_key,
            public_host_key_fingerprint=m.public_host_key_fingerprint,
            public_auth_key_fingerprint=m.public_auth_key_fingerprint,
        )


class ClusterORM(BaseORM):
    """Cluster definition."""

    __tablename__ = "clusters"
    __table_args__ = (
        CheckConstraint(
            # The tls secret and default tls can be either: ignored if http, OR
            # with https one of them can be set,
            # but we cannot have both the secret set and the default tls flag set to true.
            "(session_protocol='https' AND (session_tls_secret_name IS NOT NULL <> session_ingress_use_default_cluster_tls_cert)) "  # noqa: E501
            "OR session_protocol='http'",
            name="protocol_tls_secrets",
        ),
    )
    id: Mapped[ULID] = mapped_column("id", ULIDType, primary_key=True, default_factory=lambda: str(ULID()), init=False)
    name: Mapped[str] = mapped_column(String(40), unique=True, index=True)
    config_name: Mapped[str] = mapped_column(String(40), unique=True, index=True)
    session_protocol: Mapped[str] = mapped_column(String(10))
    session_host: Mapped[str] = mapped_column(String(256))
    session_port: Mapped[int] = mapped_column(Integer)
    session_path: Mapped[str] = mapped_column(String())
    session_ingress_class_name: Mapped[str | None] = mapped_column(String())
    session_ingress_annotations: Mapped[dict[str, str]] = mapped_column(JSONVariant)
    session_storage_class: Mapped[str | None] = mapped_column(String(256))
    session_tls_secret_name: Mapped[str | None] = mapped_column(String(256), default=None, nullable=True)
    # NOTE: The service account name is expected to point to a service account that already exists
    # in the cluster in the namespace where the sessions will be launched.
    service_account_name: Mapped[str | None] = mapped_column(String(256), default=None, nullable=True)
    session_ingress_use_default_cluster_tls_cert: Mapped[bool] = mapped_column(
        default=False, server_default=expression.false()
    )
    ssh_settings: Mapped[ClusterSshSettingsORM | None] = relationship(
        lazy="joined", cascade="all, delete-orphan", passive_deletes=True, default=None
    )

    def dump(self) -> SavedClusterSettings:
        """Create a cluster model from the ORM object."""
        return SavedClusterSettings(
            name=self.name,
            config_name=self.config_name,
            session_protocol=SessionProtocol(self.session_protocol),
            session_host=self.session_host,
            session_port=self.session_port,
            session_path=self.session_path,
            session_ingress_class_name=self.session_ingress_class_name,
            session_ingress_annotations=self.session_ingress_annotations,
            session_tls_secret_name=self.session_tls_secret_name,
            session_storage_class=self.session_storage_class,
            service_account_name=self.service_account_name,
            id=ClusterId(self.id),
            session_ingress_use_default_cluster_tls_cert=self.session_ingress_use_default_cluster_tls_cert,
            ssh_settings=self.ssh_settings.dump() if self.ssh_settings else None,
        )

    @classmethod
    def load(cls, cluster: ClusterSettings) -> ClusterORM:
        """Create an ORM object from the cluster model."""
        if cluster.session_ingress_use_default_cluster_tls_cert and cluster.session_tls_secret_name:
            raise errors.ValidationError(
                message="Specifying both a tls secret and using the default cluster tls cert is not allowed. "
                "The two configurations are mutually exclusive, if you want to use the default cluster tls cert, "
                "do not specify a tls secret name or vice versa."
            )
        return ClusterORM(
            name=cluster.name,
            config_name=cluster.config_name,
            service_account_name=cluster.service_account_name,
            session_protocol=cluster.session_protocol.value,
            session_host=cluster.session_host,
            session_port=cluster.session_port,
            session_path=cluster.session_path,
            session_ingress_class_name=cluster.session_ingress_class_name,
            session_ingress_annotations=cluster.session_ingress_annotations,
            session_tls_secret_name=cluster.session_tls_secret_name,
            session_storage_class=cluster.session_storage_class,
            session_ingress_use_default_cluster_tls_cert=cluster.session_ingress_use_default_cluster_tls_cert,
            ssh_settings=ClusterSshSettingsORM.load(cluster.ssh_settings) if cluster.ssh_settings else None,
        )


@dataclass
class ResourcePoolStorageConfigORM(MutableComposite):
    """Storage configuration for a resource pool.

    This is a composite column, see: https://docs.sqlalchemy.org/en/21/orm/composites.html
    """

    storage_class_id: str
    """ID of the storage class."""

    total_size: ByteSize
    """Total allocatable storage."""

    max_size: ByteSize
    """Maximum size for each storage."""

    def __setattr__(self, key: str, value: Any) -> None:
        object.__setattr__(self, key, value)
        self.changed()


class ResourcePoolORM(BaseORM):
    """Resource pool specifies a set of resource classes, users that can access them and a quota."""

    __tablename__ = "resource_pools"
    __table_args__ = (
        CheckConstraint(
            "cpu_limit_factor IS NULL OR cpu_limit_factor >= 1.0",
            name="chk_cpu_limit_factor_gte_1",
        ),
    )
    name: Mapped[str] = mapped_column(String(40), index=True)
    quota: Mapped[str | None] = mapped_column(String(63), index=True, default=None)
    users: Mapped[list[UserORM]] = relationship(
        secondary=resource_pools_users,
        back_populates="resource_pools",
        default_factory=list,
        repr=False,
    )
    classes: Mapped[list[ResourceClassORM]] = relationship(
        back_populates="resource_pool",
        default_factory=list,
        cascade="save-update, merge, delete",
        lazy="selectin",
        # NOTE: ResourcePoolORM.dump sorts by size, using the values resolved from the resource
        # flavor, which this column order cannot see.
        order_by="[ResourceClassORM.id]",
    )

    idle_threshold: Mapped[int | None] = mapped_column(default=None)
    """How long (in seconds) the session is idle for before it is hibernated."""

    hibernation_threshold: Mapped[int | None] = mapped_column(default=None)
    """How long (in seconds) the session is hibernated for before it is fully removed."""

    hibernation_warning_period: Mapped[int | None] = mapped_column(default=None)
    """How long (in seconds) before the session is hibernated for idleness we warn the user about it."""

    default: Mapped[bool] = mapped_column(default=False, index=True)
    public: Mapped[bool] = mapped_column(default=False, index=True)
    remote_provider_id: Mapped[str | None] = mapped_column(
        ForeignKey(cs_schemas.OAuth2ClientORM.id, ondelete="RESTRICT", name="resource_pools_remote_provider_id_fk"),
        default=None,
        server_default=None,
        nullable=True,
        index=True,
    )
    remote_json: Mapped[dict[str, Any] | None] = mapped_column(
        JSONVariant, default=None, server_default=None, nullable=True
    )
    id: Mapped[int] = mapped_column("id", Integer, Identity(always=True), primary_key=True, default=None, init=False)
    cluster_id: Mapped[ULID | None] = mapped_column(
        ForeignKey(ClusterORM.id, ondelete="SET NULL"), default=None, index=True
    )
    cluster: Mapped[ClusterORM | None] = relationship(viewonly=True, default=None, lazy="selectin", init=False)

    # NOTE: we reuse the "build_platform" enum type here
    platform: Mapped[models.RuntimePlatform] = mapped_column(
        Enum(models.RuntimePlatform, name="build_platform"), default=None, server_default=literal("linux_amd64")
    )

    cpu_limit_factor: Mapped[float | None] = mapped_column("cpu_limit_factor", Float, default=None, nullable=True)
    """Used to assign cpu limits based on the cpu value in the resource classes in the pool.
    If the value is zero or unset then cpu limits are not set.
    """

    @classmethod
    def from_unsaved_model(
        cls,
        new_resource_pool: models.UnsavedResourcePool,
        quota: models.Quota | None,
        cluster: models.SavedClusterSettings | None,
    ) -> ResourcePoolORM:
        """Create a new ORM object from an unsaved resource pool model."""
        classes = [
            ResourceClassORM.from_unsaved_model(new_resource_class=rc, resource_pool_id=None)
            for rc in new_resource_pool.classes
        ]
        remote_provider_id = None
        remote_json = None
        if new_resource_pool.remote:
            remote_provider_id = new_resource_pool.remote.provider_id
            remote_json = new_resource_pool.remote.to_dict()
            del remote_json["provider_id"]
        return cls(
            name=new_resource_pool.name,
            quota=quota.id if quota else None,
            classes=classes,
            idle_threshold=new_resource_pool.idle_threshold,
            hibernation_threshold=new_resource_pool.hibernation_threshold,
            hibernation_warning_period=new_resource_pool.hibernation_warning_period,
            public=new_resource_pool.public,
            default=new_resource_pool.default,
            remote_provider_id=remote_provider_id,
            remote_json=remote_json,
            cluster_id=cluster.id if cluster else None,
            platform=new_resource_pool.platform,
            cpu_limit_factor=new_resource_pool.cpu_limit_factor,
        )

    def dump(
        self,
        quota: models.Quota | None,
        class_match_criteria: models.ResourceClass | models.UnsavedResourceClass | None = None,
        credits_used: Credit | None = None,
    ) -> models.ResourcePool:
        """Create a resource pool model from the ORM object and a quota."""
        classes: list[ResourceClassORM] = self.classes
        if quota is not None and quota.id != self.quota:
            raise errors.BaseError(
                message="Unexpected error when dumping a resource pool ORM.",
                detail=f"The quota name in the database {self.quota} and Kubernetes {quota.id} do not match.",
            )
        if (quota is None and self.quota is not None) or (quota is not None and self.quota is None):
            logger.error(
                f"Unexpected error when dumping resource pool ORM with ID {self.id}. "
                f"The quota in the database {self.quota} and Kubernetes {quota} do not match. "
                f"Using the quota {quota} in the response."
            )
        cluster = None if self.cluster is None else self.cluster.dump()
        remote = self._dump_remote()
        dumped_classes = sorted(
            (resource_class.dump(matching_criteria=class_match_criteria) for resource_class in classes),
            key=lambda c: (c.gpu, c.cpu, c.memory, c.max_storage, c.name, c.id),
        )

        return models.ResourcePool(
            id=self.id,
            name=self.name,
            quota=quota,
            classes=dumped_classes,
            idle_threshold=self.idle_threshold,
            hibernation_threshold=self.hibernation_threshold,
            hibernation_warning_period=self.hibernation_warning_period,
            public=self.public,
            default=self.default,
            remote=remote,
            cluster=cluster,
            platform=self.platform,
            credits_used=credits_used.value if credits_used else None,
            cpu_limit_factor=self.cpu_limit_factor,
        )

    def _dump_remote(self) -> models.RemoteConfigurationFirecrest | models.RemoteConfigurationRunai | None:
        """Create a remote_configuration model from the corresponding column of the ORM object."""
        if self.remote_json is None:
            return None
        if self.remote_json.get("kind") == models.RemoteConfigurationKind.runai.value:
            return models.RemoteConfigurationRunai.from_dict(
                {**self.remote_json, "provider_id": self.remote_provider_id}
            )
        return models.RemoteConfigurationFirecrest.from_dict(
            {**self.remote_json, "provider_id": self.remote_provider_id}
        )

    def get_cluster_id(self) -> ClusterId:
        """Get the ID of the cluster the resource pool refers to."""
        if self.cluster_id is None:
            return DEFAULT_K8S_CLUSTER
        return ClusterId(self.cluster_id)


class TolerationORM(BaseORM):
    """The key for a K8s toleration used to schedule loads on tainted nodes."""

    __tablename__ = "tolerations"
    key: Mapped[str] = mapped_column(String(63), index=True)
    resource_class: Mapped[ResourceClassORM | None] = relationship(
        back_populates="tolerations", default=None, lazy="selectin"
    )
    resource_class_id: Mapped[int | None] = mapped_column(ForeignKey("resource_classes.id"), default=None, index=True)
    id: Mapped[int] = mapped_column("id", Integer, Identity(always=True), primary_key=True, default=None, init=False)


class NodeAffinityORM(BaseORM):
    """The key for a K8s node label used to schedule loads specific nodes."""

    __tablename__ = "node_affinities"
    key: Mapped[str] = mapped_column(String(63), index=True)
    resource_class: Mapped[ResourceClassORM | None] = relationship(
        back_populates="node_affinities", default=None, lazy="selectin"
    )
    resource_class_id: Mapped[int | None] = mapped_column(ForeignKey("resource_classes.id"), default=None, index=True)
    required_during_scheduling: Mapped[bool] = mapped_column(default=False)
    id: Mapped[int] = mapped_column("id", Integer, Identity(always=True), primary_key=True, default=None, init=False)

    def dump(self) -> models.NodeAffinity:
        """Create a node affinity model from the ORM object."""
        return models.NodeAffinity(
            key=self.key,
            required_during_scheduling=self.required_during_scheduling,
        )


class StorageFlavorORM(BaseORM):
    """A storage flavor."""

    __tablename__ = "storage_flavors"

    id: Mapped[ULID] = mapped_column(
        "id", ULIDType, primary_key=True, server_default=text("generate_ulid()"), init=False
    )
    """ID of the storage flavor."""

    k8s_storage_class_name: Mapped[str] = mapped_column("k8s_storage_class_name")
    """The storage class name in Kubernetes."""

    display_name: Mapped[str] = mapped_column("display_name")
    """The display name of the storage flavor."""

    min_size: Mapped[ByteSize] = mapped_column("min_size", ByteSizeType())
    """The minimum size of PVCs created with the storage class."""

    admin_documentation: Mapped[str | None] = mapped_column("admin_documentation", nullable=True)
    """Documentation for admin users."""

    documentation: Mapped[str | None] = mapped_column("documentation", nullable=True)
    """Documentation for regular users."""

    creation_date: Mapped[datetime] = mapped_column(
        "creation_date", DateTime(timezone=True), default=None, server_default=func.now(), nullable=False
    )
    """Creation timestamp of the storage flavor."""

    updated_at: Mapped[datetime] = mapped_column(
        "updated_at",
        DateTime(timezone=True),
        default=None,
        server_default=func.now(),
        onupdate=func.now(),
        nullable=False,
    )
    """Update timestamp of the storage flavor."""

    def dump(self) -> models.StorageFlavor:
        """Create a storage class model from the StorageClassORM."""
        return models.StorageFlavor(
            id=self.id,
            k8s_storage_class_name=self.k8s_storage_class_name,
            display_name=self.display_name,
            min_size_bytes=self.min_size,
            admin_documentation=self.admin_documentation,
            documentation=self.documentation,
            creation_date=self.creation_date,
            updated_at=self.updated_at,
        )


class StorageQuotaORM(BaseORM):
    """A storage quota."""

    __tablename__ = "storage_quotas"

    id: Mapped[ULID] = mapped_column(
        "id", ULIDType, primary_key=True, server_default=text("generate_ulid()"), init=False
    )
    """ID of the storage quota."""

    resource_pool_id: Mapped[int] = mapped_column(ForeignKey(ResourcePoolORM.id, ondelete="CASCADE"), index=True)
    """ID of the parent resource pool."""

    resource_pool: Mapped[ResourcePoolORM] = relationship(init=False, lazy="select")

    storage_flavor_id: Mapped[ULID] = mapped_column(ForeignKey(StorageFlavorORM.id, ondelete="RESTRICT"), index=True)
    """ID of the storage flavor used for this storage quota."""

    storage_flavor: Mapped[StorageFlavorORM] = relationship(init=False, lazy="selectin")

    total_size: Mapped[ByteSize] = mapped_column("total_size", ByteSizeType())
    """The total size of storage allocatable in the storage quota."""

    max_size: Mapped[ByteSize] = mapped_column("max_size", ByteSizeType())
    """The maximum size for each storage allocated in the quota."""

    creation_date: Mapped[datetime] = mapped_column(
        "creation_date", DateTime(timezone=True), default=None, server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        "updated_at",
        DateTime(timezone=True),
        default=None,
        server_default=func.now(),
        onupdate=func.now(),
        nullable=False,
    )

    def dump(self) -> models.StorageQuota:
        """Create a storage quota model from the StorageClassORM."""
        return models.StorageQuota(
            id=self.id,
            resource_pool_id=self.resource_pool_id,
            storage_flavor_id=self.storage_flavor_id,
            storage_flavor=self.storage_flavor.dump(),
            total_size_bytes=self.total_size,
            max_size_bytes=self.max_size,
            creation_date=self.creation_date,
            updated_at=self.updated_at,
        )
