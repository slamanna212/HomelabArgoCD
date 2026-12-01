"""sxm-proxy — SiriusXM (via aiosxm) -> M3U playlist for Dispatcharr.

One process, several SiriusXM accounts. The playlist, the stream routes and the
playlist's own loopback reads are all served here; a stream request takes the
first account with a free session and fails over to the next one when that
account cannot serve it. Dispatcharr polls /channels.m3u on its own refresh
interval; nothing here knows Dispatcharr exists.

Accounts come from SXM_USERNAME/SXM_PASSWORD, then SXM_USERNAME_2/SXM_PASSWORD_2,
SXM_USERNAME_3/SXM_PASSWORD_3, ... in that preference order.
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
import time
from dataclasses import dataclass, field
from typing import Iterable

from aiohttp import web

from aiosxm import SxmClient
from aiosxm.proxy import make_routes

LOG = logging.getLogger("sxm_proxy")

BASE = os.environ["SXM_PUBLIC_BASE"].rstrip("/")
WINDOW = int(os.environ.get("SXM_WINDOW", "90"))
PORT = int(os.environ.get("PORT", "8080"))
HEALTH_TTL = 300.0
RECHECK = float(os.environ.get("SXM_ACCOUNT_RECHECK", "60"))
VIDEO_SOURCE = os.environ.get("SXM_VIDEO_SOURCE", "color=c=black:s=640x360:r=1")


def _positive_int(name: str, default: int) -> int:
    try:
        value = int(os.environ.get(name, default))
    except ValueError:
        return default
    return value if value > 0 else default


# Concurrent sessions one SiriusXM account may carry. SiriusXM caps this per
# account; anything above the real allowance gets kicked by the server.
SESSIONS_PER_ACCOUNT = _positive_int("SXM_SESSIONS_PER_ACCOUNT", 1)
# How long a viewer waits for a free account before being told to go away.
# Short on purpose: Dispatcharr gates capacity per M3U account, so a 503 here is
# the last resort and should reach the client quickly instead of stalling it.
ACQUIRE_WAIT = float(os.environ.get("SXM_ACQUIRE_WAIT", "2"))

_SAFE = re.compile(r'["\r\n]')


def _attr(value: str | None) -> str:
    return _SAFE.sub(" ", (value or "").strip())


def _sort_key(ch):
    num = (ch.channel_number or "").strip()
    try:
        return (0, float(num), ch.title.lower())
    except ValueError:
        return (1, 0.0, ch.title.lower())


def render_m3u(channels: Iterable, base: str = BASE, window: int = WINDOW) -> str:
    """Render the playlist. Channel names stay verbatim so name-matched tools
    (Ticker EPG/now-playing) bind to them.

    `base` carries the account's path prefix when the playlist is fetched from
    /aN/channels.m3u, which pins each stream's URL to that account.
    """
    lines = ["#EXTM3U"]
    playable = [c for c in channels if not c.unentitled]
    playable.sort(key=_sort_key)
    for ch in playable:
        attrs = [f'tvg-id="sxm-{_attr(ch.id)}"']
        if ch.channel_number:
            attrs.append(f'tvg-chno="{_attr(ch.channel_number)}"')
        logo = ch.image_url("tile", "1x1", (300, 300))
        if logo:
            attrs.append(f'tvg-logo="{_attr(logo)}"')
        attrs.append(f'group-title="{_attr(ch.genre) or "SiriusXM"}"')
        attrs.append('radio="true"')
        name = ch.title.replace(",", " ").strip()
        lines.append(f"#EXTINF:-1 {' '.join(attrs)},{name}")
        # .ts, not .m3u8: Dispatcharr's profiles map video (`-map 0:v`), and
        # SiriusXM HLS is audio-only, so raw HLS dies in ffmpeg. The proxy muxes
        # audio plus a black video track into MPEG-TS instead.
        lines.append(f"{base}/stream/{ch.type}/{ch.id}/live.ts?window={window}")
    return "\n".join(lines) + "\n"


def _ffmpeg_cmd(source_url: str) -> list[str]:
    """Remux SiriusXM HLS to MPEG-TS with a synthetic video track.

    The audio is copied (AAC), never re-encoded. The black 1 fps video exists
    only so video-mapping players and Dispatcharr stream profiles get the
    stream they assume; it costs a few kbit/s.
    """
    return [
        "ffmpeg",
        "-hide_banner",
        "-loglevel", "error",
        "-i", source_url,
        "-f", "lavfi",
        "-i", VIDEO_SOURCE,
        "-map", "0:a:0",
        "-map", "1:v:0",
        "-c:a", "copy",
        "-c:v", "libx264",
        "-preset", "ultrafast",
        "-tune", "stillimage",
        "-pix_fmt", "yuv420p",
        "-r", "1",
        "-g", "10",
        "-f", "mpegts",
        "pipe:1",
    ]


class _NoOutput(Exception):
    """ffmpeg exited (or never started writing) without producing a byte."""


@dataclass
class Slot:
    """One SiriusXM account and how much of it is in use right now."""

    index: int
    label: str
    client: SxmClient
    connected: bool = True
    entitled: bool | None = None
    checked: float = 0.0
    active: int = 0
    slot_state: dict = field(default_factory=dict)

    @property
    def prefix(self) -> str:
        """Path prefix the account's aiosxm routes are mounted under."""
        return f"/a{self.index}"


