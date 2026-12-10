"""Offline check: playlist render, account pool, route surface. No credentials.

Nothing here talks to SiriusXM. The pool behaviour (prefer the first account,
spill to the next, fail when all are full) and the per-account URL prefixes are
the parts that break failover, so they are asserted directly.
"""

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


class FakeStream:
    def __init__(self, index):
        self.index = index

    async def get_proxied_playlist(self, key_url, bitrate=None, *, absolute_segments=False, window=None):
        assert key_url.startswith(f"/a{self.index}/"), key_url
        return f'#EXTM3U\n#EXT-X-KEY:METHOD=AES-128,URI="{key_url}"\n'


class FakeClient:
    def __init__(self, name="sxm-1", entitled=True, fail_catalog=False):
        self.name, self._entitled = name, entitled
        self.fail_catalog = fail_catalog
        self.catalog_calls = 0

    async def get_channels(self):
        self.catalog_calls += 1
        if self.fail_catalog:
            raise RuntimeError("account is broken")
        return [
            FakeChannel("hits-1", "2", "SiriusXM Hits 1", "Pop"),
            FakeChannel("yacht", "14", "Yacht Rock Radio", "Rock"),
            FakeChannel("gone", "99", "Dead Channel", "Rock", unentitled=True),
        ]

    async def is_entitled(self):
        return self._entitled

    async def get_stream(self, entity_type, entity_id):
        return FakeStream(int(self.name.rsplit("-", 1)[-1]))


def test_render():
    out = sxm.render_m3u([
        FakeChannel("hits-1", "2", "SiriusXM Hits 1", "Pop"),
        FakeChannel("yacht", "14", "Yacht Rock Radio", "Rock"),
        FakeChannel("gone", "99", "Dead Channel", "Rock", unentitled=True),
    ])
    assert out.startswith("#EXTM3U\n"), out
    assert 'tvg-id="sxm-hits-1"' in out
    assert 'tvg-chno="2"' in out and 'radio="true"' in out
    assert 'group-title="Pop"' in out
    # The bare playlist keeps the account-free URL Dispatcharr's streams are
    # hashed on; /a2/channels.m3u is the same list pinned to account 2.
    assert "http://sxm.dispatcharr.svc.cluster.local:8080/stream/channel-linear/yacht/live.ts?window=90" in out
    pinned = sxm.render_m3u([FakeChannel("yacht", "14", "Yacht Rock Radio", "Rock")],
                            base=sxm.BASE + "/a2")
    assert "/a2/stream/channel-linear/yacht/live.ts?window=90" in pinned, pinned
    assert "Dead Channel" not in out, "unentitled channel leaked into playlist"
    assert out.index("hits-1") < out.index("yacht"), "not sorted by channel number"
    print(out)


def test_account_specs():
    saved = dict(os.environ)
    try:
        for key in ("SXM_USERNAME", "SXM_PASSWORD", "SXM_USERNAME_2", "SXM_PASSWORD_2", "SXM_USERNAME_3"):
            os.environ.pop(key, None)
        os.environ["SXM_USERNAME"], os.environ["SXM_PASSWORD"] = "one", "pw1"
        assert sxm.account_specs() == [("sxm-1", "one", "pw1")], sxm.account_specs()
        os.environ["SXM_USERNAME_2"], os.environ["SXM_PASSWORD_2"] = "two", "pw2"
        assert [s[0] for s in sxm.account_specs()] == ["sxm-1", "sxm-2"]
        # A half-configured extra account must not be picked up.
        os.environ["SXM_USERNAME_3"] = "three"
        assert len(sxm.account_specs()) == 2, sxm.account_specs()
        print("account specs:", sxm.account_specs())
    finally:
        os.environ.clear()
        os.environ.update(saved)


async def test_pool():
    slots = [sxm.Slot(index=i, label=f"sxm-{i}", client=FakeClient(f"sxm-{i}")) for i in (1, 2)]
    pool = sxm.Pool(slots, capacity=1, wait=0.2)
    first = await pool.acquire()
    assert first.index == 1, first.index
    second = await pool.acquire()
    assert second.index == 2, "spill did not reach the second account"
    try:
        await pool.acquire()
    except sxm.PoolBusy:
        pass
    else:
        raise AssertionError("third session was handed out with both accounts full")

    await pool.release(second)
    again = await pool.acquire()
    assert again.index == 2, "released session was not reusable"
    await pool.release(again)

    await pool.release(first)

    # A pinned account is used even when it is the later one.
    slots[0].connected, slots[0].entitled = True, True
    pinned = await pool.acquire(prefer=2)
    assert pinned.index == 2, pinned.index
    await pool.release(pinned)
    pinned_full = await pool.acquire(prefer=1)
    assert pinned_full.index == 1
    spill = await pool.acquire(prefer=1)
    assert spill.index == 2, "pinned account did not spill when full"
    await pool.release(pinned_full)
    await pool.release(spill)

    # An unusable account is skipped, not handed out and left to fail.
    slots[0].entitled = False
    skipped = await pool.acquire()
    assert skipped.index == 2
    await pool.release(skipped)
    assert pool.preferred().index == 2, "preferred() ignored entitlement"
    slots[0].entitled = True
    assert pool.preferred().index == 1
    slots[0].connected = False
    dead = await pool.acquire()
    assert dead.index == 2, "disconnected account was handed out"
    await pool.release(dead)
    print("pool: prefer, spill, busy, release, skip unusable — ok")


