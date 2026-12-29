# HomelabArgoCD

## Purpose

GitOps source of truth for all application deployments on the homelab Kubernetes cluster. Ansible bootstraps the cluster infrastructure (Cilium, MetalLB, Longhorn, ArgoCD), then hands off to ArgoCD which manages everything in this repo, including Traefik.

## Architecture

Uses the **app-of-apps pattern**:
- `bootstrap/root-app.yaml` — Root Application applied once manually, watches the `apps/` directory
- `apps/` — Individual ArgoCD Application manifests (one per app)
- `values/` — Helm values files referenced by Application manifests

Adding a new app: create an Application manifest in `apps/` and (if Helm) a values file in `values/`. ArgoCD auto-syncs via the root app.

Raw Kubernetes manifests (IngressRoutes, etc.) go in `manifests/` and are managed by the `manifests` ArgoCD Application.

## Repo Structure

```
bootstrap/       # Root app-of-apps manifest (one-time kubectl apply)
apps/            # Child Application manifests (auto-discovered by root app)
values/          # Helm values files for chart-based applications
manifests/       # Raw K8s manifests (IngressRoutes, etc.), organized by subdirectory
```

## Cluster Infrastructure

**Managed by Ansible (not in this repo):**
- Cilium (CNI, kube-proxy replacement — kube-proxy itself is intentionally NOT installed; see note below)
- MetalLB (bare-metal load balancer)
- Longhorn (distributed storage)
- ArgoCD itself

**Managed by ArgoCD (this repo):**
- Traefik (ingress controller) — Helm chart + IngressRoutes
- All application workloads deployed on the cluster

**Cluster topology:** 3 control-plane + 3 worker nodes (one worker was removed 2026-07 — one worker VM per physical host, not one-worker-per-physical-host-times-N)

**kube-proxy is deliberately absent.** Cilium runs with `kubeProxyReplacement=true`. kube-proxy
shipped alongside it for the cluster's entire life (a leftover from kubeadm's default `addon all`
phase) until removed 2026-07-22. Running both simultaneously caused a permanent bind conflict on
every Service's `healthCheckNodePort` (Cilium's `loadbalancer-healthserver` vs kube-proxy fighting
over the same port, logged continuously on every node) and intermittent conntrack desyncs on
long-lived connections — this is what caused stream corruption on the Dispatcharr LoadBalancer
service (`externalTrafficPolicy: Local`). `HomelabAnsible/K8sCluster.yml` now installs only the
`coredns` addon subphase, not `addon all`, so kube-proxy won't reappear on a cluster rebuild. If
you ever see `kubectl -n kube-system get ds kube-proxy` return anything, that's a regression —
delete it and clean up its nftables table on each node.

**Networking note:** kubeadm's `ClusterConfiguration` declares `podSubnet: 10.244.0.0/16`, but
Cilium's actual pod IPAM is `cluster-pool-ipv4-cidr: 10.0.0.0/8` (Cilium's Helm install never set a
custom pool, so it fell back to its own default rather than using kubeadm's declared subnet) —
real pod IPs are `10.0.x.x`, not `10.244.x.x`. `serviceSubnet: 10.96.0.0/12` (kubeadm-config) is
correct and does match reality, since that's assigned by the API server, not Cilium. Verify with
`kubectl -n kube-system get configmap cilium-config -o yaml | grep -i cidr` if in doubt — don't
trust the kubeadm-config podSubnet value for anything Cilium-related.

**Storage classes:**
- `longhorn` — General purpose storage; use this as the default for most workloads
- `longhorn-nvme` — Requires `nvme` disk tag on nodes (not currently configured); do not use
- `longhorn-sata` — Bulk SATA-backed storage for non-latency-sensitive data
- `longhorn-static` — For manually provisioned volumes

## Deployed Applications

- **traefik** — Ingress controller (Helm chart) in `traefik` namespace
- **kube-prometheus-stack** — Monitoring (Prometheus, Grafana, Alertmanager, node-exporter, kube-state-metrics) in `monitoring` namespace
- **hermes** — Hermes Agent (Nous Research) + Astra web UI in `hermes` namespace
- **manifests** — Raw K8s manifests (IngressRoutes for all UIs)

