import pytest
from sanic_testing.testing import SanicASGITestClient
from ulid import ULID

from renku_data_services.users.models import UserInfo
from test.bases.renku_data_services.data_api.utils import merge_headers


@pytest.mark.asyncio
async def test_post_project_storage(
    sanic_client: SanicASGITestClient,
    admin_headers: dict[str, str],
    user_headers: dict[str, str],
    regular_user: UserInfo,
    create_project,
    create_resource_pool,
    create_storage_quota,
) -> None:
    project = await create_project(sanic_client, name="Test Project")
    project_id = project["id"]

    rp = await create_resource_pool(admin=True, public=False)
    rp_id = rp["id"]
    _, res = await sanic_client.post(
        f"/api/data/resource_pools/{rp_id}/members",
        headers=admin_headers,
        json=[{"member_type": "user", "id": regular_user.id, "role": "viewer"}],
    )

    sq = await create_storage_quota(resource_pool_id=rp_id)
    sq_id = sq["id"]

    payload = {"project_id": project_id, "storage_quota_id": sq_id, "requested_size": 16, "mount_path": "store"}

    _, res = await sanic_client.post("/api/data/storages", headers=user_headers, json=payload)

    assert res.status_code == 201, res.text
    assert res.json is not None
    result = res.json
    assert isinstance(result.get("id"), str) and result.get("id") != ""
    assert result.get("project_id") == project_id
    assert result.get("storage_quota_id") == sq_id
    assert result.get("requested_size") == 16
    assert result.get("actual_size") is None
    assert result.get("mount_path") == "store"
    assert result.get("k8s_pvc_name") is None
    assert result.get("k8s_pvc_status") is None
    assert isinstance(result.get("creation_date"), str) and result.get("creation_date") != ""
    assert isinstance(result.get("updated_at"), str) and result.get("updated_at") != ""


@pytest.mark.asyncio
async def test_post_project_storage_unauthenticated(
    sanic_client: SanicASGITestClient,
    create_project,
    create_resource_pool,
    create_storage_quota,
) -> None:
    project = await create_project(sanic_client, name="Test Project")
    project_id = project["id"]

    rp = await create_resource_pool(admin=True, public=True)
    rp_id = rp["id"]

    sq = await create_storage_quota(resource_pool_id=rp_id)
    sq_id = sq["id"]

    payload = {"project_id": project_id, "storage_quota_id": sq_id, "requested_size": 16, "mount_path": "store"}

    _, res = await sanic_client.post("/api/data/storages", json=payload)

    assert res.status_code == 401, res.text


@pytest.mark.asyncio
async def test_post_project_storage_forbidden(
    sanic_client: SanicASGITestClient,
    user_headers: dict[str, str],
    regular_user: UserInfo,
    create_project,
    create_resource_pool,
    create_storage_quota,
) -> None:
    project = await create_project(
        sanic_client, name="Test Project", admin=True, members=[{"id": regular_user.id, "role": "editor"}]
    )
    project_id = project["id"]

    rp = await create_resource_pool(admin=True, public=True)
    rp_id = rp["id"]

    sq = await create_storage_quota(resource_pool_id=rp_id)
    sq_id = sq["id"]

    payload = {"project_id": project_id, "storage_quota_id": sq_id, "requested_size": 16, "mount_path": "store"}

    _, res = await sanic_client.post("/api/data/storages", headers=user_headers, json=payload)

    assert res.status_code == 403, res.text


@pytest.mark.asyncio
async def test_post_project_storage_no_duplicates(
    sanic_client: SanicASGITestClient,
    admin_headers: dict[str, str],
    user_headers: dict[str, str],
    regular_user: UserInfo,
    create_project,
    create_resource_pool,
    create_storage_quota,
) -> None:
    project = await create_project(sanic_client, name="Test Project")
    project_id = project["id"]

    rp = await create_resource_pool(admin=True, public=False)
    rp_id = rp["id"]
    _, res = await sanic_client.post(
        f"/api/data/resource_pools/{rp_id}/members",
        headers=admin_headers,
        json=[{"member_type": "user", "id": regular_user.id, "role": "viewer"}],
    )

    sq = await create_storage_quota(resource_pool_id=rp_id)
    sq_id = sq["id"]

    payload = {"project_id": project_id, "storage_quota_id": sq_id, "requested_size": 16, "mount_path": "store"}
    _, res = await sanic_client.post("/api/data/storages", headers=user_headers, json=payload)
    assert res.status_code == 201, res.text

    _, res = await sanic_client.post("/api/data/storages", headers=user_headers, json=payload)

    assert res.status_code == 422, res.text


