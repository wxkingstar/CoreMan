"""邮件与企业微信群机器人两个通知渠道：从出站箱一直走到对方服务器。

邮件用真实的 SMTP 客户端连一台会 TLS 的假邮件服务器，只替换 DNS 与拨号的落点。
"""

import asyncio
import base64
import datetime as dt
import socket
import ssl
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from email import message_from_bytes
from email.message import EmailMessage
from email.policy import default
from pathlib import Path
from typing import Any

import httpx
import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID
from sqlalchemy import select

from coreman.core import notification_channels as channels
from coreman.core.bus import outbox
from coreman.core.crypto import Cipher
from coreman.core.db.models import CronRun, OutboxItem, Setting
from coreman.core.db.session import make_session_factory
from coreman.runtime.scheduler.cron import run_tick
from coreman.runtime.scheduler.notifications import deliver_one
from coreman.runtime.worker.cron_handler import CronRunHandler
from tests.api.conftest import login_as
from tests.fakes.fake_relay import FakeRelay
from tests.integration.test_cron_handler import claim
from tests.integration.test_cron_scheduler import job
from tests.integration.worker_helpers import MASTER, build_ctx

HOST = "smtp.example.com"
PUBLIC, INTRANET = "198.51.100.25", "10.0.0.25"
SETTINGS = "/api/admin/notification-settings"
WEBHOOK = "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=synthetic-hook-key"


def server_context(directory: Path) -> tuple[ssl.SSLContext, Path]:
    """给假服务器签一张只对 HOST 有效的证书，返回服务端配置和要信任的证书文件。"""
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Test Mail")])
    now = dt.datetime.now(dt.UTC)
    public = key.public_key()
    certificate = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(public)
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - dt.timedelta(minutes=5))
        .not_valid_after(now + dt.timedelta(days=1))
        .add_extension(x509.SubjectAlternativeName([x509.DNSName(HOST)]), critical=False)
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .add_extension(x509.SubjectKeyIdentifier.from_public_key(public), critical=False)
        .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(public), critical=False)
        .sign(key, hashes.SHA256())
    )
    pem, private = directory / "mail.pem", directory / "mail.key"
    pem.write_bytes(certificate.public_bytes(serialization.Encoding.PEM))
    private.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(pem, private)
    return context, pem


class MailServer:
    """收信并记下关键事实：登录时连接有没有加密、每个收件人收到什么、被连过几次。"""

    def __init__(self, context: ssl.SSLContext, *, implicit_tls: bool, refused: set[str]) -> None:
        self.context, self.implicit_tls, self.refused = context, implicit_tls, refused
        self.dialed: list[tuple[str, int]] = []
        self.logins: list[tuple[str, str, bool]] = []
        self.received: list[tuple[str, EmailMessage]] = []

    async def handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        async def say(*lines: str) -> None:
            writer.write("".join(f"{line}\r\n" for line in lines).encode())
            await writer.drain()

        encrypted, recipients = self.implicit_tls, []
        await say("220 mail ready")
        while line := (await reader.readline()).decode().strip():
            verb = line.split()[0].upper()
            if verb == "EHLO":
                extra = [] if encrypted else ["250-STARTTLS"]
                # 没加密也照样提供登录：客户端要是没先升级，账号密码就真的会明文发过来。
                await say("250-mail", *extra, "250 AUTH PLAIN")
            elif verb == "STARTTLS":
                await say("220 go ahead")
                await writer.start_tls(self.context)
                encrypted = True
            elif verb == "AUTH":
                _, user, password = base64.b64decode(line.split()[2]).decode().split("\0")
                self.logins.append((user, password, encrypted))
                await say("235 ok")
            elif verb == "RCPT":
                address = line.split("<")[1].split(">")[0]
                refused = address in self.refused
                recipients += [] if refused else [address]
                await say("550 no such user" if refused else "250 ok")
            elif verb == "DATA":
                await say("354 send it")
                raw = (await reader.readuntil(b"\r\n.\r\n"))[:-3].replace(b"\r\n..", b"\r\n.")
                message = message_from_bytes(raw, policy=default)
                self.received += [(address, message) for address in recipients]
                await say("250 queued")
            elif verb == "QUIT":
                await say("221 bye")
                break
            else:
                recipients = []
                await say("250 ok")
        writer.close()


