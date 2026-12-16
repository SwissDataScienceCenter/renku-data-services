import json
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

import pytest
from sanic_testing.testing import SanicASGITestClient
from ulid import ULID

from renku_data_services.data_api.dependencies import DependencyManager
from renku_data_services.resource_usage.db import ResourceRequestsRepo
from renku_data_services.resource_usage.model import Credit, ResourceClassCost, ResourcePoolLimits
from renku_data_services.users.models import UserInfo
from test.bases.renku_data_services.data_api.utils import create_dummy_oauth_client, create_rp
from test.components.renku_data_services.resource_usage.helper import make_resources_request
from test.utils import KindCluster


async def _create_oauth_provider_and_pool(
    sanic_client: SanicASGITestClient,
    admin_headers: dict[str, str],
    *,
    pool_name: str,
    class_remote: dict | None = None,
    remote: dict | None = None,
) -> tuple[dict[str, Any], dict[str, str]]:
    """Create an OAuth provider and a resource pool with one class."""
    provider_payload = {
        "id": "some-provider",
        "kind": "gitlab",
        "client_id": "some-client-id",
        "display_name": "my oauth2 application",
        "scope": "api",
        "url": "https://example.org",
    }
    _, res = await sanic_client.post("/api/data/oauth2/providers", headers=admin_headers, json=provider_payload)
    assert res.status_code == 201, res.text

    payload: dict[str, Any] = {
        "name": pool_name,
        "default": False,
        "public": False,
        "classes": [
            {
                "cpu": 2,
                "memory": 10,
                "gpu": 0,
                "name": f"{pool_name}-class",
                "max_storage": 100,
                "default_storage": 1,
                "default": True,
            }
        ],
    }
    if class_remote:
        payload["classes"][0]["remote"] = class_remote
    if remote:
        payload["remote"] = remote

    _, res = await create_rp(payload, sanic_client)
    assert res.status_code == 201, res.text
    return res.json, provider_payload


resource_pool_payload = [
    (
        {
            "name": "test-name",
            "classes": [
                {
                    "cpu": 1.0,
                    "memory": 10,
                    "gpu": 0,
                    "name": "test-class-name",
                    "max_storage": 100,
                    "default_storage": 1,
                    "default": True,
                    "node_affinities": [],
                    "tolerations": [],
                    "quota_enforced": False,
                }
            ],
            "quota": {"cpu": 100, "memory": 100, "gpu": 0},
            "default": False,
            "public": True,
            "idle_threshold": 86400,
            "hibernation_threshold": 99999,
            "hibernation_warning_period": 888,
            "cluster_id": "change_me",
        },
        201,
    ),
    (
        {
            "name": "test-name",
            "classes": [
                {
                    "cpu": 1.0,
                    "memory": 10,
                    "gpu": 0,
                    "name": "test-class-name",
                    "max_storage": 100,
                    "default_storage": 1,
                    "default": True,
                }
            ],
            "quota": "something",
            "default": False,
            "public": True,
        },
        422,
    ),
]


@pytest.mark.parametrize(
    "payload,expected_status_code",
    resource_pool_payload,
)
@pytest.mark.asyncio
@pytest.mark.xdist_group("sessions")  # Needs to run on the same worker as the rest of the sessions tests
async def test_resource_pool_creation(
    sanic_client: SanicASGITestClient,
    payload: dict[str, Any],
    expected_status_code: int,
    cluster: KindCluster,
) -> None:
    payload = deepcopy(payload)
    payload.pop("cluster_id", None)

    _, res = await create_rp(payload, sanic_client)
    assert res.status_code == expected_status_code, res.text


@pytest.mark.parametrize(
    "payload,expected_status_code",
    resource_pool_payload,
)
@pytest.mark.asyncio
@pytest.mark.xdist_group("sessions")  # Needs to run on the same worker as the rest of the sessions tests
async def test_resource_pool_creation_with_cluster_ids(
    sanic_client: SanicASGITestClient,
    payload: dict[str, Any],
    expected_status_code: int,
    cluster: KindCluster,
    kubeconfig_path: Path,
    monkeypatch,
    admin_headers,
) -> None:
    payload = deepcopy(payload)
    monkeypatch.setenv("ALWAYS_READ_CLUSTERS", "true")
    if "cluster_id" in payload:
        _, res = await sanic_client.post(
            "/api/data/clusters",
            json={
                "name": "test-name",
                "config_name": kubeconfig_path.name,
                "session_protocol": "http",
                "session_host": "localhost",
                "session_port": 8080,
                "session_path": "/renku-sessions",
                "session_ingress_annotations": {},
                "session_tls_secret_name": "a-domain-name-tls",
            },
            headers=admin_headers,
        )
        assert res.status_code == 201, res.text
        payload["cluster_id"] = res.json["id"]

    _, res = await create_rp(payload, sanic_client)
    assert res.status_code == expected_status_code, res.text

    if "cluster_id" in payload:
        assert "cluster" in res.json
        assert "id" in res.json["cluster"]
        assert res.json["cluster"]["id"] == payload["cluster_id"]

        rp_id = res.json["id"]
        _, res = await sanic_client.get("/api/data/resource_pools", headers=admin_headers)
        assert res.status_code == 200, res.text
        rp = next(rp for rp in res.json if rp["id"] == rp_id)
        assert rp.get("cluster_id") == payload["cluster_id"]


@pytest.mark.parametrize(
    "payload,expected_status_code",
    resource_pool_payload,
)
@pytest.mark.asyncio
@pytest.mark.xdist_group("sessions")  # Needs to run on the same worker as the rest of the sessions tests
async def test_resource_pool_creation_with_remote_firecrest(
    sanic_client: SanicASGITestClient,
    admin_headers: dict[str, str],
    payload: dict[str, Any],
    expected_status_code: int,
    cluster: KindCluster,
) -> None:
    # Create a provider
    provider_payload = {
        "id": "some-provider",
        "kind": "gitlab",
        "client_id": "some-client-id",
        "display_name": "my oauth2 application",
        "scope": "api",
        "url": "https://example.org",
    }
    _, res = await sanic_client.post("/api/data/oauth2/providers", headers=admin_headers, json=provider_payload)
    assert res.status_code == 201, res.text

    payload = deepcopy(payload)
    payload.pop("cluster_id", None)
    payload["default"] = False
    payload["public"] = False
    payload["remote"] = {
        "kind": "firecrest",
        "provider_id": provider_payload["id"],
        "api_url": "https://example.org",
        "system_name": "my-system",
    }
    for cls in payload["classes"]:
        cls["cpu"] = int(cls["cpu"])

    _, res = await create_rp(payload, sanic_client)
    assert res.status_code == expected_status_code, res.text

    if 200 <= res.status_code < 400:
        assert res.json is not None
        rp = res.json
        assert rp.get("remote") == {
            "kind": "firecrest",
            "provider_id": provider_payload["id"],
            "api_url": "https://example.org",
            "system_name": "my-system",
        }


@pytest.mark.asyncio
@pytest.mark.xdist_group("sessions")
async def test_put_resource_class_without_kind_keeps_firecrest_kind(
    sanic_client: SanicASGITestClient,
    admin_headers: dict[str, str],
) -> None:
    """PUT of a FirecREST class without kind should keep the FirecREST kind."""
    rp, _ = await _create_oauth_provider_and_pool(
        sanic_client,
        admin_headers,
        pool_name="firecrest-pool",
        remote={
            "kind": "firecrest",
            "provider_id": "some-provider",
            "api_url": "https://example.org",
            "system_name": "my-system",
        },
    )
    rc = rp["classes"][0]

    body = {
        "name": "updated-class",
        "default": True,
        "cpu": 2,
        "memory": 10,
        "gpu": 0,
        "max_storage": 100,
        "default_storage": 1,
    }
    _, res = await sanic_client.put(
        f"/api/data/resource_pools/{rp['id']}/classes/{rc['id']}",
        headers=admin_headers,
        json=body,
    )
    assert res.status_code == 200, res.text


@pytest.mark.asyncio
@pytest.mark.xdist_group("sessions")
async def test_put_resource_class_on_firecrest_pool_preserves_remote(
    sanic_client: SanicASGITestClient,
    admin_headers: dict[str, str],
) -> None:
    """Standalone PUT on a FirecREST class preserves remote_json."""
    rp, _ = await _create_oauth_provider_and_pool(
        sanic_client,
        admin_headers,
        pool_name="fc-pool",
        class_remote={"system_name": "eiger"},
        remote={
            "kind": "firecrest",
            "provider_id": "some-provider",
            "api_url": "https://firecrest.example.com",
            "system_name": "eiger",
        },
    )
    pool_id = rp["id"]
    class_id = rp["classes"][0]["id"]

    _, response = await sanic_client.put(
        f"/api/data/resource_pools/{pool_id}/classes/{class_id}",
        headers=admin_headers,
        json={
            "name": "fc-class-renamed",
            "cpu": 4,
            "memory": 16,
            "gpu": 0,
            "max_storage": 100,
            "default_storage": 1,
            "default": True,
        },
    )
    assert response.status_code == 200, response.text
    assert response.json["name"] == "fc-class-renamed"
    assert response.json.get("remote") is not None
    assert response.json["remote"]["system_name"] == "eiger"


@pytest.mark.asyncio
@pytest.mark.xdist_group("sessions")
async def test_post_resource_class_on_firecrest_pool_preserves_remote(
    sanic_client: SanicASGITestClient,
    admin_headers: dict[str, str],
) -> None:
    """POSTing a FirecREST class with a remote block stores the remote config."""
    rp, _ = await _create_oauth_provider_and_pool(
        sanic_client,
        admin_headers,
        pool_name="fc-pool-post",
        remote={
            "kind": "firecrest",
            "provider_id": "some-provider",
            "api_url": "https://firecrest.example.com",
            "system_name": "eiger",
        },
    )
    pool_id = rp["id"]

    _, response = await sanic_client.post(
        f"/api/data/resource_pools/{pool_id}/classes",
        headers=admin_headers,
        json={
            "name": "fc-posted-class",
            "cpu": 2,
            "memory": 8,
            "gpu": 0,
            "max_storage": 100,
            "default_storage": 1,
            "default": False,
            "quota_enforced": False,
            "remote": {"forward_resource_values": True},
        },
    )
    assert response.status_code == 201, response.text
    assert "id" in response.json
    assert response.json["remote"]["forward_resource_values"] is True


@pytest.mark.asyncio
@pytest.mark.xdist_group("sessions")
async def test_patch_pool_to_firecrest_converts_local_classes(
    sanic_client: SanicASGITestClient,
    admin_headers: dict[str, str],
) -> None:
    """Patching a local pool to FirecREST converts the class kinds."""
    rp, provider_payload = await _create_oauth_provider_and_pool(
        sanic_client,
        admin_headers,
        pool_name="local-pool",
    )
    rc = rp["classes"][0]

    patch = {
        "remote": {
            "kind": "firecrest",
            "provider_id": provider_payload["id"],
            "api_url": "https://example.org",
            "system_name": "my-system",
        },
        "classes": [{"id": rc["id"], "cpu": 2}],
    }
    _, res = await sanic_client.patch(f"/api/data/resource_pools/{rp['id']}", headers=admin_headers, json=patch)
    assert res.status_code == 200, res.text


@pytest.mark.asyncio
@pytest.mark.xdist_group("sessions")
async def test_patch_pool_from_firecrest_rejects_when_class_has_remote(
    sanic_client: SanicASGITestClient,
    admin_headers: dict[str, str],
) -> None:
    """Converting a FirecREST pool to local is rejected if a class has remote data."""
    rp, _ = await _create_oauth_provider_and_pool(
        sanic_client,
        admin_headers,
        pool_name="firecrest-pool",
        class_remote={"system_name": "eiger"},
        remote={
            "kind": "firecrest",
            "provider_id": "some-provider",
            "api_url": "https://example.org",
            "system_name": "my-system",
        },
    )

    patch = {"remote": {}, "classes": [{"id": rp["classes"][0]["id"], "cpu": 2}]}
    _, res = await sanic_client.patch(f"/api/data/resource_pools/{rp['id']}", headers=admin_headers, json=patch)
    assert res.status_code == 422, res.text


@pytest.mark.asyncio
@pytest.mark.xdist_group("sessions")
async def test_patch_pool_from_firecrest_clears_kind_when_class_has_no_remote(
    sanic_client: SanicASGITestClient,
    admin_headers: dict[str, str],
) -> None:
    """Converting a FirecREST pool to local clears class kind when no remote data is stored."""
    rp, _ = await _create_oauth_provider_and_pool(
        sanic_client,
        admin_headers,
        pool_name="firecrest-pool",
        remote={
            "kind": "firecrest",
            "provider_id": "some-provider",
            "api_url": "https://example.org",
            "system_name": "my-system",
        },
    )

    patch = {"remote": {}, "classes": [{"id": rp["classes"][0]["id"], "cpu": 2}]}
    _, res = await sanic_client.patch(f"/api/data/resource_pools/{rp['id']}", headers=admin_headers, json=patch)
    assert res.status_code == 200, res.text


@pytest.mark.asyncio
@pytest.mark.xdist_group("sessions")
async def test_patch_pool_from_firecrest_clears_stale_class_remote_json(
    sanic_client: SanicASGITestClient,
    admin_headers: dict[str, str],
) -> None:
    """PATCHing a FirecREST pool to local clears remote_json on classes not in the update (Finding 3)."""
    rp, _ = await _create_oauth_provider_and_pool(
        sanic_client,
        admin_headers,
        pool_name="firecrest-pool-stale",
        class_remote={"system_name": "eiger"},
        remote={
            "kind": "firecrest",
            "provider_id": "some-provider",
            "api_url": "https://example.org",
            "system_name": "my-system",
        },
    )
    pool_id = rp["id"]
    class_id = rp["classes"][0]["id"]

    # PATCH the pool to local (reset remote) WITHOUT including the class in the update
    patch = {"remote": {}}
    _, response = await sanic_client.patch(
        f"/api/data/resource_pools/{pool_id}",
        headers=admin_headers,
        json=patch,
    )
    assert response.status_code == 200, response.text

    # Verify the class's remote_json is cleared (stale data must not persist)
    _, response = await sanic_client.get(
        f"/api/data/resource_pools/{pool_id}/classes/{class_id}",
        headers=admin_headers,
    )
    assert response.status_code == 200, response.text
    assert response.json.get("remote") is None


@pytest.mark.parametrize(
    "payload,expected_status_code",
    resource_pool_payload,
)
@pytest.mark.asyncio
@pytest.mark.xdist_group("sessions")  # Needs to run on the same worker as the rest of the sessions tests
async def test_resource_pool_creation_with_remote_runai(
    sanic_client: SanicASGITestClient,
    admin_headers: dict[str, str],
    payload: dict[str, Any],
    expected_status_code: int,
    cluster: KindCluster,
) -> None:
    # Create a provider
    provider_payload = {
        "id": "some-provider",
        "kind": "gitlab",
        "client_id": "some-client-id",
        "display_name": "my oauth2 application",
        "scope": "api",
        "url": "https://example.org",
    }
    _, res = await sanic_client.post("/api/data/oauth2/providers", headers=admin_headers, json=provider_payload)
    assert res.status_code == 201, res.text

    payload = deepcopy(payload)
    if "cluster_id" in payload:
        payload["cluster_id"] = None
    payload["default"] = False
    payload["public"] = False
    payload["remote"] = {
        "kind": "runai",
        "provider_id": provider_payload["id"],
        "base_url": "https://example.org",
    }

    _, res = await create_rp(payload, sanic_client)
    assert res.status_code == expected_status_code, res.text

    if 200 <= res.status_code < 400:
        assert res.json is not None
        rp = res.json
        assert rp.get("remote") == {
            "kind": "runai",
            "provider_id": provider_payload["id"],
            "base_url": "https://example.org",
        }


@pytest.mark.parametrize(
    "payload,expected_status_code",
    resource_pool_payload,
)
@pytest.mark.asyncio
@pytest.mark.xdist_group("sessions")  # Needs to run on the same worker as the rest of the sessions tests
async def test_resource_pool_creation_with_platform(
    sanic_client: SanicASGITestClient,
    admin_headers: dict[str, str],
    payload: dict[str, Any],
    expected_status_code: int,
    cluster: KindCluster,
) -> None:
    payload = deepcopy(payload)
    payload.pop("cluster_id", None)
    payload["default"] = False
    payload["public"] = False
    payload["platform"] = "linux/arm64"

    _, res = await create_rp(payload, sanic_client)
    assert res.status_code == expected_status_code, res.text

    if 200 <= res.status_code < 400:
        assert res.json is not None
        rp = res.json
        assert rp.get("platform") == "linux/arm64"


