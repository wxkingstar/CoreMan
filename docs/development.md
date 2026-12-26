# 本地开发与测试

只想试用或部署 CoreMan 时，按 [README 的快速开始](../README.md#快速开始) 用 Docker Compose 启动即可。本文面向需要修改代码的开发者。

## 本地开发

后端需要 Python 3.12+、uv 与 PostgreSQL 16；前端需要 Node.js 22.12+。以下命令使用专用开发数据库：

```bash
uv sync --all-groups
cp .env.example .env
# 编辑 .env：配置本地 DATABASE_URL、强管理员密码、MASTER_KEY、SESSION_SECRET
# 生成 MASTER_KEY：
python3 -c 'import os,base64;print(base64.b64encode(os.urandom(32)).decode())'
# 生成 SESSION_SECRET：
python3 -c 'import secrets;print(secrets.token_urlsafe(32))'
uv run --env-file .env alembic upgrade head
uv run uvicorn coreman.api.main:app --reload --port 8000
# 另一个终端：
cd web
npm ci
npm run dev
```

访问 <http://localhost:5173/>；开发代理将 `/api` 转发到后端 8000 端口。仅启动 API 和前端不会处理聊天任务，完整链路还需要网关、worker 与 scheduler，建议使用 Compose 联调。手工启动 API 时，Runtime 安装包需另行构建，见 [Runtime 开发说明](../runtime_daemon/README.md)。

## 验证

```bash
uv run python scripts/main-flow.py pytest -n auto  # 只跑消息处理主流程，PR 和合入 main 时 CI 跑的就是这一组
uv run pytest                          # 全量；数据库测试需 Docker 或独立 TEST_DATABASE_URL
uv run pytest -n auto                  # 并行：每个 worker 在 TEST_DATABASE_URL 所在服务器上建独立库，账号需 CREATEDB
uv run ruff check .
uv run mypy coreman
cd web
npx vitest run
npm run lint
npm run build
```

没有设置 `TEST_DATABASE_URL` 时，数据库测试会自己用 Docker 起一个临时 PostgreSQL。想让多次运行共用一个临时库，可以先起一个，再让 `TEST_DATABASE_URL` 指向它。三个 `-c` 参数与 CI 的设置相同，CI 关掉它们是因为每个数据库测试结束时都要清空全部业务表：

```bash
docker run -d --name coreman-test-db -p 127.0.0.1:55432:5432 -e POSTGRES_USER=coreman -e POSTGRES_PASSWORD=coreman -e POSTGRES_DB=coreman_test postgres:16 -c fsync=off -c synchronous_commit=off -c full_page_writes=off
export TEST_DATABASE_URL=postgresql+asyncpg://coreman:coreman@127.0.0.1:55432/coreman_test
```

测试会清空 `TEST_DATABASE_URL` 指向的库。所以库名按 `_` 或 `-` 分段后，必须有一段是 `test` 或 `dev`（`coreman_test`、`coreman_dev` 可以，`coreman`、`coreman_prod` 不行），否则测试一启动就拒绝执行，不会碰任何库。

改动 Runtime 驱动时，还需在 `runtime_daemon/drivers` 下执行 `go test ./...`；只跑主流程用 `python3 scripts/main-flow.py go`。

CI 在 PR 和合入 main 时只跑静态检查和主流程用例，全量每天定时跑一次。所以提交前请在本机跑一遍和改动有关的测试。改了主流程的步骤（见 [消息处理主流程](message-main-flow.md)），或重命名了里面的用例，要同时改 `tests/main_flow.json`。

请勿让测试连接生产数据库。真实平台的权限、回调、网络及 AI CLI 登录状态需要在自己的部署环境中验证；模拟测试通过不代表外部平台接入已完成。

## 管理接口与命令行同步

管理台能做的事，`coreman` 命令行也要能做。新增或修改 `/api/admin/*`、`/api/me/*`、`/api/self-reminders/*` 接口时，在同一个 PR 里：

1. 在 `coreman/admin_cli` 补上命令或参数（写接口请求体的新字段也要有参数）；
2. 更新 [管理命令](admin-cli.md)，命令行帮助站页面 `coreman/docs_site/pages/coreman-cli.md` 的常用命令有变化时一并更新；
3. 给新命令写测试（参照 `tests/api/test_admin_cli*.py`）。

`tests/unit/test_cli_coverage.py` 会检查每个这类接口的路径和请求体字段在命令行源码里都有对应，缺了就失败。确实不该做成命令的（例如只对本人在管理台里的登录开放的接口），写进该文件的 `ROUTE_EXEMPT` 或 `FIELD_EXEMPT` 并写明原因。

## 目录结构

| 目录 | 内容 |
|---|---|
| `coreman/api` | 管理 API |
| `coreman/core` | 共享业务组件 |
| `coreman/runtime` | 网关、worker 与 scheduler |
| `web` | Vue 3 管理台 |
| `runtime_daemon` | 执行端（Runtime Daemon 与 Go 驱动） |
| `deploy` | Docker Compose、Caddy 与部署脚本 |
| `migrations` | 数据库迁移 |
| `tests` | 测试 |

提交 Pull Request 前请阅读 [CONTRIBUTING.md](../CONTRIBUTING.md) 与 [安全说明](../SECURITY.md)。
