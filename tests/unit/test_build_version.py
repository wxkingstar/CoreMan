"""coreman.__version__ 取构建时传入的版本号与提交号。"""

import importlib

import pytest

import coreman


@pytest.fixture
def reload_version(monkeypatch):
    def load(version: str | None, revision: str | None) -> str:
        env = {"COREMAN_BUILD_VERSION": version, "COREMAN_BUILD_REVISION": revision}
        for name, value in env.items():
            if value is None:
                monkeypatch.delenv(name, raising=False)
            else:
                monkeypatch.setenv(name, value)
        return importlib.reload(coreman).__version__

    yield load
    monkeypatch.delenv("COREMAN_BUILD_VERSION", raising=False)
    monkeypatch.delenv("COREMAN_BUILD_REVISION", raising=False)
    importlib.reload(coreman)


def test_daily_tag_version_replaces_the_source_version(reload_version):
    assert reload_version("1.0.7", "a359da0e7dea1234") == "1.0.7+a359da0e7dea"


def test_without_a_build_version_the_source_version_is_kept(reload_version):
    source = reload_version(None, None)
    assert reload_version("", "a359da0e7dea") == f"{source}+a359da0e7dea"


@pytest.mark.parametrize("bad", ["v1.0.7", "1.0", "latest", "1.0.7\n"])
def test_a_malformed_build_version_is_ignored(reload_version, bad):
    source = reload_version(None, None)
    assert reload_version(bad, None) == source