async def test_http():
    from aiohttp.test_utils import TestClient, TestServer

    good = FakeClient("sxm-1")
    other = FakeClient("sxm-2")
    application = sxm.make_app([good, other])
    paths = sorted({r.resource.canonical for r in application.router.routes()})
    print("routes:", paths)
    assert "/channels.m3u" in paths and "/healthz" in paths
    assert "/stream/{entity_type}/{entity_id}/live.ts" in paths, "ts route not mounted"
    for index in (1, 2):
        assert f"/a{index}/channels.m3u" in paths, index
        assert f"/a{index}/stream/{{entity_type}}/{{entity_id}}/live.ts" in paths, index
        assert f"/a{index}/stream/{{entity_type}}/{{entity_id}}/playlist.m3u8" in paths, index
        assert f"/a{index}/stream/{{entity_type}}/{{entity_id}}/key" in paths, index

    async with TestClient(TestServer(application)) as client:
        r = await client.get("/channels.m3u")
        assert r.status == 200, r.status
        body = await r.text()
        assert body.count("#EXTINF:") == 2, body

        # Each account's playlist must point the key at its own prefix, or an
        # account-2 stream fetches account-1's key.
        r = await client.get("/a2/stream/channel-linear/hits-1/playlist.m3u8")
        assert r.status == 200, r.status
        assert 'URI="/a2/stream/channel-linear/hits-1/key"' in await r.text()

        r = await client.get("/a2/channels.m3u")
        assert r.status == 200, r.status
        assert "/a2/stream/channel-linear/hits-1/live.ts" in await r.text()

        r = await client.get("/healthz")
        assert r.status == 200 and (await r.json())["entitled"] is True

    # One dead account must not take the catalog down with it.
    broken, spare = FakeClient("sxm-1", fail_catalog=True), FakeClient("sxm-2")
    async with TestClient(TestServer(sxm.make_app([broken, spare]))) as client:
        r = await client.get("/channels.m3u")
        assert r.status == 200, r.status
        assert broken.catalog_calls == 1 and spare.catalog_calls == 1

    # Both unentitled: healthz must fail closed.
    async with TestClient(TestServer(sxm.make_app([FakeClient("sxm-1", entitled=False),
                                                   FakeClient("sxm-2", entitled=False)]))) as client:
        r = await client.get("/a2/channels.m3u")
        assert r.status == 200, r.status
        assert "/a2/stream/channel-linear/hits-1/live.ts" in await r.text()

        r = await client.get("/healthz")
        assert r.status == 503, r.status
        assert (await r.json())["entitled"] is False


async def test_connect_retries():
    """The killswitch blocks everything until the tunnel is up; login must retry."""
    sleep = sxm.asyncio.sleep

    async def no_sleep(_):
        # Still yield: a patched sleep that returns without suspending lets
        # _supervise spin the event loop forever.
        await sleep(0)

    sxm.asyncio.sleep = no_sleep
    try:
        class Flaky(FakeClient):
            def __init__(self):
                super().__init__()
                self.calls = 0

            async def connect(self):
                self.calls += 1
                if self.calls < 3:
                    raise OSError("network unreachable")

        slot = sxm.Slot(index=1, label="sxm-1", client=Flaky(), connected=False)
        task = sxm.asyncio.create_task(sxm._supervise(slot))
        for _ in range(50):
            await sleep(0)  # real sleep: the patched one never yields
            if slot.connected:
                break
        task.cancel()
        assert slot.client.calls == 3, slot.client.calls
        assert slot.connected and slot.entitled is True
        print("retried login:", slot.client.calls, "attempts")
    finally:
        sxm.asyncio.sleep = sleep


test_render()
test_account_specs()
asyncio.run(test_pool())
asyncio.run(test_http())
asyncio.run(test_connect_retries())
print("OK")
