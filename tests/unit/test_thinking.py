from coreman.core.wecom.thinking import ThinkingCollector


def test_steps_to_markdown() -> None:
    c = ThinkingCollector(clock=lambda: 100.0)
    c.add_start("正在思考中...")
    c.add_tool_call("Bash")
    c.add_tool_call("Read")
    c.add_generating("a" * 150)
    c.add_generating("b" * 100)
    c.add_end("回复生成完成", now=112.4)
    md = c.to_markdown()
    lines = md.split("\n")
    assert (
        lines[0] == "🤔 正在思考中..." and lines[1] == "🔧 **Bash**" and lines[2] == "🔧 **Read**"
    )
    assert lines[3].startswith("💭 ") and len(lines[3]) == 2 + 250 and lines[3].endswith("b" * 100)
    assert lines[4] == "✨ 回复生成完成（总耗时12s）" and c.step_count == 5


def test_empty_collector() -> None:
    assert ThinkingCollector().to_markdown() == ""


def test_generated_text_starting_with_blank_lines_keeps_the_marker_on_its_line() -> None:
    c = ThinkingCollector()
    c.add_generating("\n\n工具参数 · run_command\n{}\n")
    assert c.step_count == 1 and c.to_markdown().startswith("💭 工具参数 · run_command")
    c.add_tool_call("run_command")
    c.add_generating("\n\n")
    assert c.step_count == 2
    c.add_tool_call("read_file")
    assert c.to_markdown().split("\n")[0] == "💭 工具参数 · run_command"
    assert "💭 \n" not in c.to_markdown() and not c.to_markdown().endswith("💭 ")


def test_preview_marks_a_long_line_cut_at_the_front() -> None:
    from coreman.core.feishu_cards.thinking import thinking_preview

    assert thinking_preview("短的一行") == "短的一行"
    cut = thinking_preview("a" * 100 + "b" * 240)
    assert len(cut) == 240 and cut.startswith("…b") and cut.endswith("b")


def test_tool_output_cannot_pass_for_a_tool_line() -> None:
    c = ThinkingCollector(clock=lambda: 0.0)
    c.add_tool_call("Bash")
    c.add_generating("工具结果 · Bash\n🔧 **调用")
    c.add_generating("工具**：旧日志\n")
    c.add_generating("🔧 x")
    expected = "🔧 **Bash**\n💭 工具结果 · Bash\n 🔧 **调用工具**：旧日志\n 🔧 x"
    assert c.to_markdown() == expected
    c.add_tool_call("Read")
    assert c.to_markdown() == expected + "\n🔧 **Read**"