@pytest.mark.asyncio
@pytest.mark.xdist_group("sessions")  # Needs to run on the same worker as the rest of the sessions tests
async def test_resource_pool_quotas(
    sanic_client: SanicASGITestClient,
    valid_resource_pool_payload: dict[str, Any],
    cluster: KindCluster,
) -> None:
    _, res = await create_rp(valid_resource_pool_payload, sanic_client)
    assert res.status_code == 201

    assert res.json.get("idle_threshold") == 86400
    assert res.json.get("hibernation_threshold") == 99999
    assert res.json.get("hibernation_warning_period") == 888


@pytest.mark.parametrize(
    "thresholds,expected_status_code",
    [
        ({"idle_threshold": 600, "hibernation_warning_period": 300}, 201),
        ({"idle_threshold": 600, "hibernation_warning_period": 600}, 422),
        ({"idle_threshold": 600, "hibernation_warning_period": 900}, 422),
        # The hibernation threshold (time until deletion) does not limit the warning period
        ({"idle_threshold": 3600, "hibernation_threshold": 300, "hibernation_warning_period": 900}, 201),
        # A warning period requires an idle threshold
        ({"idle_threshold": 0, "hibernation_warning_period": 500}, 422),
        ({"idle_threshold": 0, "hibernation_warning_period": 0}, 201),
    ],
)
@pytest.mark.asyncio
async def test_resource_pool_creation_hibernation_warning_period(
    sanic_client: SanicASGITestClient,
    valid_resource_pool_payload: dict[str, Any],
    thresholds: dict[str, int],
    expected_status_code: int,
) -> None:
    # NOTE: Without a quota no k8s objects are created, so the test does not need a cluster
    payload = deepcopy(valid_resource_pool_payload)
    payload.pop("quota", None)
    payload.pop("hibernation_threshold", None)
    payload.update(thresholds)

    _, res = await create_rp(payload, sanic_client)
    assert res.status_code == expected_status_code, res.text


@pytest.mark.parametrize(
    "patch,expected_status_code,expected_idle_threshold,expected_warning_period",
    [
        # The stored pool has idle_threshold=86400 and hibernation_warning_period=888
        ({"hibernation_warning_period": 1000}, 200, 86400, 1000),
        ({"hibernation_warning_period": 86400}, 422, 86400, 888),
        ({"idle_threshold": 600}, 422, 86400, 888),
        ({"idle_threshold": 888}, 422, 86400, 888),
        ({"idle_threshold": 600, "hibernation_warning_period": 300}, 200, 600, 300),
        ({"idle_threshold": 0}, 200, None, None),
        ({"idle_threshold": 0, "hibernation_warning_period": 500}, 422, 86400, 888),
        # The hibernation threshold is when the session shuts down after hibernated,
        # so when this is changed the hibernation warning period and idle threshold are unaffected.
        ({"hibernation_threshold": 300}, 200, 86400, 888),
    ],
)
@pytest.mark.asyncio
async def test_patch_resource_pool_hibernation_warning_period(
    sanic_client: SanicASGITestClient,
    admin_headers: dict[str, str],
    valid_resource_pool_payload: dict[str, Any],
    patch: dict[str, int],
    expected_status_code: int,
    expected_idle_threshold: int | None,
    expected_warning_period: int | None,
) -> None:
    # NOTE: Without a quota no k8s objects are created, so the test does not need a cluster
    del valid_resource_pool_payload["quota"]
    _, res = await create_rp(valid_resource_pool_payload, sanic_client)
    assert res.status_code == 201, res.text
    rp = res.json
    assert rp["idle_threshold"] == 86400
    assert rp["hibernation_warning_period"] == 888

    _, res = await sanic_client.patch(f"/api/data/resource_pools/{rp['id']}", headers=admin_headers, json=patch)
    assert res.status_code == expected_status_code, res.text

    _, res = await sanic_client.get(f"/api/data/resource_pools/{rp['id']}", headers=admin_headers)
    assert res.status_code == 200, res.text
    assert res.json.get("idle_threshold") == expected_idle_threshold
    assert res.json.get("hibernation_warning_period") == expected_warning_period


@pytest.mark.parametrize(
    "thresholds,expected_status_code,expected_idle_threshold,expected_warning_period",
    [
        # The stored pool has idle_threshold=86400 and hibernation_warning_period=888.
        # PUT replaces the whole pool, so an omitted idle_threshold does not allow a warning period.
        ({"hibernation_warning_period": 500}, 422, 86400, 888),
        ({"idle_threshold": 0, "hibernation_warning_period": 500}, 422, 86400, 888),
        ({"idle_threshold": 600, "hibernation_warning_period": 600}, 422, 86400, 888),
        ({"idle_threshold": 600, "hibernation_warning_period": 300}, 200, 600, 300),
        ({"idle_threshold": 600}, 200, 600, None),
        # Omitting the idle threshold removes it
        ({}, 200, None, None),
    ],
)
@pytest.mark.asyncio
async def test_put_resource_pool_hibernation_warning_period(
    sanic_client: SanicASGITestClient,
    admin_headers: dict[str, str],
    valid_resource_pool_payload: dict[str, Any],
    thresholds: dict[str, int],
    expected_status_code: int,
    expected_idle_threshold: int | None,
    expected_warning_period: int | None,
) -> None:
    # NOTE: Without a quota no k8s objects are created, so the test does not need a cluster
    del valid_resource_pool_payload["quota"]
    _, res = await create_rp(valid_resource_pool_payload, sanic_client)
    assert res.status_code == 201, res.text
    rp = res.json

    put = deepcopy(valid_resource_pool_payload)
    put.pop("idle_threshold", None)
    put.pop("hibernation_warning_period", None)
    put["classes"] = rp["classes"]
    put["platform"] = rp["platform"]
    put.update(thresholds)
    _, res = await sanic_client.put(f"/api/data/resource_pools/{rp['id']}", headers=admin_headers, json=put)
    assert res.status_code == expected_status_code, res.text

    _, res = await sanic_client.get(f"/api/data/resource_pools/{rp['id']}", headers=admin_headers)
    assert res.status_code == 200, res.text
    assert res.json.get("idle_threshold") == expected_idle_threshold
    assert res.json.get("hibernation_warning_period") == expected_warning_period


@pytest.mark.parametrize("threshold", ["idle_threshold", "hibernation_threshold"])
@pytest.mark.asyncio
async def test_put_resource_pool_removes_omitted_threshold(
    sanic_client: SanicASGITestClient,
    admin_headers: dict[str, str],
    valid_resource_pool_payload: dict[str, Any],
    threshold: str,
) -> None:
    # NOTE: Without a quota no k8s objects are created, so the test does not need a cluster
    del valid_resource_pool_payload["quota"]
    # A warning period requires an idle threshold, so it is left out here
    del valid_resource_pool_payload["hibernation_warning_period"]
    _, res = await create_rp(valid_resource_pool_payload, sanic_client)
    assert res.status_code == 201, res.text
    rp = res.json
    assert rp[threshold] is not None

    put = deepcopy(valid_resource_pool_payload)
    put["classes"] = rp["classes"]
    put["platform"] = rp["platform"]
    del put[threshold]
    _, res = await sanic_client.put(f"/api/data/resource_pools/{rp['id']}", headers=admin_headers, json=put)
    assert res.status_code == 200, res.text

    _, res = await sanic_client.get(f"/api/data/resource_pools/{rp['id']}", headers=admin_headers)
    assert res.status_code == 200, res.text
    assert res.json.get(threshold) is None


@pytest.mark.parametrize(
    "patch,expected_status_code,expected_idle_threshold,expected_warning_period",
    [
        # The stored pool has no idle_threshold and no hibernation_warning_period
        ({"hibernation_warning_period": 500}, 422, None, None),
        ({"hibernation_warning_period": 0}, 200, None, None),
        ({"idle_threshold": 600, "hibernation_warning_period": 300}, 200, 600, 300),
        ({"idle_threshold": 600}, 200, 600, None),
    ],
)
@pytest.mark.asyncio
async def test_patch_resource_pool_without_idle_threshold_hibernation_warning_period(
    sanic_client: SanicASGITestClient,
    admin_headers: dict[str, str],
    valid_resource_pool_payload: dict[str, Any],
    patch: dict[str, int],
    expected_status_code: int,
    expected_idle_threshold: int | None,
    expected_warning_period: int | None,
) -> None:
    # NOTE: Without a quota no k8s objects are created, so the test does not need a cluster
    del valid_resource_pool_payload["quota"]
    valid_resource_pool_payload.pop("idle_threshold", None)
    valid_resource_pool_payload.pop("hibernation_warning_period", None)
    _, res = await create_rp(valid_resource_pool_payload, sanic_client)
    assert res.status_code == 201, res.text
    rp = res.json
    assert rp.get("idle_threshold") is None
    assert rp.get("hibernation_warning_period") is None

    _, res = await sanic_client.patch(f"/api/data/resource_pools/{rp['id']}", headers=admin_headers, json=patch)
    assert res.status_code == expected_status_code, res.text

    _, res = await sanic_client.get(f"/api/data/resource_pools/{rp['id']}", headers=admin_headers)
    assert res.status_code == 200, res.text
    assert res.json.get("idle_threshold") == expected_idle_threshold
    assert res.json.get("hibernation_warning_period") == expected_warning_period


@pytest.mark.asyncio
@pytest.mark.xdist_group("sessions")  # Needs to run on the same worker as the rest of the sessions tests
async def test_resource_class_filtering(
    sanic_client: SanicASGITestClient,
    admin_headers: dict[str, str],
    valid_resource_pool_payload: dict[str, Any],
    cluster: KindCluster,
) -> None:
    new_classes = [
        {
            "name": "resource class 1",
            "cpu": 1.0,
            "memory": 2,
            "gpu": 0,
            "max_storage": 100,
            "default": True,
            "default_storage": 1,
            "node_affinities": [],
            "tolerations": [],
            "quota_enforced": True,
        },
        {
            "name": "resource class 2",
            "cpu": 2,
            "memory": 4,
            "gpu": 0,
            "max_storage": 100,
            "default": False,
            "default_storage": 4,
            "node_affinities": [],
            "tolerations": [],
        },
        {
            "name": "resource class 3",
            "cpu": 2.0,
            "memory": 32,
            "gpu": 1,
            "max_storage": 100,
            "default": False,
            "default_storage": 30,
            "node_affinities": [],
            "tolerations": [],
        },
    ]
    payload = valid_resource_pool_payload
    payload["quota"] = {"cpu": 100, "memory": 100, "gpu": 100}
    payload["classes"] = new_classes
    _, res = await create_rp(payload, sanic_client)
    assert res.status_code == 201
    _, res = await sanic_client.get(
        "/api/data/resource_pools",
        params={"cpu": 1, "gpu": 1},
        headers=admin_headers,
    )
    assert res.status_code == 200
    assert len(res.json) == 1
    rp_filtered = res.json[0]
    assert len(rp_filtered["classes"]) == len(new_classes)
    matching_classes = list(filter(lambda x: x["matching"], rp_filtered["classes"]))
    assert len(matching_classes) == 1
    matching_class = matching_classes[0]
    matching_class.pop("id")
    matching_class.pop("matching")
    # NOTE: `quota_enforced` and `preemptible` are `False` by default
    new_classes[2]["quota_enforced"] = False
    new_classes[2]["preemptible"] = False
    assert matching_class == new_classes[2]
    # Test without any filtering
    _, res = await sanic_client.get(
        "/api/data/resource_pools",
        headers=admin_headers,
    )
    assert res.status_code == 200
    assert len(res.json) == 1
    assert len(res.json[0]["classes"]) == len(new_classes)


@pytest.mark.asyncio
@pytest.mark.xdist_group("sessions")  # Needs to run on the same worker as the rest of the sessions tests
async def test_resource_class_ordering(
    sanic_client: SanicASGITestClient,
    admin_headers: dict[str, str],
    valid_resource_pool_payload: dict[str, Any],
    cluster: KindCluster,
) -> None:
    new_classes = [
        {
            "name": "resource class 5",
            "cpu": 0.1,
            "memory": 1,
            "gpu": 1,
            "max_storage": 1,
            "default": False,
            "default_storage": 1,
            "node_affinities": [],
            "tolerations": [],
        },
        {
            "name": "resource class 4",
            "cpu": 9.0,
            "memory": 1,
            "gpu": 0,
            "max_storage": 1,
            "default": False,
            "default_storage": 1,
            "node_affinities": [],
            "tolerations": [],
        },
        {
            "name": "resource class 3",
            "cpu": 0.1,
            "memory": 100,
            "gpu": 0,
            "max_storage": 1,
            "default": False,
            "default_storage": 1,
            "node_affinities": [],
            "tolerations": [],
        },
        {
            "name": "resource class 2",
            "cpu": 0.1,
            "memory": 1,
            "gpu": 0,
            "max_storage": 100,
            "default": False,
            "default_storage": 1,
            "node_affinities": [],
            "tolerations": [],
        },
        {
            "name": "resource class 1",
            "cpu": 0.1,
            "memory": 1,
            "gpu": 0,
            "max_storage": 10,
            "default": True,
            "default_storage": 1,
            "node_affinities": [],
            "tolerations": [],
        },
    ]
    payload = valid_resource_pool_payload
    payload["quota"] = {"cpu": 100, "memory": 100, "gpu": 100}
    payload["classes"] = new_classes
    _, res = await create_rp(payload, sanic_client)
    assert res.status_code == 201
    _, res = await sanic_client.get(
        "/api/data/resource_pools",
        params={"cpu": 1, "gpu": 1},
        headers=admin_headers,
    )
    assert res.status_code == 200
    assert len(res.json) == 1
    rp_filtered = res.json[0]

    new_classes_names = [c["name"] for c in new_classes]
    returned_names = [c["name"] for c in rp_filtered["classes"]]
    assert new_classes_names[::-1] == returned_names  # classes should show up in reverse order


@pytest.mark.asyncio
@pytest.mark.xdist_group("sessions")  # Needs to run on the same worker as the rest of the sessions tests
async def test_get_single_pool_quota(
    sanic_client: SanicASGITestClient,
    valid_resource_pool_payload: dict[str, Any],
    admin_headers: dict[str, str],
    cluster: KindCluster,
) -> None:
    _, res = await create_rp(valid_resource_pool_payload, sanic_client)
    assert res.status_code == 201
    _, res = await sanic_client.get(
        "/api/data/resource_pools/1",
        headers=admin_headers,
    )
    assert res.status_code == 200
    assert res.json.get("name") == "test-name"
    _, res = await sanic_client.get(
        "/api/data/resource_pools/1/quota",
        headers=admin_headers,
    )
    assert res.status_code == 200
    assert res.json.get("cpu") == 100.0
    assert res.json.get("memory") == 100
    assert res.json.get("gpu") == 0
    assert res.json.get("id") is not None


@pytest.mark.asyncio
@pytest.mark.xdist_group("sessions")  # Needs to run on the same worker as the rest of the sessions tests
async def test_patch_quota(
    sanic_client: SanicASGITestClient,
    valid_resource_pool_payload: dict[str, Any],
    admin_headers: dict[str, str],
    cluster: KindCluster,
) -> None:
    _, res = await create_rp(valid_resource_pool_payload, sanic_client)
    assert res.status_code == 201
    _, res = await sanic_client.patch("/api/data/resource_pools/1/quota", headers=admin_headers, json={"cpu": 1000})
    assert res.status_code == 200
    assert res.json.get("cpu") == 1000


@pytest.mark.asyncio
@pytest.mark.xdist_group("sessions")  # Needs to run on the same worker as the rest of the sessions tests
async def test_put_quota(
    sanic_client: SanicASGITestClient,
    valid_resource_pool_payload: dict[str, Any],
    admin_headers: dict[str, str],
    cluster: KindCluster,
) -> None:
    _, res = await create_rp(valid_resource_pool_payload, sanic_client)
    assert res.status_code == 201
    _, res = await sanic_client.get(
        "/api/data/resource_pools/1/quota",
        headers=admin_headers,
    )
    assert res.status_code == 200
    quota = res.json
    quota = {**quota, "cpu": 1000, "memory": 1000, "gpu": 1000}
    _, res = await sanic_client.put("/api/data/resource_pools/1/quota", headers=admin_headers, json=quota)
    assert res.status_code == 200
    assert res.json == quota


@pytest.mark.asyncio
@pytest.mark.xdist_group("sessions")  # Needs to run on the same worker as the rest of the sessions tests
async def test_patch_resource_class(
    sanic_client: SanicASGITestClient,
    valid_resource_pool_payload: dict[str, Any],
    admin_headers: dict[str, str],
    cluster: KindCluster,
) -> None:
    _, res = await create_rp(valid_resource_pool_payload, sanic_client)
    assert res.status_code == 201
    _, res = await sanic_client.patch("/api/data/resource_pools/1/classes/1", headers=admin_headers, json={"cpu": 5.0})
    assert res.status_code == 200
    assert res.json.get("cpu") == 5.0


