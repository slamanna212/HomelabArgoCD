# sxm-proxy

SiriusXM → M3U for Dispatcharr. Holds one SiriusXM session (aiosxm), serves
`/channels.m3u`, and re-serves the per-channel HLS routes the playlist points at.
Nothing here knows Dispatcharr exists — Dispatcharr polls the playlist like any
other M3U account.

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

`ExternalSecret sxm-proxy-secret` pulls `sxm-username` and `sxm-password` from
Azure Key Vault via the `azure-keyvault` ClusterSecretStore. Both keys must
exist in the vault before first sync.

## Known constraints

- One replica only: a second pod would log the same account in twice and burn a
  device slot.
- SiriusXM caps concurrent streams per account. Set `max_streams: 1` on the
  Dispatcharr M3U account and keep Channel Shutdown Delay short.
- Channel names come through verbatim from SiriusXM so name-matched tools
  (Ticker's satellite-radio auto-map + EPG fill) bind to them. `tvg-id` is
  `sxm-<channel id>`.
- Playlist is trimmed to a 90-segment window (`SXM_WINDOW`); `0` serves the raw
  ~5 hour rewind buffer, which players stall on.
