# VPS Deploy

This deploy path is the current production layout for the main Aegis VPN VPS.

For a scoped, rollbackable **web + siteapi + bot** update on the control host, see [the control release runbook](control_release/README.md). This path is separate from node provisioning and does not deploy VPN agents.

## Services

The control host uses `docker-compose.yml`:

- `bot`, `siteapi`, and `support-bot` - Telegram and public API services
- `caddy` - HTTPS reverse proxy and website; the sole TCP/443 listener
- `xray` and `agent` - optional local data plane behind the `local-exit` profile
- `hysteria` - optional Hysteria 2 data plane

Nodes whose provider path filters or black-holes QUIC on UDP/443 can expose
UDP/2053 without changing Hysteria's internal listener. Install and enable
`systemd/aegis-hy2-alt-port.service`, open `2053/udp` in the host firewall, and
set that server's `hy2_port` to `2053` in the control-plane database. UDP/443
continues to work, so this can be enabled per node without affecting others.

The production control host is not a VPN exit. A default `docker compose up`
therefore excludes `xray` and `agent`, preventing Linux `SO_REUSEPORT` from
splitting HTTPS connections between Caddy and Reality.

Remote VPN nodes use `docker-compose.node.yml`. It contains `xray`, `agent`,
and the optional `hysteria` and `mtproxy` profiles, so node updates never
require control-host-only `bot.env` or `support.env` files. MTProxy reads its
secret from root-only `data/mtproxy/config.toml`, not process arguments.

## What This Deploy Does

- runs the Telegram bot in polling or webhook mode
- stores data in SQLite by default
- bootstraps the primary VPN server from `/vpn-data/agent.env`
- enforces a single `30-day` plan at startup
- exposes the subscription endpoint through HTTPS
- hides `/` and `/info.json` with `404`

## Public Endpoints

- `GET /health`
- `GET /sub/<token>`

Typical public base URL:

```text
https://your-domain
```

So the user-facing subscription URL becomes:

```text
https://your-domain/sub/<token>
```

## Setup

1. Copy example env files:

```bash
cd deploy/vps
cp bot.env.example bot.env
cp vpn.env.example vpn.env
mkdir -p data/bot data/vpn data/caddy config/caddy
```

2. Fill `bot.env`:

- `BOT_TOKEN`
- `ADMIN_IDS`
- `PUBLIC_BASE_URL`
- `BOOTSTRAP_PLANS_JSON`

Set `BOOTSTRAP_SERVER_ENABLED=true` plus `BOOTSTRAP_SERVER_NAME` and
`BOOTSTRAP_SERVER_FLAG` only when this control host intentionally runs a
co-located VPN exit. Leave it false on control-only hosts; otherwise a stale
`data/vpn/agent.env` can be registered as a duplicate location.

3. Fill `vpn.env` only if this host is intentionally also a VPN exit. Its
   `XRAY_PORT` must not conflict with Caddy TCP/443.

4. Adjust [Caddyfile](C:/Users/detko/Documents/VPN/deploy/vps/Caddyfile) if your domain or port differs.

5. Start the control-host stack:

```bash
docker compose up -d --build
```

On a remote VPN node, use:

```bash
docker compose -f docker-compose.node.yml up -d --build
```

To deliberately enable a local VPN exit, target the profiled services and use
a non-conflicting port:

```bash
docker compose --profile local-exit up -d --build xray agent
```

## Notes

- the bot usually binds to `127.0.0.1:8080`
- Caddy exposes the website and subscriptions on TCP/443
- legacy subscription URLs may remain available on TCP/8443
- a local Xray port is configured in `vpn.env` and must not be TCP/443
- `SUBSCRIPTION_PUBLIC_BASE_URL` must match the URL seen by clients

## Adding More VPN Servers

### Guarded XHTTP onboarding

For a **purchased VPS → shared entry → fixed exit → owner’s ordinary Happ Preview**, use [onboard_cascade.py](onboard_cascade.py); [single-command instructions and safety checks](../../docs/fixed-exit-paths.md). It wraps hidden onboarding, not direct Preview publication.

Use [onboard_location.py](onboard_location.py) for a purchased VPS with root
SSH key access and a separately verified host fingerprint. With `--auto-site`,
the command creates or reuses a DNS-only IPv4 record and installs a local
Caddy site with a trusted Let's Encrypt certificate before provisioning the
VPN. Public TCP/80 and TCP/443 must be reachable; the command does not replace
an existing web server or change the provider's firewall. Start with a
read-only preflight by omitting `--apply`.