@pytest.fixture
def mail_server(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Callable[..., Any]:
    context, trusted = server_context(tmp_path)
    monkeypatch.setenv("SSL_CERT_FILE", str(trusted))

    @asynccontextmanager
    async def start(
        *,
        security: str = "tls",
        host: str = HOST,
        port: int = 465,
        addresses: tuple[str, ...] = (PUBLIC,),
        refused: tuple[str, ...] = (),
    ) -> AsyncIterator[MailServer]:
        tls = security == "tls"
        mail = MailServer(context, implicit_tls=tls, refused=set(refused))
        server = await asyncio.start_server(
            mail.handle, "127.0.0.1", 0, ssl=context if tls else None
        )
        local = server.sockets[0].getsockname()
        loop = asyncio.get_running_loop()
        resolve, connect = loop.getaddrinfo, loop.sock_connect

        # 同一个事件循环上还有数据库连接：只接管去邮件服务器的那一份解析和拨号。
        async def fake_resolve(name: Any, service: Any, **options: Any) -> Any:
            if name != host:
                return await resolve(name, service, **options)
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, port)) for ip in addresses]

        async def fake_connect(sock: socket.socket, address: Any) -> None:
            if address[1] == port and address[0] in addresses:
                mail.dialed.append(address)
                address = local
            await connect(sock, address)

        monkeypatch.setattr(loop, "getaddrinfo", fake_resolve)
        monkeypatch.setattr(loop, "sock_connect", fake_connect)
        try:
            yield mail
        finally:
            server.close()

    return start


def smtp_settings(**changes: Any) -> dict[str, Any]:
    return {
        "enabled": True,
        "host": HOST,
        "port": 465,
        "security": "tls",
        "username": "bot@example.com",
        "sender": "bot@example.com",
        "password": "synthetic-password",
        **changes,
    }


async def configure(client: httpx.AsyncClient, session: Any, **changes: Any) -> None:
    await login_as(client, session, role="platform_admin")
    result = await client.put(SETTINGS, json=smtp_settings(**changes), headers={"If-Match": '"0"'})
    assert result.status_code == 200, result.text


async def queue(session: Any, target: dict[str, Any], **payload: Any) -> OutboxItem:
    item = await outbox.add(
        session,
        bot_id=None,
        platform=str(target["channel"]),
        kind="notify",
        dedupe_key=f"test:{target['channel']}",
        target=target,
        payload={"content": "日报已生成", **payload},
    )
    assert item is not None
    await session.commit()
    return item


async def queue_mail(session: Any, email: str = "reader@example.com") -> OutboxItem:
    return await queue(session, {"channel": "email", "email": email}, subject="日报")


async def deliver(db_engine: Any, session: Any, item: OutboxItem) -> OutboxItem:
    assert await deliver_one(make_session_factory(db_engine), Cipher(MASTER))
    await session.refresh(item)
    return item


async def test_scheduled_result_reaches_every_mailbox_once(
    client, db_session, db_engine, mail_server
) -> None:
    now = dt.datetime.now(dt.UTC)
    readers = ["one@example.com", "two@example.com"]
    # 只配了邮箱：结果全靠这条路，丢了也没有别的地方会提示。
    await job(db_session, now, notify_emails=[*readers, readers[0]])
    factory = make_session_factory(db_engine)
    await run_tick(factory, now)
    task = await claim(db_session)
    fake = FakeRelay("normal")
    ctx = build_ctx(db_engine, task, relay_client_factory=lambda _: fake.client())
    await CronRunHandler().run(ctx)
    run = await db_session.scalar(select(CronRun))
    items = (await db_session.scalars(select(OutboxItem).order_by(OutboxItem.id))).all()
    assert run.status == "success" and [item.target["email"] for item in items] == readers
    assert run.delivery == {"outbox_ids": [item.id for item in items], "errors": {}}

    await configure(client, db_session)
    async with mail_server() as mail:
        while await deliver_one(factory, ctx.cipher):
            pass
        # 任务被重复执行、投递循环再转一圈，都不多发一封。
        await CronRunHandler().run(ctx)
        assert not await deliver_one(factory, ctx.cipher)
    assert [address for address, _ in mail.received] == readers
    for address, message in mail.received:
        assert message["To"] == address and message["From"] == "bot@example.com"
        assert message["Subject"] == "CoreMan · 日报"
        body = message.get_body(preferencelist=("plain",)).get_content()
        assert run.reply in body and body.startswith("**日报**")
    for item in items:
        await db_session.refresh(item)
        assert item.status == "sent"


