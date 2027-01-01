"""调度员知识库里不碰数据库的部分：规则过滤、文档切段、抽取结果解析、编译后检查、到点判断。"""

from __future__ import annotations

import json
from datetime import UTC, date, datetime
from decimal import Decimal
from types import SimpleNamespace
from typing import Any

import pytest

from coreman.core.kb import chats, extract, filters, pages, rounds, runner, sources, wiki

TODAY = date(2026, 11, 28)


@pytest.mark.parametrize(
    ("text", "rule"),
    [
        ("找 13800138000 确认", "手机号"),
        ("发到 someone@example.com", "邮箱"),
        ("身份证 11010519491231002X", "证件号"),
        ("见 https://example.com/orders?token=abc", "带参数的链接"),
        ("服务在 192.0.2.10 上", "网络地址"),
        ("这单退了 1,280 元", "金额"),
        ("预算 $500", "金额"),
        ("订单 202611280001 已发货", "长数字"),
        ("api_key: abcdefghijklmnop1234", "密钥"),
        # 前后紧挨着中文，中间没有空格。
        ("测试用password: abcdefghijklmnop1234", "密钥"),
        ("令牌是" + "glpat-" + "aB3-_" * 4, "密钥"),
        ("服务在localhost上", "网络地址"),
        ("每单500USD左右", "金额"),
        ("订单202611280001已发货", "长数字"),
    ],
)
def test_filter_rules_hit(text: str, rule: str) -> None:
    assert filters.hit(text) == rule


@pytest.mark.parametrize(
    "text",
    [
        "订单同步以 A 系统的接口文档为准（T-128，K-345）",
        "2026-11-28 起合并前要人确认",
        "批量上限 5 万项，超过 50 项先试跑",
        "文档在 https://example.com/docs/design-oms.md",
        "需要 Codex CLI 0.169.1 以上",
    ],
)
def test_filter_rules_pass_ordinary_knowledge(text: str) -> None:
    assert filters.hit(text) is None


def test_scan_reports_line_numbers() -> None:
    assert filters.scan("第一行\n联系 13800138000\n\n价格 99 元") == [(2, "手机号"), (4, "金额")]


def test_sections_split_on_headings_and_keep_heading_with_body() -> None:
    text = "开头\n\n# A\n内容 a\n## B\n内容 b\n"
    assert sources.sections(text) == ["开头", "# A\n内容 a", "## B\n内容 b"]


def test_pack_respects_limit_and_splits_oversized_sections() -> None:
    assert sources.pack(["a" * 6, "b" * 6, "c" * 25], limit=10) == [
        "a" * 6,
        "b" * 6,
        "c" * 10,
        "c" * 10,
        "c" * 5,
    ]
    assert sources.pack(["aaa", "bbb"], limit=10) == ["aaa\n\nbbb"]


def test_doc_unit_only_sends_sections_not_seen_before() -> None:
    first = sources.doc_unit("rules", "k", "rules:k", "文档", "# A\n一\n# B\n二", None, TODAY)
    assert first is not None and len(first.batches) == 1
    assert "一" in first.batches[0].text and "二" in first.batches[0].text
    assert (
        sources.doc_unit(
            "rules", "k", "rules:k", "文档", "# A\n一\n# B\n二", first.marks["k"], TODAY
        )
        is None
    )
    changed = sources.doc_unit(
        "rules", "k", "rules:k", "文档", "# A\n一\n# B\n改了\n# C\n三", first.marks["k"], TODAY
    )
    assert changed is not None
    text = changed.batches[0].text
    assert "改了" in text and "三" in text and "一" not in text
    # 只删了一段：没有要抽的，但进度要更新。
    removed = sources.doc_unit("rules", "k", "rules:k", "文档", "# A\n一", first.marks["k"], TODAY)
    assert removed is not None and removed.batches == () and len(removed.marks["k"]) == 1


