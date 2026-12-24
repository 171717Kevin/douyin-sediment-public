
import pytest

from douyin_wiki.adapters.egress import DOUYIN_EGRESS, permitted_url


@pytest.mark.parametrize(("url", "expected"), [
    ("https://www.douyin.com/user/self", True),
    ("https://v26.douyinvod.com/media-video/test", True),
    ("https://p1.douyinpic.com/test", True),
    ("https://douyin.com.evil.invalid/test", False),
    ("https://evil.invalid@www.douyin.com/test", False),
    ("https://www.douyin.com:444/test", False),
    ("http://www.douyin.com/test", False),
    ("https://127.0.0.1/test", False),
])
def test_runtime_domain_boundary(url, expected):
    assert permitted_url(url, DOUYIN_EGRESS) is expected


@pytest.mark.asyncio
async def test_direct_media_rejects_external_redirect_before_contact(monkeypatch):
    import httpx

    from douyin_wiki.adapters.egress import media_response
    from douyin_wiki.errors import ExternalToolError

    requests = []
    client = httpx.AsyncClient

    def respond(request):
        requests.append(request.url.host)
        return httpx.Response(302, headers={"location": "https://evil.invalid/test"})

    monkeypatch.setattr(
        httpx, "AsyncClient",
        lambda **kwargs: client(transport=httpx.MockTransport(respond), **kwargs),
    )
    with pytest.raises(ExternalToolError, match="未审核"):
        async with media_response("https://www.douyin.com/start", DOUYIN_EGRESS, headers={}):
            pytest.fail("外部跳转不应交给调用者")
    assert requests == ["www.douyin.com"]
