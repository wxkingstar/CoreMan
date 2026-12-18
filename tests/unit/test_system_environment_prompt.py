from types import SimpleNamespace
from typing import Any

from coreman.core.auth.system_access import (
    SAND_ENVIRONMENT_RULE,
    TEST_ENVIRONMENT_RULE,
    systems_prompt,
)


def _system(key: str, environment: str) -> Any:
    return SimpleNamespace(
        key=key,
        name="Growth",
        base_url=f"https://{key}.example.com",
        openapi_url=f"https://{key}.example.com/openapi.yaml",
        token_delivery="env",
        token_provider="builtin",
        environment=environment,
    )


def test_test_environment_systems_are_labelled_and_explained() -> None:
    prompt = systems_prompt(
        [_system("growth", "production"), _system("growth_test", "test")], mounted=True
    )
    assert "- Growth (growth)：" in prompt
    assert "- Growth (growth_test，测试环境)：" in prompt
    assert prompt.count(TEST_ENVIRONMENT_RULE) == 1


def test_no_rule_without_test_systems() -> None:
    prompt = systems_prompt([_system("growth", "production")], mounted=True)
    assert "测试环境" not in prompt
    assert SAND_ENVIRONMENT_RULE not in prompt


def test_sand_warns_about_live_data_even_without_test_systems() -> None:
    sand = _system("growth_sand", "sand")
    sand.token_delivery = "proxy"
    prompt = systems_prompt([sand], mounted=True)
    assert "growth_sand，仿真环境（Sand，操作线上数据）" in prompt
    assert "直接读写线上数据" in prompt
    assert "明确指定仿真环境或 Sand" in prompt
    assert "禁止用仿真环境做测试" in prompt
    assert TEST_ENVIRONMENT_RULE not in prompt


def test_sand_and_test_rules_coexist_and_are_not_repeated() -> None:
    prompt = systems_prompt(
        [_system("a", "sand"), _system("b", "sand"), _system("c", "test")], mounted=True
    )
    assert prompt.count(SAND_ENVIRONMENT_RULE) == prompt.count(TEST_ENVIRONMENT_RULE) == 1