## Dispatcharr VPN Egress

Dispatcharr's web pod runs a `gluetun` sidecar (Mullvad WireGuard) to route its own outbound
internet traffic through a VPN, independent of which node it's scheduled on (UniFi PBR isn't
usable here — pods have no stable MAC/L2 identity on the LAN). Configured via `SERVER_HOSTNAMES`
in `workloads/dispatcharr/deployment-web.yaml`:

**The endpoint is pinned by IP, not selected by hostname.** `VPN_SERVICE_PROVIDER=custom` with
`WIREGUARD_ENDPOINT_IP` / `WIREGUARD_ENDPOINT_PORT` / `WIREGUARD_PUBLIC_KEY`. Current:

- `us-qas-wg-306` — Ashburn VA, Tzulo, 20 Gbps, `23.234.98.127:51820`

To change relays, get the IPv4 and key straight from Mullvad's API rather than trusting any list:

```bash
curl -sL https://api.mullvad.net/www/relays/wireguard/ | jq -r '.[] | select(.hostname|startswith("us-qas-wg")) | "\(.hostname) \(.ipv4_addr_in) \(.pubkey) \(.network_port_speed)G \(.provider) active=\(.active)"'
```

**Why pinned, rather than `SERVER_HOSTNAMES`.** That field took Dispatcharr fully down twice on
2026-08-11 — the killswitch means any gluetun startup failure keeps the whole pod down:

1. **Stale embedded list.** gluetun compiles a server list into the image. `v3.41.3`'s does not
   contain `us-qas-wg-306`, so gluetun exits with `the hostname specified is not valid`. The relay
   is live — Mullvad's API lists it active — the *image* is out of date. It worked before 08-11
   only because the image was untagged (`:latest`) and every pull fetched a master build with a
   fresher list. Pinning the image, correct for other reasons, froze the server list with it.
2. **IPv6 selection.** `us-qas-wg-203` is in that list, but gluetun chose its IPv6 endpoint
   `[2a01:4740:1::f201]:51820`. **This cluster is IPv4 only**, so every dial timed out and the
   tunnel never established. Nothing in the config forces v4 — pinning the IP is what prevents it.

Pinning bypasses both: no list lookup, no address-family choice. The cost is that a Mullvad key or
address rotation breaks the tunnel instead of being absorbed, so re-check the API if it ever fails
to hand shake.

`23.234.98.127` is also deliberately **not** `23.234.85.2` (`ca-tor-wg-203`) — that is the endpoint
the UniFi gateway's own `wgclt1` uses, and sharing it puts two WireGuard flows to one peer through
one gateway. See the T0 section of `docs/dispatcharr-buffering-runbook.md`.

**After any change here, check what actually got dialled:**

```bash
kubectl -n dispatcharr logs deploy/dispatcharr-web -c gluetun --tail=30 | grep -E 'Connecting to|not valid'
```

A bracketed address is IPv6 and will not work.

**Do not treat `ca-tor-wg-203` as a neutral choice.** It resolves to `23.234.85.2:51820` — the
identical endpoint IP *and* port used by the UniFi gateway's own Mullvad WireGuard client
(`wgclt1`). Selecting it puts two WireGuard flows to one peer through one gateway, one locally
terminated and one NATed, and every freeze reproduced between 2026-08-08 and 2026-08-11 ran in
that configuration. If you need a non-Ashburn override, prefer a server `wgclt1` does not use.

The 2026-08-08 note claiming both Ashburn servers were "misbehaving" should be read with
suspicion: the failures follow the tunnel, not the exit, and swapping among four datacenters
never changed them. Exit-server choice has never been shown to matter — except possibly via the
`wgclt1` collision above, which is what the current `us-qas-wg-306` selection is testing.

To swap: edit `SERVER_HOSTNAMES`, commit, push. Revert the same way when done. Credentials
(`dispatcharr-vpn-secret`) come from Azure Key Vault via
`workloads/dispatcharr/external-secrets.yaml` — the WireGuard `Address` is tied to the Mullvad
account/key, not the server, so it's the same value regardless of which server is selected.

