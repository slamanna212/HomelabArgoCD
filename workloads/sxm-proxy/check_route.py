"""Exercise /live.ts over real HTTP and ffmpeg with fake SiriusXM sessions.

Two accounts: the preferred one hands ffmpeg a playlist that 404s its segment,
so the first attempt dies before a byte. The route must fall over to the second
account and still return MPEG-TS with an audio and a video stream.
"""

import asyncio
import os
import subprocess
import sys

HERE = os.path.dirname(__file__)
os.environ.setdefault("SXM_PUBLIC_BASE", "http://sxm.dispatcharr.svc.cluster.local:8080")
sys.path.insert(0, HERE)

from aiohttp import web  # noqa: E402

import app as sxm  # noqa: E402

AAC = os.path.join(HERE, ".check", "tone.aac")


class FakeStream:
    def __init__(self, index, segment):
        self.index, self.segment = index, segment

    async def get_proxied_playlist(self, key_url, bitrate=None, *, absolute_segments=False, window=None):
        assert key_url.startswith(f"/a{self.index}/"), key_url
        return (
            "#EXTM3U\n#EXT-X-VERSION:3\n#EXT-X-TARGETDURATION:6\n#EXT-X-MEDIA-SEQUENCE:0\n"
            f"#EXTINF:6.0,\n/a{self.index}/{self.segment}\n#EXT-X-ENDLIST\n"
        )


class FakeClient:
    def __init__(self, index, segment, calls):
        self.index, self.segment, self.calls = index, segment, calls

    async def get_channels(self):
        return []

    async def is_entitled(self):
        return True

    async def get_stream(self, entity_type, entity_id):
        self.calls.append(self.index)
        return FakeStream(self.index, self.segment)


def make_tone():
    os.makedirs(os.path.dirname(AAC), exist_ok=True)
    if os.path.exists(AAC) and os.path.getsize(AAC) > 50_000:
        return
    subprocess.run(
        ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
         "-f", "lavfi", "-i", "sine=frequency=440:duration=120",
         "-c:a", "aac", "-b:a", "64k", "-f", "adts", AAC],
        check=True,
    )


async def pull(port, path="/stream/channel-linear/fake/live.ts", limit=150_000, both_full=False):
    import aiohttp

    async with aiohttp.ClientSession() as sess:
        async with sess.get(f"http://127.0.0.1:{port}{path}") as r:
            print("status", r.status, "ctype", r.headers.get("Content-Type"))
            data = b""
            if r.status == 200:
                assert r.headers["Content-Type"] == "video/mp2t", r.headers["Content-Type"]
                while len(data) < limit:
                    chunk = await r.content.read(32768)
                    if not chunk:
                        break
                    data += chunk
    return r.status, data


async def main():
    make_tone()
    calls: list[int] = []
    client1 = FakeClient(1, "missing.aac", calls)
    client2 = FakeClient(2, "seg.aac", calls)
    application = sxm.make_app([client1, client2])
    application.router.add_get("/a2/seg.aac", lambda r: web.FileResponse(AAC))
    application.router.add_get("/a1/missing.aac", lambda r: web.Response(status=404))

    from aiohttp.test_utils import TestServer

    server = TestServer(application)
    await server.start_server()
    sxm.PORT = server.port
    try:
        status, data = await pull(server.port)
        assert status == 200, status
        print("bytes", len(data), "slot order", calls)
        assert len(data) > 10_000, len(data)
        assert calls[:2] == [1, 2], calls
        # The client closed as soon as it had enough bytes; the handler releases
        # its session a moment later.
        for _ in range(50):
            if all(s.active == 0 for s in application["pool"].slots):
                break
            await asyncio.sleep(0.1)
        assert all(s.active == 0 for s in application["pool"].slots), "session leaked"
        open(os.path.join(HERE, ".check", "route.ts"), "wb").write(data)

        # A stream pinned to account 2 must spill back to account 1 when account
        # 2 is the broken one.
        calls2: list[int] = []
        p2 = sxm.make_app([FakeClient(1, "seg.aac", calls2), FakeClient(2, "missing.aac", calls2)])
        p2.router.add_get("/a1/seg.aac", lambda r: web.FileResponse(AAC))
        p2.router.add_get("/a2/missing.aac", lambda r: web.Response(status=404))
        pin_server = TestServer(p2)
        await pin_server.start_server()
        try:
            sxm.PORT = pin_server.port
            status, data = await pull(pin_server.port, "/a2/stream/channel-linear/fake/live.ts")
            assert status == 200, status
            print("pinned a2, account 2 broken ->", status, len(data), "bytes, order", calls2)
            assert calls2[:2] == [2, 1], calls2
            assert len(data) > 10_000, len(data)
        finally:
            sxm.PORT = server.port
            await pin_server.close()

        # Both accounts unable to serve: a clean 503, not a half-written body.
        dead = sxm.make_app([FakeClient(1, "missing.aac", []), FakeClient(2, "missing.aac", [])])
        dead.router.add_get("/a1/missing.aac", lambda r: web.Response(status=404))
        dead.router.add_get("/a2/missing.aac", lambda r: web.Response(status=404))
        dead_server = TestServer(dead)
        await dead_server.start_server()
        try:
            # The loopback source follows the module-level PORT, the same way the
            # pod's fixed port does.
            sxm.PORT = dead_server.port
            status, _ = await pull(dead_server.port, limit=1)
            assert status == 503, status
            print("all accounts failing -> 503")
        finally:
            sxm.PORT = server.port
            await dead_server.close()
    finally:
        await server.close()

    out = subprocess.run(
        ["ffprobe", "-hide_banner", "-v", "error", "-show_entries",
         "stream=codec_type", "-of", "csv=p=0", os.path.join(HERE, ".check", "route.ts")],
        capture_output=True, text=True,
    )
    kinds = sorted(set(k.strip() for k in out.stdout.split() if k.strip()))
    print("streams", kinds)
    assert kinds == ["audio", "video"], kinds


asyncio.run(main())
print("OK")