@pytest.mark.asyncio
@pytest.mark.xdist_group("sessions")  # Needs to run on the same worker as the rest of the sessions tests
async def test_put_resource_class(
    sanic_client: SanicASGITestClient,
    valid_resource_pool_payload: dict[str, Any],
    admin_headers: dict[str, str],
    cluster: KindCluster,
) -> None:
    _, res = await create_rp(valid_resource_pool_payload, sanic_client)
    assert res.status_code == 201
    assert len(res.json.get("classes", [])) == 2
    res_cls_payload = {**res.json.get("classes", [])[0], "cpu": 5.0}
    res_cls_expected_response = {**res.json.get("classes", [])[0], "cpu": 5.0}
    res_cls_payload.pop("id", None)
    _, res = await sanic_client.put(
        "/api/data/resource_pools/1/classes/1",
        headers=admin_headers,
        json=res_cls_payload,
    )
    assert res.status_code == 200
    assert res.json == res_cls_expected_response


@pytest.mark.asyncio
@pytest.mark.xdist_group("sessions")  # Needs to run on the same worker as the rest of the sessions tests
async def test_restricted_default_resource_pool_access(
    sanic_client: SanicASGITestClient,
    admin_headers: dict[str, str],
    valid_resource_pool_payload: dict[str, Any],
    cluster: KindCluster,
) -> None:
    valid_resource_pool_payload["default"] = True
    valid_resource_pool_payload["public"] = True
    del valid_resource_pool_payload["quota"]
    # Create default resource pool
    _, res = await create_rp(valid_resource_pool_payload, sanic_client)
    assert res.status_code == 201
    rp_default = res.json
    # Create a public non-default resource pool
    valid_resource_pool_payload["default"] = False
    _, res = await create_rp(valid_resource_pool_payload, sanic_client)
    assert res.status_code == 201
    rp_public = res.json
    # Get existing users
    _, res = await sanic_client.get("/api/data/users", headers=admin_headers)
    existing_users = res.json
    assert res.status_code == 200
    assert len(existing_users) >= 2
    # Restrict one user to not have access to the default pool (not user[0] who is admin)
    no_default_user = existing_users[1]
    no_default_user_id = no_default_user["id"]
    no_default_access_token = json.dumps({"id": no_default_user_id})
    _, res = await sanic_client.delete(
        f"/api/data/resource_pools/{rp_default['id']}/users/{no_default_user_id}",
        headers=admin_headers,
    )
    assert res.status_code == 204
    # The other user in the db should be able to access the default pool
    default_access_user = existing_users[2]
    user_id = default_access_user["id"]
    access_token = json.dumps({"id": user_id})
    # Ensure non-authenticated users have access to the default pool
    _, res = await sanic_client.get(f"/api/data/resource_pools/{rp_default['id']}")
    assert res.status_code == 200
    assert res.json == rp_default
    # Ensure non-authenticated users have access to the public pool
    _, res = await sanic_client.get(f"/api/data/resource_pools/{rp_public['id']}")
    assert res.status_code == 200
    assert res.json == rp_public
    # Ensure that no_default_pool user cannot get the default pool
    _, res = await sanic_client.get(
        f"/api/data/resource_pools/{rp_default['id']}", headers={"Authorization": f"Bearer {no_default_access_token}"}
    )
    assert res.status_code == 404
    # Ensure that admin user can see the default pool
    _, res = await sanic_client.get(f"/api/data/resource_pools/{rp_default['id']}", headers=admin_headers)
    assert res.status_code == 200
    assert res.json == rp_default
    # Ensure that regular user can see the default pool
    _, res = await sanic_client.get(
        f"/api/data/resource_pools/{rp_default['id']}", headers={"Authorization": f"Bearer {access_token}"}
    )
    assert res.status_code == 200
    assert res.json == rp_default
    # Ensure that regular user can see the public pool
    _, res = await sanic_client.get(
        f"/api/data/resource_pools/{rp_public['id']}", headers={"Authorization": f"Bearer {access_token}"}
    )
    assert res.status_code == 200
    assert res.json == rp_public
    # Ensure that no_default user can see the public pool
    _, res = await sanic_client.get(
        f"/api/data/resource_pools/{rp_public['id']}", headers={"Authorization": f"Bearer {no_default_access_token}"}
    )
    assert res.status_code == 200
    assert res.json == rp_public


@pytest.mark.asyncio
@pytest.mark.xdist_group("sessions")  # Needs to run on the same worker as the rest of the sessions tests
async def test_restricted_default_resource_pool_access_changes(
    sanic_client: SanicASGITestClient,
    admin_headers: dict[str, str],
    valid_resource_pool_payload: dict[str, Any],
    cluster: KindCluster,
) -> None:
    valid_resource_pool_payload["default"] = True
    valid_resource_pool_payload["public"] = True
    del valid_resource_pool_payload["quota"]
    # Create default resource pool
    _, res = await create_rp(valid_resource_pool_payload, sanic_client)
    assert res.status_code == 201
    rp_default = res.json
    # Get existing users
    _, res = await sanic_client.get("/api/data/users", headers=admin_headers)
    existing_users = res.json
    assert res.status_code == 200
    assert len(existing_users) >= 2
    # Restrict one user to not have access to the default pool (not user[0] who is admin)
    no_default_user = existing_users[1]
    no_default_user_id = no_default_user["id"]
    no_default_access_token = json.dumps({"id": no_default_user_id})
    _, res = await sanic_client.delete(
        f"/api/data/resource_pools/{rp_default['id']}/users/{no_default_user_id}",
        headers=admin_headers,
    )
    assert res.status_code == 204
    # Ensure that no_default_pool user cannot get the default pool
    _, res = await sanic_client.get(
        f"/api/data/resource_pools/{rp_default['id']}", headers={"Authorization": f"Bearer {no_default_access_token}"}
    )
    assert res.status_code == 404
    # Add the no_default user back to the default pool
    _, res = await sanic_client.post(
        f"/api/data/resource_pools/{rp_default['id']}/users",
        headers=admin_headers,
        json=[{"id": no_default_user_id}],
    )
    assert res.status_code == 201
    # Ensure that the user can now see the default pool
    _, res = await sanic_client.get(
        f"/api/data/resource_pools/{rp_default['id']}", headers={"Authorization": f"Bearer {no_default_access_token}"}
    )
    assert res.status_code == 200


@pytest.mark.asyncio
@pytest.mark.xdist_group("sessions")  # Needs to run on the same worker as the rest of the sessions tests
async def test_private_resource_pool_access(
    sanic_client: SanicASGITestClient,
    admin_headers: dict[str, str],
    valid_resource_pool_payload: dict[str, Any],
    cluster: KindCluster,
) -> None:
    valid_resource_pool_payload["default"] = False
    valid_resource_pool_payload["public"] = False
    # Create private resource pool
    _, res = await create_rp(valid_resource_pool_payload, sanic_client)
    assert res.status_code == 201
    rp_private = res.json
    # Get existing users
    _, res = await sanic_client.get("/api/data/users", headers=admin_headers)
    existing_users = res.json
    assert res.status_code == 200
    assert len(existing_users) >= 2
    # Select one user that has no access (not user[0] who is admin)
    restricted_user = existing_users[3]
    restricted_user_id = restricted_user["id"]
    restricted_access_token = json.dumps({"id": restricted_user_id})
    # Give another user access to the private pool
    allowed_user = existing_users[1]
    allowed_user_id = allowed_user["id"]
    user_payload = [{"id": allowed_user_id}]
    allowed_access_token = json.dumps({"id": allowed_user_id})
    _, res = await sanic_client.post(
        f"/api/data/resource_pools/{rp_private['id']}/users",
        headers=admin_headers,
        json=user_payload,
    )
    assert res.status_code == 201
    # Ensure non-authenticated users cannot see the private pool
    _, res = await sanic_client.get(f"/api/data/resource_pools/{rp_private['id']}")
    assert res.status_code == 404
    # Ensure that a user that is not part of the private pool cannot see the pool
    _, res = await sanic_client.get(
        f"/api/data/resource_pools/{rp_private['id']}", headers={"Authorization": f"Bearer {restricted_access_token}"}
    )
    assert res.status_code == 404
    # Ensure that admin user can see the private pool
    _, res = await sanic_client.get(f"/api/data/resource_pools/{rp_private['id']}", headers=admin_headers)
    assert res.status_code == 200
    assert res.json == rp_private
    # Ensure that the user who is part of the private pool can see the pool
    _, res = await sanic_client.get(
        f"/api/data/resource_pools/{rp_private['id']}", headers={"Authorization": f"Bearer {allowed_access_token}"}
    )
    assert res.status_code == 200
    assert res.json == rp_private


@pytest.mark.asyncio
@pytest.mark.xdist_group("sessions")  # Needs to run on the same worker as the rest of the sessions tests
async def test_remove_resource_pool_users(
    sanic_client: SanicASGITestClient,
    admin_headers: dict[str, str],
    valid_resource_pool_payload: dict[str, Any],
    cluster: KindCluster,
) -> None:
    valid_resource_pool_payload["default"] = False
    valid_resource_pool_payload["public"] = False
    # Create private resource pool
    _, res = await create_rp(valid_resource_pool_payload, sanic_client)
    assert res.status_code == 201
    rp_private = res.json
    # Get existing users
    _, res = await sanic_client.get("/api/data/users", headers=admin_headers)
    existing_users = res.json
    assert res.status_code == 200
    assert len(existing_users) >= 3
    # Give another user access to the private pool
    allowed_user = existing_users[1]
    allowed_user2 = existing_users[2]
    allowed_user_id = allowed_user["id"]
    allowed_user2_id = allowed_user2["id"]
    user_payload = [{"id": allowed_user_id}, {"id": allowed_user2_id}]
    allowed_access_token = json.dumps({"id": allowed_user_id})
    _, res = await sanic_client.post(
        f"/api/data/resource_pools/{rp_private['id']}/users",
        headers=admin_headers,
        json=user_payload,
    )
    assert res.status_code == 201
    # Ensure that the user we added to the private pool can see the pool
    _, res = await sanic_client.get(
        f"/api/data/resource_pools/{rp_private['id']}", headers={"Authorization": f"Bearer {allowed_access_token}"}
    )
    assert res.status_code == 200
    assert res.json == rp_private
    # The added user should appear in the list of pool users
    _, res = await sanic_client.get(
        f"/api/data/resource_pools/{rp_private['id']}/users",
        headers=admin_headers,
    )
    assert res.status_code == 200
    assert len(res.json) == 2
    assert set([u["id"] for u in res.json]) == {allowed_user_id, allowed_user2_id}
    # Remove the user from the private pool
    _, res = await sanic_client.delete(
        f"/api/data/resource_pools/{rp_private['id']}/users/{allowed_user_id}",
        headers=admin_headers,
    )
    assert res.status_code == 204
    # The removed user cannot see the pool
    _, res = await sanic_client.get(
        f"/api/data/resource_pools/{rp_private['id']}", headers={"Authorization": f"Bearer {allowed_access_token}"}
    )
    assert res.status_code == 404
    # The removed user does not appear in the list of pool users
    _, res = await sanic_client.get(
        f"/api/data/resource_pools/{rp_private['id']}/users",
        headers=admin_headers,
    )
    assert res.status_code == 200
    assert len(res.json) == 1
    assert len([user for user in res.json if user.get("id") == allowed_user_id]) == 0
    # The remaining user can see the pool
    user2_access_token = json.dumps({"id": allowed_user2_id})
    user2_headers = {"Authorization": f"Bearer {user2_access_token}"}
    _, res = await sanic_client.get(
        f"/api/data/resource_pools/{rp_private['id']}",
        headers=user2_headers,
    )
    assert res.status_code == 200


@pytest.mark.asyncio
@pytest.mark.xdist_group("sessions")  # Needs to run on the same worker as the rest of the sessions tests
async def test_user_resource_pools(
    sanic_client: SanicASGITestClient,
    admin_headers: dict[str, str],
    valid_resource_pool_payload: dict[str, Any],
    cluster: KindCluster,
) -> None:
    # Create private resource pool
    valid_resource_pool_payload["default"] = False
    valid_resource_pool_payload["public"] = False
    _, res = await create_rp(valid_resource_pool_payload, sanic_client)
    assert res.status_code == 201
    rp_private = res.json
    # Create a public default resource pool
    valid_resource_pool_payload["default"] = True
    valid_resource_pool_payload["public"] = True
    del valid_resource_pool_payload["quota"]
    _, res = await create_rp(valid_resource_pool_payload, sanic_client)
    rp_public = res.json
    assert res.status_code == 201
    # Get existing users and pick 1 regular user to test with
    _, res = await sanic_client.get("/api/data/users", headers=admin_headers)
    existing_users = res.json
    assert res.status_code == 200
    assert len(existing_users) >= 1
    # not user[0] who is admin
    user = existing_users[1]
    user_id = user["id"]
    user_access_token = json.dumps({"id": user_id})
    user_headers = {"Authorization": f"Bearer {user_access_token}"}
    # Check that only the public default resource pool appears in the list of pools for the user
    _, res = await sanic_client.get(f"/api/data/users/{user_id}/resource_pools", headers=admin_headers)
    assert res.status_code == 200
    assert len(res.json) == 1
    assert res.json[0] == rp_public
    # Give access to the user to the private pool
    _, res = await sanic_client.post(
        f"/api/data/users/{user_id}/resource_pools",
        headers=admin_headers,
        json=[rp_private["id"]],
    )
    assert res.status_code == 201
    # Check the user can see the private pool
    _, res = await sanic_client.get(f"/api/data/resource_pools/{rp_private['id']}", headers=user_headers)
    assert res.status_code == 200
    assert res.json == rp_private
    # Check the resource pool appears in the list of pools for the user
    _, res = await sanic_client.get(f"/api/data/users/{user_id}/resource_pools", headers=admin_headers)
    assert res.status_code == 200
    assert len(res.json) == 2
    added_pool = [i for i in res.json if not i["public"]][0]
    assert added_pool == rp_private
    # Set the resource pools the user has access to with a put request
    _, res = await sanic_client.put(
        f"/api/data/users/{user_id}/resource_pools",
        headers=admin_headers,
        json=[rp_public["id"]],
    )
    assert res.status_code == 200
    # Check only the public pool appears in the list of pools for the user
    _, res = await sanic_client.get(f"/api/data/users/{user_id}/resource_pools", headers=admin_headers)
    assert res.status_code == 200
    assert len(res.json) == 1
    assert res.json[0] == rp_public
    # Check the user can only see the public pool
    _, res = await sanic_client.get("/api/data/resource_pools", headers=user_headers)
    assert res.status_code == 200
    assert len(res.json) == 1
    assert res.json[0]["id"] == rp_public["id"]


@pytest.mark.asyncio
@pytest.mark.xdist_group("sessions")  # Needs to run on the same worker as the rest of the sessions tests
async def test_adding_existing_user_does_not_fail(
    sanic_client: SanicASGITestClient,
    admin_headers: dict[str, str],
    valid_resource_pool_payload: dict[str, Any],
    member_1_user,
    cluster: KindCluster,
):
    # Create private resource pool
    valid_resource_pool_payload["default"] = False
    valid_resource_pool_payload["public"] = False
    _, res = await create_rp(valid_resource_pool_payload, sanic_client)
    assert res.status_code == 201
    rp_private = res.json
    user_id = member_1_user.id

    # Give access to the user to the private pool
    _, res = await sanic_client.post(
        f"/api/data/users/{user_id}/resource_pools", headers=admin_headers, json=[rp_private["id"]]
    )
    assert res.status_code == 201

    # Re-add the same user to the resource pool
    _, res = await sanic_client.post(
        f"/api/data/users/{user_id}/resource_pools", headers=admin_headers, json=[rp_private["id"]]
    )
    assert res.status_code == 201

    # Re-add the same user to the resource pool using PUT
    _, res = await sanic_client.put(
        f"/api/data/users/{user_id}/resource_pools", headers=admin_headers, json=[rp_private["id"]]
    )
    assert res.status_code == 200

    # Re-add the same user to the resource pool using the resource pool endpoint
    _, res = await sanic_client.post(
        f"/api/data/resource_pools/{rp_private['id']}/users", headers=admin_headers, json=[{"id": user_id}]
    )
    assert res.status_code == 201

    # Re-add the same user to the resource pool using the resource pool endpoint PUT
    _, res = await sanic_client.put(
        f"/api/data/resource_pools/{rp_private['id']}/users", headers=admin_headers, json=[{"id": user_id}]
    )
    assert res.status_code == 200


