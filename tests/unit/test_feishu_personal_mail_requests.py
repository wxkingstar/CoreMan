"""本人邮箱：搜索条件、整理方向，以及回复与转发写出来的邮件。"""

import base64
import email
from email import policy

import pytest

from coreman.core.feishu_personal import service
from coreman.core.feishu_personal.toolsets import mail
from tests.unit import test_feishu_personal_toolsets as toolsets
from tests.unit.test_feishu_personal_toolsets import UPLOAD, FakeDownload, calls, invoke

upstream = toolsets.upstream

MAILBOX = "/mail/v1/user_mailboxes/me"


def requests(mock):
    return [(method, path, kw["params"], kw["json"]) for method, path, kw in calls(mock)]


def encoded(text):
    return base64.urlsafe_b64encode(text.encode()).decode().rstrip("=")


@pytest.fixture
def original(upstream):
    """The mail being answered; a test edits this before calling the tool."""
    message = {
        "message_id": "m1",
        "subject": "Quarterly budget",
        "head_from": {"mail_address": "sender@example.com", "name": "Sender"},
        "to": [{"mail_address": "me@example.com"}, {"mail_address": "peer@example.com"}],
        "internal_date": "1790000000000",
        "body_plain_text": encoded("Numbers attached"),
    }

    async def respond(session, cipher, scope, method, path, **kwargs):
        if method == "GET" and path == f"{MAILBOX}/messages/m1":
            return {"message": message}
        return toolsets._upstream(method, path, kwargs.get("params"))

    upstream.side_effect = respond
    return message


def drafts(mock):
    return [
        email.message_from_bytes(base64.urlsafe_b64decode(body["raw"]), policy=policy.default)
        for _, path, _, body in requests(mock)
        if path == f"{MAILBOX}/drafts"
    ]


def attached(message):
    return [(part.get_filename(), part.get_content()) for part in message.iter_attachments()]


async def reply(**extra):
    return await invoke(
        "feishu_mail_create_draft", {"reply_to_message_id": "m1", "body": "OK", **extra}
    )


async def forward(**extra):
    return await invoke(
        "feishu_mail_create_draft",
        {"forward_message_id": "m1", "to": ["new@example.com"], "body": "FYI", **extra},
    )


@pytest.mark.parametrize(
    "args,body",
    [
        ({"mark_read": True}, {"remove_label_ids": ["UNREAD"]}),
        ({"mark_read": False}, {"add_label_ids": ["UNREAD"]}),
        ({"move_to_folder": "ARCHIVED"}, {"add_folder": "ARCHIVED"}),
        (
            {"mark_read": True, "move_to_folder": "fld_1"},
            {"remove_label_ids": ["UNREAD"], "add_folder": "fld_1"},
        ),
    ],
)
async def test_organizing_a_mail_changes_only_what_was_asked(upstream, args, body):
    await invoke("feishu_mail_modify", {"message_id": "m1", **args})
    assert requests(upstream) == [("PUT", f"{MAILBOX}/messages/m1/modify", None, body)]


async def test_trashing_moves_the_named_mail_to_the_trash(upstream):
    await invoke("feishu_mail_trash", {"message_id": "m1"})
    assert requests(upstream) == [("POST", f"{MAILBOX}/messages/m1/trash", None, None)]


async def test_mail_search_sends_every_condition(upstream):
    start, end = "2026-09-14T00:00:00+08:00", "2026-09-19T00:00:00+08:00"
    await invoke(
        "feishu_mail_search",
        {
            "query": "invoice",
            "sender": ["sender@example.com"],
            "recipient": ["peer@example.com", "me@example.com"],
            "subject": "September",
            "unread_only": True,
            "has_attachment": True,
            "start_time": start,
            "end_time": end,
            "limit": 5,
        },
    )
    assert requests(upstream) == [
        (
            "POST",
            f"{MAILBOX}/search",
            {"page_size": 5},
            {
                "query": "invoice",
                "filter": {
                    "from": ["sender@example.com"],
                    "to": ["peer@example.com", "me@example.com"],
                    "subject": "September",
                    "is_unread": True,
                    "has_attachment": True,
                    "create_time": {"start_time": start, "end_time": end},
                },
            },
        )
    ]


async def test_mail_search_leaves_out_conditions_nobody_asked_for(upstream):
    # 没要求「只看未读」时不能发 is_unread=false，那会变成只搜已读。
    await invoke("feishu_mail_search", {"query": "invoice"})
    await invoke("feishu_mail_search", {"unread_only": True})
    assert [body for *_, body in requests(upstream)] == [
        {"query": "invoice"},
        {"filter": {"is_unread": True}},
    ]