def test_render_system_has_no_addresses() -> None:
    system = SimpleNamespace(
        name="订单系统",
        key="orders",
        environment="production",
        description="管订单",
        default_for_all_bots=False,
        base_url="https://orders.example.com",
    )
    compiled = {
        "guide": "先查再改",
        "modules": [{"name": "refund", "display_name": "退款", "operations": ["a", "b"]}],
        "operations": {
            "a": {"summary": "查退款单", "risk": "read"},
            "b": {"summary": "旧接口", "risk": "write", "deprecated": True},
        },
    }
    text = sources.render_system(system, compiled, ["订单助手"])  # type: ignore[arg-type]
    assert "业务系统「订单系统」（orders）" in text
    assert "可用的 AI 员工：订单助手" in text
    assert "- 查退款单（读）" in text
    assert "旧接口" not in text and "example.com" not in text


def batch(*refs: str) -> sources.Batch:
    return sources.Batch(
        source="task", refs=refs, label="任务", text="…", dates={r: TODAY for r in refs}
    )


def test_parse_keeps_valid_items_and_fixes_single_source() -> None:
    output = (
        "好的：\n```json\n"
        '[{"kind": "decision", "topic": "订单同步", "text": "以 A 系统为准。", '
        '"confidence": "inferred", "source": "乱写的"},'
        ' {"kind": "gossip", "topic": "x", "text": "y"},'
        ' {"kind": "role", "topic": "", "text": "没有主题"},'
        ' "不是对象"]\n```'
    )
    drafts = extract.parse(output, batch("T-1"))
    assert [(d.kind, d.source_ref, d.confidence, d.occurred_on) for d in drafts] == [
        ("decision", "T-1", "inferred", TODAY)
    ]


def test_parse_drops_items_whose_source_is_not_in_the_batch() -> None:
    output = (
        '[{"kind": "term", "topic": "口径", "text": "按支付时间算。", "source": "T-2"},'
        ' {"kind": "term", "topic": "口径", "text": "不知道出自哪。", "source": "T-9"}]'
    )
    drafts = extract.parse(output, batch("T-1", "T-2"))
    assert [d.source_ref for d in drafts] == ["T-2"]


def test_parse_caps_the_number_of_items_per_batch() -> None:
    rows = [
        {"kind": "term", "topic": "口径", "text": f"第 {n} 条。", "source": "T-1"}
        for n in range(extract.MAX_ITEMS + 5)
    ]
    drafts = extract.parse(json.dumps(rows, ensure_ascii=False), batch("T-1"))
    assert len(drafts) == extract.MAX_ITEMS


def test_extract_prompt_tells_the_model_what_a_dispatcher_does_not_need() -> None:
    for phrase in ("调度员", "操作手册", "每个 AI 员工都一样的通用约定", "宁少勿多"):
        assert phrase in extract.SYSTEM_PROMPT


def test_parse_rejects_output_without_an_array() -> None:
    with pytest.raises(extract.ParseError):
        extract.parse("没有可抽的内容。", batch("T-1"))
    assert extract.parse("[]", batch("T-1")) == []


def test_extract_content_names_allowed_sources_and_wraps_material() -> None:
    text = extract.content(batch("T-1", "T-2"))
    assert "可用的来源标识：T-1、T-2" in text
    assert "<材料>" in text and "</材料>" in text


AGENTS_BEFORE = "# 调度员\n人写的：找 13800138000\n"


def agents(block: str) -> str:
    return f"{AGENTS_BEFORE}\n{wiki.ROUTES_START}\n{block}\n{wiki.ROUTES_END}\n"


def test_check_only_looks_at_changed_files_and_the_routes_block() -> None:
    before = {"AGENTS.md": AGENTS_BEFORE, "docs/old.md": "旧页 someone@example.com"}
    after = {
        "AGENTS.md": agents("订单归订单助手\n服务器 192.0.2.10"),
        "docs/old.md": "旧页 someone@example.com",
        "docs/roles.md": "# 职责\n张三负责退款（T-1，K-7）\n电话 13800138000（K-8）",
    }
    assert wiki.check(before, after) == [
        wiki.Hit("AGENTS.md", 6, "网络地址"),
        wiki.Hit("docs/roles.md", 3, "手机号"),
    ]
    # 人写的部分改了、编译维护的那段没变：不查。
    edited = {**after, "AGENTS.md": after["AGENTS.md"].replace("人写的", "人改的")}
    assert wiki.check(after, edited) == []