class PoolBusy(Exception):
    """Every account is at its session limit."""


class Pool:
    """Hands out accounts in preference order, spilling to the next one.

    Ordered lowest index first; the first account is the preferred one and only
    a full (or unusable) account pushes a viewer onto the next.
    """

    def __init__(self, slots: list[Slot], capacity: int = SESSIONS_PER_ACCOUNT, wait: float = ACQUIRE_WAIT):
        self.slots = slots
        self.capacity = capacity
        self.wait = wait
        self._lock = asyncio.Lock()

    def usable(self, slot: Slot, exclude: Iterable[int] = ()) -> bool:
        return (
            slot.index not in exclude
            and slot.connected
            and slot.entitled is not False
            and slot.active < self.capacity
        )

    def preferred(self) -> Slot | None:
        """First account worth reading the catalog from."""
        for slot in self.slots:
            if slot.connected and slot.entitled is not False:
                return slot
        return self.slots[0] if self.slots else None

    def ordered(self, prefer: int | None = None) -> list[Slot]:
        """Slots in preference order, the pinned one (if any) first."""
        if prefer is None:
            return list(self.slots)
        return sorted(self.slots, key=lambda s: (s.index != prefer, s.index))

    async def acquire(self, exclude: Iterable[int] = (), prefer: int | None = None) -> Slot:
        tried = set(exclude)
        deadline = time.monotonic() + self.wait
        while True:
            async with self._lock:
                for slot in self.ordered(prefer):
                    if self.usable(slot, tried):
                        slot.active += 1
                        return slot
            if time.monotonic() >= deadline:
                raise PoolBusy
            await asyncio.sleep(0.2)

    async def release(self, slot: Slot) -> None:
        async with self._lock:
            slot.active = max(0, slot.active - 1)