@pytest.mark.asyncio
@pytest.mark.xdist_group("sessions")  # Needs to run on the same worker as the rest of the sessions tests
async def test_patch_tolerations(
    sanic_client: SanicASGITestClient,
    admin_headers: dict[str, str],
    valid_resource_pool_payload: dict[str, Any],
    cluster: KindCluster,
) -> None:
    valid_resource_pool_payload["classes"][0]["tolerations"] = ["toleration1"]
    _, res = await create_rp(valid_resource_pool_payload, sanic_client)
    assert res.status_code == 201
    rp = res.json
    rp_id = rp["id"]
    assert len(rp["classes"]) > 0
    res_class = [i for i in rp["classes"] if len(i.get("tolerations", [])) > 0][0]
    res_class_id = res_class["id"]
    assert len(res_class["tolerations"]) == 1
    # Patch in a 2nd toleration
    _, res = await sanic_client.patch(
        f"/api/data/resource_pools/{rp_id}/classes/{res_class_id}",
        headers=admin_headers,
        json={"tolerations": ["toleration1", "toleration2"]},
    )
    assert res.status_code == 200
    assert "toleration2" in res.json["tolerations"]
    # Adding the same toleration again does not add copies of it
    _, res = await sanic_client.patch(
        f"/api/data/resource_pools/{rp_id}/classes/{res_class_id}",
        headers=admin_headers,
        json={"tolerations": ["toleration1", "toleration2", "toleration1"]},
    )
    assert res.status_code == 200
    assert len(res.json["tolerations"]) == 2
    # Get the resource class to make sure that toleration is truly in the DB
    _, res = await sanic_client.get(
        f"/api/data/resource_pools/{rp_id}/classes/{res_class_id}",
        headers=admin_headers,
    )
    assert res.status_code == 200
    assert "toleration2" in res.json["tolerations"]
    assert "toleration1" in res.json["tolerations"]
    assert len(res.json["tolerations"]) == 2


@pytest.mark.asyncio
@pytest.mark.xdist_group("sessions")  # Needs to run on the same worker as the rest of the sessions tests
async def test_patch_affinities(
    sanic_client: SanicASGITestClient,
    admin_headers: dict[str, str],
    valid_resource_pool_payload: dict[str, Any],
    cluster: KindCluster,
) -> None:
    valid_resource_pool_payload["classes"][0]["node_affinities"] = [{"key": "affinity1"}]
    _, res = await create_rp(valid_resource_pool_payload, sanic_client)
    assert res.status_code == 201
    rp = res.json
    rp_id = rp["id"]
    assert len(rp["classes"]) > 0
    res_class = [i for i in rp["classes"] if len(i.get("node_affinities", [])) > 0][0]
    res_class_id = res_class["id"]
    assert len(res_class["node_affinities"]) == 1
    assert res_class["node_affinities"][0] == {"key": "affinity1", "required_during_scheduling": False}
    # Patch in a 2nd affinity
    new_affinity = {"key": "affinity2"}
    _, res = await sanic_client.patch(
        f"/api/data/resource_pools/{rp_id}/classes/{res_class_id}",
        headers=admin_headers,
        json={"node_affinities": res_class["node_affinities"] + [new_affinity]},
    )
    assert res.status_code == 200
    assert len(res.json["node_affinities"]) == 2
    inserted_affinity = next(filter(lambda x: x["key"] == new_affinity["key"], res.json["node_affinities"]))
    assert inserted_affinity["key"] == new_affinity["key"]
    assert not inserted_affinity["required_during_scheduling"]
    # Adding the same affinity again does not add copies of it
    _, res = await sanic_client.patch(
        f"/api/data/resource_pools/{rp_id}/classes/{res_class_id}",
        headers=admin_headers,
        json={"node_affinities": res_class["node_affinities"] + [new_affinity, new_affinity]},
    )
    assert res.status_code == 200
    assert len(res.json["node_affinities"]) == 2
    # Updating an affinity required_during_scheduling field
    new_affinity = {"key": "affinity2", "required_during_scheduling": True}
    _, res = await sanic_client.patch(
        f"/api/data/resource_pools/{rp_id}/classes/{res_class_id}",
        headers=admin_headers,
        json={"node_affinities": res_class["node_affinities"] + [new_affinity]},
    )
    assert res.status_code == 200
    assert len(res.json["node_affinities"]) == 2
    inserted_affinity = next(filter(lambda x: x["key"] == new_affinity["key"], res.json["node_affinities"]))
    assert inserted_affinity["required_during_scheduling"]
    # Get the resource class to make sure that node affinities are truly in the DB
    _, res = await sanic_client.get(
        f"/api/data/resource_pools/{rp_id}/classes/{res_class_id}",
        headers=admin_headers,
    )
    assert res.status_code == 200
    assert len(res.json["node_affinities"]) == 2


@pytest.mark.asyncio
@pytest.mark.xdist_group("sessions")  # Needs to run on the same worker as the rest of the sessions tests
async def test_remove_all_tolerations_put(
    sanic_client: SanicASGITestClient,
    admin_headers: dict[str, str],
    valid_resource_pool_payload: dict[str, Any],
    cluster: KindCluster,
) -> None:
    valid_resource_pool_payload["classes"][0]["tolerations"] = ["toleration1"]
    _, res = await create_rp(valid_resource_pool_payload, sanic_client)
    assert res.status_code == 201
    rp = res.json
    rp_id = rp["id"]
    assert len(rp["classes"]) > 0
    res_class = [i for i in rp["classes"] if len(i.get("tolerations", [])) > 0][0]
    res_class_id = res_class["id"]
    assert len(res_class["tolerations"]) == 1
    assert res_class["tolerations"][0] == "toleration1"
    new_class = deepcopy(res_class)
    new_class.pop("id")
    new_class["tolerations"] = []
    _, res = await sanic_client.put(
        f"/api/data/resource_pools/{rp_id}/classes/{res_class_id}",
        headers=admin_headers,
        json=new_class,
    )
    assert res.status_code == 200
    assert not res.json.get("tolerations")
    _, res = await sanic_client.get(
        f"/api/data/resource_pools/{rp_id}/classes/{res_class_id}",
        headers=admin_headers,
    )
    assert res.status_code == 200
    assert res.json["tolerations"] == []


@pytest.mark.asyncio
@pytest.mark.xdist_group("sessions")  # Needs to run on the same worker as the rest of the sessions tests
async def test_remove_all_affinities_put(
    sanic_client: SanicASGITestClient,
    admin_headers: dict[str, str],
    valid_resource_pool_payload: dict[str, Any],
    cluster: KindCluster,
) -> None:
    valid_resource_pool_payload["classes"][0]["node_affinities"] = [{"key": "affinity1"}]
    _, res = await create_rp(valid_resource_pool_payload, sanic_client)
    assert res.status_code == 201
    rp = res.json
    rp_id = rp["id"]
    assert len(rp["classes"]) > 0
    res_class = [i for i in rp["classes"] if len(i.get("node_affinities", [])) > 0][0]
    res_class_id = res_class["id"]
    assert len(res_class["node_affinities"]) == 1
    assert res_class["node_affinities"][0] == {"key": "affinity1", "required_during_scheduling": False}
    new_class = deepcopy(res_class)
    new_class.pop("id")
    new_class["node_affinities"] = []
    _, res = await sanic_client.put(
        f"/api/data/resource_pools/{rp_id}/classes/{res_class_id}",
        headers=admin_headers,
        json=new_class,
    )
    assert res.status_code == 200
    assert not res.json.get("node_affinities")
    _, res = await sanic_client.get(
        f"/api/data/resource_pools/{rp_id}/classes/{res_class_id}",
        headers=admin_headers,
    )
    assert res.status_code == 200
    assert res.json["node_affinities"] == []


@pytest.mark.asyncio
@pytest.mark.xdist_group("sessions")  # Needs to run on the same worker as the rest of the sessions tests
async def test_put_tolerations(
    sanic_client: SanicASGITestClient,
    admin_headers: dict[str, str],
    valid_resource_pool_payload: dict[str, Any],
    cluster: KindCluster,
) -> None:
    valid_resource_pool_payload["classes"][0]["tolerations"] = ["toleration1"]
    _, res = await create_rp(valid_resource_pool_payload, sanic_client)
    assert res.status_code == 201, res.text
    rp = res.json
    rp_id = rp["id"]
    assert len(rp["classes"]) > 0
    res_class = [i for i in rp["classes"] if len(i.get("tolerations", [])) > 0][0]
    res_class_id = res_class["id"]
    assert len(res_class["tolerations"]) == 1
    assert res_class["tolerations"][0] == "toleration1"
    new_class = deepcopy(res_class)
    new_class.pop("id")
    new_class["tolerations"] = ["toleration2", "toleration3"]
    _, res = await sanic_client.put(
        f"/api/data/resource_pools/{rp_id}/classes/{res_class_id}",
        headers=admin_headers,
        json=new_class,
    )
    assert res.status_code == 200, res.text
    assert res.json["tolerations"] == ["toleration2", "toleration3"]
    _, res = await sanic_client.get(
        f"/api/data/resource_pools/{rp_id}/classes/{res_class_id}",
        headers=admin_headers,
    )
    assert res.status_code == 200, res.text
    assert res.json["tolerations"] == ["toleration2", "toleration3"]


@pytest.mark.asyncio
@pytest.mark.xdist_group("sessions")  # Needs to run on the same worker as the rest of the sessions tests
async def test_put_affinities(
    sanic_client: SanicASGITestClient,
    admin_headers: dict[str, str],
    valid_resource_pool_payload: dict[str, Any],
    cluster: KindCluster,
) -> None:
    valid_resource_pool_payload["classes"][0]["node_affinities"] = [{"key": "affinity1"}]
    _, res = await create_rp(valid_resource_pool_payload, sanic_client)
    assert res.status_code == 201
    rp = res.json
    rp_id = rp["id"]
    assert len(rp["classes"]) > 0
    res_class = [i for i in rp["classes"] if len(i.get("node_affinities", [])) > 0][0]
    res_class_id = res_class["id"]
    assert len(res_class["node_affinities"]) == 1
    assert res_class["node_affinities"][0] == {"key": "affinity1", "required_during_scheduling": False}
    new_class = deepcopy(res_class)
    new_class.pop("id")
    new_class["node_affinities"] = [{"key": "affinity1", "required_during_scheduling": True}, {"key": "affinity2"}]
    _, res = await sanic_client.put(
        f"/api/data/resource_pools/{rp_id}/classes/{res_class_id}",
        headers=admin_headers,
        json=new_class,
    )
    assert res.status_code == 200
    assert res.json["node_affinities"] == [
        {"key": "affinity1", "required_during_scheduling": True},
        {"key": "affinity2", "required_during_scheduling": False},
    ]
    _, res = await sanic_client.get(
        f"/api/data/resource_pools/{rp_id}/classes/{res_class_id}",
        headers=admin_headers,
    )
    assert res.status_code == 200
    assert res.json["node_affinities"] == [
        {"key": "affinity1", "required_during_scheduling": True},
        {"key": "affinity2", "required_during_scheduling": False},
    ]


@pytest.mark.asyncio
@pytest.mark.xdist_group("sessions")  # Needs to run on the same worker as the rest of the sessions tests
async def test_get_all_tolerations(
    sanic_client: SanicASGITestClient,
    admin_headers: dict[str, str],
    valid_resource_pool_payload: dict[str, Any],
    cluster: KindCluster,
) -> None:
    valid_resource_pool_payload["classes"][0]["tolerations"] = ["toleration1"]
    _, res = await create_rp(valid_resource_pool_payload, sanic_client)
    assert res.status_code == 201
    rp = res.json
    rp_id = rp["id"]
    assert len(rp["classes"]) > 0
    res_class = [i for i in rp["classes"] if len(i.get("tolerations", [])) > 0][0]
    res_class_id = res_class["id"]
    _, res = await sanic_client.get(
        f"/api/data/resource_pools/{rp_id}/classes/{res_class_id}/tolerations",
        headers=admin_headers,
    )
    assert res.status_code == 200
    assert res.json == ["toleration1"]


@pytest.mark.asyncio
@pytest.mark.xdist_group("sessions")  # Needs to run on the same worker as the rest of the sessions tests
async def test_get_all_affinities(
    sanic_client: SanicASGITestClient,
    admin_headers: dict[str, str],
    valid_resource_pool_payload: dict[str, Any],
    cluster: KindCluster,
) -> None:
    valid_resource_pool_payload["classes"][0]["node_affinities"] = [{"key": "affinity1"}]
    _, res = await create_rp(valid_resource_pool_payload, sanic_client)
    assert res.status_code == 201
    rp = res.json
    rp_id = rp["id"]
    assert len(rp["classes"]) > 0
    res_class = [i for i in rp["classes"] if len(i.get("node_affinities", [])) > 0][0]
    res_class_id = res_class["id"]
    _, res = await sanic_client.get(
        f"/api/data/resource_pools/{rp_id}/classes/{res_class_id}/node_affinities",
        headers=admin_headers,
    )
    assert res.status_code == 200
    assert res.json == [{"key": "affinity1", "required_during_scheduling": False}]


@pytest.mark.asyncio
@pytest.mark.xdist_group("sessions")  # Needs to run on the same worker as the rest of the sessions tests
async def test_delete_all_affinities(
    sanic_client: SanicASGITestClient,
    admin_headers: dict[str, str],
    valid_resource_pool_payload: dict[str, Any],
    cluster: KindCluster,
) -> None:
    valid_resource_pool_payload["classes"][0]["node_affinities"] = [{"key": "affinity1"}]
    _, res = await create_rp(valid_resource_pool_payload, sanic_client)
    assert res.status_code == 201
    rp = res.json
    rp_id = rp["id"]
    assert len(rp["classes"]) > 0
    res_class = rp["classes"][0]
    res_class_id = res_class["id"]
    _, res = await sanic_client.delete(
        f"/api/data/resource_pools/{rp_id}/classes/{res_class_id}/node_affinities",
        headers=admin_headers,
    )
    assert res.status_code == 204
    _, res = await sanic_client.get(
        f"/api/data/resource_pools/{rp_id}/classes/{res_class_id}/node_affinities",
        headers=admin_headers,
    )
    assert res.status_code == 200
    assert res.json == []


@pytest.mark.asyncio
@pytest.mark.xdist_group("sessions")  # Needs to run on the same worker as the rest of the sessions tests
async def test_delete_all_tolerations(
    sanic_client: SanicASGITestClient,
    admin_headers: dict[str, str],
    valid_resource_pool_payload: dict[str, Any],
    cluster: KindCluster,
) -> None:
    valid_resource_pool_payload["classes"][0]["tolerations"] = ["toleration1"]
    _, res = await create_rp(valid_resource_pool_payload, sanic_client)
    assert res.status_code == 201
    rp = res.json
    rp_id = rp["id"]
    assert len(rp["classes"]) > 0
    res_class = rp["classes"][0]
    res_class_id = res_class["id"]
    _, res = await sanic_client.delete(
        f"/api/data/resource_pools/{rp_id}/classes/{res_class_id}/tolerations",
        headers=admin_headers,
    )
    assert res.status_code == 204
    _, res = await sanic_client.get(
        f"/api/data/resource_pools/{rp_id}/classes/{res_class_id}/tolerations",
        headers=admin_headers,
    )
    assert res.status_code == 200
    assert res.json == []


resource_pool_payload_2 = {
    "name": "test-name",
    "classes": [
        {
            "cpu": 1.0,
            "memory": 10,
            "gpu": 0,
            "name": "test-class-name",
            "max_storage": 100,
            "default_storage": 1,
            "default": True,
            "node_affinities": [],
            "tolerations": [],
            "quota_enforced": False,
        }
    ],
    "quota": {"cpu": 100.0, "memory": 100, "gpu": 0},
    "default": False,
    "public": True,
    "idle_threshold": 86400,
    "hibernation_threshold": 99999,
    "hibernation_warning_period": 888,
}

cluster_payload = {
    "config_name": "a-filename.yaml",
    "name": "test-cluster-post",
}


