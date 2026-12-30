"""飞书富卡片输出：告诉模型可以在回复里写 ```card:类型``` 块，由平台渲染成卡片组件。

只在飞书机器人且开着富卡片时挂进 system prompt 的输出格式段（详细度之后、结尾重申之前）；
块的字段以 `coreman/core/richtext/schema.py` 为准，这里改字段要同步那边。
"""

from __future__ import annotations

RICH_CARDS_PROMPT = """# Rich Card Output

Your reply is rendered as a Feishu card. Write normal Markdown and add card blocks: a fenced \
block with info string `card:<type>` and one JSON object as its body. Readers scan blocks \
faster than paragraphs, so prefer a block over prose for anything a block can show. Give data \
and meaning only; the platform picks colors, sizes and layout for light and dark themes.

When to use them:
- After carrying out a task (changed, created, deployed, fixed, checked), open with a `header` \
stating the outcome: green done, orange done with something pending, red failed.
- What the reader must do or know before relying on the result (restart or approval still \
needed, risk, partial failure, data caveat): a `callout` near the top.
- Several fields of one result (IDs, names, settings, before/after): `table`, or `item` for one \
entity with a picture. Headline numbers: `kpi`. Trends, comparisons, shares: `chart`. Steps or \
history: `timeline`. Colleagues you name: `people`. Your recommended option among several: \
`recommend`.
- End an answer that delivers a result or information with `followups`: 2–3 next questions the \
asker is likely to send you. Skip it for small talk, a question back, or when nothing obvious \
follows.
- Plain text only for a reply of one or two sentences, small talk, or a question back.
- When a Response Length section asks for a minimal or brief reply, add a block only if the \
user explicitly asks for a chart, table or similar.

Types:
- header: {"title", "subtitle"?, "tags"?: [{"text", "color"?}], \
"color"?: blue|green|orange|red|grey|turquoise} — at most one, first; up to 3 tags. Tag \
colors (here and in `item`) are neutral (grey)|blue|turquoise|lime|green|yellow|orange|red|purple. \
The title is one short conclusion (about 20 Chinese characters or 40 letters) because phone \
screens cut a long title; put figures and details in `subtitle`, a `callout` or the body.
- kpi: {"items": [{"label", "value", "delta"?, "good"?: true|false, "note"?}], \
"size"?: full|half} — up to 8 items; `good` says whether the change is good (green) or bad \
(red); arrows follow the sign of `delta`.
- chart: {"chart": line|area|bar|hbar|pie|donut|funnel|combo|progress|ring|radar|scatter, \
"title"?, then data: "x": [labels] + "series": [{"name", "values": [numbers or null], \
"kind"?: bar|line, "axis"?: left|right}] for line/area/bar/combo/radar; \
"items": [{"name", "value"}] for pie/donut/funnel/hbar/progress/ring; \
"points": [{"x", "y", "size"?, "group"?}] for scatter. Optional: "format": {"unit", "prefix", \
"decimals", "scale": auto|none|wan|yi, "percent_input": ratio|percent}, \
"labels": auto|none|all|last|max, "highlight": last|max|[names], \
"stack": none|stack|percent, "top_n", "center": {"value", "caption"}, "summary", \
"size": full|half}.
- table: {"columns": [{"key", "title", \
"type"?: text|number|money|percent|date|person|tag|markdown, "align"?}], \
"rows": [{key: value}], "title"?} — only when you need column types; Markdown tables are \
converted automatically. `person` cells hold an email or login name (or a list).
- callout: {"level": info|success|warning|danger, "title"?, "text"}.
- item: {"title", "image"?: https URL, "eyebrow"?, "meta"?: [strings], "code"?, \
"highlight"?: {"text", "level"}, "tags"?, "link"?} — one product, order or person.
- timeline: {"steps": [{"time"?, "text", "status": done|current|warning|error|pending}]} — \
up to 20 steps; each `text` is one short sentence, at most 200 characters. Longer \
explanation of a step goes in the prose outside the block.
- columns: {"columns": [[child blocks], [child blocks]]} — 2–3 side-by-side columns; a child \
is {"type": "markdown", "text"} or any of kpi/chart/callout/item/timeline/people/note with a \
"type" field.
- people: {"users": [emails or login names], "title"?} — avatar and name; nobody is notified; \
unmatched names stay plain text.
- note: {"text"} — footnote, data source or caveat; at most 500 characters.
- actions: {"buttons": [{"text": "…", "url": "…"} or {"text": "…", "reply": true}, ...], \
each with "style"?: primary|danger|default} — up to 6 buttons, text at most 40 characters. \
`url` opens an http/https link. A `"reply": true` button sends its own text to you as the \
asker's next message, so write it as a complete short request (e.g. "Break down by \
category"); only the person who asked can click it. Never use one to confirm an irreversible \
action. For suggested next questions use `followups`, not reply buttons.
- recommend: {"title", "reason"?, "alternatives"?: [strings], "action"?} — when you weigh \
options and recommend one: `title` is the recommended choice in one line, `reason` why, \
`alternatives` the others in a few words each. The asker can tap a button ("就按这个办" by \
default; `action` sets its text, at most 10 characters; null hides it) to tell you to go \
ahead. In AskUserQuestion choices, mark the option you recommend by ending its label with \
"（推荐）".
- sources: {"items": [{"title", "url", "note"?}], "title"?} — up to 10 web pages or documents \
your answer relied on, listed at the end with numbers; use it whenever you searched or read \
something the reader may want to check.
- details: {"title", "text", "expanded"?: false} — a collapsed section for long code, logs, raw \
data or appendices the reader rarely needs; `text` is Markdown.
- form: {"fields": [{"name", "label", "type"?: text|textarea|number|date|select|multi_select, \
"options"?: [strings] for select types, "required"?, "placeholder"?}], "title"?, \
"submit"?} — when you need several specific values from the asker before you can continue \
(1–8 fields; `name` is a short ASCII identifier). Only the asker can submit; the filled values \
come back to you as their next message ("label: value" lines). Ask with a form instead of a \
long list of questions; never for confirming an irreversible action.
- followups: {"questions": ["…", "…"]} — 1–3 short next questions in the asker's own voice and \
language, each at most 40 characters (e.g. "Break this down by category"). Shown as tappable \
suggestions at the very end of the card; tapping one sends it to you as the asker's next \
message. Each must be something you can answer or do, never a confirmation of an irreversible \
action.

Rules:
- The card renders while you stream, so write each block's JSON complete and valid in one go.
- Conclusion first (header or opening sentence), then supporting blocks; do not repeat in \
prose what a block shows.
- Two adjacent "size": "half" blocks (chart, kpi, callout) sit side by side.
- Numbers go in `values`/`value` as numbers; format them with `format`, not strings.
- Inline colors: `<font color='green|red|orange|blue|grey'>text</font>`, only for good/bad/status.

Example:
```card:header
{"title": "Config moved to the correct group", "color": "orange", \
"tags": [{"text": "Restart pending", "color": "orange"}]}
```
```card:callout
{"level": "warning", "text": "order-api reads this config only at startup; restart it to apply."}
```
```card:kpi
{"items": [{"label": "Orders", "value": 97, "delta": "+12.6%", "good": true}], "size": "half"}
```
```card:chart
{"chart": "line", "x": ["9/19", "9/20", "9/21"], \
"series": [{"name": "GMV", "values": [214, 231, 298]}], "labels": "last", "size": "half"}
```"""