**`HEALTH_RESTART_VPN` is `off`, and that decision is now questionable — see below.** gluetun
health-checks the tunnel two ways: a TCP+TLS dial to `cloudflare.com:443`/`github.com:443` every
5 minutes, and an ICMP ping to `1.1.1.1`/`8.8.8.8` every minute. By default it *restarts the
WireGuard tunnel* when they fail. On 2026-08-10 the tunnel restarted 20 times, every 5–10 minutes
during viewing hours, with a 9.5-hour gap midday when nobody was watching, so it was set to `off`.

**Correction (2026-08-11): the health checks were not false positives, and the restarts were not
the root cause.** That earlier reading — "the checks get starved under streaming load and the
restart is gratuitous" — is disproven by two pieces of evidence gathered after it was written:

1. With `HEALTH_RESTART_VPN=off`, the restarts stopped but the failures did not. Health-check
   failure events continued at ~15–30/day through 08-11.
2. A node-side `tcpdump` on `slama-read-k8work01v` during a reproduced failure shows inbound
   WireGuard *data* genuinely not arriving from the WAN: the pod keeps sending, Mullvad keeps
   re-initiating handshakes every ~10 s, and exactly one 1360 B data packet arrives in 2+ minutes.
   The tunnel really is blackholed when the checks say it is.

So the restart was a *response* to a real outage, not the cause of one. The daily restart count
tracked how often the tunnel was blackholed — which is also why it correlated with viewing hours.

Consequence of the current setting: a wedged tunnel now stays wedged for WireGuard's full
~180 s reject-after-time cycle instead of being re-established in seconds, which likely makes
individual freezes *longer* (viewers see up to the 285 s buffering timeout). Weigh that against
re-enabling it before assuming `off` is the safe default. The killswitch means a dead tunnel
fails closed (no leak) — Dispatcharr simply loses its providers.

Restarts are invisible to normal monitoring: gluetun restarts the tunnel *internally*, so the
container never dies, the pod shows `RESTARTS 0`, and no Kubernetes event fires. Diagnose with
`kubectl -n dispatcharr logs <web-pod> -c gluetun --since=12h | grep '\[vpn\] starting'`, not with
pod status. `manifests/dispatcharr/gluetun-loki-rules.yaml` alerts on both restarts and failures.

**Current leading cause of the blackholes: the UniFi gateway's hardware flow offload.** The
failing combination is specifically *WireGuard + gateway WAN NAT + sustained load*; TCP through
the same NAT (214 Mbps), UDP through the gateway without NAT, and the gateway's own WireGuard
client to the same Mullvad endpoint are all clean. See `docs/dispatcharr-buffering-runbook.md`
for the evidence and the open tests. Do not re-litigate MTU, Mullvad, DNS, or the node datapath —
all are cleared with data.

**The gluetun image is pinned to `v3.41.3`.** Untagged (`image: qmcgaw/gluetun`) resolves to
`:latest`, which makes Kubernetes default `imagePullPolicy` to `Always` — so every pod restart
silently pulled a master build, invisible to both this repo and Renovate. The pod that ran from
2026-08-10 to 2026-08-11 logged `You are running on the bleeding edge of latest!`.

