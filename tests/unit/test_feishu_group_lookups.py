"""向飞书查群：群里有几个真人、应用在哪些群。查不清时如实说不知道，不能猜。"""

import asyncio
import uuid
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from coreman.core.bots.secrets import CREDENTIALS_AAD, encrypt_json
from coreman.core.chat import collaboration_setup, dispatch
from coreman.core.crypto import Cipher
from coreman.core.db.models import Bot
from coreman.core.platforms.feishu import BASE_URL, FeishuClient, FeishuError

CIPHER = Cipher(b"\x07" * 32)


class Feishu:
    """假的飞书服务端：令牌照发，业务请求按顺序回放应答（最后一个一直重复），记下每次请求。"""

    def __init__(self, *answers: Any) -> None:
        self.answers = list(answers)
        self.requests: list[httpx.Request] = []
        self.clients: list[httpx.AsyncClient] = []

    def client(self, app_id: str = "cli_demo", secret: str = "s") -> FeishuClient:
        http = httpx.AsyncClient(base_url=BASE_URL, transport=httpx.MockTransport(self._handle))
        self.clients.append(http)

        class Client(FeishuClient):
            async def aclose(self) -> None:
                await http.aclose()

        return Client(app_id, secret, http=http)

    @property
    def closed(self) -> bool:
        return bool(self.clients) and all(http.is_closed for http in self.clients)

    async def _handle(self, request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/tenant_access_token/internal"):
            return httpx.Response(
                200, json={"code": 0, "tenant_access_token": "t-demo", "expire": 7200}
            )
        self.requests.append(request)
        answer = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
        if callable(answer):
            answer = await answer()
        return httpx.Response(200, json={"code": 0, **answer})


def _bot(**fields: Any) -> Bot:
    enc = encrypt_json(CIPHER, {"app_id": "cli_demo", "app_secret": "s"}, CREDENTIALS_AAD)
    return Bot(**{"id": uuid.uuid4(), "platform": "feishu", "credentials_enc": enc, **fields})


@pytest.fixture(autouse=True)
def no_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    """人数缓存是进程内的，每条用例从空的开始。"""
    monkeypatch.setattr(dispatch, "_HUMANS", type(dispatch._HUMANS)())


@pytest.mark.parametrize(
    ("answer", "humans"),
    [
        ({"data": {"user_count": "1", "bot_count": "4"}}, 1),
        ({"data": {"user_count": 3, "bot_count": 0}}, 3),
        # 查不清：不能当成单人群，否则调度员会对每句话都直接回应。
        ({"data": {"bot_count": "1"}}, None),
        ({"data": {"user_count": "?"}}, None),
        ({"data": None}, None),
        ({"code": 99991672}, None),
    ],
)
async def test_the_number_of_people_leaves_bots_out(answer: dict, humans: int | None) -> None:
    feishu = Feishu(answer)
    client = feishu.client()
    # 查不清也记住一会儿：不会群里每来一句话就去问一次飞书。
    for _ in range(2):
        assert await dispatch.human_count_with(client, "b1", "oc_1") == humans
    assert [r.url.path for r in feishu.requests] == ["/open-apis/im/v1/chats/oc_1"]


async def test_a_lookup_that_never_answers_counts_as_unknown(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def never() -> dict:
        await asyncio.Event().wait()
        raise AssertionError("unreachable")

    # 时限照用产品代码自己设的那个，只把等待缩短。
    real = asyncio.timeout
    monkeypatch.setattr(asyncio, "timeout", lambda limit: real(limit and limit / 500))
    asked = dispatch.human_count_with(Feishu(never).client(), "b1", "oc_1")
    assert await asyncio.wait_for(asked, 5) is None


async def test_the_answer_is_remembered_per_employee_and_group_until_it_expires(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = SimpleNamespace(now=1000.0)
    monkeypatch.setattr(dispatch, "time", SimpleNamespace(monotonic=lambda: clock.now))
    feishu = Feishu(
        {"data": {"user_count": "1"}}, {"data": {"user_count": "2"}}, {"data": {"user_count": "5"}}
    )
    client = feishu.client()

    async def count(bot_id: str = "b1", chat_id: str = "oc_1") -> int | None:
        return await dispatch.human_count_with(client, bot_id, chat_id)

    assert [await count(), await count()] == [1, 1]
    assert len(feishu.requests) == 1
    # 别的群各查各的，不会拿这个群的人数去用。
    assert await count(chat_id="oc_2") == 2
    clock.now += dispatch.HUMANS_TTL_SECONDS - 1
    assert await count() == 1 and len(feishu.requests) == 2
    # 过期后重新问：有人进群了，最多晚这么久就看得到。
    clock.now += 2
    assert await count() == 5 and len(feishu.requests) == 3


async def test_people_are_counted_with_the_employees_own_app(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    feishu = Feishu({"data": {"user_count": "1"}})
    apps: list[tuple[str, str]] = []

    def connect(app_id: str, secret: str) -> FeishuClient:
        apps.append((app_id, secret))
        return feishu.client(app_id, secret)

    monkeypatch.setattr(dispatch, "FeishuClient", connect)
    bot = _bot()
    assert await dispatch.human_count(bot, "oc/1?x", CIPHER) == 1
    # 群编号放进地址里要转义，不能改变请求的路径。
    (request,) = feishu.requests
    assert request.url.raw_path == b"/open-apis/im/v1/chats/oc%2F1%3Fx"
    assert request.headers["authorization"] == "Bearer t-demo"
    assert apps == [("cli_demo", "s")] and feishu.closed
    # 网关用自己的连接问同一个群：同一份缓存，不再发请求。
    assert await dispatch.human_count_with(feishu.client(), str(bot.id), "oc/1?x") == 1
    assert await dispatch.human_count(bot, "oc/1?x", CIPHER) == 1
    assert len(feishu.requests) == 1 and len(apps) == 1
    # 凭证读不出来：说不知道，也不去连飞书。
    assert await dispatch.human_count(_bot(credentials_enc="enc:v1:x"), "oc_1", CIPHER) is None
    assert len(apps) == 1


def _page(*groups: tuple[str, str | None], more: str | None = None) -> dict:
    items = [{"chat_id": cid, **({"name": name} if name else {})} for cid, name in groups]
    return {"data": {"items": items, "has_more": more is not None, "page_token": more or ""}}


def _connect(monkeypatch: pytest.MonkeyPatch, *answers: Any) -> Feishu:
    feishu = Feishu(*answers)
    monkeypatch.setattr(collaboration_setup, "FeishuClient", feishu.client)
    return feishu


async def test_groups_from_every_page_are_listed_by_name(monkeypatch: pytest.MonkeyPatch) -> None:
    feishu = _connect(
        monkeypatch,
        _page(("oc_3", "客服群"), ("oc_unnamed", None), ("oc_2", "仓库群"), more="p2"),
        _page(("oc_4", "办公群"), more="p3"),
        _page(("oc_1", "仓库群")),
    )
    assert await collaboration_setup.bot_groups(_bot(), CIPHER) == [
        {"chat_id": "oc_1", "name": "仓库群"},
        {"chat_id": "oc_2", "name": "仓库群"},
        {"chat_id": "oc_4", "name": "办公群"},
        {"chat_id": "oc_3", "name": "客服群"},
    ]
    assert [r.url.path for r in feishu.requests] == ["/open-apis/im/v1/chats"] * 3
    assert [r.url.params["page_token"] for r in feishu.requests] == ["", "p2", "p3"]
    # 翻页次数有上限：每页要满 100 个，群多的员工才列得全。
    assert {r.url.params["page_size"] for r in feishu.requests} == {"100"}
    assert feishu.closed


async def test_a_group_list_that_cannot_be_read_says_why_and_stops(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """宁可报出可读的错误，也不拿半份群列表当完整的用；翻页不会没完没了。"""

    async def failed(*answers: Any) -> tuple[str, int]:
        feishu = _connect(monkeypatch, *answers)
        with pytest.raises(ValueError) as caught:
            await collaboration_setup.bot_groups(_bot(), CIPHER)
        assert feishu.closed
        return str(caught.value), len(feishu.requests)

    odd = {"data": {"items": {"chat_id": "oc_1"}, "has_more": False}}
    text, asked = await failed(odd)
    assert "返回异常" in text and asked == 1
    # 说还有下一页，却没给翻页标记。
    text, asked = await failed({"data": {"items": [], "has_more": True}})
    assert "分页异常" in text and asked == 1
    # 没说后面还有没有：不能当成已经列完。
    text, asked = await failed({"data": {"items": [{"chat_id": "oc_1", "name": "甲"}]}})
    assert "分页异常" in text and asked == 1
    # 翻页标记转回了已经看过的那一页。
    first, second = _page(("oc_1", "甲"), more="p2"), _page(("oc_2", "乙"), more="p3")
    text, asked = await failed(first, second, _page(("oc_3", "丙"), more="p2"))
    assert "分页异常" in text and asked == 3
    # 永远有下一页。
    text, asked = await failed(*(_page((f"oc_{n}", f"群{n}"), more=f"p{n}") for n in range(200)))
    assert "过大" in text and asked <= 20


async def test_a_refused_group_list_still_closes_the_connection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    feishu = _connect(monkeypatch, {"code": 99991672})
    with pytest.raises(FeishuError):
        await collaboration_setup.bot_groups(_bot(), CIPHER)
    assert feishu.closed