@pytest.mark.asyncio
@pytest.mark.parametrize("size", [0, -1, 8589934592])
async def test_post_project_storage_invalid_size(
    sanic_client: SanicASGITestClient,
    admin_headers: dict[str, str],
    user_headers: dict[str, str],
    regular_user: UserInfo,
    create_project,
    create_resource_pool,
    create_storage_quota,
    size: int,
) -> None:
    project = await create_project(sanic_client, name="Test Project")
    project_id = project["id"]

    rp = await create_resource_pool(admin=True, public=False)
    rp_id = rp["id"]
    _, res = await sanic_client.post(
        f"/api/data/resource_pools/{rp_id}/members",
        headers=admin_headers,
        json=[{"member_type": "user", "id": regular_user.id, "role": "viewer"}],
    )

    sq = await create_storage_quota(resource_pool_id=rp_id)
    sq_id = sq["id"]

    payload = {"project_id": project_id, "storage_quota_id": sq_id, "requested_size": size, "mount_path": "store"}

    _, res = await sanic_client.post("/api/data/storages", headers=user_headers, json=payload)

    assert res.status_code == 422, res.text
    assert "requested_size" in res.json.get("error", {}).get("message")


@pytest.mark.asyncio
async def test_get_all_project_storages_as_admin(
    sanic_client: SanicASGITestClient, admin_headers: dict[str, str], create_project, create_project_storage
) -> None:
    project_1 = await create_project(sanic_client, name="Test Project 1")
    project_2 = await create_project(sanic_client, name="Test Project 2")

    ps_1 = await create_project_storage(project_id=project_1["id"])
    ps_2 = await create_project_storage(project_id=project_2["id"])

    _, res = await sanic_client.get("/api/data/storages", headers=admin_headers)

    assert res.status_code == 200, res.text
    assert res.json is not None
    assert isinstance(res.json, list)
    result = res.json
    assert len(result) == 2
    assert result == [ps_1, ps_2]


@pytest.mark.asyncio
async def test_get_all_project_storages_visible(
    sanic_client: SanicASGITestClient,
    admin_headers: dict[str, str],
    user_headers: dict[str, str],
    regular_user: UserInfo,
    create_project,
    create_project_storage,
) -> None:
    project_1 = await create_project(
        sanic_client, name="Test Project 1", admin=True, members=[{"id": regular_user.id, "role": "viewer"}]
    )
    project_2 = await create_project(sanic_client, name="Test Project 2", admin=True)
    project_3 = await create_project(sanic_client, name="Test Project 3")

    ps_1 = await create_project_storage(project_id=project_1["id"], headers=admin_headers)  # visible
    _ps_2 = await create_project_storage(project_id=project_2["id"], headers=admin_headers)  # not visible
    ps_3 = await create_project_storage(project_id=project_3["id"])  # visible

    _, res = await sanic_client.get("/api/data/storages", headers=user_headers)

    assert res.status_code == 200, res.text
    assert res.json is not None
    assert isinstance(res.json, list)
    result = res.json
    assert len(result) == 2
    assert result == [ps_1, ps_3]


@pytest.mark.asyncio
async def test_get_project_storage(
    sanic_client: SanicASGITestClient,
    admin_headers: dict[str, str],
    user_headers: dict[str, str],
    regular_user: UserInfo,
    create_project,
    create_resource_pool,
    create_storage_quota,
    create_project_storage,
) -> None:
    project = await create_project(sanic_client, name="Test Project")
    project_id = project["id"]

    rp = await create_resource_pool(admin=True, public=False)
    rp_id = rp["id"]
    _, res = await sanic_client.post(
        f"/api/data/resource_pools/{rp_id}/members",
        headers=admin_headers,
        json=[{"member_type": "user", "id": regular_user.id, "role": "viewer"}],
    )

    sq = await create_storage_quota(resource_pool_id=rp_id)
    sq_id = sq["id"]

    ps = await create_project_storage(project_id=project_id, storage_quota_id=sq_id)
    ps_id = ps["id"]

    _, res = await sanic_client.get(f"/api/data/storages/{ps_id}", headers=user_headers)

    assert res.status_code == 200, res.text
    assert res.json is not None
    result = res.json
    assert result.get("id") == ps_id
    assert result.get("project_id") == project_id
    assert result.get("storage_quota_id") == sq_id
    assert result.get("requested_size") == 16
    assert result.get("actual_size") is None
    assert result.get("mount_path") == "store"
    assert result.get("k8s_pvc_name") is None
    assert result.get("k8s_pvc_status") is None
    assert isinstance(result.get("creation_date"), str) and result.get("creation_date") != ""
    assert isinstance(result.get("updated_at"), str) and result.get("updated_at") != ""


