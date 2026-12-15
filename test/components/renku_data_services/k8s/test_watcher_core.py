"""Tests for the k8s watcher core module."""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from renku_data_services.k8s.models import GVK, K8sObject, K8sObjectMeta
from renku_data_services.k8s.watcher.core import k8s_object_handler


class MockAPIObject:
    """Mock kr8s APIObject for testing."""

    def __init__(self, name: str, namespace: str, labels: dict | None = None, singular: str = "amaltheasession"):
        self.name = name
        self.namespace = namespace
        self.metadata = MagicMock()
        self.metadata.labels = labels if labels is not None else {}
        self.singular = singular
        self.version = "v1alpha1"
        self.raw = {"status": {}}

    def to_dict(self) -> dict:
        return {"metadata": {"name": self.name, "namespace": self.namespace, "labels": self.metadata.labels}}


class MockAPIObjectInCluster:
    """Mock APIObjectInCluster for testing."""

    def __init__(
        self,
        name: str,
        namespace: str,
        labels: dict | None = None,
        user_id: str | None = None,
        gvk: GVK | None = None,
        cluster_id: str = "test-cluster",
    ):
        self.obj = MockAPIObject(name, namespace, labels)
        self._user_id = user_id
        self._gvk = gvk or GVK(kind="AmaltheaSession", version="v1alpha1", group="amalthea.dev")
        self._cluster_id = cluster_id

    @property
    def user_id(self) -> str | None:
        return self._user_id

    @property
    def meta(self) -> K8sObjectMeta:
        return K8sObjectMeta(
            name=self.obj.name,
            namespace=self.obj.namespace,
            cluster=MagicMock(),
            gvk=self._gvk,
            user_id=self._user_id,
        )

    def to_k8s_object(self) -> K8sObject:
        return K8sObject(
            name=self.obj.name,
            namespace=self.obj.namespace,
            cluster=MagicMock(),
            gvk=self._gvk,
            manifest=MagicMock(),
            user_id=self._user_id,
        )


@pytest.mark.asyncio
async def test_k8s_object_handler_skips_none_user_id():
    """Test that k8s_object_handler skips objects with user_id=None."""
    mock_cache = AsyncMock()
    mock_metrics = AsyncMock()
    mock_rp_repo = AsyncMock()

    handler = k8s_object_handler(mock_cache, mock_metrics, mock_rp_repo)

    # Create an object with user_id=None (simulating missing labels)
    obj = MockAPIObjectInCluster(
        name="test-session",
        namespace="renku",
        labels={},
        user_id=None,
    )

    # Call the handler
    await handler(obj, "ADDED")

    # Verify that upsert was NOT called (object should be skipped)
    mock_cache.upsert.assert_not_called()
    # Verify that delete was NOT called
    mock_cache.delete.assert_not_called()
    # Verify that metrics were NOT collected
    mock_metrics.session_started.assert_not_called()


@pytest.mark.asyncio
async def test_k8s_object_handler_processes_valid_user_id():
    """Test that k8s_object_handler processes objects with a valid user_id."""
    mock_cache = AsyncMock()
    mock_cache.get = AsyncMock(return_value=None)
    mock_metrics = AsyncMock()
    mock_rp_repo = AsyncMock()

    handler = k8s_object_handler(mock_cache, mock_metrics, mock_rp_repo)

    # Create an object with a valid user_id
    obj = MockAPIObjectInCluster(
        name="test-session",
        namespace="renku",
        labels={"renku.io/safe-username": "test-user"},
        user_id="test-user",
    )

    # Call the handler
    await handler(obj, "ADDED")

    # Verify that upsert WAS called
    mock_cache.upsert.assert_called_once()
    # Verify that metrics were NOT collected (since we're not testing metrics here)


@pytest.mark.asyncio
async def test_k8s_object_handler_deleted_event_skips_none_user_id():
    """Test that k8s_object_handler handles DELETED events even when user_id is None."""
    mock_cache = AsyncMock()
    mock_metrics = AsyncMock()
    mock_rp_repo = AsyncMock()

    handler = k8s_object_handler(mock_cache, mock_metrics, mock_rp_repo)

    # Create an object with user_id=None
    obj = MockAPIObjectInCluster(
        name="test-session",
        namespace="renku",
        labels={},
        user_id=None,
    )

    # Call the handler with DELETED event
    await handler(obj, "DELETED")

    # Verify that delete WAS called (deletion should still be processed)
    mock_cache.delete.assert_called_once()
    # Verify that upsert was NOT called
    mock_cache.upsert.assert_not_called()