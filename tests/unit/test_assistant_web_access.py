import httpx
import pytest
from pydantic import ValidationError

from coreman.core.assistants import web_access
from coreman.core.settings_schema import SettingsPatch


@pytest.mark.parametrize(
    "host",
    [
        "*.example.org",
        "faß.example",
        "127.0.0.1",
        "localhost",
        "a/b",
        "a:443",
        "a..com",
        "user@a.com",
        "example.com.",
        "https://docs.example.org",
    ],
)
def test_strict_hostname(host):
    with pytest.raises(ValidationError):
        SettingsPatch(assistant_web_domains=[host])


def test_idna_hosts_are_distinct():
    assert not web_access.permitted(httpx.URL("https://faß.example/"), ["fass.example"])
    assert web_access.permitted(httpx.URL("https://faß.example/"), ["xn--fa-hia.example"])


def test_normalized_domains():
    assert SettingsPatch(
        assistant_web_domains=["Docs.Example.org", "docs.example.org"]
    ).changes() == {"assistant_web_domains": ["docs.example.org"]}


@pytest.mark.parametrize(
    "url",
    [
        "http://docs.example.org",
        "https://other.docs.example.org",
        "https://x@docs.example.org",
        "https://docs.example.org:99",
        "https://docs.example.org/?q=data",
    ],
)
def test_exact_origin(url):
    assert not web_access.permitted(httpx.URL(url), ["docs.example.org"])


async def test_read_only_text_and_recheck_redirect():
    requests = []

    def serve(request):
        requests.append(request)
        if request.url.path == "/redirect":
            return httpx.Response(302, headers={"Location": "https://outside.example.org/"})
        return httpx.Response(200, html="<p>Public information</p><script>doSomething()</script>")

    async def check(url):
        return web_access.permitted(url, ["docs.example.org"])

    async with httpx.AsyncClient(transport=httpx.MockTransport(serve)) as client:
        result = await web_access.read(client, "https://docs.example.org/hello", check)
        assert result["text"] == "Public information"
        assert (await web_access.read(client, "https://docs.example.org/redirect", check))[
            "error"
        ] == "domain_not_allowed"
    assert [r.url.host for r in requests] == ["docs.example.org"] * 2