def test_cited_and_summary() -> None:
    tree = {"docs/a.md": "一（T-1，K-7）二（名录，K-12）", "docs/b.md": "RK-9 不算，K-x 也不算"}
    assert wiki.cited(tree) == {7, 12}
    assert wiki.summary("做完了\n<摘要>改了 docs/a.md：补了退款职责</摘要>") == (
        "改了 docs/a.md：补了退款职责"
    )
    assert wiki.summary("没按格式写") == "没按格式写"


def test_still_cited_skips_logs_and_batch_ranges() -> None:
    tree = {
        "docs/a.md": "一（K-7）",
        "docs/index-决策与日志.md": "四批（K-20 至 K-29）的编译记录，另见 K-8",
        "docs/log.md": "清除 K-7、K-9",
        "docs/log-归档-3.md": "（K-30 至 K-39），K-40",
        "docs/logbook.md": "K-50",
    }
    assert wiki.still_cited(tree) == {7, 8, 50}


def test_old_compile_logs_are_frozen() -> None:
    # 编译和清除回合都不再往日志里追加，日志超长也不再起整理回合。
    for prompt in (wiki.SYSTEM_PROMPT, wiki.PURGE_PROMPT):
        assert "末尾追加" not in prompt
    long = "x" * (wiki.PAGE_CHARS + 1)
    tree = {
        "docs/index.md": "[日志](log.md) [归档](log-归档-1.md) [甲](a.md)",
        "docs/log.md": long,
        "docs/log-归档-1.md": long,
        "docs/a.md": long,
    }
    assert [(p.kind, p.path) for p in wiki.lint(tree)] == [("page_too_long", "docs/a.md")]


def test_source_label_uses_names_and_falls_back_to_keys() -> None:
    def item(kind: str, ref: str) -> SimpleNamespace:
        return SimpleNamespace(source_kind=kind, source_ref=ref)

    names = {"rules:alpha": "订单助手", "catalog:orders": "订单系统"}
    assert wiki.source_label(item("task", "T-128"), names) == "T-128"  # type: ignore[arg-type]
    assert (
        wiki.source_label(item("rules", "rules:alpha/docs/a.md"), names)  # type: ignore[arg-type]
        == "规则文档 订单助手"
    )
    assert wiki.source_label(item("catalog", "catalog:orders"), names) == "系统目录 订单系统"  # type: ignore[arg-type]
    assert wiki.source_label(item("rules", "rules:beta/AGENTS.md"), names) == "规则文档 beta"  # type: ignore[arg-type]
    assert wiki.source_label(item("catalog", "catalog:crm"), {}) == "系统目录 crm"  # type: ignore[arg-type]
    assert wiki.source_label(item("roster", "roster"), names) == "名录"  # type: ignore[arg-type]


def config(hour: int = 2) -> runner.Config:
    return runner.Config(
        bot_id=None,
        enabled=True,
        quota=dict(rounds.DEFAULT_QUOTA),
        hour=hour,
        timezone="Asia/Shanghai",
        cold_start=False,
    )


def at(day: int, hour: int, minute: int = 0) -> datetime:
    """北京时间的某一刻。"""
    return datetime(
        2026, 11, day, hour, minute, tzinfo=runner.ZoneInfo("Asia/Shanghai")
    ).astimezone(UTC)


def test_due_once_a_day_after_the_hour() -> None:
    assert runner.due(config(), {}, at(28, 1)) is True
    ran = {"at": at(28, 2, 5).isoformat(), "status": "ok"}
    assert runner.due(config(), ran, at(28, 9)) is False
    assert runner.due(config(), ran, at(29, 1, 59)) is False
    assert runner.due(config(), ran, at(29, 2, 1)) is True