@pytest.mark.parametrize("edge", ["start_time", "end_time"])
async def test_mail_search_accepts_a_time_range_open_on_one_side(upstream, edge):
    asked = {edge: "2026-09-14T00:00:00+08:00"}
    await invoke("feishu_mail_search", asked)
    assert [body for *_, body in requests(upstream)] == [{"filter": {"create_time": asked}}]


@pytest.mark.parametrize(
    "reply_to", [{"mail_address": "tickets@example.com", "name": "Tickets"}, "tickets@example.com"]
)
async def test_reply_goes_to_the_reply_to_address(upstream, original, reply_to):
    original["reply_to"] = reply_to
    out = await reply()
    [message] = drafts(upstream)
    assert message["To"] == "tickets@example.com" and message["Cc"] is None
    assert out["to"] == ["tickets@example.com"]


async def test_reply_all_uses_the_reply_to_address_and_never_repeats_it(upstream, original):
    original["reply_to"] = {"mail_address": "tickets@example.com"}
    original["cc"] = [{"mail_address": "Tickets@example.com"}, {"mail_address": "boss@example.com"}]
    out = await reply(reply_all=True)
    [message] = drafts(upstream)
    assert message["To"] == "tickets@example.com"
    # 本人和已在收件人里的地址都不再抄送一遍。
    assert message["Cc"] == "peer@example.com, boss@example.com"
    assert (out["to"], out["cc"]) == (
        ["tickets@example.com"],
        ["peer@example.com", "boss@example.com"],
    )


@pytest.mark.parametrize("answer", [reply, forward])
async def test_html_mail_quotes_the_original_as_plain_text(upstream, original, answer):
    # 引用的是原信的纯文本：里面的尖括号要原样显示，不能变成新邮件里的标签。
    original["body_plain_text"] = encoded(
        'See <a href="https://example.com/x">here</a>\n<b>Bye</b>'
    )
    await answer(body="<p>Thanks</p>", body_format="html")
    [message] = drafts(upstream)
    assert message.get_content_type() == "text/html"
    text = message.get_content().strip()
    assert text.startswith("<p>Thanks</p><br><br><blockquote>") and text.endswith("</blockquote>")
    quote = text.removeprefix("<p>Thanks</p><br><br><blockquote>").removesuffix("</blockquote>")
    assert "Sender &lt;sender@example.com&gt;" in quote
    assert "See &lt;a href=&quot;https://example.com/x&quot;&gt;here&lt;/a&gt;<br>" in quote
    assert "&lt;b&gt;Bye&lt;/b&gt;" in quote
    assert "<" not in quote.replace("<br>", "")


@pytest.mark.parametrize(
    "subject", ["Quarterly budget", "Re: Quarterly budget", "FW: RE: Quarterly budget"]
)
async def test_english_mail_gets_one_english_prefix(upstream, original, subject):
    original["subject"] = subject
    replied, forwarded = await reply(), await forward()
    first, second = drafts(upstream)
    assert first["Subject"] == replied["subject"] == "Re: Quarterly budget"
    assert second["Subject"] == forwarded["subject"] == "Fwd: Quarterly budget"
    # 正文里的引用说明也跟着原信用英文。
    assert "Sender <sender@example.com> wrote:" in first.get_content()
    assert "---------- Forwarded message ----------" in second.get_content()


async def test_reply_without_a_known_sender_needs_a_recipient(upstream, original):
    del original["head_from"]
    with pytest.raises(service.PersonalError) as refused:
        await reply()
    assert refused.value.code == "mail_recipient_unknown"
    assert drafts(upstream) == []
    # 补上收件人就能继续回。
    assert (await reply(to=["peer@example.com"]))["to"] == ["peer@example.com"]
    assert [message["To"] for message in drafts(upstream)] == ["peer@example.com"]


@pytest.mark.parametrize("header", ["Cc", "Bcc"])
async def test_reply_without_a_known_sender_can_go_to_copies_only(upstream, original, header):
    del original["head_from"]
    await reply(**{header.lower(): ["peer@example.com"]})
    [message] = drafts(upstream)
    assert message["To"] is None and message[header] == "peer@example.com"


def own_uploads(mock, *sizes):
    ids = []
    for index, size in enumerate(sizes):
        ids.append(f"own-upload-{index:08d}")
        mock.relay.uploads[ids[-1]] = (f"own{index}.bin", "application/zip", b"x" * size)
    return ids


async def compose(ids):
    return await invoke(
        "feishu_mail_create_draft",
        {"to": ["a@example.com"], "subject": "Files", "body": "Attached", "attachment_ids": ids},
    )


