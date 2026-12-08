"""Tests for nyaa search and torrent download."""

from functools import partial

import httpx
import pytest

from local_mcp.lib import torrent
from local_mcp.tools.anime import anime_add

NYAA_ROW_HTML = """
<html><body><table><tbody>
<tr class="success">
  <td>cat</td>
  <td><a href="/view/1" title="[SubsPlease] Tenmaku no Jaadugar - 03 (1080p) [AAAA].mkv">[SubsPlease] Tenmaku no Jaadugar - 03 (1080p) [AAAA].mkv</a></td>
  <td><a href="/download/1.torrent"><i class="fa-download"></i></a><a href="magnet:?xt=urn:btih:abc"><i class="fa-magnet"></i></a></td>
  <td>1.4 GiB</td><td>2026-07-08</td><td>100</td><td>2</td><td>500</td>
</tr>
</tbody></table></body></html>
"""


@pytest.mark.asyncio
async def test_search_releases_builds_query_and_parses(monkeypatch):
    captured = {}

    class FakeResponse:
        text = NYAA_ROW_HTML

        def raise_for_status(self):
            pass

    class FakeClient:
        def __init__(self, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def get(self, url, timeout=None):
            captured["url"] = url
            return FakeResponse()

    monkeypatch.setattr(torrent.httpx, "AsyncClient", FakeClient)
    results = await torrent.search_releases("jaadugar", group="SubsPlease", quality="1080")
    assert "f=2" in captured["url"] and "c=1_2" in captured["url"]
    assert "SubsPlease" in captured["url"] and "jaadugar" in captured["url"]
    assert len(results) == 1
    assert results[0]["title"] == "Tenmaku no Jaadugar"
    assert results[0]["episode"] == 3.0
    assert results[0]["torrent"] == "https://nyaa.si/download/1.torrent"


@pytest.fixture
def watch_dir(temp_dir, monkeypatch):
    monkeypatch.setattr(torrent, "WATCH_DIR", temp_dir / "watch")
    return temp_dir / "watch"


def serve(monkeypatch, handler):
    """Answer torrent.download's request with handler; return the URLs it saw."""
    seen = []

    def record(request):
        seen.append(str(request.url))
        return handler(request)

    monkeypatch.setattr(
        torrent.httpx, "Client", partial(httpx.Client, transport=httpx.MockTransport(record))
    )
    return seen


def test_download_saves_nyaa_torrent(watch_dir, monkeypatch):
    serve(monkeypatch, lambda request: httpx.Response(200, content=b"d4:infod4:name1:xee"))

    dest = torrent.download("https://nyaa.si/download/123.torrent")

    assert dest == watch_dir / "123.torrent"
    assert dest.read_bytes() == b"d4:infod4:name1:xee"


@pytest.mark.parametrize("src", [
    "/etc/shared-htpasswd",
    "relative.torrent",
    "file:///etc/passwd",
    "http://nyaa.si/download/1.torrent",
    "http://127.0.0.1:8083/admin/1.torrent",
    "https://nyaa.si.evil.example/download/1.torrent",
    "https://evil.example/https://nyaa.si/download/1.torrent",
    "https://user@nyaa.si/download/1.torrent",
    "https://nyaa.si:8443/download/1.torrent",
    "https://nyaa.si/download/../view/1.torrent",
    "https://nyaa.si/download/1.torrent?x=1",
    "https://nyaa.si/download/1.torrent\n",
    "https://nyaa.si/view/1",
])
def test_download_refuses_anything_but_nyaa_download_urls(watch_dir, monkeypatch, src):
    seen = serve(monkeypatch, lambda request: httpx.Response(200, content=b"x"))

    with pytest.raises(ValueError):
        torrent.download(src)

    assert seen == []
    assert list(watch_dir.glob("*")) == []


@pytest.mark.parametrize("response", [
    httpx.Response(302, headers={"location": "http://127.0.0.1:8083/admin"}),
    httpx.Response(404),
    httpx.Response(200, content=b"x" * (torrent.MAX_TORRENT_BYTES + 1)),
])
def test_download_writes_nothing_on_bad_response(watch_dir, monkeypatch, response):
    seen = serve(monkeypatch, lambda request: response)

    with pytest.raises((ValueError, httpx.HTTPError)):
        torrent.download("https://nyaa.si/download/1.torrent")

    assert seen == ["https://nyaa.si/download/1.torrent"]
    assert list(watch_dir.glob("*")) == []


def test_download_gives_up_after_deadline(watch_dir, monkeypatch):
    serve(monkeypatch, lambda request: httpx.Response(200, content=b"x"))
    monkeypatch.setattr(torrent, "DOWNLOAD_DEADLINE", -1)

    with pytest.raises(ValueError):
        torrent.download("https://nyaa.si/download/1.torrent")

    assert list(watch_dir.glob("*")) == []


@pytest.mark.parametrize("src", ["/etc/shared-htpasswd", "http://127.0.0.1:8083/x"])
def test_anime_add_reports_refused_source(watch_dir, src):
    result = anime_add.fn(torrent_src=src, series="../../../../var/lib/mcp/big", episode=1)

    assert "error" in result
    assert list(watch_dir.parent.rglob("*.torrent")) == []