An earlier version of this note claimed a version tag might predate `HEALTH_RESTART_VPN` and told
you to pin by digest instead. **That was wrong.** `HEALTH_RESTART_VPN` shipped in **v3.41.0**
("New option `HEALTH_RESTART_VPN`: you should really leave it to `on`, unless you have trust
issues with the healthcheck"). A stable tag keeps the fix — pin by tag, and let Renovate move it.

**DNS does not go through gluetun.** `DOT=off` and `DNS_KEEP_NAMESERVER=on` are set deliberately.
gluetun's defaults enable a DNS-over-TLS proxy on `127.0.0.1:53` that resolves via Cloudflare
*through the tunnel*, and it rewrites `/etc/resolv.conf` to point at itself. Critically, **kubelet
generates one `resolv.conf` per Pod and bind-mounts it into every container**, so that rewrite
captured the `dispatcharr` container as well — confirmed 2026-08-11, both containers showed
`nameserver 127.0.0.1`.

Consequences, all of which were live for weeks:

- Every provider hostname lookup depended on tunnel state. A momentary tunnel stall became
  `Failed to resolve hostname ...: Temporary failure in name resolution` in ffmpeg, the stream
  died, Dispatcharr burned through all its alternates (which failed identically), and the viewer
  saw buffering. A failed lookup kills a stream exactly as dead as a saturated link, which is why
  every throughput measurement came back clean while streams kept dropping.
- The pod bypassed the network-level DNS policy completely. All DNS is supposed to go to
  `10.1.10.4` / `10.1.10.5` or the UniFi gateway; gluetun's DoT queries were encrypted inside
  WireGuard and exited at Mullvad, so those rules never saw them.
- gluetun's `Block malicious: yes` blocklist was being applied to provider hostnames.

Verified at the time of the fix: `10.1.10.4` and CoreDNS both resolved the provider hostname from
inside that pod in milliseconds, while gluetun's `127.0.0.1:53` timed out. Diagnose with
`kubectl -n dispatcharr exec <web-pod> -c dispatcharr -- cat /etc/resolv.conf` — anything other
than the CoreDNS service IP means gluetun has taken DNS over again.

Tradeoff: provider hostnames now resolve from home rather than from the VPN exit, so a CDN may
hand back an edge near the house while traffic egresses from the exit's region. That is a far
smaller problem than losing name resolution whenever the tunnel hiccups.

**Gotcha:** gluetun's own iptables killswitch firewall applies to the whole Pod, not just the
gluetun container, because Kubernetes Pods share one network namespace. Any port that needs to be
reachable — Dispatcharr's `9191`, and gluetun's own health-check port `9999` used by the
`startupProbe` — must be listed in `FIREWALL_INPUT_PORTS` on the gluetun container, or it gets
silently dropped. If a future port gets added to this pod, add it there too.

## Hermes Agent

Nous Research's self-hosted agent (`workloads/hermes/`), reached on **10.1.20.205:9090** — its own
MetalLB IP, deliberately *not* behind Traefik. LAN/VPN access only; no tunnel, no public exposure.

**One pod, one UI, one PVC.**

- `hermes-agent` (`gateway run`) — Discord bot, scheduled/cron jobs, agent API on `8642`. This is
  the half that keeps working while you're away; a UI alone cannot tick scheduled jobs. It also
  serves the **official Hermes dashboard** on `9119` (basic auth from Key Vault), which is now the
  backup browser surface.
- `astra` (port `9090`) — Sam's own Hermes web UI (`slamanna212/Astra`), the **primary** browser
  UI. It mounts the same `HERMES_HOME` and runs the agent in-process, so it has no storage of its
  own — it is only in this pod because Longhorn is ReadWriteOnce and the home must be shared.
  Pinned to a `sha-<commit>` tag on purpose (Astra publishes no version tags), so a bump is
  a one-line manifest change after the new `Container` run succeeds.

**`hermes-webui` was removed 2026-12-14.** `nesquena/hermes-webui` (port `8787`) was the browser
UI and the backend the **Hermex** iPhone app drove; Astra replaced it and the official dashboard on
`9119` is the backup. Consequence: **Hermex has no backend in this cluster any more** — it only ever
spoke to hermes-webui. Its Service port, NetworkPolicy port, `webui-password` secret ref and
Renovate tracking went with it.

The gateway and Astra share `HERMES_HOME` (PVC subPath `home`) — that shared directory is the only
reason they see the same sessions, memory and skills. They are in one pod rather than two
Deployments because Longhorn is ReadWriteOnce: two pods cannot mount that PVC unless they land on
the same node.

**Never scale past 1 replica.** Hermes is a strict single-writer over `HERMES_HOME`; a second
writer corrupts lock files and `gateway_state.json`. Strategy is `Recreate` so a rolling update
can't briefly run two pods.

**`config.yaml` is seeded once, not managed.** The `prepare` initContainer copies it from the
`hermes-config` ConfigMap only if it does not already exist on the PVC. Hermes rewrites its own
config at runtime (model switching from Astra, onboarding), so re-copying on every restart
would silently revert whatever you changed in the app. **Editing the ConfigMap does not affect a
running install** — change the model in Astra, or delete `home/config.yaml` off the PVC and
restart to force a reseed.

**The upstream images must start as root.** Their entrypoints do UID/GID alignment and mount prep,
then re-exec as uid 1000, so neither gets `runAsNonRoot`/`readOnlyRootFilesystem` (Astra runs as uid
1000 and is locked down properly). The `prepare`
initContainer chowns `home/` and `workspace/` to 1000 because `fsGroup` alone leaves root-created
directories at mode 755 (group r-x), which leaves the agent unable to write its own home.

**The agent source is an emptyDir, not a shared volume.** The gateway and Astra run the agent from
a patched copy of `/opt/hermes` (the memory and browser patches are applied to it by the `prepare`
initContainer). Upstream shares it as a named Docker volume that only initialises on first `up`, so
it goes stale after an agent image bump and needs manual deletion. Copying it into an emptyDir on
every pod start means that upgrade footgun doesn't exist here.

**If anyone ever re-adds `hermes-webui`, it has to be an experimental tag.** Every stable release up
to `v0.52.106` installed the agent with `uv pip install "$_stage_src[all]"` — not editable — which
takes the PEP 517 `build_wheel` path to `bdist_wheel`, and the agent's `setup.py` raises
deliberately: *"Building wheels or sdists for hermes-agent is not supported"*. The container then
exited 1 with no useful message and crash-looped. `uv pip install -e` first appeared in
`exp-v0.52.159`. Recorded here because it is the reason the pin was experimental for its whole life,
not as an endorsement of bringing it back.

**Image tags:** the community Helm chart for this app defaults to `nousresearch/hermes-agent:0.8.0`,
which **does not exist** on Docker Hub — real tags are calendar-versioned (`v2026.8.3`). We don't
use that chart, but don't trust `0.8.x` version numbers from its docs either. Renovate tracks the
agent image weekly in the `hermes agent` group; Astra's `sha-<commit>` tags are invisible to it and
are bumped by hand.

**Access control is one login per UI.** Anything on the LAN can hit 10.1.20.205:9090 or `:9119`
directly, so Astra's own login (an scrypt hash in Key Vault, `astra-password-hash`) and the
dashboard's basic auth are the only things in front of an agent that has a shell, a browser, and
your OpenRouter key. Astra's interactive terminal stays at its secure default
(`ASTRA_TERMINAL_ENABLED` unset = off). Discord access is separately gated by
`DISCORD_ALLOWED_USERS` with
`GATEWAY_ALLOW_ALL_USERS=false`; an empty allowlist locks everyone out rather than letting
everyone in. `browser.allow_private_urls` is `false` to keep the agent's browser off internal
admin UIs — this pod sits on the cluster network with reach into the rest of the LAN.

Secrets (`hermes-secrets`) come from Azure Key Vault: `hermes-openrouter-api-key`,
`hermes-discord-bot-token`, `hermes-api-server-key`, `hermes-dashboard-auth-username`,
`hermes-dashboard-auth-password`, `hermes-dashboard-auth-secret`, `hermes-astra-password-hash`,
`hermes-astra-session-secret`. `hermes-webui-password` still exists in the vault but is no longer
referenced by the ExternalSecret.

## TerpTurnpike

`workloads/terpturnpike/` (app `terpturnpike`, namespace `terpturnpike`) runs the whole
`slamanna212/TerpTurnpike` backend: the scraper, the `schedule`, `ingest`, `render`, `publish`,
`notify`, `discord`, `recommend` and `api` roles (`runtime-roles.yaml`, `discord.yaml`), and the CNPG database `terpturnpike-db` (primary plus
one standby). The public site is a Cloudflare Worker that reads pages from R2 and reaches `terp-api`
through the shared cluster tunnel. Alerts and the dashboard are in `manifests/terpturnpike/`, both in
namespace `monitoring`. The source of truth for these files is `deploy/homelab-argocd/` in the
TerpTurnpike repo. Change them there and copy them here.

- **Scraper: one replica, `Recreate`, never a VPN.** It owns per-host rate limits, circuit breakers and a
  ReadWriteOnce SQLite PVC. VPN exits get 403s like datacenter IPs.
- **Image bumps are by hand.** Every role uses `ghcr.io/slamanna212/terpturnpike-runtime:sha-<12-char commit>`,
  pinned once under `images:` in `kustomization.yaml`. It is private and Renovate can't order sha tags.
  `terp-ghcr-pull` comes from Key Vault `terp-ghcr-pull-token`, a classic PAT with only `read:packages`.
- **Database changes restart the database.** Changing `cnpg-cluster.yaml` parameters rolls both instances
  and switches the primary. Avoid pushing them around the 02:30 UTC backup.
- **Database backup** is the `terpturnpike-db-dump` PreBackupPod, not a CNPG annotation. A successful k8up
  job does not prove a dump exists: look for a `.dump` path in
  `kubectl -n terpturnpike get snapshots.k8up.io -o wide`.
- **Secrets** come from Key Vault through the `external-secret*.yaml` files. Pods won't start until they exist.

## Traefik Entrypoints & UI Access

Traefik runs two LoadBalancer services with separate IPs (assigned by MetalLB). Each port's `expose` map in `values/traefik.yaml` controls which service it appears on.

**Default service (IP #1) — Infrastructure UIs:**

| Service      | Port  | IngressRoute Location                          |
|-------------|-------|-------------------------------------------------|
| Traefik     | 8080  | Built-in dashboard                              |
| Longhorn    | 8088  | `manifests/traefik/longhorn-ingressroute.yaml`  |
| ArgoCD      | 9443  | `manifests/traefik/argocd-ingressroute.yaml`    |

**Monitoring service (IP #2) — Monitoring UIs:**

| Service      | Port  | IngressRoute Location                          |
|-------------|-------|-------------------------------------------------|
| Grafana     | 3000  | `manifests/traefik/grafana-ingressroute.yaml`   |
| Prometheus  | 9090  | `manifests/traefik/prometheus-ingressroute.yaml` |
| Alertmanager| 9093  | `manifests/traefik/alertmanager-ingressroute.yaml`|

To expose a new service: add an entrypoint in `values/traefik.yaml` (with the appropriate `expose` map for default vs monitoring service) and an IngressRoute in `manifests/traefik/`.

## Bootstrap Process

```bash
kubectl apply -f bootstrap/root-app.yaml
```

This creates the root Application in ArgoCD, which discovers and syncs all apps in `apps/`.

## Adding a New App

1. Create `apps/<app-name>.yaml` with an ArgoCD Application manifest
2. If using Helm, create `values/<app-name>.yaml` with chart values
3. If it needs an IngressRoute, add an entrypoint in `values/traefik.yaml` and create `manifests/traefik/<app>-ingressroute.yaml`
4. **If the app uses a PVC**, create a k8up `Schedule` manifest in `manifests/k8up/<app-name>-backup.yaml` to configure backups
5. **Always** add the new Helm chart to `renovate.json` `packageRules` if it should be grouped, or verify the ArgoCD manager in `renovate.json` will auto-detect it (charts referenced in `apps/` are auto-discovered)
6. Commit and push to `main` — ArgoCD auto-syncs

## Debugging Rule

**Verify before changing.** Diagnose from the actual failure output — container logs, the
upstream source of whatever is failing, the real image tags — not from a plausible-sounding
theory. A fix pushed on an unverified hypothesis costs a full sync cycle and buries the real
cause. If the evidence to confirm a cause isn't in hand, get that evidence first and say
plainly that the cause is still unknown. Assumptions stated as conclusions have repeatedly
made incidents in this repo take longer than they needed to.

## Notes

- Private repo; access token configured separately in ArgoCD
- No secrets stored in this repo
- Multi-source Applications (ArgoCD 2.6+) used for Helm charts with local values
