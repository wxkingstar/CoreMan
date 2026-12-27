# Contributing

Issues and pull requests are welcome. Describe the behavior you want to change, include a minimal reproduction, and explain how the change was verified.

Use a dedicated development database. Never commit credentials, production data, personal conversations, installation tokens, or internal screenshots. Follow [SECURITY.md](SECURITY.md) for private vulnerability reports.

## Local development

The backend needs Python 3.12+, uv and PostgreSQL 16. The frontend needs Node.js 22.12+.

```sh
uv sync --all-groups
cp .env.example .env
# Edit .env: set a local DATABASE_URL, a strong administrator password, MASTER_KEY and SESSION_SECRET
# Generate MASTER_KEY:
python3 -c 'import os,base64;print(base64.b64encode(os.urandom(32)).decode())'
# Generate SESSION_SECRET:
python3 -c 'import secrets;print(secrets.token_urlsafe(32))'
uv run --env-file .env alembic upgrade head
uv run uvicorn coreman.api.main:app --reload --port 8000
# In another terminal:
cd web
npm ci
npm run dev
```

Open <http://localhost:5173/>. The dev proxy forwards `/api` to the backend on port 8000. The API and frontend alone do not process chat tasks; the full path also needs the gateways, workers and scheduler, so use Compose for end-to-end testing. When you run the API by hand, build the runtime bundles separately, see [Runtime development](runtime_daemon/README.md).

`coreman/api` is the management API, `coreman/core` holds shared business components, and `coreman/runtime` contains the gateways, workers and scheduler. `web` is the Vue 3 admin console, `runtime_daemon` is the execution side, `deploy` holds deployment configuration, `migrations` holds database migrations and `tests` holds the test suites.

## Checks

Pull requests and pushes to main only run static checks and the tests that guard the main message flow (a message comes in, the answer goes out); the complete suites run once a day on main. So before submitting, run the checks relevant to your change yourself:

```sh
uv run python scripts/main-flow.py pytest -n auto  # the main message flow, same as CI
uv run pytest                                      # everything
uv run ruff check .
uv run mypy coreman
cd web
npm ci
npx vitest run
npm run lint
npm run build
```

`uv run pytest -n auto` runs the suite in parallel. With `TEST_DATABASE_URL` set, each worker recreates its own database `<name>_gw<N>` on that server, so the role needs `CREATEDB`.

Without `TEST_DATABASE_URL`, the database tests start a temporary PostgreSQL container themselves. To use one throwaway server across runs instead, start it and point `TEST_DATABASE_URL` at it. The three `-c` settings are the ones CI turns off, because every database test ends by truncating all business tables:

```sh
docker run -d --name coreman-test-db -p 127.0.0.1:55432:5432 -e POSTGRES_USER=coreman -e POSTGRES_PASSWORD=coreman -e POSTGRES_DB=coreman_test postgres:16 -c fsync=off -c synchronous_commit=off -c full_page_writes=off
export TEST_DATABASE_URL=postgresql+asyncpg://coreman:coreman@127.0.0.1:55432/coreman_test
```

The tests wipe the database `TEST_DATABASE_URL` names. The run is therefore refused at startup, before anything is touched, unless the database name, split on `_` or `-`, has a part that is exactly `test` or `dev`: `coreman_test` and `coreman_dev` pass, `coreman` and `coreman_prod` do not.

Runtime driver changes also require `go test ./...` from `runtime_daemon/drivers`.

The main message flow is described in [docs/message-main-flow.md](docs/message-main-flow.md) (Chinese), and `tests/main_flow.json` lists the tests that guard each step. Update that file when you change a step or rename one of those tests.

Everything the admin console can do must also be possible from the `coreman` CLI. When you add or change an `/api/admin/*`, `/api/me/*` or `/api/self-reminders/*` endpoint, add the matching command or option in `coreman/admin_cli`, document it in [docs/admin-cli.md](docs/admin-cli.md) and test it in the same pull request. `tests/unit/test_cli_coverage.py` fails when an endpoint path or request-body field has no CLI counterpart; endpoints that must not be exposed (for example those only open to the owner's own console login) go into its `ROUTE_EXEMPT` or `FIELD_EXEMPT` table with a reason.

This repository is public: use placeholders such as `example.com` and `/Users/alice` in code, tests and docs. `tests/unit/test_internal_names.py` fails when a tracked file mentions the maintainers' company name or mail domain.

Never point tests at a production database. Permissions, callbacks, networking and AI CLI sign-in on real platforms must be verified in your own deployment; passing simulated tests does not mean the external platform integration is complete.

A Chinese version of these notes is in [docs/development.md](docs/development.md).

Only contribute work you have permission to share under this project's MIT license. Keep existing third-party copyright and license notices intact.
