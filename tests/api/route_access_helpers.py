"""接口权限登记表的读法，以及核对它要用的一份数据：几种身份的人，和各自名下的对象。"""

from __future__ import annotations

import tomllib
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path
from typing import Any

from fastapi import FastAPI
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from coreman.api.security import CSRF_COOKIE, SESSION_COOKIE, sign_session_id
from coreman.core import personal_schedules, reminders
from coreman.core.api_tasks import tokens
from coreman.core.assistants import keys, sealed
from coreman.core.assistants.records import new_assistant_bot
from coreman.core.assistants.session import SealedSession
from coreman.core.auth.system_access import PLATFORM_AUDIENCE
from coreman.core.auth.tokens import active_key, issue_token
from coreman.core.bots.secrets import CREDENTIALS_AAD, encrypt_json
from coreman.core.db.models import (
    AdminSession,
    ApiClient,
    ApiTaskUpload,
    AssistantGap,
    Bot,
    BotAlertSource,
    BotConversationAlias,
    BotHumanPartner,
    BotMember,
    BotSkill,
    BusinessSystem,
    ChatLog,
    CredentialBinding,
    CredentialRequest,
    CronJob,
    FeishuAppRegistration,
    GroupObserveDecision,
    InteractionState,
    Memory,
    OAuthClient,
    OAuthGrant,
    PersonalAccessToken,
    PersonalCredential,
    PlatformApp,
    RuntimeInstallLink,
    Skill,
    SkillApproval,
    SkillSource,
    SystemAccessRequest,
    Task,
    Team,
    User,
    UserIdentity,
    UserReached,
    WecomBotProvision,
    WorkTask,
    WorkTaskAttachment,
)
from coreman.core.oauth import server as oauth
from coreman.core.object_store import object_store
from coreman.core.runtime_nodes.common import token_digest
from coreman.core.systems_catalog import batch
from coreman.core.timeutils import utcnow
from tests.fakes.runtime_node import add_node, add_node_relay

REGISTRY = Path(__file__).resolve().parents[1] / "fixtures" / "route_access.toml"
SHA = "a" * 64
NODE_TOKEN = "node-token-" + "n" * 40
RELAY_TOKEN = "relay-token-" + "r" * 40
CLIENT_SECRET = "client-secret"

# 核对用的几个人。creator 是下面各样东西的主人；outsider 没有团队，other_leader 是别的团队的负责人。
PEOPLE = ("creator", "colleague", "leader", "outsider", "other_leader", "committee", "admin")
_MANAGERS = ("committee", "admin")
# 另有命令行会话、授权令牌、机器人令牌的人：两人合起来，几乎每条接口都有一个本来能用的。
AGENT_USERS = ("creator", "admin")
# 登记的每项要求 → 该放行的人（含义见登记表开头）。
LET_IN: dict[str, tuple[str, ...]] = {
    "login": PEOPLE,
    "page": PEOPLE,
    "in_person": PEOPLE,
    "not_bot": PEOPLE,
    "leads": ("leader", "other_leader", *_MANAGERS),
    "managers": _MANAGERS,
    "admin": ("admin",),
    "in_team": ("creator", "colleague", "leader", "other_leader", *_MANAGERS),
    "own": ("creator",),
    "assistant": ("creator",),
    "user.edit": ("leader", *_MANAGERS),
    "bot.visible": ("creator",),
    "bot.edit": ("creator", "colleague"),
    "bot.toggle": ("creator", "colleague", "leader", *_MANAGERS),
    "bot.switch": ("creator", "colleague", *_MANAGERS),
    "bot.delete": ("creator", *_MANAGERS),
    "node.edit": ("creator", *_MANAGERS),
    "task.manage": ("creator", "colleague", *_MANAGERS),
    "task.resume": ("creator", *_MANAGERS),
    "task.answer": ("creator", "colleague", *_MANAGERS),
    "task.assignee": ("colleague",),
    "batch.view": ("creator", "colleague", "leader", *_MANAGERS),
    "batch.stop": ("creator", *_MANAGERS),
    "chat.view": ("creator", "colleague", "leader", *_MANAGERS),
    "session.view": _MANAGERS,
}
# 不认登录的人：带着管理员的登录也不行。
MACHINES = ("link", "callback", "node", "relay", "task", "token", "mcp")
# 只看角色和登录方式的要求：不满足一律 403；其余要看对象归属，也可以装作不存在（404）。
ROLE_NEEDS = ("page", "in_person", "not_bot", "leads", "managers", "admin", "in_team")
# 只收 UUID 的路径参数：没有对应对象时填一个不存在的编号，不能停在格式校验上。
UUID_PARAMS = (
    "account_id",
    "app_id",
    "binding_id",
    "call_id",
    "identity",
    "provider_id",
    "release_id",
    "skill_id",
    "task_id",
    "transfer",
    "upload_id",
)