For automatic DNS creation, add the following to the **Git-ignored project
`.env`**, mode `0600` (or use `--cloudflare-env` with another protected file).
Use a token restricted to **DNS Edit for only this zone**. The command never
sends the token to the VPS; it uses the zone ID directly and does not require
Zone Read.

```dotenv
CLOUDFLARE_API_TOKEN=replace-me
CLOUDFLARE_ZONE_ID=replace-me
CLOUDFLARE_ZONE_NAME=example.com
```

Use a new subdomain (not the zone apex or an existing proxied, CNAME or
multi-address name). The command creates only one exact DNS-only A record;
there is no update or delete operation. If the record already exists and
matches, it is reused. If setup stops after creating DNS, the matching record
is intentionally left for the next run.

```bash
uv run --no-project --with paramiko python -m deploy.vps.onboard_location \
  --main-host "$CONTROL_IP" --new-host "$NODE_IP" \
  --main-key-file "$OPS_KEY" --new-key-file "$OPS_KEY" \
  --new-host-fingerprint "$VERIFIED_NODE_FINGERPRINT" \
  --control-url "$CONTROL_HTTPS_URL" --control-ca-dir "$CONTROL_CA_DIR" \
  --name 'Japan | Tokyo' --country-code JP \
  --host "$NODE_HOSTNAME" --auto-site --owner-preview
```

Add `--apply` for real onboarding. In automatic mode Caddy serves the site
on loopback `18443`, handles ACME HTTP-01 and redirects public HTTP to HTTPS.
The command checks TLS 1.3/h2, HSTS, the articles, robots.txt and sitemap over
public 443 after Xray is installed. Caddy renews certificates independently
of Xray and the bot. If managing the site separately, omit `--auto-site` and
pass `--sni` and `--cover` explicitly; the same guarded VPN stages apply.

The wrapper pins the agent and node Compose
to `--agent-ref` (default: the current `HEAD` commit), takes the guarded
fresh-node path in `add_server.py`, and registers an **empty, restricted,
hidden** XHTTP/443 node. It keeps alternate transports, WARP and MTProxy off,
verifies the node's existing registry identity, promotes to pull, waits for a
fresh exact generation/digest ACK and checks ordinary HTTPS through public
443. The agent listener must be loopback-only after promotion.

- Without `--owner-preview`, the node stays hidden. With it, only the
  configured owner's existing subscription is enrolled, and the location
  is shown in that normal subscription only after another exact ACK and a
  rendering comparison. Specify `--owner-subscription-id` if the owner has
  multiple active subscriptions. No standalone client file is generated.
- If a run stops **after registering** the node, rerun with the same inputs
  plus `--resume-server-id ID`. The command checks the saved Reality and
  control identities and does not rerun bootstrap. If the VPS has state but is
  not registered, stop and recover the partial install without regenerating
  credentials; this case is intentionally not adopted automatically.
- This does not buy the VPS, install its initial SSH key, create a cascade,
  or activate a location for everyone. A successful native HTTPS test is not
  an authenticated VPN test. Test from the user's client before a separate
  public rollout.

### Adding a fixed cascade to a split Xray entry without restarting it

`live_cascade.py` is a deploy primitive, not a public onboarding command. It
accepts only one new dedicated loopback XHTTP listener and one fixed VLESS exit
on 443. It compares the entire on-disk candidate to the old configuration,
checks live tags and rule order, then adds the exit, two scoped rules, and the
listener (in that order). It does not replace the live router or remove existing
handlers; transient IP-limit rules remain in place. Existing blocking rules
that precede the appended live route may make the new path more restrictive
than after a normal boot. In-place route or balancer changes are not supported.

Keep the new frontend on its ordinary HTTPS site while staging. Pause just the
split agent writer, stage a hidden snapshot, validate the boot config, apply the
additive changes, and persist the same snapshot's configuration with its boot
deny guard. Recreate only the agent with the expanded entry tag list and
`XRAY_PREAPPLIED_THROUGH_GENERATION` set to the staged generation; if it detects
drift before that generation is applied, it stops rather than reloads Xray.
Set `XRAY_REQUIRE_LIVE_CASCADE_UPDATES=true` on the entry so that even a
post-ACK withdrawal cannot fall through to a child restart. Check Xray PID,
exact ACKs from entry and exit, and the site before switching the new frontend
and advertising the route. On rollback, verify it was never advertised, switch
the frontend back and confirm the entry agent is paused **before** withdrawing
the desired route. Then remove the new inbound before its rules and outbound.
If SSH or publication status is uncertain, stop and inspect rather than
withdrawing or restarting implicitly.