async def _resource_pools_request(
    sanic_client: SanicASGITestClient,
    method: str,
    admin_headers: dict[str, str],
    expected_status_code: int,
    auth: bool,
    resource_pool_id: int | None,
    payload: dict | None,
) -> None:
    base_url = "/api/data/resource_pools"

    input_payload = deepcopy(payload)
    check_payload = None
    if resource_pool_id is None:
        assert input_payload is not None, "Payload must be provided when creating a resource pool"
        tmp = deepcopy(resource_pool_payload_2)
        if "cluster_id" in input_payload and input_payload["cluster_id"] == "replace-me":
            _, res = await sanic_client.post("/api/data/clusters/", headers=admin_headers, json=cluster_payload)
            assert res.status_code == 201, res.text

            input_payload["cluster_id"] = res.json["id"]
            tmp["cluster_id"] = res.json["id"]

        _, res = await sanic_client.post(base_url, headers=admin_headers, json=tmp)
        assert res.status_code == 201, res.text
        rp = res.json
        resource_pool_id = rp["id"]

        if method == "PUT" and "id" not in input_payload["quota"]:
            input_payload["quota"]["id"] = rp["quota"]["id"]

        for i, c in enumerate(input_payload["classes"]):
            if "id" not in c:
                c["id"] = rp["classes"][i]["id"]
            if "quota_enforced" not in c:
                c["quota_enforced"] = False
            if "preemptible" not in c:
                c["preemptible"] = False

        if "platform" not in input_payload:
            input_payload["platform"] = "linux/amd64"

        check_payload = deepcopy(input_payload)

        if "id" not in check_payload:
            check_payload["id"] = resource_pool_id
        if "id" not in check_payload["quota"]:
            check_payload["quota"]["id"] = rp["quota"]["id"]

    url = f"{base_url}/{resource_pool_id}"

    if auth:
        _, res = await sanic_client.request(url=url, method=method, headers=admin_headers, json=input_payload)
    else:
        _, res = await sanic_client.request(url=url, method=method, json=input_payload)

    assert res.status_code == expected_status_code, res.text
    if res.is_success and check_payload is not None:
        assert res.json == check_payload, res.json


put_patch_common_test_inputs = [
    (401, False, -1, None),
    (422, True, -1, None),
    (401, False, 0, None),
    (422, True, 0, None),
    (401, False, -1, resource_pool_payload_2),
    (422, True, -1, resource_pool_payload_2),
    (401, False, 0, resource_pool_payload_2),
    (422, True, 0, resource_pool_payload_2),
    (401, False, 100, resource_pool_payload_2),
    (422, True, 100, resource_pool_payload_2),
    (401, False, None, resource_pool_payload_2),
    (200, True, None, resource_pool_payload_2),
]


@pytest.mark.parametrize("expected_status_code,auth,resource_pool_id,payload", put_patch_common_test_inputs)
@pytest.mark.asyncio
@pytest.mark.xdist_group("sessions")  # Needs to run on the same worker as the rest of the sessions tests
async def test_resource_pools_put(
    sanic_client: SanicASGITestClient,
    admin_headers: dict[str, str],
    expected_status_code: int,
    auth: bool,
    resource_pool_id: int,
    payload: dict | None,
    cluster: KindCluster,
) -> None:
    await _resource_pools_request(
        sanic_client, "PUT", admin_headers, expected_status_code, auth, resource_pool_id, payload
    )


@pytest.mark.parametrize("expected_status_code,auth,resource_pool_id,payload", put_patch_common_test_inputs)
@pytest.mark.asyncio
@pytest.mark.xdist_group("sessions")  # Needs to run on the same worker as the rest of the sessions tests
async def test_resource_pools_patch(
    sanic_client: SanicASGITestClient,
    admin_headers: dict[str, str],
    expected_status_code: int,
    auth: bool,
    resource_pool_id: int | None,
    payload: dict | None,
    cluster: KindCluster,
) -> None:
    await _resource_pools_request(
        sanic_client, "PATCH", admin_headers, expected_status_code, auth, resource_pool_id, payload
    )


@pytest.mark.parametrize(
    "expected_status_code,auth,resource_pool_id",
    [
        (401, False, -1),
        (422, True, -1),
        (204, True, 0),
        (204, True, 10),
        (401, False, None),
        (204, True, None),
    ],
)
@pytest.mark.asyncio
@pytest.mark.xdist_group("sessions")  # Needs to run on the same worker as the rest of the sessions tests
async def test_resource_pools_delete(
    sanic_client: SanicASGITestClient,
    admin_headers: dict[str, str],
    expected_status_code: int,
    auth: bool,
    resource_pool_id: str | None,
    cluster: KindCluster,
) -> None:
    base_url = "/api/data/resource_pools"

    if resource_pool_id is None:
        _, res = await sanic_client.post(base_url, headers=admin_headers, json=resource_pool_payload_2)
        assert res.status_code == 201, res.text
        resource_pool_id = res.json["id"]

    url = f"{base_url}/{resource_pool_id}"

    if auth:
        _, res = await sanic_client.delete(url, headers=admin_headers)
    else:
        _, res = await sanic_client.delete(url)
    assert res.status_code == expected_status_code, res.text


@pytest.mark.asyncio
@pytest.mark.xdist_group("sessions")  # Needs to run on the same worker as the rest of the sessions tests
async def test_resource_pool_patch_remote_firecrest(
    sanic_client: SanicASGITestClient,
    admin_headers: dict[str, str],
    cluster: KindCluster,
) -> None:
    # Create a provider
    provider_payload = {
        "id": "some-provider",
        "kind": "gitlab",
        "client_id": "some-client-id",
        "display_name": "my oauth2 application",
        "scope": "api",
        "url": "https://example.org",
    }
    _, res = await sanic_client.post("/api/data/oauth2/providers", headers=admin_headers, json=provider_payload)
    assert res.status_code == 201, res.text

    # First, create a non-remote resource pool
    payload = deepcopy(resource_pool_payload_2)
    payload.pop("cluster_id", None)

    _, res = await create_rp(payload, sanic_client)
    assert res.status_code == 201, res.text
    rp_id = res.json["id"]

    # Patch with the remote configuration
    patch = {
        "default": False,
        "public": False,
        "remote": {
            "kind": "firecrest",
            "provider_id": provider_payload["id"],
            "api_url": "https://example.org",
            "system_name": "my-system",
        },
    }

    _, res = await sanic_client.patch(f"/api/data/resource_pools/{rp_id}", headers=admin_headers, json=patch)
    assert res.status_code == 200, res.text
    assert res.json is not None
    rp = res.json
    assert rp.get("remote") == {
        "kind": "firecrest",
        "provider_id": provider_payload["id"],
        "api_url": "https://example.org",
        "system_name": "my-system",
    }

    # Patch to reset the resource pool
    patch = {"default": False, "public": False, "remote": {}}

    _, res = await sanic_client.patch(f"/api/data/resource_pools/{rp_id}", headers=admin_headers, json=patch)
    assert res.status_code == 200, res.text
    assert res.json is not None
    rp = res.json
    assert "remote" not in rp


@pytest.mark.asyncio
@pytest.mark.xdist_group("sessions")  # Needs to run on the same worker as the rest of the sessions tests
async def test_resource_pool_patch_remote_runai(
    sanic_client: SanicASGITestClient,
    admin_headers: dict[str, str],
    cluster: KindCluster,
) -> None:
    # Create a provider
    provider_payload = {
        "id": "some-provider",
        "kind": "gitlab",
        "client_id": "some-client-id",
        "display_name": "my oauth2 application",
        "scope": "api",
        "url": "https://example.org",
    }
    _, res = await sanic_client.post("/api/data/oauth2/providers", headers=admin_headers, json=provider_payload)
    assert res.status_code == 201, res.text

    # First, create a non-remote resource pool
    payload = deepcopy(resource_pool_payload_2)
    if "cluster_id" in payload:
        payload["cluster_id"] = None

    _, res = await create_rp(payload, sanic_client)
    assert res.status_code == 201, res.text
    rp_id = res.json["id"]

    # Patch with the remote configuration
    patch = {
        "default": False,
        "public": False,
        "remote": {
            "kind": "runai",
            "provider_id": provider_payload["id"],
            "base_url": "https://example.org",
        },
    }

    _, res = await sanic_client.patch(f"/api/data/resource_pools/{rp_id}", headers=admin_headers, json=patch)
    assert res.status_code == 200, res.text
    assert res.json is not None
    rp = res.json
    assert rp.get("remote") == {
        "kind": "runai",
        "provider_id": provider_payload["id"],
        "base_url": "https://example.org",
    }

    # Patch to reset the resource pool
    patch = {"default": False, "public": False, "remote": {}}

    _, res = await sanic_client.patch(f"/api/data/resource_pools/{rp_id}", headers=admin_headers, json=patch)
    assert res.status_code == 200, res.text
    assert res.json is not None
    rp = res.json
    assert "remote" not in rp


@pytest.mark.asyncio
@pytest.mark.xdist_group("sessions")  # Needs to run on the same worker as the rest of the sessions tests
async def test_resource_pool_patch_platform(
    sanic_client: SanicASGITestClient,
    admin_headers: dict[str, str],
    cluster: KindCluster,
) -> None:
    # First, create a resource pool with the default runtime platform
    payload = deepcopy(resource_pool_payload_2)
    payload.pop("cluster_id", None)

    _, res = await create_rp(payload, sanic_client)
    assert res.status_code == 201, res.text
    rp_id = res.json["id"]
    rp = res.json
    assert rp.get("platform") == "linux/amd64"

    # Patch with a different runtime platform
    patch = {"platform": "linux/arm64"}

    _, res = await sanic_client.patch(f"/api/data/resource_pools/{rp_id}", headers=admin_headers, json=patch)
    assert res.status_code == 200, res.text
    assert res.json is not None
    rp = res.json
    assert rp.get("platform") == "linux/arm64"

    # Put to reset the resource pool
    put = deepcopy(resource_pool_payload_2)
    put["quota"] = rp["quota"]
    put["classes"] = rp["classes"]
    put["platform"] = "linux/amd64"

    _, res = await sanic_client.put(f"/api/data/resource_pools/{rp_id}", headers=admin_headers, json=put)
    assert res.status_code == 200, res.text
    assert res.json is not None
    rp = res.json
    assert rp.get("platform") == "linux/amd64"


@pytest.mark.asyncio
@pytest.mark.xdist_group("sessions")  # Needs to run on the same worker as the rest of the sessions tests
async def test_resource_pool_empty_patch_noop(
    sanic_client: SanicASGITestClient,
    admin_headers: dict[str, str],
    cluster: KindCluster,
) -> None:
    # First, create a resource pool
    payload = deepcopy(resource_pool_payload_2)
    payload.pop("cluster_id", None)
    payload["public"] = True

    _, res = await create_rp(payload, sanic_client)
    assert res.status_code == 201, res.text
    rp_id = res.json["id"]
    original_rp = res.json

    # Patch with an empty patch
    patch = {}

    _, res = await sanic_client.patch(f"/api/data/resource_pools/{rp_id}", headers=admin_headers, json=patch)
    assert res.status_code == 200, res.text
    assert res.json is not None
    rp = res.json
    assert rp == original_rp


@pytest.mark.asyncio
@pytest.mark.xdist_group("sessions")  # Needs to run on the same worker as the rest of the sessions tests
async def test_resource_class_empty_patch_noop(
    sanic_client: SanicASGITestClient,
    admin_headers: dict[str, str],
    cluster: KindCluster,
) -> None:
    # First, create a resource pool
    payload = deepcopy(resource_pool_payload_2)
    payload.pop("cluster_id", None)
    payload["public"] = True

    _, res = await create_rp(payload, sanic_client)
    assert res.status_code == 201, res.text
    rp_id = res.json["id"]

    # Get the default class in the pool
    default_rc = None
    for rc in res.json.get("classes", []):
        if rc.get("default"):
            default_rc = rc
    assert default_rc is not None
    assert default_rc.get("id") != ""
    rc_id = default_rc["id"]

    # Patch with an empty patch
    patch = {}

    _, res = await sanic_client.patch(
        f"/api/data/resource_pools/{rp_id}/classes/{rc_id}", headers=admin_headers, json=patch
    )
    assert res.status_code == 200, res.text
    assert res.json is not None
    rc = res.json
    assert rc == default_rc


@pytest.mark.asyncio
@pytest.mark.xdist_group("sessions")
async def test_resource_pool_visibility_toggle(
    sanic_client: SanicASGITestClient,
    admin_headers: dict[str, str],
    valid_resource_pool_payload: dict[str, Any],
    cluster: KindCluster,
) -> None:
    """E2E: toggling the public flag via PATCH updates Authzed access for non-admin users."""
    valid_resource_pool_payload["default"] = False
    valid_resource_pool_payload["public"] = True

    _, res = await create_rp(valid_resource_pool_payload, sanic_client)
    assert res.status_code == 201
    rp_id = res.json["id"]

    # Pick a regular user (not user[0] who is admin)
    _, res = await sanic_client.get("/api/data/users", headers=admin_headers)
    assert res.status_code == 200
    assert len(res.json) >= 1
    user_id = res.json[1]["id"]
    user_headers = {"Authorization": f"Bearer {json.dumps({'id': user_id})}"}

    # Visible while public
    _, res = await sanic_client.get(f"/api/data/resource_pools/{rp_id}", headers=user_headers)
    assert res.status_code == 200

    # PATCH → private
    _, res = await sanic_client.patch(
        f"/api/data/resource_pools/{rp_id}", headers=admin_headers, json={"public": False}
    )
    assert res.status_code == 200
    assert res.json["public"] is False

    # Hidden after going private
    _, res = await sanic_client.get(f"/api/data/resource_pools/{rp_id}", headers=user_headers)
    assert res.status_code == 404

    # PATCH → public again
    _, res = await sanic_client.patch(f"/api/data/resource_pools/{rp_id}", headers=admin_headers, json={"public": True})
    assert res.status_code == 200
    assert res.json["public"] is True

    # Visible again
    _, res = await sanic_client.get(f"/api/data/resource_pools/{rp_id}", headers=user_headers)
    assert res.status_code == 200


@pytest.mark.asyncio
@pytest.mark.xdist_group("sessions")
@pytest.mark.parametrize("total_limit,user_limit", [(1000, 200), (200, 1000), (200, 0), (0, 200)])
async def test_resource_pools_quota_with_partial_usage(
    sanic_client,
    admin_headers,
    user_headers,
    regular_user,
    valid_resource_pool_payload,
    cluster,
    app_manager_instance,
    total_limit,
    user_limit,
) -> None:
    """Test resource pools endpoint returns correct credits_used and usage_hours_remaining."""
    payload = valid_resource_pool_payload.copy()
    payload["classes"] = [
        {
            "cpu": 1.0,
            "memory": 2048,
            "gpu": 0,
            "name": "test-class",
            "max_storage": 100,
            "default_storage": 10,
            "default": True,
            "node_affinities": [],
            "tolerations": [],
            "quota_enforced": True,
        }
    ]
    payload["quota"] = {"cpu": 10, "memory": 10000, "gpu": 0}

    _, res = await create_rp(payload, sanic_client)
    assert res.status_code == 201
    created_pool = res.json
    resource_pool_id = created_pool["id"]
    class_id = created_pool["classes"][0]["id"]

    repo = ResourceRequestsRepo(app_manager_instance.config.db.async_session_maker)

    # Cost is 50 credits per hour
    cost = ResourceClassCost(resource_class_id=class_id, cost=Credit.from_int(50))
    await repo.set_resource_class_costs(cost)

    # Set limits total=1000 credits and user=200 credits
    limits = ResourcePoolLimits(
        pool_id=resource_pool_id,
        total_limit=Credit.from_int(total_limit),
        user_limit=Credit.from_int(user_limit),
    )
    await repo.set_resource_pool_limits(limits)

    # Insert resource usage data for the current week (partial usage: 50 credits = 1 hour)
    current_time = datetime.now(UTC)
    # NOTE: Other days won't work because the endpoint calculates usage based on the current week (Monday to Sunday)
    monday = current_time - timedelta(days=current_time.weekday())
    monday = monday.replace(hour=12, minute=0, second=0, microsecond=0)

    one_hour_usage = timedelta(hours=1)
    usage_record = make_resources_request(
        date=monday,
        interval=one_hour_usage,
        cpu_request=1.0,
        memory_request="2048Mi",
        resource_class_id=class_id,
        resource_pool_id=resource_pool_id,
        user_id=regular_user.id,
    )
    await repo.insert_one(usage_record)

    _, res = await sanic_client.get("/api/data/resource_pools", headers=user_headers)
    assert res.status_code == 200
    assert len(res.json) > 0

    resource_pool = next((p for p in res.json if p["id"] == resource_pool_id), None)
    assert resource_pool is not None, "Resource pool not found in response"

    # credits_used should be 50 credits that equals to 1 hour
    assert resource_pool["credits_used"] == 50

    resource_class = resource_pool["classes"][0]

    # usage_hours_remaining should be 3 hours which is 75 percent of the total 4 hours available
    assert resource_class["usage_hours_remaining"] == 3.0
    # usage_hours_total should be 4 hours (200 credits total limit / 50 credits per hour)
    assert resource_class["usage_hours_total"] == 4.0