@dataclass(frozen=True)
class Entry:
    """登记表里的一条接口。"""

    module: str
    route: str  # 「方法 路径」，路径与代码里一致
    needs: tuple[str, ...]
    request: dict[str, Any] = field(default_factory=dict)
    object: str | None = None
    anonymous: int = 401  # 没有任何凭证时的返回码

    # 被拒的那句话：放行后的下一步失败也回同一个返回码时，靠它分清。
    refused_text: str = ""
    # 列表里的对象 → 看得到它的人要满足的要求。
    lists: dict[str, str] = field(default_factory=dict)

    @property
    def for_people(self) -> bool:
        return any(need in LET_IN for need in self.needs)

    @property
    def owned(self) -> bool:
        """放行与否要看具体那一条是谁的。"""
        return any(need in LET_IN and need not in ("login", *ROLE_NEEDS) for need in self.needs)

    def refusals(self, who: str) -> tuple[int, ...]:
        """这个人被拒时可以回的返回码。"""
        by_role = [need for need in self.needs if need in ROLE_NEEDS and who not in LET_IN[need]]
        return (403,) if by_role else (403, 404)

    @property
    def let_in(self) -> tuple[str, ...]:
        """每项要求都满足的人。"""
        rules = [LET_IN[need] for need in self.needs if need in LET_IN]
        return tuple(who for who in PEOPLE if all(who in rule for rule in rules))

    @property
    def scope(self) -> str | None:
        """要求外部系统开的接口组。"""
        found = [need.rpartition("client:")[2] for need in self.needs if "client:" in need]
        return found[0] if found else None


def registry() -> list[Entry]:
    entries = []
    for module, rows in tomllib.loads(REGISTRY.read_text()).items():
        for route, value in rows.items():
            row = {"need": value} if isinstance(value, str) else dict(value)
            needs = tuple(row.pop("need").split())
            unknown = [
                need
                for need in needs
                if need not in LET_IN and need not in MACHINES and need != "public"
                if "client:" not in need
            ]
            assert not unknown, f"{route} 登记了不认识的要求：{unknown}"
            entries.append(
                Entry(
                    module,
                    route,
                    needs,
                    object=row.pop("object", "assistant" if "bot.visible" in needs else None),
                    anonymous=row.pop("anonymous", row.pop("refused", 401)),
                    refused_text=row.pop("refused_text", ""),
                    lists=row.pop("lists", {}),
                    request=row,
                )
            )
    return entries


