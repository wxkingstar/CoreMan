import httpx
from sqlalchemy.ext.asyncio import AsyncSession

from tests.api.conftest import login_as


async def test_duplicate_key_is_reported_in_the_wording_the_create_form_relies_on(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    """新建表单按 409 和「标识已存在」这几个字认出重名，再自动换成 -2、-3；
    这句话没有单独的错误码，改了措辞页面就只会报错，要两边一起改（web/src/views/BotForm.vue）。"""
    await login_as(client, db_session, role="platform_admin")
    body: dict[str, object] = {
        "bot_key": "sales_bot",
        "platform": "feishu",
        "name": "销售助手",
        "model": "claude-sonnet-5-6",
        "working_dir": "/home/ai/sales_bot",
        "credentials": {"app_id": "cli_demo", "app_secret": "demo-secret"},
    }
    created = await client.post("/api/admin/bots", json=body)
    assert created.status_code == 201, created.text
    # 表单先只校验（扫码建应用之前），再真正提交：两步都可能撞上重名。
    again = body | {"working_dir": "/home/ai/other"}
    checked = await client.post(
        "/api/admin/bots", params={"dry_run": "true"}, json=again | {"credentials": {}}
    )
    submitted = await client.post(
        "/api/admin/bots",
        json=again | {"credentials": {"app_id": "cli_other", "app_secret": "demo-secret"}},
    )
    for response in (checked, submitted):
        assert response.status_code == 409
        assert "标识已存在" in response.json()["message"]