@pytest.mark.asyncio
@pytest.mark.xdist_group("sessions")
async def test_resource_pools_quota_with_no_usage(
    sanic_client: SanicASGITestClient,
    admin_headers: dict[str, str],
    user_headers: dict[str, str],
    regular_user,
    valid_resource_pool_payload: dict[str, Any],
    cluster: KindCluster,
    app_manager_instance,
) -> None:
    """Test resource pools endpoint returns correct usage_hours_remaining when user has no usage."""
    payload = valid_resource_pool_payload.copy()
    payload["classes"] = [
        {
            "cpu": 1.0,
            "memory": 2048,
            "gpu": 0,
            "name": "test-class",
            "max_storage": 100,
            "default_storage": 10,
            "default": True,
            "node_affinities": [],
            "tolerations": [],
        }
    ]
    payload["quota"] = {"cpu": 10, "memory": 10000, "gpu": 0}

    _, res = await create_rp(payload, sanic_client)
    assert res.status_code == 201
    created_pool = res.json
    resource_pool_id = created_pool["id"]
    class_id = created_pool["classes"][0]["id"]

    repo = ResourceRequestsRepo(app_manager_instance.config.db.async_session_maker)

    # Cost is 50 credits per hour
    cost = ResourceClassCost(resource_class_id=class_id, cost=Credit.from_int(50))
    await repo.set_resource_class_costs(cost)

    # Set limits total=1000 credits and user=200 credits
    limits = ResourcePoolLimits(
        pool_id=resource_pool_id,
        total_limit=Credit.from_int(1000),
        user_limit=Credit.from_int(200),
    )
    await repo.set_resource_pool_limits(limits)

    # No usage records inserted

    _, res = await sanic_client.get("/api/data/resource_pools", headers=user_headers)
    assert res.status_code == 200
    assert len(res.json) > 0

    resource_pool = next((p for p in res.json if p["id"] == resource_pool_id), None)
    assert resource_pool is not None, "Resource pool not found in response"

    # credits_used should not exist in the response since it's None
    assert "credits_used" not in resource_pool

    resource_class = resource_pool["classes"][0]

    # usage_hours_remaining should be full quota: 200/50 = 4.0 hours
    assert resource_class["usage_hours_remaining"] == 4.0
    # usage_hours_total should be 4 hours (200 credits total limit / 50 credits per hour)
    assert resource_class["usage_hours_total"] == 4.0


@pytest.mark.asyncio
@pytest.mark.xdist_group("sessions")  # Needs to run on the same worker as the rest of the sessions tests
async def test_resource_pool_members_add_group(
    sanic_client: SanicASGITestClient,
    admin_headers: dict[str, str],
    valid_resource_pool_payload: dict[str, Any],
    create_group,
    member_1_headers,
    member_1_user,
    cluster: KindCluster,
) -> None:
    valid_resource_pool_payload["default"] = False
    valid_resource_pool_payload["public"] = False
    _, res = await create_rp(valid_resource_pool_payload, sanic_client)
    assert res.status_code == 201
    rp = res.json

    group = await create_group(
        sanic_client, "test-pool-group", admin=True, members=[{"id": member_1_user.id, "role": "viewer"}]
    )

    # Add the group to the pool via /members
    member_payload = [{"member_type": "group", "id": group["id"], "role": "group_viewer"}]
    _, res = await sanic_client.post(
        f"/api/data/resource_pools/{rp['id']}/members",
        headers=admin_headers,
        json=member_payload,
    )
    assert res.status_code == 201
    assert res.json[0]["slug"] == "test-pool-group"
    assert res.json[0]["name"] == "test-pool-group"

    # GET /members should return the group
    _, res = await sanic_client.get(
        f"/api/data/resource_pools/{rp['id']}/members",
        headers=admin_headers,
    )
    assert res.status_code == 200
    members = res.json
    group_members = [m for m in members if m.get("member_type") == "group" and m.get("id") == group["id"]]
    assert len(group_members) == 1
    assert group_members[0]["slug"] == "test-pool-group"
    assert group_members[0]["name"] == "test-pool-group"

    # member_1 (in the group) should now be able to access the pool
    _, res = await sanic_client.get(
        f"/api/data/resource_pools/{rp['id']}",
        headers=member_1_headers,
    )
    assert res.status_code == 200

    # GET /users should resolve and include member_1
    _, res = await sanic_client.get(
        f"/api/data/resource_pools/{rp['id']}/users",
        headers=admin_headers,
    )
    assert res.status_code == 200
    users = res.json
    user_ids = [u["id"] for u in users]
    assert member_1_user.id in user_ids


@pytest.mark.asyncio
@pytest.mark.xdist_group("sessions")
async def test_resource_pools_quota_exceeded(
    sanic_client: SanicASGITestClient,
    admin_headers: dict[str, str],
    user_headers: dict[str, str],
    regular_user,
    valid_resource_pool_payload: dict[str, Any],
    cluster: KindCluster,
    app_manager_instance,
) -> None:
    """Test resource pools endpoint returns correct values when quota is exceeded."""
    payload = valid_resource_pool_payload.copy()
    payload["classes"] = [
        {
            "cpu": 1.0,
            "memory": 2048,
            "gpu": 0,
            "name": "test-class",
            "max_storage": 100,
            "default_storage": 10,
            "default": True,
            "node_affinities": [],
            "tolerations": [],
            "quota_enforced": True,
        }
    ]
    payload["quota"] = {"cpu": 10, "memory": 10000, "gpu": 0}

    _, res = await create_rp(payload, sanic_client)
    assert res.status_code == 201
    created_pool = res.json
    resource_pool_id = created_pool["id"]
    class_id = created_pool["classes"][0]["id"]

    repo = ResourceRequestsRepo(app_manager_instance.config.db.async_session_maker)

    # Cost is 50 credits per hour
    cost = ResourceClassCost(resource_class_id=class_id, cost=Credit.from_int(50))
    await repo.set_resource_class_costs(cost)

    # Set limits total=1000 credits and user=100 credits
    limits = ResourcePoolLimits(
        pool_id=resource_pool_id,
        total_limit=Credit.from_int(1000),
        user_limit=Credit.from_int(100),
    )
    await repo.set_resource_pool_limits(limits)

    # Insert usage that exceeds quota: 3 hours = 150 credits > 100 limit
    current_time = datetime.now(UTC)
    monday = current_time - timedelta(days=current_time.weekday())
    monday = monday.replace(hour=12, minute=0, second=0, microsecond=0)

    three_hour_usage = timedelta(hours=3)
    usage_record = make_resources_request(
        date=monday,
        interval=three_hour_usage,
        cpu_request=1.0,
        memory_request="2048Mi",
        resource_class_id=class_id,
        resource_pool_id=resource_pool_id,
        user_id=regular_user.id,
    )
    await repo.insert_one(usage_record)

    _, res = await sanic_client.get("/api/data/resource_pools", headers=user_headers)
    assert res.status_code == 200
    assert len(res.json) > 0

    resource_pool = next((p for p in res.json if p["id"] == resource_pool_id), None)
    assert resource_pool is not None, "Resource pool not found in response"

    # credits_used should be 150 credits (3 hours * 50 credits/hour)
    assert resource_pool["credits_used"] == 150

    resource_class = resource_pool["classes"][0]

    # usage_hours_remaining should be 0 (quota exceeded)
    assert resource_class["usage_hours_remaining"] == 0.0
    # usage_hours_total should be 2.0 hours (50 credits/hour * 2 hours = 100 credits limit)
    assert resource_class["usage_hours_total"] == 2.0


@pytest.mark.asyncio
@pytest.mark.xdist_group("sessions")
async def test_resource_pool_members_add_project(
    sanic_client: SanicASGITestClient,
    admin_headers: dict[str, str],
    valid_resource_pool_payload: dict[str, Any],
    create_project,
    member_1_headers,
    member_1_user,
    cluster: KindCluster,
) -> None:
    valid_resource_pool_payload["default"] = False
    valid_resource_pool_payload["public"] = False
    _, res = await create_rp(valid_resource_pool_payload, sanic_client)
    assert res.status_code == 201
    rp = res.json

    project = await create_project(
        sanic_client, "test-pool-project", admin=True, members=[{"id": member_1_user.id, "role": "viewer"}]
    )

    # Add the project to the pool via /members
    member_payload = [{"member_type": "project", "id": project["id"], "role": "project_viewer"}]
    _, res = await sanic_client.post(
        f"/api/data/resource_pools/{rp['id']}/members",
        headers=admin_headers,
        json=member_payload,
    )
    assert res.status_code == 201
    assert res.json[0]["namespace"] == "admin.doe/test-pool-project"
    assert res.json[0]["name"] == "test-pool-project"

    # GET /members should return the project
    _, res = await sanic_client.get(
        f"/api/data/resource_pools/{rp['id']}/members",
        headers=admin_headers,
    )
    assert res.status_code == 200
    members = res.json
    project_members = [m for m in members if m.get("member_type") == "project" and m.get("id") == project["id"]]
    assert len(project_members) == 1
    assert project_members[0]["namespace"] == "admin.doe/test-pool-project"
    assert project_members[0]["name"] == "test-pool-project"

    # member_1 (in the project) should now be able to access the pool
    _, res = await sanic_client.get(
        f"/api/data/resource_pools/{rp['id']}",
        headers=member_1_headers,
    )
    assert res.status_code == 200

    # GET /users should resolve and include member_1
    _, res = await sanic_client.get(
        f"/api/data/resource_pools/{rp['id']}/users",
        headers=admin_headers,
    )
    assert res.status_code == 200
    users = res.json
    user_ids = [u["id"] for u in users]
    assert member_1_user.id in user_ids


@pytest.mark.asyncio
@pytest.mark.xdist_group("sessions")
async def test_resource_pools_quota_with_no_limits(
    sanic_client: SanicASGITestClient,
    admin_headers: dict[str, str],
    user_headers: dict[str, str],
    regular_user,
    valid_resource_pool_payload: dict[str, Any],
    cluster: KindCluster,
    app_manager_instance,
) -> None:
    """Test resource pools endpoint returns null for usage_hours_remaining when no limits are set."""
    payload = valid_resource_pool_payload.copy()
    payload["classes"] = [
        {
            "cpu": 1.0,
            "memory": 2048,
            "gpu": 0,
            "name": "test-class",
            "max_storage": 100,
            "default_storage": 10,
            "default": True,
            "node_affinities": [],
            "tolerations": [],
            "quota_enforced": True,
        }
    ]
    payload["quota"] = {"cpu": 10, "memory": 10000, "gpu": 0}

    _, res = await create_rp(payload, sanic_client)
    assert res.status_code == 201
    created_pool = res.json
    resource_pool_id = created_pool["id"]
    class_id = created_pool["classes"][0]["id"]

    repo = ResourceRequestsRepo(app_manager_instance.config.db.async_session_maker)

    # Set cost but NO limits
    cost = ResourceClassCost(resource_class_id=class_id, cost=Credit.from_int(50))
    await repo.set_resource_class_costs(cost)

    # Insert some usage
    current_time = datetime.now(UTC)
    monday = current_time - timedelta(days=current_time.weekday())
    monday = monday.replace(hour=12, minute=0, second=0, microsecond=0)

    one_hour_usage = timedelta(hours=1)
    usage_record = make_resources_request(
        date=monday,
        interval=one_hour_usage,
        cpu_request=1.0,
        memory_request="2048Mi",
        resource_class_id=class_id,
        resource_pool_id=resource_pool_id,
        user_id=regular_user.id,
    )
    await repo.insert_one(usage_record)

    _, res = await sanic_client.get("/api/data/resource_pools", headers=user_headers)
    assert res.status_code == 200
    assert len(res.json) > 0

    resource_pool = next((p for p in res.json if p["id"] == resource_pool_id), None)
    assert resource_pool is not None, "Resource pool not found in response"

    # credits_used should still be calculated
    assert resource_pool["credits_used"] == 50

    resource_class = resource_pool["classes"][0]

    # usage_hours_remaining should not exist in the response since it's None
    assert "usage_hours_remaining" not in resource_class
    # usage_hours_total should not exist in the response since it's None
    assert "usage_hours_total" not in resource_class


@pytest.mark.asyncio
@pytest.mark.xdist_group("sessions")
async def test_resource_pool_members_put_replaces(
    sanic_client: SanicASGITestClient,
    admin_headers: dict[str, str],
    valid_resource_pool_payload: dict[str, Any],
    create_group,
    cluster: KindCluster,
) -> None:
    valid_resource_pool_payload["default"] = False
    valid_resource_pool_payload["public"] = False
    _, res = await create_rp(valid_resource_pool_payload, sanic_client)
    assert res.status_code == 201
    rp = res.json

    group1 = await create_group(sanic_client, "test-group-1", admin=True)
    group2 = await create_group(sanic_client, "test-group-2", admin=True)

    # Add group1
    _, res = await sanic_client.post(
        f"/api/data/resource_pools/{rp['id']}/members",
        headers=admin_headers,
        json=[{"member_type": "group", "id": group1["id"], "role": "group_viewer"}],
    )
    assert res.status_code == 201

    # PUT with only group2 should replace
    _, res = await sanic_client.put(
        f"/api/data/resource_pools/{rp['id']}/members",
        headers=admin_headers,
        json=[{"member_type": "group", "id": group2["id"], "role": "group_viewer"}],
    )
    assert res.status_code == 200
    assert res.json[0]["slug"] == "test-group-2"
    assert res.json[0]["name"] == "test-group-2"

    _, res = await sanic_client.get(
        f"/api/data/resource_pools/{rp['id']}/members",
        headers=admin_headers,
    )
    assert res.status_code == 200
    members = res.json
    assert len(members) == 1
    assert members[0]["id"] == group2["id"]
    assert members[0]["slug"] == "test-group-2"
    assert members[0]["name"] == "test-group-2"


@pytest.mark.asyncio
@pytest.mark.xdist_group("sessions")
async def test_resource_pools_quota_with_no_costs(
    sanic_client: SanicASGITestClient,
    admin_headers: dict[str, str],
    user_headers: dict[str, str],
    regular_user,
    valid_resource_pool_payload: dict[str, Any],
    cluster: KindCluster,
    app_manager_instance,
) -> None:
    """Test resource pools endpoint returns null for usage_hours_remaining when no costs are defined."""
    payload = valid_resource_pool_payload.copy()
    payload["classes"] = [
        {
            "cpu": 1.0,
            "memory": 2048,
            "gpu": 0,
            "name": "test-class",
            "max_storage": 100,
            "default_storage": 10,
            "default": True,
            "node_affinities": [],
            "tolerations": [],
            "quota_enforced": True,
        }
    ]
    payload["quota"] = {"cpu": 10, "memory": 10000, "gpu": 0}

    _, res = await create_rp(payload, sanic_client)
    assert res.status_code == 201
    created_pool = res.json
    resource_pool_id = created_pool["id"]
    class_id = created_pool["classes"][0]["id"]

    repo = ResourceRequestsRepo(app_manager_instance.config.db.async_session_maker)

    # Set limits but NO costs
    limits = ResourcePoolLimits(
        pool_id=resource_pool_id,
        total_limit=Credit.from_int(1000),
        user_limit=Credit.from_int(200),
    )
    await repo.set_resource_pool_limits(limits)

    # Insert some usage (though without costs it won't be calculated properly)
    current_time = datetime.now(UTC)
    monday = current_time - timedelta(days=current_time.weekday())
    monday = monday.replace(hour=12, minute=0, second=0, microsecond=0)

    one_hour_usage = timedelta(hours=1)
    usage_record = make_resources_request(
        date=monday,
        interval=one_hour_usage,
        cpu_request=1.0,
        memory_request="2048Mi",
        resource_class_id=class_id,
        resource_pool_id=resource_pool_id,
        user_id=regular_user.id,
    )
    await repo.insert_one(usage_record)

    _, res = await sanic_client.get("/api/data/resource_pools", headers=user_headers)
    assert res.status_code == 200
    assert len(res.json) > 0

    resource_pool = next((p for p in res.json if p["id"] == resource_pool_id), None)
    assert resource_pool is not None, "Resource pool not found in response"

    # credits_used should be 0
    assert resource_pool["credits_used"] == 0

    resource_class = resource_pool["classes"][0]

    # usage_hours_remaining should not exist in the response since it's None
    assert "usage_hours_remaining" not in resource_class
    # usage_hours_total should not exist in the response since it's None
    assert "usage_hours_total" not in resource_class


