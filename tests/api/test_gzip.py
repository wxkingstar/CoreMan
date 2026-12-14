import httpx


async def test_json_gzip_when_client_accepts(client: httpx.AsyncClient) -> None:
    """大 JSON 在客户端声明支持 gzip 时压缩传输；不声明时原样返回。"""
    r = await client.get("/api/openapi.json", headers={"Accept-Encoding": "gzip"})
    assert r.status_code == 200
    assert r.headers["content-encoding"] == "gzip"
    assert r.json()["info"]["title"] == "CoreMan"

    r = await client.get("/api/openapi.json", headers={"Accept-Encoding": "identity"})
    assert r.status_code == 200
    assert "content-encoding" not in r.headers