async def _pump(request: web.Request, slot: Slot, entity_type: str, entity_id: str, window: str) -> web.StreamResponse:
    """Serve one channel as live MPEG-TS from one account.

    Reads the account's own playlist back over loopback, so the SiriusXM session
    and AES key stay inside this process and ffmpeg needs no auth handling.

    The response is only prepared once ffmpeg has produced a byte, so an
    account that refuses the tune can be retried on the next one without the
    client seeing a half-written response.
    """
    source = f"http://127.0.0.1:{PORT}{slot.prefix}/stream/{entity_type}/{entity_id}/playlist.m3u8?window={window}"
    proc = await asyncio.create_subprocess_exec(
        *_ffmpeg_cmd(source),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    resp = web.StreamResponse(
        status=200,
        headers={"Content-Type": "video/mp2t", "Cache-Control": "no-cache"},
    )
    started = False
    err = ""
    try:
        while True:
            chunk = await proc.stdout.read(65536)
            if not chunk:
                break
            if not started:
                await resp.prepare(request)
                started = True
                LOG.info("serving %s/%s from %s", entity_type, entity_id, slot.label)
            await resp.write(chunk)
    except (ConnectionResetError, asyncio.CancelledError):
        pass
    finally:
        if proc.returncode is None:
            proc.kill()
        await proc.wait()
        err = (await proc.stderr.read()).decode(errors="replace").strip()
        if err:
            LOG.warning("ffmpeg %s/%s on %s: %s", entity_type, entity_id, slot.label, err[:500])
    if not started:
        # ffmpeg's stderr is several lines; the last one is the useful one and
        # this ends up in a 503 body.
        tail = [line for line in err.splitlines() if line.strip()]
        raise _NoOutput(tail[-1][:200] if tail else "no output")
    return resp


async def stream_ts(request: web.Request, prefer: int | None = None) -> web.StreamResponse:
    """Serve a channel from the pinned account, else the first one that can take it."""
    entity_type = request.match_info["entity_type"]
    entity_id = request.match_info["entity_id"]
    window = request.query.get("window", str(WINDOW))
    pool: Pool = request.app["pool"]

    tried: list[int] = []
    last_err = ""
    while True:
        try:
            slot = await pool.acquire(exclude=tried, prefer=prefer)
        except PoolBusy:
            detail = f": {last_err}" if last_err else ""
            LOG.warning("no free SiriusXM session for %s/%s%s", entity_type, entity_id, detail)
            raise web.HTTPServiceUnavailable(text=f"all SiriusXM accounts busy{detail}") from None
        tried.append(slot.index)
        try:
            return await _pump(request, slot, entity_type, entity_id, window)
        except _NoOutput as exc:
            last_err = str(exc)
            LOG.warning("account %s produced no audio for %s/%s: %s", slot.label, entity_type, entity_id, last_err)
        finally:
            await pool.release(slot)


def _playlist_handler(slot: Slot):
    """Playlist route bound to one account.

    aiosxm's own playlist handler hardcodes the key URI at the application root,
    which would send an account-2 stream to account 1's key. The rewrite here
    keeps the key and the segments under this account's prefix.
    """

    async def handler(request: web.Request) -> web.Response:
        entity_type = request.match_info["entity_type"]
        entity_id = request.match_info["entity_id"]
        try:
            window = int(request.query.get("window", WINDOW))
        except ValueError:
            raise web.HTTPBadRequest(text="window must be an integer") from None
        absolute = request.query.get("absolute", "") in ("1", "true", "yes")
        stream = await slot.client.get_stream(entity_type, entity_id)
        key_url = f"{slot.prefix}/stream/{entity_type}/{entity_id}/key"
        body = await stream.get_proxied_playlist(
            key_url,
            absolute_segments=absolute,
            window=window if window > 0 else None,
        )
        return web.Response(body=body.encode(), content_type="application/vnd.apple.mpegurl")

    return handler


def make_app(clients) -> web.Application:
    """Build the application around an ordered account list or slot list.

    Slots are preferred first: index 1 is the account every viewer starts on.
    """
    if not isinstance(clients, (list, tuple)):
        clients = [clients]
    slots = [c if isinstance(c, Slot) else Slot(index=i, label=f"sxm-{i}", client=c)
             for i, c in enumerate(clients, start=1)]

    app = web.Application()
    app["pool"] = Pool(slots)
    app["slots"] = slots

    # Registered before every aiosxm route: their final
    # /stream/{type}/{id}/{segment_file} catch-all would otherwise swallow live.ts.
    # The bare path prefers account 1; /aN/... pins that account and spills to
    # the others, which is what makes one playlist per Dispatcharr M3U account
    # behave as "prefer this one, fall back".
    app.router.add_get("/stream/{entity_type}/{entity_id}/live.ts", stream_ts)

    for slot in slots:
        app.router.add_get(
            f"{slot.prefix}/stream/{{entity_type}}/{{entity_id}}/live.ts",
            lambda request, index=slot.index: stream_ts(request, prefer=index),
        )
        app.router.add_get(f"{slot.prefix}/stream/{{entity_type}}/{{entity_id}}/playlist.m3u8", _playlist_handler(slot))
        for method, path, handler in make_routes(slot.client, prefix=slot.prefix, stream_only=True):
            app.router.add_route(method, path, handler)

    # Slot one also answers at the bare root, so the playlist's own unprefixed
    # paths keep working for debugging (curl, a browser on the ClusterIP).
    for method, path, handler in make_routes(slots[0].client, stream_only=True):
        app.router.add_route(method, path, handler)

    async def refresh(slot: Slot) -> None:
        if slot.entitled is None or time.monotonic() - slot.checked > HEALTH_TTL:
            try:
                slot.entitled = await slot.client.is_entitled()
            except Exception:  # noqa: BLE001 - unknown, not necessarily dead
                slot.entitled = None
            slot.checked = time.monotonic()

    async def channels(pool: Pool, prefix: str = "") -> web.Response:
        candidates = [s for s in pool.slots if s.connected and s.entitled is not False] or pool.slots
        last: Exception | None = None
        for slot in candidates:
            try:
                body = render_m3u(await slot.client.get_channels(), base=f"{BASE}{prefix}")
            except Exception as exc:  # noqa: BLE001 - try the next account
                last = exc
                LOG.warning("playlist read failed on %s (%s)", slot.label, exc)
                continue
            LOG.info("served playlist%s: %d channels from %s", prefix, body.count("#EXTINF:"), slot.label)
            return web.Response(text=body, content_type="text/plain")
        raise web.HTTPServiceUnavailable(text=f"no SiriusXM account could serve the catalog: {last}")

    async def channels_m3u(_: web.Request) -> web.Response:
        return await channels(app["pool"])

    for slot in slots:
        app.router.add_get(
            f"{slot.prefix}/channels.m3u",
            lambda request, prefix=slot.prefix: channels(request.app["pool"], prefix),
        )

    async def healthz(_: web.Request) -> web.Response:
        pool: Pool = app["pool"]
        for slot in pool.slots:
            await refresh(slot)
        entitled = any(s.entitled for s in pool.slots)
        body = {
            "entitled": entitled,
            "accounts": [
                {
                    "label": s.label,
                    "connected": s.connected,
                    "entitled": s.entitled,
                    "active": s.active,
                    "capacity": pool.capacity,
                }
                for s in pool.slots
            ],
        }
        return web.json_response(body, status=200 if entitled else 503)

    async def root(_: web.Request) -> web.Response:
        return web.Response(
            text="sxm-proxy\n/channels.m3u\n/a{n}/channels.m3u\n/healthz\n/stream/{type}/{id}/live.ts\n"
        )

    app.router.add_get("/channels.m3u", channels_m3u)
    app.router.add_get("/healthz", healthz)
    app.router.add_get("/", root)
    return app


def account_specs() -> list[tuple[str, str, str]]:
    """Ordered (label, username, password) from the environment.

    Slot one keeps the original SXM_USERNAME/SXM_PASSWORD names so the existing
    secret keys stay valid; further accounts are SXM_USERNAME_2, _3, ...
    """
    specs: list[tuple[str, str, str]] = []
    first = (os.environ.get("SXM_USERNAME"), os.environ.get("SXM_PASSWORD"))
    if all(first):
        specs.append(("sxm-1", *first))
    index = 2
    while True:
        pair = (os.environ.get(f"SXM_USERNAME_{index}"), os.environ.get(f"SXM_PASSWORD_{index}"))
        if not all(pair):
            break
        specs.append((f"sxm-{index}", *pair))
        index += 1
    if not specs:
        raise ValueError("SXM_USERNAME/SXM_PASSWORD (and optional _2, _3 ...) must be set")
    return specs


async def _supervise(slot: Slot) -> None:
    """Keep one account logged in and its entitlement state fresh.

    gluetun's killswitch drops everything until the tunnel is up, so the first
    attempts after pod start are expected to fail. A second account that is
    down must never hold up the pod.
    """
    delay = 2.0
    while True:
        if not slot.connected:
            try:
                await slot.client.connect()
            except Exception as exc:  # noqa: BLE001 - any transport failure
                LOG.warning("account %s login failed (%s); retrying in %.0fs", slot.label, exc, delay)
                await asyncio.sleep(delay)
                delay = min(delay * 2, 60)
                continue
            slot.connected = True
            delay = 2.0
            LOG.info("account %s logged in", slot.label)
        try:
            slot.entitled = await slot.client.is_entitled()
            slot.checked = time.monotonic()
            if not slot.entitled:
                LOG.warning("account %s has no active entitlements — playback will fail", slot.label)
        except Exception as exc:  # noqa: BLE001 - unknown, not necessarily dead
            LOG.debug("account %s entitlement check failed: %s", slot.label, exc)
        await asyncio.sleep(RECHECK)


async def _main() -> None:
    logging.basicConfig(
        level=os.environ.get("LOG_LEVEL", "info").upper(),
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    specs = account_specs()
    slots = [
        Slot(index=i, label=label, client=SxmClient(user, password), connected=False)
        for i, (label, user, password) in enumerate(specs, start=1)
    ]
    tasks = [asyncio.create_task(_supervise(slot), name=f"supervise-{slot.label}") for slot in slots]
    # Serve once the first account answers; the rest keep connecting in the
    # background. healthz is 503 until then, so the startupProbe still holds.
    while not slots[0].connected:
        for task in tasks:
            if task.done():
                task.result()
        await asyncio.sleep(1)

    runner = web.AppRunner(make_app(slots))
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", PORT)
    await site.start()
    LOG.info("listening on :%d, %d account(s), playlist base %s", PORT, len(slots), BASE)
    try:
        await asyncio.gather(*tasks)
    finally:
        await runner.cleanup()
        for slot in slots:
            await slot.client.disconnect()


if __name__ == "__main__":
    asyncio.run(_main())