@pytest.mark.asyncio
async def test_get_project_storage_not_modified(
    sanic_client: SanicASGITestClient,
    user_headers: dict[str, str],
    create_project_storage,
) -> None:
    ps = await create_project_storage()
    ps_id = ps["id"]
    etag = ps["etag"]

    headers = merge_headers(user_headers, {"If-None-Match": etag})
    _, res = await sanic_client.get(f"/api/data/storages/{ps_id}", headers=headers)

    assert res.status_code == 304, res.text


@pytest.mark.asyncio
async def test_patch_project_storage(
    sanic_client: SanicASGITestClient,
    user_headers: dict[str, str],
    create_project_storage,
) -> None:
    ps = await create_project_storage()
    ps_id = ps["id"]
    etag = ps["etag"]

    headers = merge_headers(user_headers, {"If-Match": etag})
    payload = {"requested_size": 18, "mount_path": "scratch"}
    _, res = await sanic_client.patch(f"/api/data/storages/{ps_id}", headers=headers, json=payload)

    assert res.status_code == 200, res.text
    assert res.json is not None
    result = res.json
    assert result.get("requested_size") == 18
    assert result.get("mount_path") == "scratch"
    assert isinstance(result.get("etag"), str) and result.get("etag") != ""
    assert result.get("etag") != etag


@pytest.mark.asyncio
async def test_patch_project_storage_conflict(
    sanic_client: SanicASGITestClient,
    user_headers: dict[str, str],
    create_project_storage,
) -> None:
    ps = await create_project_storage()
    ps_id = ps["id"]

    headers = merge_headers(user_headers, {"If-Match": "invalid-etag"})
    payload = {"mount_path": "scratch"}
    _, res = await sanic_client.patch(f"/api/data/storages/{ps_id}", headers=headers, json=payload)

    assert res.status_code == 409, res.text
    assert res.json.get("error", {}).get("message") == f"Current ETag is {ps['etag']}, not invalid-etag."


@pytest.mark.asyncio
async def test_patch_project_storage_noop(
    sanic_client: SanicASGITestClient,
    user_headers: dict[str, str],
    create_project_storage,
) -> None:
    ps = await create_project_storage()
    ps_id = ps["id"]
    etag = ps["etag"]

    headers = merge_headers(user_headers, {"If-Match": etag})
    payload = {}
    _, res = await sanic_client.patch(f"/api/data/storages/{ps_id}", headers=headers, json=payload)

    assert res.status_code == 200, res.text
    assert res.json is not None
    result = res.json
    assert result.get("requested_size") == 16
    assert result.get("mount_path") == "store"
    # Check that the etag is not changed for a NOOP patch
    assert result.get("etag") == etag


@pytest.mark.asyncio
async def test_delete_project_storage(
    sanic_client: SanicASGITestClient,
    user_headers: dict[str, str],
    create_project_storage,
) -> None:
    ps = await create_project_storage()
    ps_id = ps["id"]

    _, res = await sanic_client.delete(f"/api/data/storages/{ps_id}", headers=user_headers)

    assert res.status_code == 204, res.text

    _, res = await sanic_client.get(f"/api/data/storages/{ps_id}", headers=user_headers)

    assert res.status_code == 404, res.text


@pytest.mark.asyncio
async def test_delete_project_storage_non_existent(
    sanic_client: SanicASGITestClient,
    user_headers: dict[str, str],
    create_project_storage,
) -> None:
    ps_id = str(ULID())

    _, res = await sanic_client.delete(f"/api/data/storages/{ps_id}", headers=user_headers)

    assert res.status_code == 204, res.text


@pytest.mark.asyncio
async def test_delete_project_storage_forbidden(
    sanic_client: SanicASGITestClient,
    member_1_headers: dict[str, str],
    member_1_user: UserInfo,
    create_project,
    create_project_storage,
) -> None:
    project = await create_project(
        sanic_client, name="Test Project", members=[{"id": member_1_user.id, "role": "editor"}]
    )
    project_id = project["id"]

    ps = await create_project_storage(project_id=project_id)
    ps_id = ps["id"]

    _, res = await sanic_client.delete(f"/api/data/storages/{ps_id}", headers=member_1_headers)

    assert res.status_code == 403, res.text


@pytest.mark.asyncio
async def test_delete_project_triggers_project_storage_deletion(
    sanic_client: SanicASGITestClient,
    user_headers: dict[str, str],
    create_project_storage,
) -> None:
    ps = await create_project_storage()
    ps_id = ps["id"]
    project_id = ps["project_id"]
    _, res = await sanic_client.get(f"/api/data/projects/{project_id}", headers=user_headers)
    assert res.status_code == 200, res.text

    _, res = await sanic_client.delete(f"/api/data/projects/{project_id}", headers=user_headers)

    assert res.status_code == 0, res.text
    assert res.json is None

    _, res = await sanic_client.get(f"/api/data/storages/{ps_id}", headers=user_headers)

    assert res.status_code == 0, res.text
    assert res.json is None