@dataclass
class World:
    """`objects`：对象名（默认是路径里的集合名）→ 编号；`headers`：身份 → 请求头。"""

    objects: dict[str, str]
    headers: dict[str, dict[str, str]]

    def build(self, entry: Entry, *, object: str | None = None) -> tuple[str, str, dict[str, Any]]:
        """这条接口的一次请求：路径里的编号换成真实对象，没有对象的用占位值。"""
        method, path = entry.route.split(" ")
        chosen = object or entry.object
        parts: list[str] = []
        params = path.count("{")
        for part in path.split("/"):
            if part.startswith("{"):
                name = part.strip("{}").removesuffix(":path")
                params -= 1
                collection = parts[-1] if parts else ""
                if chosen is not None and params == 0:
                    part = self.objects[chosen]
                else:
                    fallback = self.objects["nobody"] if name in UUID_PARAMS else "1"
                    part = self.objects.get(name, self.objects.get(collection, fallback))
            parts.append(part)
        options = {key: self._fill(value) for key, value in entry.request.items()}
        if "files" in options:
            options["files"] = {
                key: (name, b"\x89PNG\r\n\x1a\n", "image/png")
                for key, name in options["files"].items()
            }
        return method, "/".join(parts), options

    def _fill(self, value: Any) -> Any:
        if isinstance(value, str) and value.startswith("$"):
            return self.objects[value[1:]]
        if isinstance(value, dict):
            return {key: self._fill(item) for key, item in value.items()}
        if isinstance(value, list):
            return [self._fill(item) for item in value]
        return value


async def session_headers(
    db: AsyncSession, user: User, *, auth_method: str = "wecom_qr"
) -> dict[str, str]:
    now = utcnow()
    row = AdminSession(
        user_id=user.id,
        auth_method=auth_method,
        expires_at=now + timedelta(days=7),
        last_seen_at=now,
    )
    db.add(row)
    await db.flush()
    signed = sign_session_id("unit-test-session-secret-0123456789", row.id)
    return {"Cookie": f"{SESSION_COOKIE}={signed}; {CSRF_COOKIE}=csrf", "X-CSRF-Token": "csrf"}


async def _once(content: bytes) -> AsyncIterator[bytes]:
    yield content


async def _people(db: AsyncSession) -> dict[str, User]:
    team, other = Team(slug="team-a", name_zh="甲团队"), Team(slug="team-b", name_zh="乙团队")
    db.add_all([team, other])
    await db.flush()
    roles = {"leader": "team_lead", "other_leader": "team_lead"}
    roles |= {"committee": "ai_committee", "admin": "platform_admin"}
    teams = {"creator": team.id, "colleague": team.id, "leader": team.id, "other_leader": other.id}
    people = {
        who: User(
            login_name=f"u-{who}",
            display_name=who,
            email=f"{who}@example.test",
            role=roles.get(who, "member"),
            team_id=teams.get(who),
            source="sync",
        )
        for who in PEOPLE
    }
    db.add_all(people.values())
    await db.flush()
    # 人人都绑了飞书账号：被拒只能是因为没有权限。
    db.add_all(
        UserIdentity(user_id=user.id, platform="feishu", platform_user_id=who, open_id=f"ou_{who}")
        for who, user in people.items()
    )
    return people