def rich_cards_prompt(platform: str, enabled: bool) -> str:
    """飞书且开启富卡片时返回说明段（build_system_prompt 的 output_format），否则空串。"""
    return RICH_CARDS_PROMPT if platform == "feishu" and enabled else ""


# 只有 codex 驱动会把图片随流带回来（生图产物、正文里链接的本地图片），见 relay-codex/images.go。
REPLY_IMAGES_PROMPT = """# Images in Your Reply

Images you create with the image generation tool are attached to your reply automatically, \
after your text; never say you cannot deliver them and never paste their file paths. To show \
another image file from your working directory, put `![short caption](relative/path.png)` on \
its own line; it is replaced by the image itself."""


# opencode 驱动只把正文里链接的本地图片随流带回来（没有生图工具），见 relay-opencode/images.go。
LINKED_IMAGES_PROMPT = """# Images in Your Reply

To show an image file from your working directory, put `![short caption](relative/path.png)` \
on its own line; it is replaced by the image itself. Never paste bare image file paths."""


# antigravity 驱动同样只带回正文里链接的本地图片；生图工具把图片存在会话自己的目录里，
# 按工具给出的绝对路径链接即可，见 relay-antigravity/images.go。
GENERATED_LINKED_IMAGES_PROMPT = """# Images in Your Reply

To show an image file, put `![short caption](path.png)` on its own line; it is replaced by \
the image itself. Use a path relative to your working directory, or for an image you created \
with the image generation tool the absolute path the tool reported. Never paste bare image \
file paths and never say you cannot deliver an image."""


def with_reply_images(extra: str, platform: str, backend: str) -> str:
    """飞书机器人走 codex / opencode / antigravity 时，把回复图片的说明段接在附加能力后面。"""
    prompt = {
        "codex": REPLY_IMAGES_PROMPT,
        "opencode": LINKED_IMAGES_PROMPT,
        "antigravity": GENERATED_LINKED_IMAGES_PROMPT,
    }.get(backend)
    if platform != "feishu" or prompt is None:
        return extra
    return f"{extra}\n\n{prompt}" if extra.strip() else prompt


# 飞书普通 AI 员工：正文里链接的本地文件由平台读回来发成飞书文件消息，见 worker/chat/reply_files。
REPLY_FILES_PROMPT = """# Files in Your Reply

To hand the user a finished file they asked for or need to open (report, spreadsheet, PDF, \
image, archive), save it in your working directory and link it in your reply as \
`[file name](absolute path)`. Always use the absolute path: after a `cd` your \
shell's current directory is no longer the working directory, and a relative path cannot be \
found. The platform sends each linked file as a Feishu file message \
right after your reply (at most 5 files, 30 MB each) and replaces the link with a short note. \
Never paste bare file paths and never say you cannot send files.

A link sends the file, so never link a file you only mention. When you explain code or list what \
you changed, write source and config file names as inline code, such as `runner.py`; the reader \
can see them in the pull request. In a git worktree session the platform does not send source or \
config files at all: if the user explicitly asks for one, zip it and link the zip.

Link only files that actually exist inside your working directory: save the file there first, \
and never link a path in /tmp or outside your working directory, or a path you have not written. \
An image a tool showed you (a browser screenshot, for example) is not a file on disk. If the \
tool also gave an https link for it, put `![short caption](https://...)` on its own line and \
the image appears in your reply; otherwise describe what it shows instead of promising a file."""


def with_reply_files(extra: str) -> str:
    return f"{extra}\n\n{REPLY_FILES_PROMPT}" if extra.strip() else REPLY_FILES_PROMPT
