import pytest
from sanic_testing.testing import SanicASGITestClient


@pytest.mark.asyncio
async def test_get_apispec(sanic_client: SanicASGITestClient, snapshot) -> None:
    _, res = await sanic_client.get("/api/data/spec.json")

    assert res.status_code == 200
    assert res.json is not None
    result = res.json
    assert result.get("openapi") == "3.0.2"
    assert result.get("info", {}).get("title") == "Renku Data Services API"
    assert result.get("info", {}).get("version") == "latest"
    assert result.keys() == snapshot
    assert result.get("info") == snapshot
    assert result.get("servers") == snapshot
    assert result.get("security") == snapshot


@pytest.mark.asyncio
async def test_get_apispec_v1(sanic_client: SanicASGITestClient, snapshot) -> None:
    _, res = await sanic_client.get("/api/data/v1/spec.json")

    assert res.status_code == 200
    assert res.json is not None
    result = res.json
    assert result.get("openapi") == "3.0.2"
    assert result.get("info", {}).get("title") == "Renku Data Services API"
    assert result.get("info", {}).get("version") == "v1"
    assert result.keys() == snapshot
    assert result.get("info") == snapshot
    assert result.get("servers") == snapshot
    assert result.get("security") == snapshot


@pytest.mark.asyncio
async def test_get_error(sanic_client: SanicASGITestClient) -> None:
    _, res = await sanic_client.get("/api/data/error")

    assert res.status_code == 422
    assert res.json == {"error": {"code": 1422, "message": "Sample validation error"}}


@pytest.mark.asyncio
async def test_get_version(sanic_client: SanicASGITestClient) -> None:
    _, res = await sanic_client.get("/api/data/version")

    assert res.status_code == 200
    assert res.json is not None
    result = res.json
    assert isinstance(result.get("version"), str)
    assert result.get("version") != ""


@pytest.mark.asyncio
async def test_get_readyz(sanic_client: SanicASGITestClient) -> None:
    _, res = await sanic_client.get("/readyz")

    assert res.status_code == 200
    assert res.json == {"ready": True}
