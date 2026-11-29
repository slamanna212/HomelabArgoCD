"""sxm-proxy — SiriusXM (via aiosxm) -> M3U playlist for Dispatcharr.

One process: holds the SiriusXM session, serves the playlist, and re-serves the
stream routes the playlist points at. Dispatcharr polls /channels.m3u on its own
refresh interval; nothing here knows Dispatcharr exists.
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
import time
from typing import Iterable

from aiohttp import web

from aiosxm import SxmClient
from aiosxm.proxy import make_routes

LOG = logging.getLogger("sxm_proxy")

BASE = os.environ["SXM_PUBLIC_BASE"].rstrip("/")
WINDOW = int(os.environ.get("SXM_WINDOW", "90"))
PORT = int(os.environ.get("PORT", "8080"))
HEALTH_TTL = 300.0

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
    (Ticker EPG/now-playing) bind to them."""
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
        lines.append(f"{base}/stream/{ch.type}/{ch.id}/playlist.m3u8?window={window}")
    return "\n".join(lines) + "\n"


def make_app(client: SxmClient) -> web.Application:
    app = web.Application()
    for method, path, handler in make_routes(client, stream_only=True):
        app.router.add_route(method, path, handler)

    state: dict = {"entitled": None, "checked": 0.0}

    async def channels_m3u(_: web.Request) -> web.Response:
        channels = await client.get_channels()
        body = render_m3u(channels)
        LOG.info("served playlist: %d channels", body.count("#EXTINF:"))
        return web.Response(text=body, content_type="text/plain")

    async def healthz(_: web.Request) -> web.Response:
        now = time.monotonic()
        if state["entitled"] is None or now - state["checked"] > HEALTH_TTL:
            state["entitled"] = await client.is_entitled()
            state["checked"] = now
        if not state["entitled"]:
            return web.json_response({"entitled": False}, status=503)
        return web.json_response({"entitled": True})

    async def root(_: web.Request) -> web.Response:
        return web.Response(
            text="sxm-proxy\n/channels.m3u\n/healthz\n/stream/{type}/{id}/playlist.m3u8\n"
        )

    app.router.add_get("/channels.m3u", channels_m3u)
    app.router.add_get("/healthz", healthz)
    app.router.add_get("/", root)
    return app


async def _connect(client: SxmClient) -> None:
    """Log in, retrying until the tunnel and SiriusXM answer.

    gluetun's killswitch drops everything until the tunnel is up, so the first
    attempts after pod start are expected to fail.
    """
    delay = 2.0
    while True:
        try:
            await client.connect()
            break
        except Exception as exc:  # noqa: BLE001 - any transport failure
            LOG.warning("login failed (%s); retrying in %.0fs", exc, delay)
            await asyncio.sleep(delay)
            delay = min(delay * 2, 60)
    if not await client.is_entitled():
        LOG.warning("account has no active entitlements — playback will fail")


async def _main() -> None:
    logging.basicConfig(
        level=os.environ.get("LOG_LEVEL", "info").upper(),
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    client = SxmClient()
    await _connect(client)
    runner = web.AppRunner(make_app(client))
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", PORT)
    await site.start()
    LOG.info("listening on :%d, playlist base %s", PORT, BASE)
    try:
        while True:
            await asyncio.sleep(3600)
    finally:
        await runner.cleanup()
        await client.disconnect()


if __name__ == "__main__":
    asyncio.run(_main())
