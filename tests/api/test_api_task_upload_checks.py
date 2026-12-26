"""API 任务附图的边界：WebP 也收；图片只归传它的那个业务系统、过期就不能引用；
下载链接写坏、图片已清掉、表单缺字段都给明确的 4xx。"""

from __future__ import annotations

import hashlib
import uuid
from datetime import timedelta
from urllib.parse import parse_qs, urlsplit

import pytest
from sqlalchemy import select

from coreman.core.api_tasks import uploads
from coreman.core.db.models import ApiClient, ApiTask, ApiTaskUpload, User
from coreman.core.timeutils import utcnow
from tests.api.test_api_task_clients_api import _setup
from tests.api.test_api_task_uploads import PNG, _signed_form, _upload
from tests.api.test_escalations import Signed

PATH = "/api/infra/tasks/uploads"
WEBP = b"RIFF\x24\x00\x00\x00WEBPVP8 " + b"\x00" * 24
WAVE = b"RIFF\x24\x00\x00\x00WAVEfmt " + b"\x00" * 24


async def _run(client, *images: str, **extra):  # type: ignore[no-untyped-def]
    body = {"user": "alice", "bot_key": "sales_bot", "prompt": "识别截图", "images": list(images)}
    return await client.post("/api/infra/tasks/run", json={**body, **extra})


async def test_webp_screenshots_are_accepted_and_served_as_webp(client, db_session, app):
    await _setup(client, db_session)
    uploaded = await _upload(client, WEBP)
    assert uploaded.status_code == 201, uploaded.text
    data = uploaded.json()["data"]
    assert data["content_type"] == "image/webp"
    assert (await _run(client, data["upload_id"])).status_code == 202
    url = uploads.link(app.state.cipher, "http://test", uuid.UUID(data["upload_id"]), utcnow())
    got = await client.get(url.removeprefix("http://test"))
    assert got.headers["content-type"] == "image/webp" and got.content == WEBP
    # 同样的容器头、里面不是图片：不收。
    assert (await _upload(client, WAVE)).status_code == 415


async def test_an_image_belongs_to_the_business_system_that_uploaded_it(client, db_session, app):
    bot = await _setup(client, db_session)
    db_session.add(
        ApiClient(
            app_key="portal",
            name="另一个业务系统",
            scopes=["tasks"],
            bot_ids=[bot.id],
            secret_enc=app.state.cipher.encrypt("portal-secret", "api_clients.secret_enc"),
        )
    )
    await db_session.commit()
    image = (await _upload(client, PNG)).json()["data"]["upload_id"]
    # 同一位员工，换一个业务系统来引用：当作不存在，不建任务。
    client.auth = Signed("portal", "portal-secret")
    denied = await _run(client, image)
    assert denied.status_code == 404 and image in denied.json()["message"]
    # 跟自己的图混在一起引用，也不会漏过去。
    member = await db_session.scalar(select(User).where(User.login_name == "u-alice"))
    own = await uploads.save(db_session, client_key="portal", user_id=member.id, data=PNG)
    own_id = str(own.id)
    await db_session.commit()
    mixed = await _run(client, own_id, image)
    assert mixed.status_code == 404 and image in mixed.json()["message"]
    assert await db_session.scalar(select(ApiTask.id)) is None
    # 两边传了一模一样的图：各存各的，各自都能用。
    assert own_id != image
    assert (await _run(client, own_id)).status_code == 202
    client.auth = Signed("intake", "client-secret")
    assert (await _run(client, image)).status_code == 202


async def test_an_expired_image_has_to_be_uploaded_again(client, db_session):
    await _setup(client, db_session)
    image = (await _upload(client, PNG)).json()["data"]["upload_id"]
    row = await db_session.get(ApiTaskUpload, uuid.UUID(image))
    # 到期了、还没被定时清理删掉。
    row.expires_at = utcnow() - timedelta(seconds=1)
    await db_session.commit()
    denied = await _run(client, image)
    assert denied.status_code == 404 and "重新上传" in denied.json()["message"]
    assert await db_session.scalar(select(ApiTask.id)) is None
    again = (await _upload(client, PNG)).json()["data"]["upload_id"]
    assert (await _run(client, again)).status_code == 202


async def test_a_broken_or_outdated_download_link_is_not_found(client, db_session, app):
    await _setup(client, db_session)
    image = uuid.UUID((await _upload(client, PNG)).json()["data"]["upload_id"])
    url = uploads.link(app.state.cipher, "http://test", image, utcnow())
    token = parse_qs(urlsplit(url).query)["token"][0]
    client.auth = None
    # 乱写的、复制时截断的、平台为别的用途加密的：都打不开。
    for bad in ("abc", token[:-8], app.state.cipher.encrypt(f"{image}:9999999999", "other.v1")):
        got = await client.get(f"{PATH}/{image}/raw", params={"token": bad})
        assert got.status_code == 404 and "图片不存在或链接已过期" in got.json()["message"]
    assert (await client.get(f"{PATH}/{image}/raw", params={"token": token})).status_code == 200
    # 一条链接只开一张图：换成另一张真实存在的图也打不开。
    another = (await _upload(client, WEBP)).json()["data"]["upload_id"]
    crossed = await client.get(f"{PATH}/{another}/raw", params={"token": token})
    assert crossed.status_code == 404
    # 链接还在有效期，图片已经清掉。
    assert await uploads.sweep(db_session, utcnow() + timedelta(days=2)) == 2
    await db_session.commit()
    gone = await client.get(f"{PATH}/{image}/raw", params={"token": token})
    assert gone.status_code == 404 and "图片不存在或链接已过期" in gone.json()["message"]


SHA = hashlib.sha256(PNG).hexdigest()


@pytest.mark.parametrize(
    ("fields", "with_file", "missing"),
    [
        ({"user": "alice"}, True, "sha256"),
        ({"sha256": SHA}, True, "user"),
        ({"user": "alice", "sha256": SHA}, False, "文件 file"),
        # file 当成文字字段传了。
        ({"user": "alice", "sha256": SHA, "file": "shot.png"}, False, "文件 file"),
    ],
    ids=["no_sha256", "no_user", "no_file", "file_as_text"],
)
async def test_an_incomplete_upload_form_says_what_is_missing(
    client, db_session, fields, with_file, missing
):
    await _setup(client, db_session)
    client.auth = None
    files = {"file": ("shot.png", PNG, "image/png")} if with_file else None
    got = await client.post(PATH, data=fields, files=files, headers=_signed_form(PATH, fields))
    assert got.status_code == 422, got.text
    assert missing in got.json()["message"]
    assert await db_session.scalar(select(ApiTaskUpload.id)) is None
