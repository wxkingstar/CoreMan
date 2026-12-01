import pytest

from coreman.core.runtime_nodes.common import install_root, root_matches


@pytest.mark.parametrize("value", ["~/CoreMan", "~/work/ai", "/home/ai"])
def test_install_root_accepts(value):
    assert install_root(value) == value


@pytest.mark.parametrize("value", ["~", "~/", "~/../x", "~user/x", "relative", "/", "~/a\x01"])
def test_install_root_rejects(value):
    with pytest.raises(ValueError):
        install_root(value)


def test_root_matches():
    assert root_matches("~/CoreMan", "/srv/demo/CoreMan")
    assert root_matches("~/work/ai", "/home/demo/work/ai")
    assert not root_matches("~/CoreMan", "/srv/demo/Other")
    assert not root_matches("~/CoreMan", "CoreMan")
    assert not root_matches("~/CoreMan", "/CoreMan")
    assert not root_matches("~/work/ai", "/work/ai")
    assert root_matches("~/CoreMan", "/root/CoreMan")
    assert root_matches("/home/ai", "/home/ai")
    assert not root_matches("/home/ai", "/home/ai2")
