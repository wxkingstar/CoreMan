"""风险判定的完整入口：一次写请求进去，最后算高风险还是低风险、理由是什么。

单条规则各自的用例在 test_risk.py；这里都从判断入口进，某条规则没接进入口也会失败。
"""

from __future__ import annotations

import pytest

from coreman.core.cloud_proxy.risk import FALLBACK_REASON, Assessment
from tests.unit.cloud_proxy.test_risk import (
    INSTANCE,
    NOW,
    TEST_NS,
    FakeReader,
    _acl,
    _add,
    _cur,
    _dns,
    _dns_reader,
    _nacos,
    _record,
    _slb,
    assess,
)

CERT = "cert-manager"
TXT = "TXT 常用于域名所有权验证"
LOW = Assessment(high=False, reasons=())


# 域名解析：证书验证与域名归属记录 ----------------------------------------------------------------


@pytest.mark.parametrize(
    ("params", "expected"),
    [
        (_add(RR="_acme-challenge.test", Type="TXT", Value="token"), (CERT, TXT)),
        # 证书验证也可以用 CNAME 委托出去：目标可信、类型不敏感，只有这一条规则拦得住。
        (_add(RR="_acme-challenge", Type="CNAME", Value="x.example.net"), (CERT,)),
        (_add(RR="_dmarc", Type="TXT", Value="v=DMARC1; p=none"), (TXT,)),
        (_add(RR="_Verify", Type="txt", Value="owner"), (TXT,)),
        (_add(RR="@", Type="TXT", Value="v=spf1 -all"), ("根域名或泛解析", TXT)),
    ],
)
async def test_adding_ownership_records_needs_approval(
    params: dict[str, str], expected: tuple[str, ...]
) -> None:
    a = await _dns("AddDomainRecord", params)
    assert a.high and len(a.reasons) == len(expected), a.reasons
    assert all(part in reason for part, reason in zip(expected, a.reasons, strict=True)), a.reasons


async def test_renaming_a_certificate_record_away_needs_approval() -> None:
    """改名后的新名字很普通，被挪走的却是证书验证记录：按改之前的名字也要拦。"""
    record = _record(RR="_acme-challenge", Type="TXT", Value="token", Status="DISABLE")
    params = {"RecordId": "1", "RR": "notes", "Type": "TXT", "Value": "token"}
    a = await _dns("UpdateDomainRecord", params, _dns_reader(record=record))
    assert a.high and len(a.reasons) == 1 and CERT in a.reasons[0], a.reasons


async def test_turning_a_plain_record_into_an_ownership_record_needs_approval() -> None:
    record = _record(RR="notes", Type="TXT", Value="hello", Status="DISABLE")
    params = {"RecordId": "1", "RR": "_dmarc", "Type": "TXT", "Value": "hello"}
    a = await _dns("UpdateDomainRecord", params, _dns_reader(record=record))
    assert a.high and len(a.reasons) == 1 and TXT in a.reasons[0], a.reasons


async def test_enabling_a_paused_ownership_record_needs_approval() -> None:
    """启用时请求里只有记录编号，名称和类型得从现有记录里看。"""
    record = _record(RR="_dmarc", Type="TXT", Value="v=DMARC1; p=none", Status="DISABLE")
    params = {"RecordId": "1", "Status": "Enable"}
    a = await _dns("SetDomainRecordStatus", params, _dns_reader(record=record))
    assert a.high and len(a.reasons) == 1 and TXT in a.reasons[0], a.reasons


async def test_an_ordinary_txt_record_stays_low_risk() -> None:
    assert await _dns("AddDomainRecord", _add(RR="notes", Type="TXT", Value="hello")) == LOW


# 配置中心：请求带实例编号 ------------------------------------------------------------------------


@pytest.mark.parametrize("action", ["UpdateNacosConfig", "CreateNacosConfig"])
async def test_an_unregistered_nacos_instance_needs_approval(action: str) -> None:
    """命名空间是登记过的、内容也没删键，但写去的是另一个实例。"""
    content = "a: 0" if action == "UpdateNacosConfig" else None
    reader = _cur(content) if content else FakeReader({"GetNacosConfig": {}})
    a = await assess("mse", action, _nacos(TEST_NS, InstanceId="mse-elsewhere"), reader, now=NOW)
    assert a == Assessment(high=True, reasons=("MSE 实例 mse-elsewhere 不是登记的 Nacos 实例",))


@pytest.mark.parametrize("action", ["UpdateNacosConfig", "CreateNacosConfig"])
async def test_current_content_is_read_from_the_instance_being_written(action: str) -> None:
    content = "a: 0" if action == "UpdateNacosConfig" else None
    reader = _cur(content) if content else FakeReader({"GetNacosConfig": {}})
    a = await assess("mse", action, _nacos(TEST_NS, InstanceId=INSTANCE), reader, now=NOW)
    assert a == LOW
    assert reader.calls == [
        (
            "mse",
            "GetNacosConfig",
            {
                "NamespaceId": TEST_NS,
                "Group": "g",
                "DataId": "d.yaml",
                "InstanceId": INSTANCE,
            },
        )
    ]


# 配置中心：YAML 内容 ----------------------------------------------------------------------------

TYPED = """\
enabled: true
debug: False
verbose: FALSE
mode: 0o17
mask: 0x1f
limit: {limit}
true: x
"""


async def test_changing_one_value_among_booleans_and_based_integers_is_low_risk() -> None:
    params = _nacos(TEST_NS, Content=TYPED.format(limit=20))
    a = await assess("mse", "UpdateNacosConfig", params, _cur(TYPED.format(limit=10)), now=NOW)
    assert a == LOW


async def test_dropping_a_boolean_key_is_still_noticed() -> None:
    params = _nacos(TEST_NS, Content=TYPED.format(limit=10).replace("true: x\n", ""))
    a = await assess("mse", "UpdateNacosConfig", params, _cur(TYPED.format(limit=10)), now=NOW)
    assert a == Assessment(high=True, reasons=("删除了现有的键：True",))


async def test_writing_the_same_integer_key_in_another_base_drops_nothing() -> None:
    params = _nacos(TEST_NS, Content="15: a\n31: b\n")
    a = await assess("mse", "UpdateNacosConfig", params, _cur("0o17: a\n0x1f: b\n"), now=NOW)
    assert a == LOW


async def test_a_new_config_with_several_yaml_documents_needs_approval() -> None:
    params = _nacos(TEST_NS, Content="a: 1\n---\nb: 2\n")
    a = await assess("mse", "UpdateNacosConfig", params, _cur("a: 0"), now=NOW)
    assert a.high and "无法按 yaml 解析" in a.reasons[0]


async def test_a_current_config_with_several_yaml_documents_needs_approval() -> None:
    """现有内容有两段、新内容只剩第一段：只比第一段就看不出第二段被删了。"""
    params = _nacos(TEST_NS, Content="a: 1\n")
    a = await assess("mse", "UpdateNacosConfig", params, _cur("a: 0\n---\nb: 2\n"), now=NOW)
    assert a == Assessment(high=True, reasons=(FALLBACK_REASON,))


# 白名单：不是公网的地址 --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "entry",
    ["10.0.0.1", "100.64.0.1", "127.0.0.1", "169.254.1.1", "224.0.1.1", "fd00:1:2:3::/64"],
)
async def test_allowing_a_non_public_address_needs_approval(entry: str) -> None:
    a = await _slb(_acl(entry))
    assert a.high and len(a.reasons) == 1 and "不是公网地址" in a.reasons[0], a.reasons
