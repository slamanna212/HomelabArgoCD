# sxm-proxy

SiriusXM → M3U for Dispatcharr. Holds one or more SiriusXM sessions (aiosxm),
serves `/channels.m3u`, and re-serves the per-channel HLS routes the playlist
points at. Nothing here knows Dispatcharr exists — Dispatcharr polls the
playlist like any other M3U account.

## Accounts

Accounts are configured in preference order and used by need, not by viewer:
**account 1 takes every stream until it is at its session limit**, and only then
does a request spill to account 2.

- `SXM_USERNAME` / `SXM_PASSWORD` — account 1, preferred.
- `SXM_USERNAME_2` / `SXM_PASSWORD_2` — account 2, spill. `_3`, `_4`, ... extend
  the pool the same way; the list is read while the pair is complete.
- `SXM_SESSIONS_PER_ACCOUNT` — concurrent streams one account carries (default
  `1`; SiriusXM enforces it server-side).
- `SXM_ACCOUNT_RECHECK` — seconds between entitlement checks and login retries
  for a dead account (default `60`).

There is **one playlist per Dispatcharr M3U account**, and that is where the
preference is expressed: `/channels.m3u` pins every URL to account 1,
`/a2/channels.m3u` to account 2. Set `max_streams: 1` on each Dispatcharr account
and add them to a channel in order (proxy 1, proxy 2, then Infinity). Dispatcharr
skips an account that is at its limit and moves to the next stream, so the
preference, the spill and the existing Infinity fallback are all Dispatcharr's
own behaviour — no 503 in the path of a viewer.

A pinned stream (`/a2/.../live.ts`) still spills to the other account if the
pinned one is unavailable, and the account's own routes live under `/a1`, `/a2`:
its playlist points the AES key at its own prefix, and `live.ts` reads that
account's playlist back over loopback.

If a chosen account refuses the tune (ffmpeg dies before its first byte) the
request is retried on the next account, so a stale or revoked account degrades
instead of failing the channel. The response is only started once real audio
exists, so the retry is invisible to the player.

Each M3U account needs a hash key that survives the duplicate: account 1 keeps
`tvg_id`, account 2 uses `tvg_id,m3u_id` (same `tvg_id`s, distinct identity).
With a bare `tvg_id` on both, the second refresh would take over the first
account's stream rows, because `stream_hash` is globally unique.

`app.py` is the source; `configmap-code.yaml` is generated from it (no registry
image yet). Regenerate after any edit:

```bash
cd /workspace/sxm-proxy && python3 - <<'EOF'
import pathlib, yaml
cm = {"apiVersion":"v1","kind":"ConfigMap",
      "metadata":{"name":"sxm-proxy-code","namespace":"dispatcharr","labels":{"app":"sxm-proxy"}},
      "data":{"app.py": pathlib.Path("app.py").read_text()}}
pathlib.Path("manifests/configmap-code.yaml").write_text(
    "# Source of app.py for the sxm-proxy pod (no registry image yet).\n"
    + yaml.safe_dump(cm, sort_keys=False, default_flow_style=False, width=100))
EOF
```

## Why a proxy at all

Dispatcharr stream profiles carry a `user_agent` but no arbitrary headers, and
SiriusXM requires `Authorization` on playlist and key requests. The CDN also only
sends `Access-Control-Allow-Origin: https://www.siriusxm.com`. So something has
to hold the session — that is aiosxm's proxy routes.

## Why MPEG-TS, not HLS

SiriusXM's HLS is audio-only, and Dispatcharr's profiles map video
(`-map 0:v`). Feeding it the raw playlist makes ffmpeg abort with
`Stream map '' matches no streams` before a byte is written. So the playlist
points at `/stream/{type}/{id}/live.ts`, which the proxy muxes to MPEG-TS:
audio copied untouched, plus a black 640x360 1 fps H.264 track so anything that
assumes video gets one. No Dispatcharr profile edit needed.

The raw HLS routes still exist (`/playlist.m3u8`) for debugging and for clients
that handle audio-only HLS.

## Address

ClusterIP only, in the `dispatcharr` namespace:

```
http://sxm-proxy.dispatcharr.svc.cluster.local:8080/channels.m3u
http://sxm-proxy.dispatcharr.svc.cluster.local:8080/healthz
```

The Dispatcharr pod's gluetun already allows `10.96.0.0/12` outbound, so it
reaches the ClusterIP with no extra firewall work. A NetworkPolicy limits
ingress to `app=dispatcharr` pods only.

## Secrets

`ExternalSecret sxm-proxy-secret` pulls six keys from Azure Key Vault via the
`azure-keyvault` ClusterSecretStore. All six must exist in the vault before the
first sync:

| Key | What |
|---|---|
| `sxm-username` | SiriusXM subscriber login, account 1 (preferred) |
| `sxm-password` | account 1 password |
| `sxm-username-2` | SiriusXM subscriber login, account 2 (spill when 1 is in use) |
| `sxm-password-2` | account 2 password |
| `sxm-vpn-private-key` | WireGuard private key generated locally for this pod |
| `sxm-vpn-addresses` | the `/32` address Mullvad assigned to that key |

The public half of the WireGuard key is registered with Mullvad; the endpoint
IP/port/pubkey are not secret and live in the Deployment.

## VPN

The pod carries **its own gluetun sidecar and its own Mullvad key** — not the
dispatcharr pod's tunnel, because sharing that would mean living inside the
Dispatcharr pod, and this is a separate app on purpose.

Relay: `us-nyc-wg-001` (23.165.56.3, xtom, New York, 100 Gbps) — a different
provider and datacenter from dispatcharr's `us-qas-wg-306` (Ashburn, Tzulo), so
the two tunnels never share a peer or a gateway flow. Pinned by IP for the same
reasons documented in `workloads/dispatcharr/deployment-web.yaml`: the embedded
server list goes stale and hostname selection can return an IPv6 endpoint this
IPv4-only cluster cannot dial.

Two consequences of the killswitch, both handled in the manifest:

- `8080` is in `FIREWALL_INPUT_PORTS` — without it gluetun drops the ClusterIP,
  the kubelet probes and Dispatcharr alike.
- The app retries its SiriusXM login with backoff until the tunnel is up, so a
  slow tunnel start does not crashloop the pod.

## Known constraints

- One replica only: a second pod would log every account in twice and burn
  device slots.
- SiriusXM caps concurrent streams per account. Set `SXM_SESSIONS_PER_ACCOUNT` to
  the real per-subscription allowance, `max_streams` to that same number on each
  Dispatcharr M3U account, and keep Channel Shutdown Delay short.
- Channel names come through verbatim from SiriusXM so name-matched tools
  (Ticker's satellite-radio auto-map + EPG fill) bind to them. `tvg-id` is
  `sxm-<channel id>`.
- Playlist is trimmed to a 90-segment window (`SXM_WINDOW`); `0` serves the raw
  ~5 hour rewind buffer, which players stall on.
