"""Exercise the /live.ts route over real HTTP with a fake SiriusXM session.

Serves a local HLS playlist in place of aiosxm's, then pulls the TS route and
checks MPEG-TS actually comes back with both an audio and a video stream.
"""

import asyncio
import os
import subprocess
import sys

os.environ.setdefault("SXM_PUBLIC_BASE", "http://sxm.dispatcharr.svc.cluster.local:8080")
sys.path.insert(0, os.path.dirname(__file__))

from aiohttp import web  # noqa: E402

import app as sxm  # noqa: E402


class FakeClient:
    async def get_channels(self):
        return []

    async def is_entitled(self):
        return True


async def main():
    playlist = (
        "#EXTM3U\n#EXT-X-VERSION:3\n#EXT-X-TARGETDURATION:6\n"
        "#EXT-X-MEDIA-SEQUENCE:0\n#EXTINF:6.0,\n/seg.aac\n#EXT-X-ENDLIST\n"
    )
    application = sxm.make_app(FakeClient())
    # fake aiosxm playlist + segment routes, same shape ffmpeg reads back
    application.router.add_get(
        "/stream/channel-linear/{id}/playlist.m3u8",
        lambda r: web.Response(text=playlist, content_type="application/vnd.apple.mpegurl"),
    )
    application.router.add_get("/seg.aac", lambda r: web.FileResponse("/tmp/a.aac"))
    # aiohttp matches in registration order and aiosxm's
    # /stream/{type}/{id}/{segment_file} catch-all was registered first, so hoist
    # the fake playlist route just behind /live.ts.
    resources = application.router._resources
    seg = resources.pop()
    pl = resources.pop()
    resources.insert(1, pl)
    resources.insert(2, seg)

    from aiohttp.test_utils import TestServer

    server = TestServer(application)
    await server.start_server()
    sxm.PORT = server.port
    try:
        import aiohttp

        url = f"http://127.0.0.1:{server.port}/stream/channel-linear/fake/live.ts"
        async with aiohttp.ClientSession() as sess:
            async with sess.get(url) as r:
                print("status", r.status, "ctype", r.headers["Content-Type"])
                assert r.headers["Content-Type"] == "video/mp2t", r.headers["Content-Type"]
                data = b""
                while len(data) < 150_000:
                    chunk = await r.content.read(32768)
                    if not chunk:
                        break
                    data += chunk
        print("bytes", len(data))
        assert len(data) > 10_000, len(data)
        open("/tmp/route.ts", "wb").write(data)
    finally:
        await server.close()
    out = subprocess.run(
        ["ffprobe", "-hide_banner", "-v", "error", "-show_entries",
         "stream=codec_type", "-of", "csv=p=0", "/tmp/route.ts"],
        capture_output=True, text=True,
    )
    kinds = sorted(set(k.strip() for k in out.stdout.split() if k.strip()))
    print("streams", kinds)
    assert kinds == ["audio", "video"], kinds


asyncio.run(main())
print("OK")