@pytest.mark.parametrize("security,port", [("tls", 465), ("starttls", 587)])
@pytest.mark.parametrize("address", [PUBLIC, INTRANET])
async def test_account_is_only_sent_over_an_encrypted_connection(
    client, db_session, db_engine, mail_server, security, port, address
) -> None:
    await configure(client, db_session, security=security, port=port)
    item = await queue_mail(db_session)
    async with mail_server(security=security, port=port, addresses=(address,)) as mail:
        await deliver(db_engine, db_session, item)
    assert mail.logins == [("bot@example.com", "synthetic-password", True)]
    assert mail.dialed == [(address, port)]
    assert [to for to, _ in mail.received] == ["reader@example.com"] and item.status == "sent"


async def test_account_is_withheld_from_a_server_with_the_wrong_certificate(
    client, db_session, db_engine, mail_server
) -> None:
    # 证书只对 HOST 有效：对方证明不了自己是要连的那台，就不能把账号交出去。
    host = "other.example.com"
    await configure(client, db_session, host=host)
    item = await queue_mail(db_session)
    async with mail_server(host=host) as mail:
        await deliver(db_engine, db_session, item)
    assert len(mail.dialed) == 1 and mail.logins == [] and mail.received == []
    assert item.status == "pending" and item.last_error


async def test_server_without_account_is_used_without_login(
    client, db_session, db_engine, mail_server
) -> None:
    await configure(client, db_session, username="", password=None)
    item = await queue_mail(db_session)
    async with mail_server() as mail:
        await deliver(db_engine, db_session, item)
    assert mail.logins == [] and len(mail.received) == 1 and item.status == "sent"


@pytest.mark.parametrize("saved", [True, False])
async def test_mail_waits_while_the_channel_is_off(
    client, db_session, db_engine, mail_server, saved
) -> None:
    if saved:
        await configure(client, db_session, enabled=False)
    item = await queue_mail(db_session)
    async with mail_server() as mail:
        await deliver(db_engine, db_session, item)
    # 没启用不能算发过：留在队列里，启用之后还会再试。
    assert mail.dialed == [] and (item.status, item.attempts) == ("pending", 1)
    assert item.last_error == "ValueError"


@pytest.mark.parametrize("email", ["gone@example.com", "ok@example.com, gone@example.com"])
async def test_refused_recipient_is_not_reported_as_sent(
    client, db_session, db_engine, mail_server, email
) -> None:
    await configure(client, db_session)
    item = await queue_mail(db_session, email)
    async with mail_server(refused=("gone@example.com",)) as mail:
        await deliver(db_engine, db_session, item)
    assert "gone@example.com" not in [address for address, _ in mail.received]
    assert item.status == "pending" and item.last_error and item.sent_at is None


@pytest.mark.parametrize(
    "host,addresses",
    [
        (HOST, ("127.0.0.1",)),
        (HOST, ("169.254.169.254",)),
        (HOST, ("100.100.100.200",)),
        # 混着一个允许的地址也不行，不管它排在前面还是后面
        (HOST, (PUBLIC, "169.254.169.254")),
        (HOST, ("127.0.0.1", PUBLIC)),
        # 名字本身就不允许，解析结果看着正常也不连
        ("metadata.google.internal", (PUBLIC,)),
    ],
)
async def test_forbidden_destination_is_never_dialed(
    client, db_session, db_engine, mail_server, host, addresses
) -> None:
    await configure(client, db_session)
    row = await db_session.get(Setting, "notification_smtp", populate_existing=True)
    row.value = {**row.value, "host": host}
    item = await queue_mail(db_session)
    async with mail_server(host=host, addresses=addresses) as mail:
        await deliver(db_engine, db_session, item)
    assert mail.dialed == [] and mail.logins == [] and mail.received == []
    assert item.status == "pending" and item.last_error == "ValueError"


@pytest.mark.parametrize(
    "host", ["127.0.0.1", "::1", "localhost", "169.254.169.254", "metadata.google.internal"]
)
async def test_forbidden_mail_host_cannot_be_saved(client, db_session, host) -> None:
    await login_as(client, db_session, role="platform_admin")
    headers = {"If-Match": '"0"'}
    result = await client.put(SETTINGS, json=smtp_settings(host=host), headers=headers)
    assert result.status_code == 422, result.text
    assert await db_session.get(Setting, "notification_smtp") is None
    # 自建邮件服务器在内网是正常用法，不能一起拦掉。
    result = await client.put(SETTINGS, json=smtp_settings(host=INTRANET), headers=headers)
    assert result.status_code == 200, result.text