@pytest.mark.asyncio
@pytest.mark.xdist_group("sessions")
async def test_resource_pool_members_delete(
    sanic_client: SanicASGITestClient,
    admin_headers: dict[str, str],
    valid_resource_pool_payload: dict[str, Any],
    create_group,
    member_1_headers,
    member_1_user,
    cluster: KindCluster,
) -> None:
    valid_resource_pool_payload["default"] = False
    valid_resource_pool_payload["public"] = False
    _, res = await create_rp(valid_resource_pool_payload, sanic_client)
    assert res.status_code == 201
    rp = res.json

    group = await create_group(
        sanic_client,
        "test-del-group",
        admin=True,
        members=[{"id": member_1_user.id, "role": "viewer"}],
    )

    _, res = await sanic_client.post(
        f"/api/data/resource_pools/{rp['id']}/members",
        headers=admin_headers,
        json=[{"member_type": "group", "id": group["id"], "role": "group_viewer"}],
    )
    assert res.status_code == 201

    # member_1 can access the pool
    _, res = await sanic_client.get(
        f"/api/data/resource_pools/{rp['id']}",
        headers=member_1_headers,
    )
    assert res.status_code == 200

    # Delete the group from the pool
    _, res = await sanic_client.delete(
        f"/api/data/resource_pools/{rp['id']}/members/group/{group['id']}",
        headers=admin_headers,
    )
    assert res.status_code == 204

    # member_1 can no longer access the pool
    _, res = await sanic_client.get(
        f"/api/data/resource_pools/{rp['id']}",
        headers=member_1_headers,
    )
    assert res.status_code == 404


@pytest.mark.asyncio
@pytest.mark.xdist_group("sessions")
async def test_resource_pool_members_get_includes_role(
    sanic_client: SanicASGITestClient,
    admin_headers: dict[str, str],
    valid_resource_pool_payload: dict[str, Any],
    cluster: KindCluster,
) -> None:
    valid_resource_pool_payload["default"] = False
    valid_resource_pool_payload["public"] = False
    _, res = await create_rp(valid_resource_pool_payload, sanic_client)
    assert res.status_code == 201
    rp = res.json

    _, res = await sanic_client.get("/api/data/users", headers=admin_headers)
    existing_users = res.json
    user = existing_users[1]

    _, res = await sanic_client.post(
        f"/api/data/resource_pools/{rp['id']}/members",
        headers=admin_headers,
        json=[{"member_type": "user", "id": user["id"], "role": "viewer"}],
    )
    assert res.status_code == 201
    assert "email" in res.json[0]

    _, res = await sanic_client.get(
        f"/api/data/resource_pools/{rp['id']}/members",
        headers=admin_headers,
    )
    assert res.status_code == 200
    members = res.json
    assert len(members) == 1
    assert members[0]["member_type"] == "user"
    assert members[0]["id"] == user["id"]
    assert members[0]["role"] == "viewer"
    assert "email" in members[0]


@pytest.mark.asyncio
@pytest.mark.xdist_group("sessions")
async def test_resource_pool_users_resolved_via_authz_empty_for_public(
    sanic_client: SanicASGITestClient,
    admin_headers: dict[str, str],
    valid_resource_pool_payload: dict[str, Any],
    cluster: KindCluster,
) -> None:
    valid_resource_pool_payload["default"] = False
    valid_resource_pool_payload["public"] = True
    _, res = await create_rp(valid_resource_pool_payload, sanic_client)
    assert res.status_code == 201
    rp = res.json

    _, res = await sanic_client.get(
        f"/api/data/resource_pools/{rp['id']}/users",
        headers=admin_headers,
    )
    assert res.status_code == 200
    assert res.json == []


@pytest.mark.asyncio
@pytest.mark.xdist_group("sessions")
async def test_resource_pool_members_empty_array(
    sanic_client: SanicASGITestClient,
    admin_headers: dict[str, str],
    valid_resource_pool_payload: dict[str, Any],
    cluster: KindCluster,
) -> None:
    valid_resource_pool_payload["default"] = False
    valid_resource_pool_payload["public"] = False
    _, res = await create_rp(valid_resource_pool_payload, sanic_client)
    assert res.status_code == 201
    rp = res.json

    # POST empty array should succeed and return 201
    _, res = await sanic_client.post(
        f"/api/data/resource_pools/{rp['id']}/members",
        headers=admin_headers,
        json=[],
    )
    assert res.status_code == 201
    assert res.json == []

    # PUT empty array should succeed and return 200
    _, res = await sanic_client.put(
        f"/api/data/resource_pools/{rp['id']}/members",
        headers=admin_headers,
        json=[],
    )
    assert res.status_code == 200
    assert res.json == []

    # PUT empty array on /users should also succeed
    _, res = await sanic_client.put(
        f"/api/data/resource_pools/{rp['id']}/users",
        headers=admin_headers,
        json=[],
    )
    assert res.status_code == 200
    assert res.json == []


@pytest.mark.asyncio
@pytest.mark.xdist_group("sessions")
async def test_resource_pool_users_put_syncs_authz(
    sanic_client: SanicASGITestClient,
    admin_headers: dict[str, str],
    valid_resource_pool_payload: dict[str, Any],
    member_1_user,
    member_1_headers,
    member_2_user,
    member_2_headers,
    cluster: KindCluster,
) -> None:
    valid_resource_pool_payload["default"] = False
    valid_resource_pool_payload["public"] = False
    _, res = await create_rp(valid_resource_pool_payload, sanic_client)
    assert res.status_code == 201
    rp = res.json

    # Add user1 to the pool
    _, res = await sanic_client.post(
        f"/api/data/resource_pools/{rp['id']}/users",
        headers=admin_headers,
        json=[{"id": member_1_user.id}],
    )
    assert res.status_code == 201

    # Verify user1 can access
    _, res = await sanic_client.get(
        f"/api/data/resource_pools/{rp['id']}",
        headers=member_1_headers,
    )
    assert res.status_code == 200

    # PUT replace with only user2
    _, res = await sanic_client.put(
        f"/api/data/resource_pools/{rp['id']}/users",
        headers=admin_headers,
        json=[{"id": member_2_user.id}],
    )
    assert res.status_code == 200

    # Verify user1 can NO LONGER access
    _, res = await sanic_client.get(
        f"/api/data/resource_pools/{rp['id']}",
        headers=member_1_headers,
    )
    assert res.status_code == 404

    # Verify user2 CAN access
    _, res = await sanic_client.get(
        f"/api/data/resource_pools/{rp['id']}",
        headers=member_2_headers,
    )
    assert res.status_code == 200


@pytest.mark.asyncio
@pytest.mark.xdist_group("sessions")
async def test_resource_pool_members_put_replaces_prohibited(
    sanic_client: SanicASGITestClient,
    admin_headers: dict[str, str],
    valid_resource_pool_payload: dict[str, Any],
    member_1_user,
    member_1_headers,
    cluster: KindCluster,
) -> None:
    valid_resource_pool_payload["default"] = False
    valid_resource_pool_payload["public"] = False
    _, res = await create_rp(valid_resource_pool_payload, sanic_client)
    assert res.status_code == 201
    rp = res.json

    # Add user1 as viewer
    _, res = await sanic_client.post(
        f"/api/data/resource_pools/{rp['id']}/members",
        headers=admin_headers,
        json=[{"member_type": "user", "id": member_1_user.id, "role": "viewer"}],
    )
    assert res.status_code == 201

    # Verify user1 can access
    _, res = await sanic_client.get(
        f"/api/data/resource_pools/{rp['id']}",
        headers=member_1_headers,
    )
    assert res.status_code == 200

    # PUT replace with user1 as prohibited
    _, res = await sanic_client.put(
        f"/api/data/resource_pools/{rp['id']}/members",
        headers=admin_headers,
        json=[{"member_type": "user", "id": member_1_user.id, "role": "prohibited"}],
    )
    assert res.status_code == 200
    assert "email" in res.json[0]

    # Verify GET /members shows prohibited
    _, res = await sanic_client.get(
        f"/api/data/resource_pools/{rp['id']}/members",
        headers=admin_headers,
    )
    assert res.status_code == 200
    members = res.json
    assert len(members) == 1
    assert members[0]["role"] == "prohibited"
    assert "email" in members[0]

    # Verify user1 can NO LONGER access
    _, res = await sanic_client.get(
        f"/api/data/resource_pools/{rp['id']}",
        headers=member_1_headers,
    )
    assert res.status_code == 404

    # PUT replace back with viewer
    _, res = await sanic_client.put(
        f"/api/data/resource_pools/{rp['id']}/members",
        headers=admin_headers,
        json=[{"member_type": "user", "id": member_1_user.id, "role": "viewer"}],
    )
    assert res.status_code == 200

    # Verify user1 can access again
    _, res = await sanic_client.get(
        f"/api/data/resource_pools/{rp['id']}",
        headers=member_1_headers,
    )
    assert res.status_code == 200


@pytest.mark.asyncio
@pytest.mark.xdist_group("sessions")
async def test_resource_pool_members_put_mixed_types(
    sanic_client: SanicASGITestClient,
    admin_headers: dict[str, str],
    valid_resource_pool_payload: dict[str, Any],
    create_group,
    create_project,
    member_1_user,
    cluster: KindCluster,
) -> None:
    valid_resource_pool_payload["default"] = False
    valid_resource_pool_payload["public"] = False
    _, res = await create_rp(valid_resource_pool_payload, sanic_client)
    assert res.status_code == 201
    rp = res.json

    group = await create_group(sanic_client, "test-mixed-group", admin=True)
    project = await create_project(sanic_client, "test-mixed-project", admin=True)

    # PUT with user + group + project
    _, res = await sanic_client.put(
        f"/api/data/resource_pools/{rp['id']}/members",
        headers=admin_headers,
        json=[
            {"member_type": "user", "id": member_1_user.id, "role": "viewer"},
            {"member_type": "group", "id": group["id"], "role": "group_viewer"},
            {"member_type": "project", "id": project["id"], "role": "project_viewer"},
        ],
    )
    assert res.status_code == 200
    members = res.json
    assert len(members) == 3
    types = {m["member_type"] for m in members}
    assert types == {"user", "group", "project"}
    for m in members:
        if m["member_type"] == "user":
            assert "email" in m
        elif m["member_type"] == "group":
            assert m["slug"] == "test-mixed-group"
            assert m["name"] == "test-mixed-group"
        elif m["member_type"] == "project":
            assert m["namespace"] == "admin.doe/test-mixed-project"
            assert m["name"] == "test-mixed-project"


@pytest.mark.asyncio
@pytest.mark.xdist_group("sessions")
async def test_resource_pool_members_add_user_via_members(
    sanic_client: SanicASGITestClient,
    admin_headers: dict[str, str],
    valid_resource_pool_payload: dict[str, Any],
    member_1_user,
    member_1_headers,
    cluster: KindCluster,
) -> None:
    valid_resource_pool_payload["default"] = False
    valid_resource_pool_payload["public"] = False
    _, res = await create_rp(valid_resource_pool_payload, sanic_client)
    assert res.status_code == 201
    rp = res.json

    # Add user via /members (not legacy /users)
    _, res = await sanic_client.post(
        f"/api/data/resource_pools/{rp['id']}/members",
        headers=admin_headers,
        json=[{"member_type": "user", "id": member_1_user.id, "role": "viewer"}],
    )
    assert res.status_code == 201
    assert "email" in res.json[0]

    # User should be able to access
    _, res = await sanic_client.get(
        f"/api/data/resource_pools/{rp['id']}",
        headers=member_1_headers,
    )
    assert res.status_code == 200


@pytest.mark.asyncio
@pytest.mark.xdist_group("sessions")
async def test_resource_pool_members_get_single_member(
    sanic_client: SanicASGITestClient,
    admin_headers: dict[str, str],
    valid_resource_pool_payload: dict[str, Any],
    create_group,
    cluster: KindCluster,
) -> None:
    valid_resource_pool_payload["default"] = False
    valid_resource_pool_payload["public"] = False
    _, res = await create_rp(valid_resource_pool_payload, sanic_client)
    assert res.status_code == 201
    rp = res.json

    group = await create_group(sanic_client, "test-single-group", admin=True)

    _, res = await sanic_client.post(
        f"/api/data/resource_pools/{rp['id']}/members",
        headers=admin_headers,
        json=[{"member_type": "group", "id": group["id"], "role": "group_viewer"}],
    )
    assert res.status_code == 201
    assert res.json[0]["slug"] == "test-single-group"
    assert res.json[0]["name"] == "test-single-group"

    # GET single member
    _, res = await sanic_client.get(
        f"/api/data/resource_pools/{rp['id']}/members/group/{group['id']}",
        headers=admin_headers,
    )
    assert res.status_code == 200
    assert res.json["member_type"] == "group"
    assert res.json["id"] == group["id"]
    assert res.json["slug"] == "test-single-group"
    assert res.json["name"] == "test-single-group"

    # GET non-existent member
    _, res = await sanic_client.get(
        f"/api/data/resource_pools/{rp['id']}/members/user/nonexistent",
        headers=admin_headers,
    )
    assert res.status_code == 404


@pytest.mark.asyncio
@pytest.mark.xdist_group("sessions")
async def test_resource_pool_members_add_nonexistent_group(
    sanic_client: SanicASGITestClient,
    admin_headers: dict[str, str],
    valid_resource_pool_payload: dict[str, Any],
    cluster: KindCluster,
) -> None:
    valid_resource_pool_payload["default"] = False
    valid_resource_pool_payload["public"] = False
    _, res = await create_rp(valid_resource_pool_payload, sanic_client)
    assert res.status_code == 201
    rp = res.json

    fake_group_id = str(ULID())
    _, res = await sanic_client.post(
        f"/api/data/resource_pools/{rp['id']}/members",
        headers=admin_headers,
        json=[{"member_type": "group", "id": fake_group_id, "role": "group_viewer"}],
    )
    assert res.status_code == 404


@pytest.mark.asyncio
@pytest.mark.xdist_group("sessions")
async def test_resource_pool_members_add_nonexistent_project(
    sanic_client: SanicASGITestClient,
    admin_headers: dict[str, str],
    valid_resource_pool_payload: dict[str, Any],
    cluster: KindCluster,
) -> None:
    valid_resource_pool_payload["default"] = False
    valid_resource_pool_payload["public"] = False
    _, res = await create_rp(valid_resource_pool_payload, sanic_client)
    assert res.status_code == 201
    rp = res.json

    fake_project_id = str(ULID())
    _, res = await sanic_client.post(
        f"/api/data/resource_pools/{rp['id']}/members",
        headers=admin_headers,
        json=[{"member_type": "project", "id": fake_project_id, "role": "project_viewer"}],
    )
    assert res.status_code == 404


@pytest.mark.asyncio
@pytest.mark.xdist_group("sessions")
async def test_resource_pool_members_add_prohibited_group(
    sanic_client: SanicASGITestClient,
    admin_headers: dict[str, str],
    valid_resource_pool_payload: dict[str, Any],
    create_group,
    cluster: KindCluster,
) -> None:
    valid_resource_pool_payload["default"] = False
    valid_resource_pool_payload["public"] = False
    _, res = await create_rp(valid_resource_pool_payload, sanic_client)
    assert res.status_code == 201
    rp = res.json

    group = await create_group(sanic_client, "test-prohibited-group", admin=True)

    _, res = await sanic_client.post(
        f"/api/data/resource_pools/{rp['id']}/members",
        headers=admin_headers,
        json=[{"member_type": "group", "id": group["id"], "role": "prohibited"}],
    )
    assert res.status_code == 422


@pytest.mark.asyncio
@pytest.mark.xdist_group("sessions")
async def test_resource_pool_members_delete_user_inherited_access(
    sanic_client: SanicASGITestClient,
    admin_headers: dict[str, str],
    valid_resource_pool_payload: dict[str, Any],
    create_group,
    member_1_user,
    member_1_headers,
    cluster: KindCluster,
) -> None:
    valid_resource_pool_payload["default"] = False
    valid_resource_pool_payload["public"] = False
    _, res = await create_rp(valid_resource_pool_payload, sanic_client)
    assert res.status_code == 201
    rp = res.json

    group = await create_group(
        sanic_client,
        "test-inherited-group",
        admin=True,
        members=[{"id": member_1_user.id, "role": "viewer"}],
    )

    # Add group to pool
    _, res = await sanic_client.post(
        f"/api/data/resource_pools/{rp['id']}/members",
        headers=admin_headers,
        json=[{"member_type": "group", "id": group["id"], "role": "group_viewer"}],
    )
    assert res.status_code == 201

    # member_1 has inherited access
    _, res = await sanic_client.get(
        f"/api/data/resource_pools/{rp['id']}",
        headers=member_1_headers,
    )
    assert res.status_code == 200

    # Try to DELETE the user directly (they only have inherited access)
    _, res = await sanic_client.delete(
        f"/api/data/resource_pools/{rp['id']}/members/user/{member_1_user.id}",
        headers=admin_headers,
    )
    # Should return 204 because user is not a direct member
    assert res.status_code == 204

    # member_1 should STILL have access through the group
    _, res = await sanic_client.get(
        f"/api/data/resource_pools/{rp['id']}",
        headers=member_1_headers,
    )
    assert res.status_code == 200