### Shared public hostname for more than one cascade (lab only)

When two locations must use the same client-side hostname, SNI and port,
HAProxy cannot distinguish the locations before Xray authenticates VLESS.
Use separate per-route credentials for the new location, keeping the existing
UUIDs for the established route. Scope the new UUIDs to the shared listener;
resolve them to the original subscription/device for expiry, revocation and
limits. Only a matched credential can select an exit. An unmatched credential
or withdrawn exit must not fall through to another location or to `direct`.

Do not replace the live router to introduce a higher-precedence rule. Prepare
a second loopback listener **with the same TLS and XHTTP identity** via additive
API calls, with its user-scoped routes and deny guard in place before accepting
traffic. Then move only the frontend's backend through a graceful HAProxy
reload, let the old connections drain and only then remove the old listener.
This still exposes one hostname to clients. The current one-entry-per-route
control-plane model and the existing systemd unit require changes before a
production handoff. In particular, reconcile and IP-limit enforcement must
preserve guards on both listeners for the entire drain.

Local regression tests (with the applicable binaries and `grpcio` installed):

- `AEGIS_TEST_XRAY=/path/to/xray ... pytest deploy/vps/tests/test_shared_entry_xray.py`
  exercises the two user-scoped routes and denial using synthetic routing RPCs;
  it does not establish a VPN tunnel.
- `AEGIS_TEST_HAPROXY=/path/to/haproxy ... pytest deploy/vps/tests/test_shared_entry_haproxy.py`
  uses only loopback HTTPS to check that reload and rollback keep existing TLS
  sessions open while steering new sessions on the same frontend.

### Legacy provisioning for nonstandard nodes

Use [add_server.py](add_server.py) from the project root to provision and
register a fresh VPN node. By default it configures both VLESS transports,
registers and applies a unique WARP identity, sets `GEMINI_EGRESS=warp` and
`WARP_DOMAIN_STRATEGY=ForceIPv6` for Gemini through WARP IPv6. Microsoft
uses a ForceIPv4 freedom/dialerProxy adapter over that same WARP peer, without
creating another WireGuard identity. The helper starts a pinned,
Compose-managed MTProxy on TCP/80. Games and ordinary unmatched traffic keep
the node's direct egress. WARP registration or MTProxy startup
failures stop provisioning; `--no-warp` and `--no-mtproxy` are explicit opt-outs.
Hysteria2 remains a separate per-node opt-in, not a prerequisite for VLESS.

Do not rerun the fresh-node bootstrap on an existing node: it resets client
state and observation settings. For a partial installation, back up the node
and database, preserve its Reality/control identities and current control
mode, then complete only the missing components. For a fresh rollout, pass `--hidden-from-subscription` to stage the new
location without advertising it; publish it only after verification. Before
advertising success, verify real WARP egress (`warp=on`), ordinary direct egress, both VLESS
transports, MTProxy health, current exact control ACK, and existing-device
subscription output. Keep private-network blocking enabled and game traffic
outside WARP. GitHub also uses the node's direct egress ahead of the broad
Microsoft rule, because IPv4-only GitHub endpoints cannot use IPv6-only WARP.
Record explicitly whether optional Hysteria2 is enabled.

Temporary per-node Gemini relays use `GEMINI_EGRESS=proxy` with
`GEMINI_PROXY_HOST`, `GEMINI_PROXY_PORT`, `GEMINI_PROXY_USER`,
`GEMINI_PROXY_PASSWORD`, `GEMINI_PROXY_SERVER_NAME`, and
`GEMINI_PROXY_CA_FILE` (a path inside Xray's container). The relay is
SOCKS5 over verified TLS, with no native-egress fallback. Keep its receiving
listener authenticated and source-IP restricted; only managed Gemini names
use it, and their QUIC remains blocked. Restore the previous `GEMINI_EGRESS`
value to remove the proxy outbound at the next Agent start.