async def test_enabling_an_account_needs_its_password(client, db_session) -> None:
    await login_as(client, db_session, role="platform_admin")
    headers = {"If-Match": '"0"'}
    body = smtp_settings(password=None)
    result = await client.put(SETTINGS, json=body, headers=headers)
    assert result.status_code == 422 and "密码" in result.text
    assert await db_session.get(Setting, "notification_smtp") is None
    # 先存着不启用可以；之后要启用还得补上密码。
    result = await client.put(SETTINGS, json={**body, "enabled": False}, headers=headers)
    assert result.status_code == 200, result.text
    headers = {"If-Match": '"1"'}
    assert (await client.put(SETTINGS, json=body, headers=headers)).status_code == 422
    result = await client.put(SETTINGS, json=smtp_settings(), headers=headers)
    assert result.status_code == 200 and result.json()["data"]["has_password"]
    # 密码存过之后，只改别的设置不用再填一遍。
    result = await client.put(
        SETTINGS, json={**body, "sender": "daily@example.com"}, headers={"If-Match": '"2"'}
    )
    assert result.status_code == 200 and result.json()["data"]["has_password"], result.text


@pytest.mark.parametrize(
    "answer,label",
    [
        ({"errcode": 93000, "errmsg": f"invalid webhook url {WEBHOOK}"}, "93000"),
        ({"errmsg": WEBHOOK}, "unknown"),
        ({"errcode": WEBHOOK}, "unknown"),
    ],
)
async def test_group_robot_refusal_is_a_failure_without_the_address(
    db_session, db_engine, monkeypatch, answer, label
) -> None:
    posted = []

    def robot(request: httpx.Request) -> httpx.Response:
        posted.append(str(request.url))
        return httpx.Response(200, json=answer if len(posted) == 1 else {"errcode": 0})

    monkeypatch.setattr(
        channels, "RegisteredTransport", lambda *a, **kw: httpx.MockTransport(robot)
    )
    sealed = Cipher(MASTER).encrypt(WEBHOOK, "notifications.webhook_url")
    item = await queue(db_session, {"channel": "webhook", "url_enc": sealed})
    await deliver(db_engine, db_session, item)
    assert posted == [WEBHOOK]
    assert (item.status, item.attempts, item.sent_at) == ("pending", 1, None)
    # 后台能看到错误码；地址等于发消息的权限，平台把它写在错误文字里也不能带出来。
    assert item.last_error == f"企微群通知被拒绝（错误码 {label}）"
    # 群机器人恢复后，重试照样能发出去。
    item.not_before = dt.datetime.now(dt.UTC) - dt.timedelta(seconds=1)
    await db_session.commit()
    await deliver(db_engine, db_session, item)
    assert len(posted) == 2 and item.status == "sent"


async def test_group_robot_that_is_rate_limited_is_not_counted_as_failed(
    db_session, db_engine, monkeypatch
) -> None:
    answers = [{"errcode": 45009, "errmsg": f"api freq out of limit {WEBHOOK}"}] * 2
    monkeypatch.setattr(
        channels,
        "RegisteredTransport",
        lambda *a, **kw: httpx.MockTransport(lambda _: httpx.Response(200, json=answers.pop())),
    )
    sealed = Cipher(MASTER).encrypt(WEBHOOK, "notifications.webhook_url")
    item = await queue(db_session, {"channel": "webhook", "url_enc": sealed})
    await deliver(db_engine, db_session, item)
    assert (item.status, item.attempts) == ("pending", 0)
    assert item.not_before > dt.datetime.now(dt.UTC)
    # 满 30 分钟还在限流才放弃；原因里有错误码，没有等于发送权限的地址。
    since = dt.datetime.now(dt.UTC) - outbox.RATE_LIMIT_GIVE_UP
    item.payload = {**item.payload, outbox.LIMITED_SINCE: since.timestamp()}
    item.not_before = since
    await db_session.commit()
    await deliver(db_engine, db_session, item)
    assert item.status == "failed"
    assert item.last_error == "企微群通知被拒绝（错误码 45009）（持续限流，已放弃）"