async def test_attachments_are_limited_in_total_not_only_one_by_one(upstream, monkeypatch):
    nine = 9 * 1024 * 1024
    with pytest.raises(service.PersonalError) as refused:
        await compose(own_uploads(upstream, nine, nine + 1))
    assert refused.value.code == "file_too_large" and drafts(upstream) == []
    # 正好用满额度仍然可以发。
    monkeypatch.setattr(mail, "MAIL_ATTACHMENT_LIMIT", 20)
    out = await compose(own_uploads(upstream, 12, 8))
    assert out["attachments"] == ["own0.bin", "own1.bin"] and len(drafts(upstream)) == 1


async def test_a_mail_is_refused_when_its_encoded_size_is_over_the_limit(upstream, monkeypatch):
    # 附件编码后会变大约三分之一：9000 字节的原件没超 12000，写成邮件就超了。
    monkeypatch.setattr(mail, "MAX_EML", 12_000)
    with pytest.raises(service.PersonalError) as refused:
        await compose(own_uploads(upstream, 9_000))
    assert refused.value.code == "file_too_large" and drafts(upstream) == []
    await compose(own_uploads(upstream, 6_000))
    assert [attached(message) for message in drafts(upstream)] == [[("own0.bin", b"x" * 6_000)]]


@pytest.fixture
def downloads(upstream, monkeypatch):
    """What each attachment link answers: bytes, or the error raised when opening it."""
    answers = {}

    async def signed(url):
        upstream.signed.append(url)
        answer = answers[url.rsplit("/", 1)[1]]
        if isinstance(answer, Exception):
            raise answer
        return FakeDownload(answer, None, "application/zip")

    monkeypatch.setattr(service, "signed_download", signed)
    return answers


def with_files(original, files):
    original["attachments"] = [
        {"id": found, "filename": f"{found}.zip", "attachment_type": 1} for found in files
    ]


async def test_forward_lists_attachments_that_could_not_be_downloaded(
    upstream, original, downloads
):
    downloads.update(first=b"one", broken=service.PersonalError("feishu_read_failed"), last=b"two")
    with_files(original, ["first", "broken", "unlinked", "last"])
    answer = upstream.side_effect

    async def without_one_link(*args, **kwargs):
        data = await answer(*args, **kwargs)
        if "download_urls" in data:
            data["download_urls"] = [
                item for item in data["download_urls"] if item["attachment_id"] != "unlinked"
            ]
        return data

    upstream.side_effect = without_one_link
    out = await forward()
    # 有附件带不上时邮件照常写好，并说清楚少了哪些。
    [message] = drafts(upstream)
    assert attached(message) == [("first.zip", b"one"), ("last.zip", b"two")]
    assert out["draft_id"] == "d1" and out["attachments"] == ["first.zip", "last.zip"]
    assert out["attachments_not_forwarded"] == ["broken.zip", "unlinked.zip"]


async def test_forward_lists_attachments_over_the_remaining_allowance(
    upstream, original, downloads, monkeypatch
):
    monkeypatch.setattr(mail, "MAIL_ATTACHMENT_LIMIT", 20)
    downloads.update(big=b"12345678", fits=b"12345", late=b"123")
    with_files(original, ["big", "fits", "late"])
    # 自己加的 13 字节先占额度，剩 7：8 字节的带不上，5 字节的带上后只剩 2。
    out = await forward(attachment_ids=[UPLOAD])
    [message] = drafts(upstream)
    assert attached(message) == [("report.pdf", b"%PDF-1.4 demo"), ("fits.zip", b"12345")]
    assert out["attachments"] == ["report.pdf", "fits.zip"]
    assert out["attachments_not_forwarded"] == ["big.zip", "late.zip"]


async def test_forward_downloads_nothing_once_the_allowance_is_used_up(
    upstream, original, downloads, monkeypatch
):
    monkeypatch.setattr(mail, "MAIL_ATTACHMENT_LIMIT", 13)
    downloads["late"] = b"123"
    with_files(original, ["late"])
    out = await forward(attachment_ids=[UPLOAD])
    assert upstream.signed == [] and len(drafts(upstream)) == 1
    assert out["attachments_not_forwarded"] == ["late.zip"]


async def test_forward_takes_twenty_attachments_and_lists_the_rest(upstream, original, downloads):
    files = [f"f{index:02d}" for index in range(21)]
    downloads.update({found: found.encode() for found in files})
    with_files(original, files)
    out = await forward()
    [asked] = [
        params["attachment_ids"]
        for _, path, params, _ in requests(upstream)
        if path == f"{MAILBOX}/messages/m1/attachments/download_url"
    ]
    assert asked == files[:20]
    [message] = drafts(upstream)
    assert attached(message) == [(f"{found}.zip", found.encode()) for found in files[:20]]
    assert out["attachments_not_forwarded"] == ["f20.zip"]