def test_due_retries_hourly_within_the_window_after_a_failed_run() -> None:
    failed = {"at": at(28, 2, 5).isoformat(), "status": "skipped"}
    assert runner.due(config(), failed, at(28, 2, 30)) is False
    assert runner.due(config(), failed, at(28, 3, 10)) is True
    assert runner.due(config(), {**failed, "at": at(28, 8, 5).isoformat()}, at(28, 9, 10)) is False


def test_quota_ignores_windows_that_already_reset() -> None:
    now = at(28, 3)

    def relay(seven: int, five: int, resets: datetime) -> SimpleNamespace:
        return SimpleNamespace(
            rate_limit_7d_used_pct=Decimal(seven),
            rate_limit_7d_resets_at=resets,
            rate_limit_5h_used_pct=Decimal(five),
            rate_limit_5h_resets_at=resets,
        )

    later, earlier = at(29, 3), at(27, 3)
    quota = dict(rounds.DEFAULT_QUOTA)
    assert rounds.within_quota(relay(69, 79, later), quota, now) is True  # type: ignore[arg-type]
    assert rounds.within_quota(relay(70, 10, later), quota, now) is False  # type: ignore[arg-type]
    assert rounds.within_quota(relay(10, 80, later), quota, now) is False  # type: ignore[arg-type]
    assert rounds.within_quota(relay(99, 99, earlier), quota, now) is True  # type: ignore[arg-type]


def test_group_batch_shows_an_alias_instead_of_the_chat_id() -> None:
    ref = chats.ref("feishu", "oc_abc", date(2026, 11, 27))
    assert ref == "group:feishu:oc_abc:2026-11-27" and ref.startswith(
        chats.ref_prefix("feishu", "oc_abc")
    )
    item = sources.Batch(
        source="group", refs=(ref,), label="群对话", text="张三：好", alias="群聊 2026-11-27"
    )
    shown = extract.content(item)
    assert "可用的来源标识：群聊 2026-11-27" in shown and "oc_abc" not in shown
    # 模型照抄别名，条目的来源仍是平台填的那个。
    output = json.dumps(
        [{"kind": "role", "topic": "分工", "text": "张三负责对接。", "source": "群聊 2026-11-27"}]
    )
    (draft,) = extract.parse(output, item)
    assert draft.source_ref == ref
    label = wiki.source_label(SimpleNamespace(source_kind="group", source_ref=ref), {})  # type: ignore[arg-type]
    assert label == "群聊 2026-11-27"


@pytest.mark.parametrize(
    ("info", "reason"),
    [
        (None, "unknown"),
        (chats.Info(name="供应商", external=True, humans=9), "external"),
        (chats.Info(name="就我自己", external=False, humans=1), "solo"),
        (chats.Info(name="HR 周会", external=False, humans=4), "sensitive_name"),
        (chats.Info(name="薪酬方案讨论", external=False, humans=4), "sensitive_name"),
        (chats.Info(name="订单对接", external=False, humans=4), None),
    ],
)
def test_group_verdict(info: chats.Info | None, reason: str | None) -> None:
    assert chats.verdict(info, chats.DEFAULT_KEYWORDS) == reason


def test_keywords_setting_replaces_the_defaults() -> None:
    assert chats.keywords_of(None) == chats.DEFAULT_KEYWORDS
    assert chats.keywords_of([" 董事会 ", "", 3, "Board"]) == ("董事会", "board")
    assert chats.verdict(chats.Info("薪酬讨论", False, 3), chats.keywords_of(["董事会"])) is None


def test_message_text_reads_text_and_voice_transcripts() -> None:
    payload = {
        "parts": [
            {"type": "text", "text": " 先这样 "},
            {"type": "image", "key": "k"},
            {"type": "audio", "transcript": "明天再看"},
        ]
    }
    assert chats.message_text(payload) == "先这样\n明天再看"
    assert chats.message_text({}) == ""


