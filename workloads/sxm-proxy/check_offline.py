"""Offline check: render_m3u output + HTTP surface, no SiriusXM credentials."""

import asyncio
import os
import sys

os.environ.setdefault("SXM_PUBLIC_BASE", "http://sxm.dispatcharr.svc.cluster.local:8080")
sys.path.insert(0, os.path.dirname(__file__))

import app as sxm  # noqa: E402


class FakeChannel:
    def __init__(self, cid, num, title, genre, unentitled=False):
        self.id, self.channel_number, self.title = cid, num, title
        self.type, self.genre, self.unentitled = "channel-linear", genre, unentitled

    def image_url(self, name="tile", aspect_ratio="1x1", size=(300, 300)):
        return f"https://img.siriusxm.com/{self.id}_300.jpg"


class FakeClient:
    async def get_channels(self):
        return [
            FakeChannel("hits-1", "2", "SiriusXM Hits 1", "Pop"),
            FakeChannel("yacht", "14", "Yacht Rock Radio", "Rock"),
            FakeChannel("gone", "99", "Dead Channel", "Rock", unentitled=True),
        ]

    async def is_entitled(self):
        return True


def test_render():
    out = sxm.render_m3u(FakeClient().get_channels.__self__ and [
        FakeChannel("hits-1", "2", "SiriusXM Hits 1", "Pop"),
        FakeChannel("yacht", "14", "Yacht Rock Radio", "Rock"),
        FakeChannel("gone", "99", "Dead Channel", "Rock", unentitled=True),
    ])
    assert out.startswith("#EXTM3U\n"), out
    assert 'tvg-id="sxm-hits-1"' in out
    assert 'tvg-chno="2"' in out and 'radio="true"' in out
    assert 'group-title="Pop"' in out
    assert "http://sxm.dispatcharr.svc.cluster.local:8080/stream/channel-linear/yacht/live.ts?window=90" in out
    assert "Dead Channel" not in out, "unentitled channel leaked into playlist"
    assert out.index("hits-1") < out.index("yacht"), "not sorted by channel number"
    print(out)


async def test_connect_retries():
    """The killswitch blocks everything until the tunnel is up; login must retry."""
    sleep = sxm.asyncio.sleep

    async def no_sleep(_):
        return None

    sxm.asyncio.sleep = no_sleep
    try:
        class Flaky(FakeClient):
            def __init__(self):
                self.calls = 0

            async def connect(self):
                self.calls += 1
                if self.calls < 3:
                    raise OSError("network unreachable")

        client = Flaky()
        await sxm._connect(client)
        assert client.calls == 3, client.calls
        print("retried login:", client.calls, "attempts")
    finally:
        sxm.asyncio.sleep = sleep


async def test_http():
    from aiohttp.test_utils import TestClient, TestServer

    application = sxm.make_app(FakeClient())
    paths = sorted({r.resource.canonical for r in application.router.routes()})
    print("routes:", paths)
    assert "/channels.m3u" in paths and "/healthz" in paths
    assert "/stream/{entity_type}/{entity_id}/live.ts" in paths, "ts route not mounted"
    assert any(p.startswith("/stream/") for p in paths), "stream routes not mounted"
    assert "/channels.m3u" in paths

    async with TestClient(TestServer(application)) as client:
        r = await client.get("/channels.m3u")
        assert r.status == 200, r.status
        body = await r.text()
        assert body.count("#EXTINF:") == 2, body
        r = await client.get("/healthz")
        assert r.status == 200 and (await r.json())["entitled"] is True


test_render()
asyncio.run(test_connect_retries())
asyncio.run(test_http())
print("OK")
