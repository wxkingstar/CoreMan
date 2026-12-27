"""管理台照着后端又写了一遍的规则，与 `tests/fixtures/web_mirrored_rules.json` 对照，后端这一侧。

凭证字段、提示词段落、模型归属、思考档位、知识库双链、助理设置校验在前端各有一份，注释里写着
「改动要同步」。`web/tests/mirroredRules.spec.ts` 用同一份清单核对前端：只改一边会有一侧变红。
"""

from __future__ import annotations

import json
from pathlib import Path

import httpx
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.assistants import notes
from coreman.core.bots.secrets import CREDENTIAL_KEYS
from coreman.core.db.models import EFFORT_LEVELS, ModelCatalog
from coreman.core.prompting.defaults import PROMPT_DEFAULTS_BY_KEY
from coreman.core.relay.models import backend_of, fit_effort
from coreman.core.settings_schema import SettingsPatch
from tests.api.my_assistant_helpers import URL, code, owned

RULES = json.loads(
    (Path(__file__).resolve().parents[1] / "fixtures" / "web_mirrored_rules.json").read_text(
        "utf-8"
    )
)


def test_credential_fields() -> None:
    fields = {platform: [key for key, _ in spec] for platform, spec in CREDENTIAL_KEYS.items()}
    assert fields == RULES["credential_keys"]


def test_prompt_segments() -> None:
    listed = [f"prompt_{name}" for name in RULES["prompt_segments"]]
    assert list(PROMPT_DEFAULTS_BY_KEY) == listed
    # 设置接口收的提示词也是这几段：多一段而管理台不知道，就没有地方能填。
    assert {name for name in SettingsPatch.model_fields if name.startswith("prompt_")} == set(
        listed
    )


def test_backend_of_a_model() -> None:
    assert {model: backend_of(model) for model in RULES["backends"]} == RULES["backends"]


def test_effort_levels() -> None:
    assert list(EFFORT_LEVELS) == RULES["effort_levels"]
    catalog = [ModelCatalog(**row) for row in RULES["effort_catalog"]]
    fitted = {
        model: {level: fit_effort(model, level, catalog) for level in EFFORT_LEVELS}
        for model in RULES["effort_fits"]
    }
    assert fitted == RULES["effort_fits"]


def test_note_links() -> None:
    pages = {notes.same_page(path): path for path in RULES["note_paths"]}
    found = {target: notes._resolve(pages, target) for target in RULES["note_links"]}
    assert found == RULES["note_links"]


async def test_assistant_settings(client: httpx.AsyncClient, db_session: AsyncSession) -> None:
    await owned(client, db_session)
    shown = (await client.get(f"{URL}/settings")).json()["data"]
    assert RULES["prefs_limits"].items() <= shown["limits"].items()
    for case in RULES["prefs_cases"]:
        # 每次都把各项给全：上一条通过的改动不影响这一条。
        r = await client.patch(f"{URL}/settings", json=RULES["prefs"] | case["change"])
        assert (r.status_code == 200, code(r)) == (case["code"] is None, case["code"]), case