def test_lint_finds_oversize_broken_links_and_orphans() -> None:
    tree = {
        "AGENTS.md": agents(
            "入口见 [目录](docs/index.md) 和 [没有的页](docs/gone.md)\n" + "长" * 8000
        ),
        "docs/index.md": "- [职责](roles.md)\n- [外部](https://example.com/a.md)\n- [锚点](#x)",
        "docs/roles.md": "见 [系统](systems/orders.md) 和 [丢了](systems/none.md)",
        "docs/systems/orders.md": "回 [职责](../roles.md)\n" + "字" * wiki.PAGE_CHARS,
        "docs/alone.md": "没人链接",
    }
    assert [(p.kind, p.path) for p in wiki.lint(tree)] == [
        ("routes_too_long", "AGENTS.md"),
        ("page_too_long", "docs/systems/orders.md"),
        ("broken_link", "AGENTS.md"),
        ("broken_link", "docs/roles.md"),
        ("orphan", "docs/alone.md"),
    ]


def test_cited_by_page_and_round_inputs() -> None:
    tree = {"AGENTS.md": "K-1", "docs/a.md": "一（T-1，K-7）", "docs/b.md": "没有来源"}
    assert wiki.cited_by_page(tree) == {"docs/a.md": {7}, "docs/b.md": set()}
    assert wiki.purge_content([7, 9], "2026-11-29").endswith("- K-7\n- K-9")
    problem = wiki.Problem("orphan", "docs/a.md", "没有任何页面链接到它")
    assert "- docs/a.md：没有任何页面链接到它" in wiki.tidy_content([problem])


def test_chat_state_names_why_a_group_is_not_read() -> None:
    assert runner.chat_state(SimpleNamespace(manual=True, skip_reason="external")) == "manual"  # type: ignore[arg-type]
    assert runner.chat_state(SimpleNamespace(manual=False, skip_reason="solo")) == "solo"  # type: ignore[arg-type]
    assert runner.chat_state(SimpleNamespace(manual=False, skip_reason=None)) == "scanning"  # type: ignore[arg-type]


def test_runs_table_shows_total_and_phase_durations() -> None:
    from coreman.admin_cli.knowledge import durations

    row = durations(
        {
            "started_at": "2026-12-05T18:04:40+00:00",
            "finished_at": "2026-12-05T18:30:30Z",
            "detail": {"timings": {"collect": 12.4, "extract": 1110.0, "compile": 330.0}},
        }
    )
    assert row["duration"] == "25.8m"
    assert row["phases"] == "读12s 抽18.5m 编5.5m"
    assert durations({"started_at": None})["duration"] == ""


def test_recheck_goes_to_whoever_waited_longest() -> None:
    # 旧格式只存了指纹：读出来时间为空，排在复核过的员工最前。
    seen = runner.recheck_state(
        {
            "busy": {"mark": "m1", "at": "2026-12-15T18:10:00+00:00"},
            "calm": {"mark": "m2", "at": "2026-12-11T18:10:00+00:00"},
            "legacy": "m3",
        }
    )
    assert seen["legacy"] == {"mark": "m3", "at": ""}
    assert runner.recheck_order(["busy", "calm", "fresh", "legacy"], seen) == [
        "fresh",
        "legacy",
        "calm",
        "busy",
    ]
    assert runner.recheck_state(None) == {}