async def build_world(app: FastAPI, db: AsyncSession) -> World:
    cipher = app.state.cipher
    now, later = utcnow(), utcnow() + timedelta(hours=1)
    people = await _people(db)
    me, colleague = people["creator"], people["colleague"]

    node = await add_node(db, name="demo-node", owner_id=me.id, visibility="all")
    node.token_hash = token_digest(NODE_TOKEN)
    relay = await add_node_relay(
        db, node=node, agent_token_enc=cipher.encrypt(RELAY_TOKEN, "relay_servers.agent_token_enc")
    )
    private_node = await add_node(db, name="own-node", owner_id=me.id, visibility="private")
    private_relay = await add_node_relay(
        db, node=private_node, owner_id=me.id, visibility="private"
    )
    link = RuntimeInstallLink(
        token_hash=SHA,
        created_by=me.id,
        name="demo",
        workspace_root="/data/skills",
        expires_at=later,
    )
    bot = Bot(
        bot_key="demo-bot",
        platform="feishu",
        name="示例员工",
        created_by=me.id,
        team_id=me.team_id,
        relay_server_id=relay.id,
        model="vllm/claude-sonnet-4-6",
        working_dir="/data/skills/demo",
        workspace_state="ready",
        api_access=True,
        credentials_enc=encrypt_json(
            cipher, {"app_id": "cli_demo", "app_secret": "synthetic"}, CREDENTIALS_AAD
        ),
    )
    app_row = PlatformApp(
        platform="feishu",
        name="个人助理",
        capabilities=["assistant"],
        app_id="cli_assistant",
        secret_enc=cipher.encrypt("synthetic", "platform_apps.secret_enc"),
    )
    callback_app = PlatformApp(
        platform="wecom",
        name="回调应用",
        capabilities=["callback"],
        app_id="1000001",
        corp_id="demo-corp",
        secret_enc=cipher.encrypt("synthetic", "platform_apps.secret_enc"),
        callback_token_enc=cipher.encrypt("synthetic", "platform_apps.callback_token_enc"),
        callback_aes_key_enc=cipher.encrypt("a" * 43, "platform_apps.callback_aes_key_enc"),
    )
    source = SkillSource(key="tools", label="Tools", git_url="https://example.com/tools.git")
    service = User(login_name="svc-demo", display_name="服务账号", email="svc-demo@example.test")
    grant_client = OAuthClient(
        client_id="demo-client", client_name="demo", redirect_uris=["http://127.0.0.1/cb"]
    )
    system = BusinessSystem(key="demo", name="订单", base_url="https://demo.example.com")
    db.add_all([link, bot, app_row, callback_app, source, service, grant_client, system])
    await db.flush()

    assistant = new_assistant_bot(
        me, app_row, relay_server_id=None, model="m", working_dir="/w", credentials_enc=""
    )
    assistant.assistant_state = "active"
    skill = Skill(
        name="query",
        source_id=source.id,
        enabled=True,
        install_type="mcp",
        mcp_oauth=True,
        mcp_config_enc=cipher.encrypt("{}", "skills.mcp_config_enc"),
    )
    task = Task(kind="relay_switch", bot_id=bot.id, status="queued", payload={})
    disabled = Skill(name="retired", source_id=source.id, enabled=False)
    uploader = ApiClient(app_key="uploader", name="uploader", scopes=["tasks"], secret_enc="x")
    db.add_all([assistant, skill, disabled, task, uploader])
    await db.flush()
    await keys.ensure_key(db, sealed.master(), me.id)
    store = object_store(app.state.settings)
    stored = await store.put(db, _once(b"a"), filename="a.txt", content_type="text/plain", now=now)
    grants = {
        who: OAuthGrant(
            client_id=grant_client.client_id,
            user_id=people[who].id,
            scope="api",
            refresh_hash=token_digest(who),
            refresh_expires_at=later,
            last_used_at=now,
        )
        for who in AGENT_USERS
    }
    db.add(grants["admin"])
    # 只授权给本机工具查业务系统的令牌：进不了管理接口。
    mcp_grant = OAuthGrant(
        client_id=grant_client.client_id,
        user_id=people["admin"].id,
        scope="mcp",
        refresh_hash=token_digest("mcp"),
        refresh_expires_at=later,
        last_used_at=now,
    )
    db.add(mcp_grant)

    def job(mode: str, **values: Any) -> CronJob:
        return CronJob(
            bot_id=bot.id,
            execution_mode=mode,
            name="日报",
            cron_expression="0 9 * * *",
            prompt="写日报",
            created_by=me.id,
            **values,
        )

    def work(status: str, **values: Any) -> WorkTask:
        return WorkTask(
            title="示例任务",
            status=status,
            requester_user_id=me.id,
            principal_user_id=me.id,
            requester_name="creator",
            **values,
        )

    def form(**values: Any) -> CredentialRequest:
        return CredentialRequest(
            bot_id=bot.id,
            user_id=me.id,
            origin_kind="chat",
            origin_chat_id="oc_private",
            origin_chat_type="single",
            fields=[{"key": "DEMO_TOKEN", "label": "令牌", "secret": True}],
            expires_at=later,
            **values,
        )

    ask = {"id": "a1", "kind": "question", "to_user_id": str(colleague.id), "question": "可以吗"}
    ask |= {"options": [{"key": "yes", "label": "可以"}, {"key": "no", "label": "不可以"}]}
    rows: dict[str, Any] = {
        "human-collaborators": BotHumanPartner(source_bot_id=bot.id, user_id=colleague.id),
        "alert-sources": BotAlertSource(
            bot_id=bot.id, chat_id="oc_alert", sender_union_id="on_x", service_user_id=service.id
        ),
        "api-aliases": BotConversationAlias(bot_id=bot.id, alias="订单", chat_id="oc_g"),
        "decisions": GroupObserveDecision(
            bot_id=bot.id, chat_id="oc_g", mode="shadow", outcome="silent"
        ),
        "memories": Memory(
            bot_id=bot.id, file_name="policy.md", content="原来的规则", content_hash=SHA
        ),
        "skill-approvals": SkillApproval(
            bot_id=bot.id,
            skill_id=skill.id,
            requested_security_prompt="",
            skill_revision=1,
            request_inputs_enc=cipher.encrypt("{}", "skill_approvals.request_inputs_enc"),
            requested_by=me.id,
        ),
        "cron-jobs": job("ai"),
        "self-reminders": job(personal_schedules.MODE),
        "reminder": job(reminders.MODE, schedule_kind="once", run_at=later),
        "work-tasks": work("in_progress", assignee_user_id=colleague.id),
        "asking-task": work("waiting", assignee_user_id=colleague.id, ask=ask),
        "paused-task": work("waiting", assignee_bot_id=bot.id, waiting_on={"kind": "paused"}),
        "done-task": work("done", assignee_user_id=colleague.id, closed_at=now),
        "system-batches": InteractionState(
            bot_id=bot.id, kind=batch.KIND, scope_key="demo", state={"user_id": str(me.id)}
        ),
        "chat-logs": ChatLog(
            bot_id=bot.id,
            bot_key=bot.bot_key,
            platform="feishu",
            user_id=me.id,
            chat_type="group",
            message_type="text",
            message_content="群里说的话",
            status="success",
            relay_session_id=uuid.uuid4(),
            request_at=now,
        ),
        "feishu-app-registrations": FeishuAppRegistration(
            user_id=me.id, purpose="create", status="failed", expires_at=later
        ),
        "wecom-bot-provisions": WecomBotProvision(user_id=me.id, status="failed", expires_at=later),
        "api-tokens": PersonalAccessToken(
            user_id=me.id,
            name="脚本",
            token_prefix="cmt_demo",
            token_hash=SHA,
            bot_ids=[bot.id],
            expires_at=later,
        ),
        "oauth-grants": grants["creator"],
        "credential-requests": form(),
        "credential-items": PersonalCredential(
            user_id=me.id, env_key="DEMO_TOKEN", label="令牌", value_enc="x"
        ),
        "gaps": AssistantGap(
            bot_id=assistant.id, seq=1, kind="business_system", key="demo", need_enc="查订单"
        ),
        # 图片真的在：链接里的令牌不对也回 404，不能靠「没有这张图」蒙混过去。
        "upload_id": ApiTaskUpload(
            client_key=uploader.app_key,
            user_id=me.id,
            sha256=SHA,
            size=1,
            content_type="image/png",
            data=b"a",
            expires_at=later,
        ),
    }
    db.add_all(rows.values())
    db.add_all(
        [
            BotMember(bot_id=bot.id, user_id=colleague.id),
            BotSkill(bot_id=bot.id, skill_id=skill.id, status="installed", installed_at=now),
            UserReached(bot_id=bot.id, user_id=me.id, platform_chat_id="oc_private"),
        ]
    )
    await db.flush()
    db.add(
        SystemAccessRequest(
            bot_id=assistant.id,
            gap_id=rows["gaps"].id,
            system_key="demo",
            reason="查订单要用",
            requested_by=me.id,
        )
    )
    credential = rows["credential-items"]
    attachment = WorkTaskAttachment(
        work_task_id=rows["work-tasks"].id,
        object_id=stored.id,
        filename="a.txt",
        content_type="text/plain",
        size=1,
        sha256=SHA,
        source="web",
        added_by_user_id=me.id,
    )
    db.add_all(
        [
            attachment,
            CredentialBinding(
                credential_id=credential.id, bot_id=bot.id, user_id=me.id, env_key="DEMO_TOKEN"
            ),
        ]
    )
    minted = await tokens.mint(db, me, name="脚本二", bot_ids=[bot.id], days=1)
    headers = {who: await session_headers(db, user) for who, user in people.items()}
    key = await active_key(db, cipher)
    for who, grant in grants.items():
        headers[f"cli:{who}"] = await session_headers(db, people[who], auth_method="cli")
        access = await oauth._mint_access(db, grant)
        headers[f"oauth:{who}"] = {"Authorization": f"Bearer {access}"}
        bot_token = issue_token(
            key,
            cipher,
            issuer="coreman",
            login=who,
            name=who,
            audience=PLATFORM_AUDIENCE,
            ttl=600,
        )
        headers[f"bot:{who}"] = {"Cookie": f"bot_token={bot_token}"}
    headers["token"] = {"Authorization": f"Bearer {minted.plaintext}"}
    mcp_access = await oauth._mint_access(db, mcp_grant)
    headers["mcp"] = {"Authorization": f"Bearer {mcp_access}"}
    headers["node"] = {"Authorization": f"Bearer {NODE_TOKEN}"}
    headers["relay"] = {"Authorization": f"Bearer {RELAY_TOKEN}"}
    # 都带上真的节点编号：编号不是秘密，认的得是令牌。
    for machine in ("token", "mcp", "node", "relay"):
        headers[machine]["X-Runtime-ID"] = str(node.id)
    objects = {
        name: str(row.code if isinstance(row, WorkTask) else row.id) for name, row in rows.items()
    }
    objects |= {
        "switch-jobs": str(task.id),
        "wecom": str(callback_app.id),
        # 链接是真的、秘密不对：编号认得出来也不能放行。
        "token": f"{link.id}.wrong",
        "now": str(int(now.timestamp())),
        "gaps": "G001",
        "systems": "demo",
        "bots": str(bot.id),
        "assistant": str(assistant.id),
        "relay": str(relay.id),
        "private-relay": str(private_relay.id),
        "private-node": str(private_node.id),
        "disabled-skill": str(disabled.id),
        "colleague-email": str(colleague.email),
        "chat-text": rows["chat-logs"].message_content,
        "runtime-nodes": str(node.id),
        "install-links": str(link.id),
        "skills": str(skill.id),
        "skill-sources": str(source.id),
        "users": str(colleague.id),
        "members": str(colleague.id),
        "colleague": str(colleague.id),
        "service": str(service.id),
        "attachments": str(attachment.id),
        "credentials": str(bot.id),
        "env_key": "DEMO_TOKEN",
        "provider": "claude",
        "session": str(rows["chat-logs"].relay_session_id),
        "env-group": "demo",
        "sha256": SHA,
        "nobody": str(uuid.uuid4()),
        "platform": "linux",
        "arch": "amd64",
    }
    await db.commit()
    return World(objects, headers)


@asynccontextmanager
async def undone(app: FastAPI) -> AsyncIterator[None]:
    """里面的请求照常提交，出来时整个撤销：有权的人每次都从同一份数据开始，也能真的删。"""
    kept = app.state.session_factory
    async with app.state.engine.connect() as conn:
        outer = await conn.begin()
        app.state.session_factory = async_sessionmaker(
            conn,
            class_=SealedSession,
            expire_on_commit=False,
            join_transaction_mode="create_savepoint",
        )
        try:
            yield
        finally:
            app.state.session_factory = kept
            await outer.rollback()


async def add_client(app: FastAPI, db: AsyncSession, key: str, scopes: list[str]) -> None:
    secret = app.state.cipher.encrypt(CLIENT_SECRET, "api_clients.secret_enc")
    db.add(ApiClient(app_key=key, name=key, scopes=scopes, secret_enc=secret))
    await db.flush()