@pytest.mark.asyncio
@pytest.mark.xdist_group("sessions")
async def test_resource_pool_members_put_preserves_admin(
    sanic_client: SanicASGITestClient,
    admin_headers: dict[str, str],
    valid_resource_pool_payload: dict[str, Any],
    create_group,
    member_1_user,
    member_1_headers,
    cluster: KindCluster,
) -> None:
    valid_resource_pool_payload["default"] = False
    valid_resource_pool_payload["public"] = False
    _, res = await create_rp(valid_resource_pool_payload, sanic_client)
    assert res.status_code == 201
    rp = res.json

    group = await create_group(sanic_client, "test-admin-preserve-group", admin=True)

    # Add user1 as direct viewer
    _, res = await sanic_client.post(
        f"/api/data/resource_pools/{rp['id']}/members",
        headers=admin_headers,
        json=[{"member_type": "user", "id": member_1_user.id, "role": "viewer"}],
    )
    assert res.status_code == 201

    # user1 can access
    _, res = await sanic_client.get(
        f"/api/data/resource_pools/{rp['id']}",
        headers=member_1_headers,
    )
    assert res.status_code == 200

    # Admin can access (inherited admin permission)
    _, res = await sanic_client.get(
        f"/api/data/resource_pools/{rp['id']}",
        headers=admin_headers,
    )
    assert res.status_code == 200

    # PUT replace with only the group
    _, res = await sanic_client.put(
        f"/api/data/resource_pools/{rp['id']}/members",
        headers=admin_headers,
        json=[{"member_type": "group", "id": group["id"], "role": "group_viewer"}],
    )
    assert res.status_code == 200

    # user1 should NO LONGER have access (direct relation removed)
    _, res = await sanic_client.get(
        f"/api/data/resource_pools/{rp['id']}",
        headers=member_1_headers,
    )
    assert res.status_code == 404

    # Admin should STILL have access (inherited admin relation not corrupted)
    _, res = await sanic_client.get(
        f"/api/data/resource_pools/{rp['id']}",
        headers=admin_headers,
    )
    assert res.status_code == 200


@pytest.mark.asyncio
@pytest.mark.xdist_group("sessions")
async def test_resource_pool_members_malformed_discriminator(
    sanic_client: SanicASGITestClient,
    admin_headers: dict[str, str],
    valid_resource_pool_payload: dict[str, Any],
    cluster: KindCluster,
) -> None:
    valid_resource_pool_payload["default"] = False
    valid_resource_pool_payload["public"] = False
    _, res = await create_rp(valid_resource_pool_payload, sanic_client)
    assert res.status_code == 201
    rp = res.json

    # Missing member_type
    _, res = await sanic_client.post(
        f"/api/data/resource_pools/{rp['id']}/members",
        headers=admin_headers,
        json=[{"id": "some-id", "role": "viewer"}],
    )
    assert res.status_code == 422

    # Invalid member_type
    _, res = await sanic_client.post(
        f"/api/data/resource_pools/{rp['id']}/members",
        headers=admin_headers,
        json=[{"member_type": "invalid", "id": "some-id", "role": "viewer"}],
    )
    assert res.status_code == 422


@pytest.mark.asyncio
@pytest.mark.xdist_group("sessions")
async def test_resource_pool_members_unknown_role(
    sanic_client: SanicASGITestClient,
    admin_headers: dict[str, str],
    valid_resource_pool_payload: dict[str, Any],
    member_1_user,
    cluster: KindCluster,
) -> None:
    valid_resource_pool_payload["default"] = False
    valid_resource_pool_payload["public"] = False
    _, res = await create_rp(valid_resource_pool_payload, sanic_client)
    assert res.status_code == 201
    rp = res.json

    # Unknown role "view" (typo) should be rejected
    _, res = await sanic_client.post(
        f"/api/data/resource_pools/{rp['id']}/members",
        headers=admin_headers,
        json=[{"member_type": "user", "id": member_1_user.id, "role": "view"}],
    )
    assert res.status_code == 422


@pytest.mark.asyncio
@pytest.mark.xdist_group("sessions")
async def test_resource_pool_members_delete_nonexistent_group(
    sanic_client: SanicASGITestClient,
    admin_headers: dict[str, str],
    valid_resource_pool_payload: dict[str, Any],
    cluster: KindCluster,
) -> None:
    valid_resource_pool_payload["default"] = False
    valid_resource_pool_payload["public"] = False
    _, res = await create_rp(valid_resource_pool_payload, sanic_client)
    assert res.status_code == 201
    rp = res.json

    fake_group_id = str(ULID())
    _, res = await sanic_client.delete(
        f"/api/data/resource_pools/{rp['id']}/members/group/{fake_group_id}",
        headers=admin_headers,
    )
    assert res.status_code == 204


@pytest.mark.asyncio
@pytest.mark.xdist_group("sessions")
async def test_resource_pool_members_delete_nonexistent_project(
    sanic_client: SanicASGITestClient,
    admin_headers: dict[str, str],
    valid_resource_pool_payload: dict[str, Any],
    cluster: KindCluster,
) -> None:
    valid_resource_pool_payload["default"] = False
    valid_resource_pool_payload["public"] = False
    _, res = await create_rp(valid_resource_pool_payload, sanic_client)
    assert res.status_code == 201
    rp = res.json

    fake_project_id = str(ULID())
    _, res = await sanic_client.delete(
        f"/api/data/resource_pools/{rp['id']}/members/project/{fake_project_id}",
        headers=admin_headers,
    )
    assert res.status_code == 204


# --- Integration Group API Tests (D1-D3) ---


async def _complete_oauth_flow(
    test_client: SanicASGITestClient,
    provider_id: str,
    user_headers: dict[str, str],
) -> None:
    """Helper to complete a dummy OAuth2 authorization flow for a given provider."""
    _, res = await test_client.get(f"/api/data/oauth2/providers/{provider_id}/authorize", headers=user_headers)
    assert res.status_code == 302, res.text
    location = res.headers["location"]
    state = parse_qs(urlparse(location).query)["state"][0]
    _, res = await test_client.get(f"/api/data/oauth2/callback?state={state}")
    assert res.status_code == 200, res.text


@pytest.mark.asyncio
@pytest.mark.xdist_group("sessions")
async def test_post_resource_pool_with_remote_grants_connected_users(
    sanic_client: SanicASGITestClient,
    app_manager_instance: "DependencyManager",
    admin_headers: dict[str, str],
    user_headers: dict[str, str],
    regular_user: UserInfo,
    cluster: KindCluster,
) -> None:
    # Set up dummy OAuth client so the flow works
    app_manager_instance.oauth_http_client_factory.create_client = create_dummy_oauth_client

    # Create provider
    provider_payload = {
        "id": "d1-provider",
        "kind": "gitlab",
        "client_id": "cid",
        "client_secret": "secret",
        "display_name": "D1 Provider",
        "scope": "api",
        "url": "https://example.org",
        "use_pkce": False,
    }
    _, res = await sanic_client.post("/api/data/oauth2/providers", headers=admin_headers, json=provider_payload)
    assert res.status_code == 201, res.text
    provider_id = provider_payload["id"]

    # Regular user connects to provider
    await _complete_oauth_flow(sanic_client, provider_id, user_headers)

    # Admin creates linked RP
    rp_payload = {
        "name": "d1-rp",
        "classes": [
            {
                "cpu": 1,
                "memory": 10,
                "gpu": 0,
                "name": "class1",
                "max_storage": 100,
                "default_storage": 1,
                "default": True,
                "node_affinities": [],
                "tolerations": [],
            }
        ],
        "quota": {"cpu": 100, "memory": 100, "gpu": 0},
        "default": False,
        "public": False,
        "remote": {
            "kind": "firecrest",
            "provider_id": provider_id,
            "api_url": "https://example.org",
            "system_name": "sys",
        },
    }
    _, res = await create_rp(rp_payload, sanic_client)
    assert res.status_code == 201, res.text
    rp = res.json

    # Regular user can now see the RP
    _, res = await sanic_client.get("/api/data/resource_pools", headers=user_headers)
    assert res.status_code == 200, res.text
    rp_ids = {r["id"] for r in res.json}
    assert rp["id"] in rp_ids

    # Cleanup
    _, res = await sanic_client.delete(f"/api/data/resource_pools/{rp['id']}", headers=admin_headers)
    assert res.status_code == 204, res.text


@pytest.mark.asyncio
@pytest.mark.xdist_group("sessions")
async def test_patch_resource_pool_remote_change_swaps_access(
    sanic_client: SanicASGITestClient,
    app_manager_instance: "DependencyManager",
    admin_headers: dict[str, str],
    user_headers: dict[str, str],
    member_1_headers: dict[str, str],
    regular_user: UserInfo,
    member_1_user: UserInfo,
    cluster: KindCluster,
) -> None:
    app_manager_instance.oauth_http_client_factory.create_client = create_dummy_oauth_client

    # Create two providers
    p1_payload = {
        "id": "d3-p1",
        "kind": "gitlab",
        "client_id": "c1",
        "client_secret": "s1",
        "display_name": "D3 P1",
        "scope": "api",
        "url": "https://example.org",
        "use_pkce": False,
    }
    p2_payload = {
        "id": "d3-p2",
        "kind": "gitlab",
        "client_id": "c2",
        "client_secret": "s2",
        "display_name": "D3 P2",
        "scope": "api",
        "url": "https://example.org",
        "use_pkce": False,
    }
    _, res = await sanic_client.post("/api/data/oauth2/providers", headers=admin_headers, json=p1_payload)
    assert res.status_code == 201, res.text
    _, res = await sanic_client.post("/api/data/oauth2/providers", headers=admin_headers, json=p2_payload)
    assert res.status_code == 201, res.text

    # Connect regular_user to P1 and member_1 to P2
    await _complete_oauth_flow(sanic_client, p1_payload["id"], user_headers)
    await _complete_oauth_flow(sanic_client, p2_payload["id"], member_1_headers)

    # Admin creates RP linked to P1
    rp_payload = {
        "name": "d3-rp",
        "classes": [
            {
                "cpu": 1,
                "memory": 10,
                "gpu": 0,
                "name": "class1",
                "max_storage": 100,
                "default_storage": 1,
                "default": True,
                "node_affinities": [],
                "tolerations": [],
            }
        ],
        "quota": {"cpu": 100, "memory": 100, "gpu": 0},
        "default": False,
        "public": False,
        "remote": {
            "kind": "firecrest",
            "provider_id": p1_payload["id"],
            "api_url": "https://example.org",
            "system_name": "sys",
        },
    }
    _, res = await create_rp(rp_payload, sanic_client)
    assert res.status_code == 201, res.text
    rp = res.json

    # regular_user can see RP; member_1 cannot
    _, res = await sanic_client.get("/api/data/resource_pools", headers=user_headers)
    assert res.status_code == 200, res.text
    assert rp["id"] in {r["id"] for r in res.json}

    _, res = await sanic_client.get("/api/data/resource_pools", headers=member_1_headers)
    assert res.status_code == 200, res.text
    assert rp["id"] not in {r["id"] for r in res.json}

    # Admin patches RP to P2
    patch = {
        "remote": {
            "kind": "firecrest",
            "provider_id": p2_payload["id"],
            "api_url": "https://example.org",
            "system_name": "sys2",
        }
    }
    _, res = await sanic_client.patch(f"/api/data/resource_pools/{rp['id']}", headers=admin_headers, json=patch)
    assert res.status_code == 200, res.text

    # regular_user can no longer see RP; member_1 can
    _, res = await sanic_client.get("/api/data/resource_pools", headers=user_headers)
    assert res.status_code == 200, res.text
    assert rp["id"] not in {r["id"] for r in res.json}

    _, res = await sanic_client.get("/api/data/resource_pools", headers=member_1_headers)
    assert res.status_code == 200, res.text
    assert rp["id"] in {r["id"] for r in res.json}

    # Cleanup
    _, res = await sanic_client.delete(f"/api/data/resource_pools/{rp['id']}", headers=admin_headers)
    assert res.status_code == 204, res.text


@pytest.mark.asyncio
@pytest.mark.xdist_group("sessions")  # Needs to run on the same worker as the rest of the sessions tests
async def test_get_group_resource_pools(
    sanic_client: SanicASGITestClient,
    admin_headers: dict[str, str],
    valid_resource_pool_payload: dict[str, Any],
    create_group,
    member_1_headers,
    member_1_user,
    member_2_user,
    member_2_headers,
    cluster: KindCluster,
) -> None:
    # Create public and private resource pools
    resource_pool_public = deepcopy(valid_resource_pool_payload)
    resource_pool_public["default"] = False
    resource_pool_public["public"] = True
    _, res = await create_rp(resource_pool_public, sanic_client)
    assert res.status_code == 201

    resource_pool_private = deepcopy(valid_resource_pool_payload)
    resource_pool_private["default"] = False
    resource_pool_private["public"] = False
    _, res = await create_rp(resource_pool_private, sanic_client)
    assert res.status_code == 201
    rp_private = res.json

    group = await create_group(
        sanic_client, "test-pool-group", admin=True, members=[{"id": member_1_user.id, "role": "viewer"}]
    )

    # Check that the route does not return the public resource pool if not explicitly added to the group
    _, response = await sanic_client.get(f"/api/data/groups/{group['slug']}/resource_pools", headers=member_1_headers)
    assert response.status_code == 200
    group_rps = response.json
    assert len(group_rps) == 0

    # Add the group to the private resource pool via /members
    member_payload = [{"member_type": "group", "id": group["id"], "role": "group_viewer"}]
    _, res = await sanic_client.post(
        f"/api/data/resource_pools/{rp_private['id']}/members",
        headers=admin_headers,
        json=member_payload,
    )
    assert res.status_code == 201
    assert res.json[0]["slug"] == "test-pool-group"
    assert res.json[0]["name"] == "test-pool-group"

    # GET /groups/{slug}/resource_pools should now return the private resource pool
    _, response = await sanic_client.get(f"/api/data/groups/{group['slug']}/resource_pools", headers=member_1_headers)
    assert response.status_code == 200
    group_rps = response.json
    assert len(group_rps) == 1
    assert {rp["id"] for rp in group_rps} == {rp_private["id"]}

    # Check that a user not in the group gets a 404 error
    _, response = await sanic_client.get(f"/api/data/groups/{group['slug']}/resource_pools", headers=member_2_headers)
    assert response.status_code == 404

    # Test route with a non-existent group slug
    _, response = await sanic_client.get("/api/data/groups/nonexistent-group/resource_pools", headers=member_1_headers)
    assert response.status_code == 404


@pytest.mark.asyncio
async def test_preemptible_classes_require_a_quota(
    sanic_client: SanicASGITestClient,
    admin_headers: dict[str, str],
    valid_resource_pool_payload: dict[str, Any],
) -> None:
    del valid_resource_pool_payload["quota"]
    valid_resource_pool_payload["classes"][1]["preemptible"] = True
    _, res = await create_rp(valid_resource_pool_payload, sanic_client)
    assert res.status_code == 422, res.text

    valid_resource_pool_payload["classes"][1]["preemptible"] = False
    _, res = await create_rp(valid_resource_pool_payload, sanic_client)
    assert res.status_code == 201, res.text
    rp = res.json
    rc = next(c for c in rp["classes"] if not c["default"])

    new_class = dict(valid_resource_pool_payload["classes"][1], name="new-class", preemptible=True)
    _, res = await sanic_client.post(
        f"/api/data/resource_pools/{rp['id']}/classes", headers=admin_headers, json=new_class
    )
    assert res.status_code == 422, res.text

    _, res = await sanic_client.patch(
        f"/api/data/resource_pools/{rp['id']}/classes/{rc['id']}", headers=admin_headers, json={"preemptible": True}
    )
    assert res.status_code == 422, res.text

    _, res = await sanic_client.patch(
        f"/api/data/resource_pools/{rp['id']}",
        headers=admin_headers,
        json={"classes": [{"id": rc["id"], "preemptible": True}]},
    )
    assert res.status_code == 422, res.text

    _, res = await sanic_client.get(f"/api/data/resource_pools/{rp['id']}", headers=admin_headers)
    assert res.status_code == 200, res.text
    assert len(res.json["classes"]) == len(rp["classes"])
    assert not any(c["preemptible"] for c in res.json["classes"])