async def test_command_line_opens_the_knowledge_base_and_handles_feedback(
    capsys: pytest.CaptureFixture[str],
) -> None:
    import argparse

    from coreman.admin_cli import knowledge

    calls: list[tuple[Any, ...]] = []

    class Client:
        async def request(
            self, method: str, path: str, *, params: Any = None, body: Any = None
        ) -> Any:
            if method == "GET":
                assert params == {"path": "systems/orders", "edition": "live"}
                return {"id": 5, "path": "systems/orders", "content": "# 订单系统"}
            calls.append((method, path, body))
            return {"path": "systems/orders", "visibility": "released"}

        async def get(self, path: str, **params: Any) -> Any:
            calls.append(("GET", path, params))
            if path.endswith("/usage"):
                return {
                    "searches": 9,
                    "tasks": 4,
                    "missed": 2,
                    "opened": 5,
                    "bots": [{"name": "demo-bot", "count": 9}],
                    "missed_queries": [{"query": "换货", "count": 2}],
                }
            if path.endswith("/pages"):
                shown = {"path": "systems/orders", "title": "订单系统", "visibility": "held"}
                return {"items": [{**shown, "held_for": [], "mentions": ["财务"], "snippets": []}]}
            row = {"id": 3, "status": "open", "bot": None, "user": "张三", "page": ""}
            return {"items": [{**row, "problem": "缺换货流程"}]}

    parser = argparse.ArgumentParser()
    knowledge.register(parser.add_subparsers())

    async def run(*argv: str) -> str:
        args = parser.parse_args(["knowledge", *argv])
        args.json = False
        assert await args.admin(Client(), args) == 0
        return capsys.readouterr().out

    await run("set", "--readers", "selected", "--reader-bots", "demo-bot, other")
    await run("set", "--reader-topics", "", "--no-members-can-browse")
    await run("handle", "3", "--status", "dismissed")
    assert [body for _, _, body in calls] == [
        {"readers": "selected", "reader_bots": ["demo-bot", "other"]},
        {"members_can_browse": False, "reader_topics": []},
        {"status": "dismissed"},
    ]
    said = await run("usage")
    assert "查了 9 次" in said and "换货" in said
    said = await run("feedback", "--status", "open")
    assert "张三" in said and "（缺内容）" in said
    assert "财务" in await run("pages", "--search", "退货")
    assert "# 订单系统" in await run("page", "systems/orders")
    assert "released" in await run("page", "systems/orders", "--released")
    assert calls[-1] == (
        "POST",
        "/api/admin/knowledge/pages/5/visibility",
        {"hidden": False},
    )
    assert knowledge.readers_text({"mode": "off"}) == "没有开放"


@pytest.mark.parametrize(
    ("name", "skipped"),
    [
        ("Chrome 插件开发", False),
        ("Three.js 前端", False),
        ("Christmas 大促", False),
        ("HR 周会", True),
        ("集团hr", True),
        ("HRBP 沟通", True),
        ("HR2026", True),
        ("GlobalHR", True),
        ("APACHR", True),
        # 前一处夹在单词里，后一处是真的。
        ("ChromeHR", True),
        ("GlobalhrTeam", True),
        # 长的词照旧：出现就算。
        ("Recruitment 2026", True),
        ("薪酬讨论", True),
        ("订单对接", False),
    ],
)
def test_short_english_words_inside_a_word_do_not_hide_a_group(name: str, skipped: bool) -> None:
    assert chats.sensitive(name, chats.DEFAULT_KEYWORDS) is skipped


def test_a_claim_marked_as_waiting_is_kept_apart_from_the_current_one() -> None:
    """编译提示词要求弱来源的说法这样写：入库时另成一句、待确认，原来那句照旧是现行的。"""
    parsed = pages.parse(
        "systems/orders",
        "# 订单系统\n\n- 退款由财务审核（规则文档 甲，K-12）\n"
        "- （待确认）退款由客服审核（群聊 2027-01-01，K-98）\n",
    )
    assert [(line.status, line.cites) for line in parsed.statements] == [
        ("current", {12}),
        ("unconfirmed", {98}),
    ]


def test_a_claim_never_confirmed_does_not_become_history() -> None:
    parsed = pages.parse(
        "systems/orders",
        "# 订单系统\n\n## 已变更\n- 退款由仓储审核（规则文档 甲，K-1）\n"
        "- （待确认）退款由客服审核（群聊 2027-01-01，K-98）\n",
    )
    assert [line.status for line in parsed.statements] == ["superseded", "unconfirmed"]
