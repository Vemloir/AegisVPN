import asyncio
import base64
import copy
import hashlib
import json
import re
import secrets
import uuid as _uuid_mod
from collections import Counter, defaultdict
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from urllib.parse import parse_qsl, quote, unquote, urlencode, urlsplit, urlunsplit

from sqlalchemy import and_, delete, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from src.control.state import latest_snapshot
from src.core.config import settings
from src.core.logger import logger
from src.models import (
    CascadeRoute,
    Device,
    NodeSnapshotPage,
    Server,
    ServerTransportPref,
    Subscription,
    SubscriptionServer,
    User,
)
from src.services import cdn_service, geoip
from src.services.agent_client import AgentClient
from src.services.cascade_service import (
    additional_location_exit,
    advertisable_routes,
    cascade_subscription_routes,
    is_additional_location,
    is_shared_entry_route,
    route_inbound_tag,
    route_public_hostname,
    route_subscription_source_id,
    scoped_cascade_source,
    shared_entry_alias_uuid,
    shared_entry_source_tag,
    shared_public_source,
    supports_multi_entry,
)
from src.services.node_control_service import NodeControlService
from src.services.preview import sees_previews, visible_servers
from src.services.server_access_service import ServerAccessService

_UA_VERSION_RE = re.compile(r"/[\d.]+")
_UA_DIGITS_RE = re.compile(r"\b\d[\d.]*\b")
_UA_PRODUCT_RE = re.compile(r"^([A-Za-z0-9][\w\-.+]*)")
_UA_IOS_VER_RE = re.compile(r"(?:iPhone OS|iOS)\s+([\d_]+)", re.IGNORECASE)
_UA_AND_VER_RE = re.compile(r"Android[/ ]([\d.]+)", re.IGNORECASE)
_UA_WIN_VER_RE = re.compile(r"Windows NT\s+([\d.]+)", re.IGNORECASE)
_WIN_NT = {"10.0": "10/11", "6.3": "8.1", "6.2": "8", "6.1": "7"}
_UA_MAC_VER_RE = re.compile(r"Mac OS X[/ ]([\d_]+)", re.IGNORECASE)
_HEADER_CTRL_RE = re.compile(r"[\x00-\x1f\x7f]")

# --- xray-JSON subscription building blocks ---------------------------------
# Clean "default-proxy" policy: everything is tunneled EXCEPT RU/CN/private,
# which go direct (so RU banking/gosuslugi see the user's real RU IP, not the
# exit's).

# RU/CN kept off the tunnel as a small static suffix list instead of
# geosite:category-ru / geosite:cn (those .dat files blow the iOS 50 MB cap).
# National TLDs + a couple of big RU services that aren't on a .ru TLD.
_RU_CN_DIRECT_DOMAINS = [
    "domain:ru",
    "domain:su",
    "domain:рф",
    "domain:moscow",
    "domain:cn",
    "domain:中国",
    "domain:vk.com",
    "domain:yandex.net",
]

# Split DNS. The rule that matters: a name whose traffic rides the tunnel must be
# RESOLVED through the tunnel too.
#
# It is not enough that routing forwards the hostname to the exit node (sniffing
# + domainStrategy AsIs do exactly that). The client still asks for the name
# first — in TUN mode the OS query lands in this dns section — and whatever this
# section does with it is visible to whoever answers. Point it at the system
# resolver and every domain the user visits goes to their ISP in clear text, from
# their real IP, tunnel or no tunnel. That is a textbook DNS leak, and dnsleak
# tests report it as such.
#
# So:
#   - RU/CN suffixes -> the system resolver. Their traffic bypasses the tunnel
#     anyway, so this reveals nothing the ISP cannot already see, and it keeps RU
#     CDN answers local and fast.
#   - everything else -> DoH over `https://` (NOT `https+local://`). Without the
#     +local suffix the query follows the routing rules, so it rides the vless
#     outbound: the resolver sees the exit node's IP and never the user's.
#
# The node address in the outbound is a literal IP, so there is no bootstrap
# name to resolve and no chicken-and-egg: after a Wi-Fi<->cellular switch the
# tunnel re-establishes on its own and DNS resumes with it.
#
# No geosite/geoip: the geo .dat files blow the ~50 MB iOS Network Extension cap
# ("XrayCore: tunnel memory limit exceeded").
_XRAY_CLEAN_DNS = {
    "queryStrategy": "UseIPv4",
    "servers": [
        {
            "address": "localhost",
            "domains": _RU_CN_DIRECT_DOMAINS,
            "skipFallback": True,
        },
        "https://9.9.9.9/dns-query",
    ],
}
_XRAY_CLEAN_INBOUNDS = [
    {
        "tag": "socks",
        "listen": "127.0.0.1",
        "port": 10808,
        "protocol": "socks",
        "settings": {"auth": "noauth", "udp": True},
        "sniffing": {"enabled": True, "destOverride": ["http", "tls", "quic"]},
    },
    {
        "tag": "http",
        "listen": "127.0.0.1",
        "port": 10809,
        "protocol": "http",
        "sniffing": {"enabled": True, "destOverride": ["http", "tls", "quic"]},
    },
]
# Private/reserved ranges as explicit CIDRs so the config never loads geoip.dat.
_PRIVATE_CIDRS = [
    "127.0.0.0/8",
    "10.0.0.0/8",
    "172.16.0.0/12",
    "192.168.0.0/16",
    "169.254.0.0/16",
    "::1/128",
    "fc00::/7",
    "fe80::/10",
]
_XRAY_CLEAN_ROUTING = {
    # AsIs: never resolve a domain to an IP for matching, so geoip.dat is never
    # loaded. With the geosite-free rules below the whole config stays well under
    # the iOS Network Extension ~50 MB cap — geo .dat files were the cause of
    # "XrayCore: tunnel memory limit exceeded (50 MB)" on iPhone clients.
    "domainStrategy": "AsIs",
    "rules": [
        {"type": "field", "protocol": ["bittorrent"], "outboundTag": "direct"},
        {"type": "field", "ip": _PRIVATE_CIDRS, "outboundTag": "direct"},
        {"type": "field", "domain": _RU_CN_DIRECT_DOMAINS, "outboundTag": "direct"},
    ],
}
# Clients key the location icon off the leading regional-indicator pair and look
# it up in a flag set built from ISO 3166-1. Unicode has exactly two
# supranational sequences, EU and UN, and UN is not an ISO country code — Happ
# has no asset for it and renders no icon at all. EU is a reserved ISO code and
# is present in essentially every flag set, so it is the only non-country flag
# that actually draws. It overstates the case once a non-European node exists,
# which is the price of having an icon at all.
_XRAY_AUTOSELECT_REMARKS = "🇪🇺 Автовыбор"



def _cascade_visible_servers(
    servers: list[Server],
    route_labels_by_entry: dict[int, str],
) -> list[Server]:
    # An entry-only node must never be emitted as a direct exit. It appears only
    # after its enabled route has been acknowledged by the entry and all exits.
    return [server for server in servers if server.node_role != "entry" or server.id in route_labels_by_entry]


def _replace_link_label(link: str, label: str) -> str:
    parts = urlsplit(link)
    return urlunsplit((parts.scheme, parts.netloc, parts.path, parts.query, label.strip()))


# Legacy private route captions hidden from subscriptions only. Their credentials,
# transit and readiness checks still serve existing manually imported profiles.
_HIDDEN_ENTRY_CAPTIONS = frozenset({"Sweden via Russia", "Germany via Russia", "USA via Russia"})


def _display_pairs(pairs):
    """Move US locations to the end of the public list, before trailing Preview profiles.

    Presentation only: do not reorder the input used to build Auto-select or CDN tags.
    """
    def public_us(pair):
        server = pair[0]
        return getattr(server, "country_code", None) == "US" and not getattr(server, "preview_only", False)

    rest, us = [], []
    for pair in pairs:
        (us if public_us(pair) else rest).append(pair)
    if us:
        cut = len(rest)
        while cut and getattr(rest[cut - 1][0], "preview_only", False):
            cut -= 1
        rest[cut:cut] = us
    return rest


class SubscriptionService:
    SAFE_PROFILE = "safe"
    FAST_PROFILE = "fast"
    LIFETIME_PLAN_DAYS = 0

    # Per-location protocol/transport preferences.
    PROTOCOL_VLESS = "vless"
    PROTOCOL_HY2 = "hy2"  # emitted only for an hy2_capable server (see build_hy2_link).
    DEFAULT_PROTOCOL = PROTOCOL_VLESS
    TRANSPORT_XHTTP = "xhttp"
    TRANSPORT_TCP = "tcp"
    DEFAULT_TRANSPORT = TRANSPORT_XHTTP
    # XHTTP is the subscription default. A provisioned TCP/Vision port remains
    # available for explicit selection and already-imported configurations.
    VLESS_TRANSPORTS = (TRANSPORT_XHTTP, TRANSPORT_TCP)

    @staticmethod
    def default_transport_for(server: Server) -> str:
        """Prefer XHTTP without disabling a node's TCP/Vision listener."""
        return SubscriptionService.TRANSPORT_XHTTP

    @staticmethod
    def available_transports(server: Server) -> list[str]:
        """VLESS transports this server can serve, subscription default first."""
        if getattr(server, "tcp_port", None):
            return [SubscriptionService.TRANSPORT_XHTTP, SubscriptionService.TRANSPORT_TCP]
        return [SubscriptionService.TRANSPORT_XHTTP]

    @staticmethod
    def resolve_protocol(server: Server, protocol: str | None) -> str:
        """Emit Hy2 only when both the user selected it and the node can serve it."""
        if protocol == SubscriptionService.PROTOCOL_HY2 and getattr(server, "hy2_capable", False):
            return SubscriptionService.PROTOCOL_HY2
        return SubscriptionService.PROTOCOL_VLESS

    @staticmethod
    def resolve_transport(server: Server, protocol: str | None, transport: str | None) -> str:
        """Collapse a stored (protocol, transport) preference into the concrete
        VLESS transport to emit. Hy2 (handled separately) and a tcp pref on a
        server that lost the capability fall back to the server's current
        capability-aware default."""
        default_transport = SubscriptionService.default_transport_for(server)
        if protocol and protocol != SubscriptionService.PROTOCOL_VLESS:
            # hy2 (or any future non-vless protocol) is not a VLESS transport.
            return default_transport
        if transport in SubscriptionService.available_transports(server):
            return transport
        return default_transport

    @staticmethod
    def build_hy2_link(
        server: Server,
        device_uuid: str,
        duplicate_name_keys: set[str] | None = None,
    ) -> str | None:
        """A ``hysteria2://`` URI for an hy2_capable server, or None.

        The auth secret is the SAME per-device UUID the vless link carries, so
        device suspension / conn-limit / re-issue key identically on the node
        (Hy2 auth maps that UUID -> the device's email via the agent). The node
        serves a real Let's Encrypt cert for server.hy2_sni, so the client
        validates normally (no insecure). Xray JSON clients may additionally use
        the node's explicit Reno/BBR selection; a NULL selection keeps their
        native congestion-control default.

        salamander obfs is emitted ONLY when the node carries an obfs password
        (``server.hy2_obfs_password``). On some networks a no-obfs connection
        completes the QUIC handshake but loses its data streams (observed
        server-side: auth OK, then "accepting stream failed: timeout"); obfs
        keeps the stream packets intact. A no-obfs node looks like plain HTTP/3
        QUIC, which other networks carry fine. Per-node so we can serve both kinds.
        Returns None when not Hy2-capable so the caller falls back to a vless link.
        """
        if not getattr(server, "hy2_capable", False) or not device_uuid:
            return None
        userinfo = quote(device_uuid, safe="")
        fragment = SubscriptionService.format_server_label(server, duplicate_name_keys)
        netloc = f"{userinfo}@{server.host}:{server.hy2_port}"
        query = {"sni": server.hy2_sni}
        if server.hy2_obfs_password:
            query["obfs"] = "salamander"
            query["obfs-password"] = server.hy2_obfs_password
        return urlunsplit(("hysteria2", netloc, "", urlencode(query), fragment))

    @staticmethod
    def build_mtproxy_link(server: Server) -> str | None:
        """A ``https://t.me/proxy?...`` MTProto-proxy link for an
        ``mtproxy_capable`` server, or None. The fake-TLS (``ee``) secret already
        encodes the camouflage domain the mtg server fronts, so the link only
        needs the node host, the listen port, and that secret."""
        if not getattr(server, "mtproxy_capable", False):
            return None
        query = {
            "server": server.host,
            "port": server.mtproxy_port,
            "secret": server.mtproxy_secret,
        }
        return urlunsplit(("https", "t.me", "/proxy", urlencode(query), ""))

    @staticmethod
    async def get_transport_pref(session: AsyncSession, user_id: int, server_id: int) -> tuple[str, str]:
        """The effective choice shown by the UI and emitted right now.

        Keep stale rows in storage so an explicitly selected protocol can become
        active again after an operator restores that capability.  The user must
        nevertheless see the current fallback, not a selected-but-unavailable
        protocol that the subscription builder has already collapsed to VLESS.
        """
        pref = await session.get(ServerTransportPref, (user_id, server_id))
        server = await session.get(Server, server_id)
        if pref is None:
            transport = (
                SubscriptionService.default_transport_for(server)
                if server is not None
                else SubscriptionService.DEFAULT_TRANSPORT
            )
            return SubscriptionService.DEFAULT_PROTOCOL, transport
        if server is None:
            return SubscriptionService.DEFAULT_PROTOCOL, SubscriptionService.DEFAULT_TRANSPORT
        protocol = SubscriptionService.resolve_protocol(server, pref.protocol)
        transport = SubscriptionService.resolve_transport(server, pref.protocol, pref.transport)
        return protocol, transport

    @staticmethod
    async def set_transport_pref(
        session: AsyncSession,
        user_id: int,
        server_id: int,
        protocol: str,
        transport: str,
    ) -> None:
        """Store an explicit choice; selecting this server's default deletes it."""
        server = await session.get(Server, server_id)
        default_transport = (
            SubscriptionService.default_transport_for(server)
            if server is not None
            else SubscriptionService.DEFAULT_TRANSPORT
        )
        if protocol == SubscriptionService.DEFAULT_PROTOCOL and transport == default_transport:
            await SubscriptionService.reset_transport_pref(session, user_id, server_id)
            return
        pref = await session.get(ServerTransportPref, (user_id, server_id))
        if pref is None:
            session.add(
                ServerTransportPref(
                    user_id=user_id,
                    server_id=server_id,
                    protocol=protocol,
                    transport=transport,
                )
            )
        else:
            pref.protocol = protocol
            pref.transport = transport
        await session.commit()

    @staticmethod
    async def reset_transport_pref(session: AsyncSession, user_id: int, server_id: int) -> None:
        """Drop a location's preference, returning it to the server default."""
        await session.execute(
            delete(ServerTransportPref).where(
                ServerTransportPref.user_id == user_id,
                ServerTransportPref.server_id == server_id,
            )
        )
        await session.commit()

    @staticmethod
    async def _transport_prefs_for_user(session: AsyncSession, user_id: int, server_ids: list[int]) -> dict[int, str]:
        """Resolve a concrete VLESS transport for every existing requested server."""
        if not server_ids:
            return {}
        prefs = (
            (
                await session.execute(
                    select(ServerTransportPref).where(
                        ServerTransportPref.user_id == user_id,
                        ServerTransportPref.server_id.in_(server_ids),
                    )
                )
            )
            .scalars()
            .all()
        )
        servers = (
            (await session.execute(select(Server).where(Server.id.in_(server_ids))))
            .scalars()
            .all()
        )
        prefs_by_server = {pref.server_id: pref for pref in prefs}
        return {
            server.id: SubscriptionService.resolve_transport(
                server,
                prefs_by_server[server.id].protocol if server.id in prefs_by_server else None,
                prefs_by_server[server.id].transport if server.id in prefs_by_server else None,
            )
            for server in servers
        }

    @staticmethod
    async def _hy2_servers_for_user(session: AsyncSession, user_id: int, server_ids: list[int]) -> set[int]:
        """The subset of ``server_ids`` whose stored preference resolves to Hy2.

        A server is included only when the user picked protocol=hy2 AND the
        server is Hy2-capable (enabled + port + CA-certificate SNI). A stale hy2 pref
        on a node that is not capable resolves to vless and is omitted, so the
        caller emits a vless link there instead of a broken Hy2 one."""
        if not server_ids:
            return set()
        rows = (
            (
                await session.execute(
                    select(ServerTransportPref).where(
                        ServerTransportPref.user_id == user_id,
                        ServerTransportPref.server_id.in_(server_ids),
                        ServerTransportPref.protocol == SubscriptionService.PROTOCOL_HY2,
                    )
                )
            )
            .scalars()
            .all()
        )
        result: set[int] = set()
        for pref in rows:
            server = await session.get(Server, pref.server_id)
            if server is None:
                continue
            if SubscriptionService.resolve_protocol(server, pref.protocol) == SubscriptionService.PROTOCOL_HY2:
                result.add(pref.server_id)
        return result

    @staticmethod
    def normalize_profile(profile: str | None) -> str:
        return (
            SubscriptionService.FAST_PROFILE
            if profile == SubscriptionService.FAST_PROFILE
            else SubscriptionService.SAFE_PROFILE
        )

    @staticmethod
    def is_lifetime_subscription(sub: Subscription | None) -> bool:
        return sub is not None and sub.is_lifetime

    @staticmethod
    def expiry_after(current: datetime | None, now: datetime, days: int) -> datetime | None:
        """Expiry once ``days`` are added to a subscription expiring at ``current``.

        The lifetime plan (0 days) gives no expiry, and a lifetime subscription
        keeps none: adding days to it must never turn it into a dated one.
        """
        if days == SubscriptionService.LIFETIME_PLAN_DAYS or current is None:
            return None
        return max(current, now) + timedelta(days=days)

    @staticmethod
    def generate_sub_token_value(existing_tokens: set[str] | None = None) -> str:
        taken = existing_tokens or set()
        while True:
            token = secrets.token_urlsafe(24)
            if token not in taken:
                return token

    @staticmethod
    async def generate_sub_token(session: AsyncSession) -> str:
        while True:
            token = SubscriptionService.generate_sub_token_value()
            result = await session.execute(select(Subscription.id).where(Subscription.sub_token == token))
            if result.scalar_one_or_none() is None:
                return token

    @staticmethod
    def build_subscription_url(sub_token: str, profile: str | None = None) -> str:
        normalized_profile = SubscriptionService.normalize_profile(profile)
        path = "sub-fast" if normalized_profile == SubscriptionService.FAST_PROFILE else "sub"
        return f"{settings.subscription_base_url}/{path}/{sub_token}"

    @staticmethod
    async def get_subscription_by_token(
        session: AsyncSession, token: str, active_only: bool = True
    ) -> Subscription | None:
        stmt = select(Subscription).where(or_(Subscription.sub_token == token, Subscription.legacy_sub_token == token))
        if active_only:
            stmt = stmt.where(Subscription.is_active == True)
        result = await session.execute(stmt)
        return result.scalar_one_or_none()

    @staticmethod
    async def find_latest_subscription(session: AsyncSession, user_id: int) -> "Subscription | None":
        result = await session.execute(
            select(Subscription).where(Subscription.user_id == user_id).order_by(Subscription.id.desc()).limit(1)
        )
        return result.scalar_one_or_none()

    @staticmethod
    def server_sort_key(server: Server) -> tuple[int, int, str, int]:
        # Explicit display_order (>0) takes priority; ties or unset fall back to
        # alphabetical name, with "Exp" servers winning their base-name group.
        name = server.name.strip() or f"server {server.id}"
        folded = name.casefold()
        is_exp = folded.endswith(" exp")
        base_name = folded[:-4] if is_exp else folded
        explicit_order = getattr(server, "display_order", 0) or 0
        if explicit_order > 0:
            return (0, explicit_order, "", server.id)
        return (1, 0 if is_exp else 1, base_name, server.id)

    @staticmethod
    def server_display_name(server: Server) -> str:
        """User-facing label text: the full stored name, e.g. 'Germany | Frankfurt'.
        Locations are shown as 'Country | City' both in the bot UI and in the
        subscription (the per-server remark carried in the vless link fragment)."""
        name = (server.name or "").strip()
        return name or f"Server {server.id}"

    @staticmethod
    def format_server_label(server: Server, duplicate_name_keys: set[str] | None = None) -> str:
        name = SubscriptionService.server_display_name(server)
        key = name.casefold()
        suffix = f" \u2116{server.id}" if duplicate_name_keys and key in duplicate_name_keys else ""
        if getattr(server, "preview_only", False):
            suffix += " | Preview"
        label = f"{server.flag} {name}{suffix}".strip()
        return label or f"Server {server.id}"

    @staticmethod
    def normalize_vless_uri(
        raw_uri: str,
        server: Server,
        duplicate_name_keys: set[str] | None = None,
        profile: str | None = None,
        transport: str | None = None,
    ) -> str:
        """Normalize the agent's raw vless link onto the bot's authoritative
        params (host/port/reality keypair).

        ``transport`` selects which of the server's VLESS+REALITY inbounds to
        target. ``None`` resolves to XHTTP even when ``tcp_port`` is provisioned.
        An explicit choice always wins when the node supports it.
        """
        parts = urlsplit(raw_uri)
        userinfo, _, _ = parts.netloc.rpartition("@")
        query = dict(parse_qsl(parts.query, keep_blank_values=True))
        effective = SubscriptionService.resolve_transport(
            server,
            SubscriptionService.PROTOCOL_VLESS,
            transport.lower() if transport else None,
        )
        is_xhttp = effective == "xhttp"
        is_tcp = effective == SubscriptionService.TRANSPORT_TCP
        query["security"] = "reality"
        query["encryption"] = "none"
        query["fp"] = query.get("fp", "chrome")
        query["sni"] = query.get("sni", "")
        query["pbk"] = server.public_key
        query["sid"] = server.short_id
        query["spx"] = query.get("spx", "/")
        # Per-transport stream params.
        override_port: int | None = None
        if is_tcp:
            query["type"] = "tcp"
            query["headerType"] = "none"
            # The tcp alt-transport runs TCP+REALITY with the vision flow
            # (must match the agent's vless-in-tcp inbound, whose clients carry
            # flow=xtls-rprx-vision). No Mux/xudp — vision breaks under Mux.
            query["flow"] = "xtls-rprx-vision"
            query.pop("path", None)
            query.pop("mode", None)
            query.pop("host", None)
            query.pop("serviceName", None)
            query.pop("packetEncoding", None)
            override_port = server.tcp_port
        elif is_xhttp:
            query["type"] = "xhttp"
            query.pop("headerType", None)
            query.pop("flow", None)
            query["path"] = query.get("path", "/")
            query["mode"] = query.get("mode", "packet-up")
            if not query.get("packetEncoding"):
                query.pop("packetEncoding", None)
            if not query.get("host"):
                query.pop("host", None)
        else:
            query["type"] = "tcp"
            query["headerType"] = "none"
            query["flow"] = "xtls-rprx-vision"
            query.pop("path", None)
            query.pop("mode", None)
            query.pop("host", None)
        normalized_query = urlencode(query)
        # Happ expects raw emoji in subscription headers; percent-encoding them
        # makes the server name degrade to n/a there.
        fragment = SubscriptionService.format_server_label(server, duplicate_name_keys)
        # server.host (from the bot DB) is authoritative for the address the
        # client connects to — we deliberately override whatever hostname the
        # agent baked into its own URL. This lets us pin bare IPs in the DB and
        # drop the sslip.io dependency (a third-party DNS that, when it hiccups,
        # takes down every location except the one already on a bare IP).
        target_host = server.host or parts.hostname
        if is_xhttp:
            pool = server.xhttp_ipv4_pool
            if pool:
                target_host = pool[0]
            if (override := settings.xhttp_subscription_ipv6.get(server.id)) is not None:
                target_host = str(override)
        if target_host and ":" in target_host and not target_host.startswith("["):
            target_host = f"[{target_host}]"
        # TCP carries its own inbound port; XHTTP keeps the agent/server port.
        target_port = override_port or parts.port or server.port
        netloc = f"{userinfo}@{target_host}:{target_port}" if userinfo else f"{target_host}:{target_port}"
        return urlunsplit((parts.scheme, netloc, parts.path, normalized_query, fragment))

    @staticmethod
    async def sync_subscription_to_servers(
        session: AsyncSession,
        sub: Subscription,
        servers: list[Server],
    ) -> None:
        if not servers:
            return

        email = f"user_{sub.user_id}_sub_{sub.id}"
        # The sub's own UUID PLUS every active, non-suspended device. A newly
        # added server MUST receive all of them: a device whose UUID isn't on the
        # node makes that node's per-device /sub fetch 404, so the whole location
        # is silently dropped from that device's config — it shows in the bot's
        # location list (which never hits the agent) but never in the imported
        # subscription. Bulk-add so it's one round-trip per node. (Without the
        # devices, only the bare sub UUID synced, so existing devices created
        # before the node lost that location.)
        devices = (
            (
                await session.execute(
                    select(Device).where(
                        Device.subscription_id == sub.id,
                        Device.is_active == True,  # noqa: E712
                        Device.is_suspended == False,  # noqa: E712
                    )
                )
            )
            .scalars()
            .all()
        )
        clients = [{"uuid": sub.client_uuid, "email": email, "expire_ms": 0}]
        clients += [{"uuid": d.uuid, "email": f"{email}_dev_{d.id}", "expire_ms": 0} for d in devices]

        async def sync_to_server(server: Server) -> tuple[int, bool]:
            if not NodeControlService.pushes_to(server):
                return server.id, False
            client = AgentClient(server.agent_url, server.agent_token)
            try:
                success = await client.bulk_add(clients)
            except Exception as exc:
                logger.error(f"Failed to sync sub {sub.id} ({len(clients)} clients) to server {server.id}: {exc}")
                success = False
            return server.id, success

        sync_results = dict(await asyncio.gather(*(sync_to_server(server) for server in servers)))
        existing_links = await session.execute(
            select(SubscriptionServer).where(
                SubscriptionServer.subscription_id == sub.id,
                SubscriptionServer.server_id.in_(sync_results.keys()),
            )
        )
        by_server_id = {link.server_id: link for link in existing_links.scalars().all()}

        for server_id, is_synced in sync_results.items():
            link = by_server_id.get(server_id)
            if link:
                link.is_synced = is_synced
                continue

            session.add(
                SubscriptionServer(
                    subscription_id=sub.id,
                    server_id=server_id,
                    is_synced=is_synced,
                )
            )
        await session.flush()
        await NodeControlService.publish_for_servers(
            session,
            set(sync_results),
        )

    @staticmethod
    async def _cascade_location_link(
        session: AsyncSession, route: CascadeRoute, location: Server, client_uuid: str, duplicate_name_keys: set[str],
    ) -> str | None:
        entry = await session.get(Server, route.entry_server_id)
        if not entry:
            return None
        if is_shared_entry_route(route):
            source = await shared_public_source(session, route)
            label = (route.transport_policy or {}).get("public_label")
            if (not source or source.id != location.id or not isinstance(label, str) or not label.strip()
                    or len(label) > 80 or not label.isprintable()
                    or not any(r.id == route.id for r in await advertisable_routes(session, {entry.id}))):
                return None
            return await SubscriptionService._shared_cascade_link(session, entry, route, client_uuid,
                                                                  f"{location.flag} {label}".strip())
        scope = await scoped_cascade_source(session, entry)
        if not scope or scope[0].id != location.id or scope[1].id != route.id:
            return None
        _, _, tag = scope
        if (
            entry.applied_generation < 1 or entry.applied_generation != entry.desired_generation
            or not entry.applied_digest or entry.control_last_error or not entry.control_last_seen_at
            or entry.control_last_seen_at < datetime.now(UTC).replace(tzinfo=None)
            - timedelta(seconds=settings.node_control_health_max_age_seconds)
        ):
            return None
        snapshot = await latest_snapshot(session, entry.id)
        if not snapshot or snapshot.generation != entry.applied_generation or snapshot.digest != entry.applied_digest:
            return None
        if not any(ready.id == route.id for ready in await advertisable_routes(session, {entry.id})):
            return None
        pages = await session.scalars(select(NodeSnapshotPage.items).where(
            NodeSnapshotPage.server_id == entry.id, NodeSnapshotPage.generation == snapshot.generation,
        ))
        if not any(
            item.get("uuid") == client_uuid and (
                item.get("kind") == "client"
                or (item.get("kind") == "scoped_client" and item.get("inbound_tags") == [tag])
            )
            for page in pages for item in page
        ):
            return None
        raw = await NodeControlService.build_subscription_uri(session, entry, client_uuid, profile="cascade", inbound_tag=tag)
        if not raw:
            return None
        query = dict(parse_qsl(urlsplit(raw).query))
        hostname = route_public_hostname(route)
        if not hostname or query.get("sni", "").lower() != hostname or query.get("pbk") != entry.public_key or query.get("sid") != entry.short_id:
            return None
        normalized = urlsplit(SubscriptionService.normalize_vless_uri(raw, entry, transport="xhttp"))
        label = SubscriptionService.format_server_label(location, duplicate_name_keys)
        return urlunsplit(normalized._replace(netloc=f"{client_uuid}@{hostname}:443", fragment=label))

    @staticmethod
    async def _acknowledged_shared_uuid(
        session: AsyncSession, server: Server, route: CascadeRoute, client_uuid: str,
    ) -> str | None:
        try:
            alias = shared_entry_alias_uuid(route, client_uuid)
        except ValueError:
            return None
        now = datetime.now(UTC).replace(tzinfo=None)
        snap = await latest_snapshot(session, server.id)
        if (
            not snap or snap.generation != server.applied_generation or snap.generation != server.desired_generation
            or snap.digest != server.applied_digest or server.control_last_error or not server.control_last_seen_at
            or server.control_last_seen_at < now - timedelta(seconds=settings.node_control_health_max_age_seconds)
        ):
            return None
        pages = await session.scalars(select(NodeSnapshotPage.items).where(
            NodeSnapshotPage.server_id == server.id, NodeSnapshotPage.generation == snap.generation,
        ))
        if any(item.get("uuid") == alias and item.get("kind") == "scoped_client"
                and item.get("inbound_tags") == [route_inbound_tag(route)]
                for page in pages for item in page):
            return alias
        return None

    @staticmethod
    async def _shared_cascade_link(session, entry, route, client_uuid, label):
        hostname = route_public_hostname(route)
        alias = await SubscriptionService._acknowledged_shared_uuid(session, entry, route, client_uuid)
        if not hostname or not alias:
            return None
        raw = await NodeControlService.build_subscription_uri(
            session, entry, alias, profile="cascade", inbound_tag=route_inbound_tag(route),
        )
        if not raw:
            return None
        parts = urlsplit(raw)
        query = dict(parse_qsl(parts.query))
        if (parts.username != alias or parts.port != 443 or query.get("sni") != hostname
                or query.get("type") != "xhttp" or query.get("security") != "reality"
                or query.get("pbk") != entry.public_key or query.get("sid") != entry.short_id
                or not query.get("path")):
            return None
        normalized = urlsplit(SubscriptionService.normalize_vless_uri(raw, entry, transport="xhttp"))
        return _replace_link_label(urlunsplit(normalized._replace(netloc=f"{alias}@{hostname}:443")), label)

    @staticmethod
    async def _collect_links(
        session: AsyncSession,
        sub_token: str,
        profile: str | None = None,
        device_uuid: str | None = None,
    ) -> list[tuple[Server, str]]:
        normalized_profile = SubscriptionService.normalize_profile(profile)
        include_all_profiles = profile != SubscriptionService.FAST_PROFILE
        sub = await SubscriptionService.get_subscription_by_token(session, sub_token)

        if not sub or sub.is_expired(datetime.now(UTC).replace(tzinfo=None)):
            return []

        if include_all_profiles:
            server_filter = and_(Server.is_active == True, Server.hidden_from_subscription == False)
        else:
            server_filter = and_(
                Server.is_active == True,
                Server.hidden_from_subscription == False,
                or_(
                    Server.subscription_group == normalized_profile,
                    Server.subscription_group == "both",
                ),
            )
        result = await session.execute(
            select(Server)
            .join(SubscriptionServer)
            .where(
                SubscriptionServer.subscription_id == sub.id,
                SubscriptionServer.is_synced == True,
                server_filter,
            )
        )
        servers = result.scalars().all()
        owner = await session.get(User, sub.user_id)
        servers = visible_servers(list(servers), owner.tg_id if owner else None)

        routes = await advertisable_routes(
            session,
            {server.id for server in servers if server.node_role == "entry"},
        )
        routes_by_entry: dict[int, list[CascadeRoute]] = defaultdict(list)
        for route in routes:
            routes_by_entry[route.entry_server_id].append(route)
        route_labels_by_entry = {server_id: group[0].label for server_id, group in routes_by_entry.items()}
        servers = _cascade_visible_servers(servers, route_labels_by_entry)

        servers = sorted(servers, key=SubscriptionService.server_sort_key)
        server_name_counts = Counter(SubscriptionService.server_display_name(server).casefold() for server in servers)
        duplicate_name_keys = {name for name, count in server_name_counts.items() if count > 1}

        effective_uuid = device_uuid or sub.client_uuid

        # Resolve a concrete per-location transport. A missing preference row
        # uses XHTTP; an explicit TCP preference remains usable.
        server_ids = [server.id for server in servers]
        transport_by_server = await SubscriptionService._transport_prefs_for_user(session, sub.user_id, server_ids)
        # Locations the user pinned to Hysteria2 (only those that are actually
        # Hy2-capable; a stale/misconfigured pref is dropped so the vless path
        # below runs instead).
        hy2_server_ids = await SubscriptionService._hy2_servers_for_user(session, sub.user_id, server_ids)
        # Cascade is deliberately client-facing VLESS only. Per-location Hy2
        # remains authoritative for direct locations and is ignored for entry
        # routes until a separate UDP cascade is designed.
        hy2_server_ids.difference_update(route_labels_by_entry)
        # A hidden direct backend can replace just the primary XHTTP link.
        # Keep the logical server in the result for CDN, label and selection.
        xhttp_locations = {
            server.id for server in servers
            if server.node_role != "entry" and server.control_mode == "pull"
            and server.id not in hy2_server_ids
            and SubscriptionService.resolve_transport(
                server, SubscriptionService.PROTOCOL_VLESS, transport_by_server.get(server.id),
            ) == "xhttp"
        }
        published: dict[int, list[CascadeRoute]] = defaultdict(list)
        extra_routes = []
        for route in await cascade_subscription_routes(session, server_ids):
            if (route.transport_policy or {}).get("publish_to_location") is not True:
                continue
            source_id = route_subscription_source_id(route)
            if is_additional_location(route):
                if include_all_profiles:
                    extra_routes.append(route)
            elif source_id in xhttp_locations:
                published[source_id].append(route)
        replacement_by_location = {
            id_: settings.xhttp_subscription_nodes[id_] for id_ in xhttp_locations if id_ in settings.xhttp_subscription_nodes
        }
        replacements: dict[int, Server] = {}
        if replacement_by_location:
            results = await session.scalars(
                select(Server).join(SubscriptionServer).where(
                    Server.id.in_(set(replacement_by_location.values())),
                    Server.is_active.is_(True),
                    Server.hidden_from_subscription.is_(True),
                    Server.node_role != "entry",
                    Server.access_mode == "public",
                    Server.control_mode == "pull",
                    Server.control_last_error.is_(None),
                    Server.control_last_seen_at >= datetime.now(UTC).replace(tzinfo=None)
                    - timedelta(seconds=settings.node_control_health_max_age_seconds),
                    Server.applied_generation > 0,
                    Server.applied_generation == Server.desired_generation,
                    SubscriptionServer.subscription_id == sub.id,
                    SubscriptionServer.is_synced.is_(True),
                )
            )
            replacements = {server.id: server for server in results}

        # AsyncSession cannot run concurrent queries. Resolve pull-node templates
        # sequentially before the network fetches below are gathered.
        pull_links: dict[int, str | None] = {}
        replacement_links: dict[int, str] = {}
        multi_entry_links: dict[int, list[str]] = {}
        for server in servers:
            if server.control_mode != "pull":
                continue
            if server.node_role == "entry" and supports_multi_entry(server):
                # A missing or ambiguous template must not silently turn these
                # routes into the same entry's ordinary direct link.
                multi_entry_links[server.id] = []
                group = routes_by_entry[server.id]
                tagged_links = []
                names: dict[str, str | None] = {}
                ordinary = [route for route in group if not is_shared_entry_route(route)]
                shared = [route for route in group if is_shared_entry_route(route)]
                for route in ordinary:
                    tag = route_inbound_tag(route)
                    raw = await NodeControlService.build_subscription_uri(
                        session, server, effective_uuid, profile="cascade", inbound_tag=tag,
                    )
                    if not raw:
                        break
                    name = dict(parse_qsl(urlsplit(raw).query)).get("sni", "").lower()
                    if not name or name in names:
                        break
                    names[name] = tag
                    normalized = SubscriptionService.normalize_vless_uri(raw, server, transport="xhttp")
                    if "public_hostname" in (route.transport_policy or {}):
                        hostname = route_public_hostname(route)
                        if not server.preview_only or hostname != name:
                            break
                        parts = urlsplit(normalized)
                        userinfo = parts.netloc.rpartition("@")[0]
                        normalized = urlunsplit(parts._replace(netloc=f"{userinfo}@{hostname}:443"))
                    tagged_links.append(_replace_link_label(normalized, route.label))
                if len(tagged_links) != len(ordinary):
                    continue
                # Keep all validated SNI/tag pairs for shared-route lookup, but
                # don't emit a second entry profile for a promoted location.
                tagged_links = [link for route, link in zip(ordinary, tagged_links, strict=True)
                                if (route.transport_policy or {}).get("publish_to_location") is not True
                                and route.label not in _HIDDEN_ENTRY_CAPTIONS]
                for route in shared:
                    hostname = route_public_hostname(route)
                    source = shared_entry_source_tag(route)
                    if not hostname or not source or names.get(hostname) != source:
                        continue
                    if (not owner or owner.is_banned or owner.tg_id not in settings.admin_ids
                            or (route.transport_policy or {}).get("publish_to_location") is True):
                        continue
                    shared_link = await SubscriptionService._shared_cascade_link(session, server, route, effective_uuid, route.label)
                    if shared_link:
                        tagged_links.append(shared_link)
                multi_entry_links[server.id] = tagged_links
                continue
            target_profile = (
                SubscriptionService.FAST_PROFILE
                if server.subscription_group == SubscriptionService.FAST_PROFILE
                else SubscriptionService.SAFE_PROFILE
            )
            routes_for_location = published.get(server.id, [])
            # A promoted shared route uses a geographically distinct exit. Do
            # not silently replace it with the former primary on missing ACK.
            if any(is_shared_entry_route(r) for r in routes_for_location) and len(routes_for_location) != 1:
                continue
            if len(routes_for_location) == 1:
                link = await SubscriptionService._cascade_location_link(
                    session, routes_for_location[0], server, effective_uuid, duplicate_name_keys,
                )
                if link:
                    replacement_links[server.id] = link
                    continue
                if is_shared_entry_route(routes_for_location[0]):
                    continue
            backend = replacements.get(replacement_by_location.get(server.id))
            if backend is not None and backend.subscription_group == server.subscription_group:
                raw = await NodeControlService.build_subscription_uri(
                    session, backend, effective_uuid, profile=target_profile,
                )
                if raw:
                    parts = urlsplit(raw)
                    query = dict(parse_qsl(parts.query))
                    if (
                        parts.port == backend.port == 443 and query.get("type") == "xhttp"
                        and query.get("security") == "reality" and query.get("sni") and query.get("path")
                        and query.get("pbk") == backend.public_key and query.get("sid") == backend.short_id
                    ):
                        normalized = SubscriptionService.normalize_vless_uri(raw, backend, transport="xhttp")
                        replacement_links[server.id] = _replace_link_label(
                            normalized, SubscriptionService.format_server_label(server, duplicate_name_keys),
                        )
                        continue
            pull_links[server.id] = await NodeControlService.build_subscription_uri(
                session,
                server,
                effective_uuid,
                profile=target_profile,
            )

        async def fetch_link(server: Server) -> str:
            if server.id in replacement_links:
                return replacement_links[server.id]
            # Hy2-picked location: emit a hysteria2:// link directly. xray-core
            # cannot speak Hy2, so this never goes through the agent's vless
            # /sub endpoint. Same auth (effective_uuid = device or sub UUID) as
            # vless, so suspension / conn-limit / re-issue key identically.
            if server.id in hy2_server_ids:
                hy2 = SubscriptionService.build_hy2_link(server, effective_uuid, duplicate_name_keys)
                if hy2:
                    return hy2
                # Capability lost between pref-resolution and emission: fall back
                # to a vless link rather than ship nothing.
            target_profile = (
                SubscriptionService.FAST_PROFILE
                if server.subscription_group == SubscriptionService.FAST_PROFILE
                else SubscriptionService.SAFE_PROFILE
            )
            try:
                if server.control_mode == "pull":
                    text = pull_links.get(server.id)
                else:
                    client = AgentClient(server.agent_url, server.agent_token)
                    text = await client.get_subscription(
                        effective_uuid,
                        profile=target_profile,
                    )
                if text:
                    normalized = SubscriptionService.normalize_vless_uri(
                        text,
                        server,
                        duplicate_name_keys,
                        profile=target_profile,
                        transport=transport_by_server.get(server.id),
                    )
                    if server.id in route_labels_by_entry:
                        return _replace_link_label(
                            normalized,
                            route_labels_by_entry[server.id],
                        )
                    return normalized
            except Exception as exc:
                logger.error(f"Failed to fetch sub from server {server.id}: {exc}")
            return ""

        regular = [server for server in servers if server.id not in multi_entry_links]
        links = await asyncio.gather(*(fetch_link(server) for server in regular))
        regular_links = {server.id: [link] for server, link in zip(regular, links, strict=True)}
        result_links = [
            (server, link)
            for server in servers
            for link in multi_entry_links.get(server.id, regular_links.get(server.id, []))
            if link
        ]
        if extra_routes and owner and not owner.is_banned:
            ready_ids = {r.id for r in await advertisable_routes(session, {r.entry_server_id for r in extra_routes})}
            for route in sorted(extra_routes, key=lambda r: r.id):
                if route.id not in ready_ids or not await shared_public_source(session, route):
                    continue
                location = await additional_location_exit(session, route)
                entry = await session.get(Server, route.entry_server_id)
                if not entry or not location or any(n.id == location.id for n, _ in result_links):
                    continue
                link = await SubscriptionService._shared_cascade_link(
                    session, entry, route, effective_uuid, SubscriptionService.format_server_label(location),
                )
                if link:
                    result_links.append((location, link))
            # Stable partition: keep the configured public order and the order
            # of private entry profiles, with newly public exits before Preview.
            result_links.sort(key=lambda pair: bool(pair[0].preview_only))
        return result_links

    @staticmethod
    async def get_subscription_vless_links(
        session: AsyncSession,
        sub_token: str,
        profile: str | None = None,
        device_uuid: str | None = None,
    ) -> str:
        pairs = await SubscriptionService._collect_links(session, sub_token, profile, device_uuid)
        links = [link for _, link in _display_pairs(pairs)]
        # Standalone diagnostic CDN entries are not published. Automatic CDN
        # fallback is available in the full Xray JSON, not in a flat link list.
        body = "\n".join(links)
        return base64.b64encode(body.encode("utf-8")).decode("utf-8") if body else ""

    @staticmethod
    async def build_xray_json_subscription(
        session: AsyncSession,
        sub_token: str,
        profile: str | None = None,
        device_uuid: str | None = None,
    ) -> tuple[str, str]:
        """Subscription for xray-JSON clients (Happ, v2rayTun, v2rayNG, …).

        Returns ``(kind, body)`` where ``kind`` is ``"json"`` for the xray-JSON
        config array, or ``"links"`` only as a safety-net fallback for an entry
        that cannot be expressed as a config object. Each JSON config carries the
        clean default-proxy routing (everything tunneled except RU/CN/private) +
        DNS resolved DIRECT + the xhttp recovery knobs (hKeepAlivePeriod /
        tcpKeepAlive), so a Wi-Fi<->cellular switch recovers instead of hanging.

        Both vless AND hysteria2 entries become xray config objects — the Hy2 one
        via the fork's hysteria outbound (see _hy2_link_to_xray_config), which is
        exactly the config Happ/v2rayTun build from our hysteria2:// link
        themselves. So a Hy2-picked location keeps the SAME baked-in routing as
        the vless ones instead of forcing the whole subscription down to a flat
        link list. Non-Hy2 subscriptions are byte-identical to before.
        """
        pairs = await SubscriptionService._collect_links(session, sub_token, profile, device_uuid)
        configs = []
        for server, link in pairs:
            if link.startswith("vless://"):
                cfg = SubscriptionService._vless_link_to_xray_config(link, server)
            elif link.startswith("hysteria2://"):
                cfg = SubscriptionService._hy2_link_to_xray_config(link, server)
            else:
                cfg = None
            if cfg is None:
                # An entry we cannot express as an xray config object — fall the
                # WHOLE subscription back to the base64 link list so nothing is
                # silently dropped (vless + hysteria2 both convert, so this is
                # only a safety net).
                body = "\n".join(lnk for _, lnk in _display_pairs(pairs))
                return "links", (base64.b64encode(body.encode("utf-8")).decode("utf-8") if body else "")
            configs.append((server, cfg))
        autoselect = SubscriptionService._build_autoselect_config(configs)
        plain_configs = [cfg for _server, cfg in configs]
        # Every location keeps its direct outbound as the primary and gains its
        # CDN resources as a fallback tier; auto-select falls back to all of them.
        preview = await SubscriptionService._sees_previews(session, sub_token)
        endpoints = await cdn_service.endpoints_by_server(
            session, [server for server, _cfg in configs], include_preview=preview
        )
        if endpoints:
            every_cdn_outbound: list[dict] = []
            # CDN inbounds authenticate the ordinary subscription/device UUID,
            # never the credential of a user-routed cascade primary.
            cdn_uuid = device_uuid
            for index, (server, cfg) in enumerate(configs):
                fallback_endpoints = [endpoint for endpoint in endpoints.get(server.id, []) if not endpoint.preview_only]
                if fallback_endpoints and not cdn_uuid:
                    subscription = await SubscriptionService.get_subscription_by_token(session, sub_token)
                    cdn_uuid = subscription.client_uuid if subscription else None
                client_id = cdn_uuid or cdn_service.client_id_of(cfg)
                outbounds = [
                    cdn_service.build_outbound(
                        server,
                        endpoint,
                        client_id,
                        f"{cdn_service.CDN_TAG_PREFIX}{len(every_cdn_outbound) + position}",
                    )
                    for position, endpoint in enumerate(fallback_endpoints, start=1)
                ]
                every_cdn_outbound.extend(outbounds)
                plain_configs[index] = cdn_service.attach_fallback(cfg, outbounds)
            if autoselect is not None:
                autoselect = cdn_service.attach_fallback(autoselect, every_cdn_outbound)

        plain_configs = [cfg for _, cfg in _display_pairs(zip((s for s, _ in configs), plain_configs, strict=True))]
        if autoselect is not None:
            # First, not last: it is the entry most users should take, and the
            # one that stops mattering the moment it is scrolled past.
            plain_configs.insert(0, autoselect)
        return "json", (json.dumps(plain_configs, ensure_ascii=False) if plain_configs else "")

    @staticmethod
    async def _sees_previews(session: AsyncSession, sub_token: str) -> bool:
        if not settings.preview_tg_ids:
            return False
        sub = await SubscriptionService.get_subscription_by_token(session, sub_token)
        user = await session.get(User, sub.user_id) if sub else None
        return sees_previews(user.tg_id if user else None)

    @staticmethod
    def _build_autoselect_config(configs: list[tuple[Server, dict]]) -> dict | None:
        """One extra xray-JSON entry that bundles every location's proxy outbound
        into a single leastPing balancer, so the client itself (not us) measures
        real per-user RTT to each node and picks between them — the thing a
        server-rendered subscription structurally cannot do on its own. Skipped
        below 2 locations, where there is nothing to choose between.

        With `autoselect_load_probe` on, each health check goes through the
        node to its own load probe instead of a public URL. The node delays
        its answer by a penalty for its current load and for not being the
        node this user is already active on, so what the client ranks is

            ping + load penalty + switching penalty

        and a saturated node stops answering and drops out. The path carries
        a hash of the client UUID so the node can recognise its active users.
        The bot still decides nothing: it has neither the per-user latency nor
        live load, the node and the client each supply their half."""
        # A location on trial is taken only when picked by hand.
        candidates = [(server, cfg) for server, cfg in configs if not getattr(server, "preview_only", False)]
        if len(candidates) < 2:
            return None
        outbounds: list[dict] = []
        for i, (_server, cfg) in enumerate(candidates, start=1):
            proxy = copy.deepcopy(cfg["outbounds"][0])
            proxy["tag"] = "proxy" if i == 1 else f"proxy-{i}"
            outbounds.append(proxy)
        outbounds.append({"tag": "direct", "protocol": "freedom", "settings": {"domainStrategy": "UseIP"}})
        outbounds.append({"tag": "block", "protocol": "blackhole"})
        routing = copy.deepcopy(_XRAY_CLEAN_ROUTING)
        routing["rules"].append({"type": "field", "network": "tcp,udp", "balancerTag": "auto"})
        routing["balancers"] = [
            {
                "tag": "auto",
                "selector": ["proxy"],
                # leastPing, NOT leastLoad. leastLoad sorts on RTTDeviationCost
                # — the jitter of the link — and only breaks ties on average
                # RTT, so a far-away node with a metronome-steady connection
                # outranks a near one that wobbles. In practice that handed
                # European users Hong Kong. leastPing ranks on the single number
                # that matters here, lowest measured delay.
                #
                # The cost is that leastPing returns exactly one node, so there
                # is no spreading across comparable nodes any more. That is the
                # right trade while no node is anywhere near saturated: picking
                # the wrong continent is a real, visible defect, and uneven load
                # is currently hypothetical.
                #
                # No fallbackTag on purpose: the strategy returns nothing when
                # the observatory has no usable report, and the caller then
                # defers to fallbackTag — pointing that at "direct" would push
                # traffic outside the tunnel while the user still sees a
                # connected VPN.
                "strategy": {"type": "leastPing"},
            }
        ]
        return {
            "remarks": _XRAY_AUTOSELECT_REMARKS,
            "dns": _XRAY_CLEAN_DNS,
            "inbounds": _XRAY_CLEAN_INBOUNDS,
            "outbounds": outbounds,
            "routing": routing,
            "burstObservatory": {
                "subjectSelector": ["proxy"],
                "pingConfig": {
                    "destination": SubscriptionService._autoselect_probe_url(outbounds[0]),
                    "connectivity": "",
                    # A node counts as alive while any of its last `sampling`
                    # checks succeeded, so the round (interval x sampling) is
                    # roughly how long a dead node keeps getting picked.
                    "interval": "20s",
                    "sampling": 3,
                    "timeout": "3s",
                },
            },
        }

    @staticmethod
    def _autoselect_probe_url(first_proxy: dict) -> str:
        if not settings.autoselect_load_probe:
            return "http://www.gstatic.com/generate_204"
        client_id = ""
        for server in first_proxy.get("settings", {}).get("vnext", []):
            for user in server.get("users", []):
                client_id = client_id or str(user.get("id") or "")
        probe_id = hashlib.sha256(client_id.encode()).hexdigest()[:16] if client_id else "anon"
        return f"http://{settings.lb_probe_host}/p/{probe_id}"

    @staticmethod
    def _vless_link_to_xray_config(link: str, server: Server) -> dict | None:
        """Parse one normalized vless:// link into a complete, standalone xray
        client config. Returns None for non-vless links (which xray-core cannot
        run as an outbound)."""
        if not link.startswith("vless://"):
            return None
        parts = urlsplit(link)
        q = dict(parse_qsl(parts.query, keep_blank_values=True))
        network = (q.get("type") or "tcp").lower()
        user: dict = {"id": parts.username or "", "encryption": "none", "level": 8}
        stream: dict = {
            "network": network,
            "security": "reality",
            "realitySettings": {
                "publicKey": q.get("pbk", ""),
                "shortId": q.get("sid", ""),
                "serverName": q.get("sni", ""),
                "fingerprint": q.get("fp", "firefox"),
                "show": False,
            },
        }
        if network == "xhttp":
            stream["xhttpSettings"] = {
                "host": q.get("host", ""),
                "path": q.get("path", "/"),
                "mode": q.get("mode", "auto"),
                # Primary roaming-recovery knob: the H2 PING health-check fires
                # in ~15s instead of the 45-60s default, tearing down the dead
                # download GET fast after a network change.
                "xmux": {"hKeepAlivePeriod": 15},
            }
            stream["sockopt"] = {"tcpKeepAliveIdle": 10, "tcpKeepAliveInterval": 5}
        elif q.get("flow"):
            # tcp/REALITY with the vision flow (the tcp alt-transport, and
            # any legacy tcp inbound). Plain reality stream settings, no Mux/xudp —
            # Mux breaks xtls-rprx-vision (see the note in main.py).
            user["flow"] = q["flow"]
        proxy = {
            "tag": "proxy",
            "protocol": "vless",
            "settings": {"vnext": [{"address": parts.hostname, "port": parts.port or 443, "users": [user]}]},
            "streamSettings": stream,
        }
        return {
            "remarks": unquote(parts.fragment) if parts.fragment else (server.name or "").strip(),
            "dns": _XRAY_CLEAN_DNS,
            "inbounds": _XRAY_CLEAN_INBOUNDS,
            "outbounds": [
                proxy,
                {"tag": "direct", "protocol": "freedom", "settings": {"domainStrategy": "UseIP"}},
                {"tag": "block", "protocol": "blackhole"},
            ],
            "routing": _XRAY_CLEAN_ROUTING,
        }

    @staticmethod
    def _hy2_link_to_xray_config(link: str, server: Server) -> dict | None:
        """Parse one hysteria2:// link into an xray-JSON config object.

        xray-core proper has no hysteria2 outbound, but the xray FORK Happ /
        v2rayTun bundle DOES run hysteria as an xray outbound — it is exactly the
        config those clients generate from our hysteria2:// link themselves
        (protocol "hysteria", auth under hysteriaSettings). Emitting it directly
        lets the Hy2 location keep the SAME baked-in routing/DNS as the vless
        entries instead of forcing the whole subscription down to a flat link
        list. The client validates the real Let's
        Encrypt cert (no allowInsecure). Plain HY2 normally omits finalmask to
        match the native Xray HY2 shape used by compatible clients. An explicit
        per-node congestion controller is the one exception: it is emitted as
        finalmask.quicParams independently of Salamander. Xray's native default
        is BBR when no bandwidth is specified. Salamander obfs is added as
        finalmask.udp only when the link carries it.
        """
        if not link.startswith("hysteria2://"):
            return None
        parts = urlsplit(link)
        q = dict(parse_qsl(parts.query, keep_blank_values=True))
        userinfo = parts.netloc.split("@", 1)[0] if "@" in parts.netloc else ""
        hostpart = parts.netloc.split("@", 1)[1] if "@" in parts.netloc else parts.netloc
        host = hostpart.split(":", 1)[0]
        # netloc port may carry a hop range (host:port,start-end) — take the base.
        port_str = hostpart.split(":", 1)[1].split(",", 1)[0] if ":" in hostpart else "443"
        try:
            port = int(port_str)
        except ValueError:
            return None
        proxy = {
            "tag": "proxy",
            "protocol": "hysteria",
            "settings": {"address": host, "port": port, "version": 2},
            "streamSettings": {
                "network": "hysteria",
                "security": "tls",
                "hysteriaSettings": {"version": 2, "auth": userinfo},
                "tlsSettings": {
                    "serverName": q.get("sni", ""),
                    # Match the client-native HY2 JSON shape used by Happ/
                    # Varmlen. This is intentionally independent of the REALITY
                    # fingerprint used by VLESS transports.
                    "fingerprint": "qq",
                    "alpn": ["h3"],
                },
            },
        }
        # Some filtered paths classify QUIC by ClientHello SNI even after the
        # TLS/HY2 auth exchange succeeds. Keep the URI's SNI as the certificate
        # name for native clients, but Xray JSON can safely separate the visible
        # SNI from certificate verification. ``verifyPeerCertByName`` performs
        # normal system-root validation against the real name; unlike
        # allowInsecure, a forged or MITM certificate is still rejected.
        certificate_sni = q.get("sni", "").strip()
        camouflage_sni = (getattr(server, "hy2_camouflage_sni", None) or "").strip()
        if camouflage_sni and certificate_sni and camouflage_sni != certificate_sni:
            tls_settings = proxy["streamSettings"]["tlsSettings"]
            tls_settings["serverName"] = camouflage_sni
            tls_settings["verifyPeerCertByName"] = certificate_sni

        # Both Salamander and Xray's QUIC tuning live under ``finalmask``, but
        # they are independent: a plain-QUIC node may need Reno while carrying
        # no UDP mask at all. Keep NULL/unknown operator values out of generated
        # configs; ``brutal`` is intentionally excluded because it additionally
        # requires valid per-user bandwidth settings.
        finalmask: dict = {}
        has_obfs = q.get("obfs") == "salamander" and bool(q.get("obfs-password"))
        if has_obfs:
            finalmask["udp"] = [{"type": "salamander", "settings": {"password": q["obfs-password"]}}]

        congestion = (getattr(server, "hy2_congestion", None) or "").strip().lower()
        if congestion not in {"reno", "bbr"}:
            congestion = ""
        if congestion:
            finalmask["quicParams"] = {
                "congestion": congestion,
                # Keep the explicit controller usable on lossy/mobile paths:
                # Xray otherwise enables PMTU probing and has no HY2 keepalive
                # by default. Both knobs are valid independently of obfs.
                "disablePathMTUDiscovery": True,
                "keepAlivePeriod": 10,
            }
        elif has_obfs:
            # Preserve the already deployed exceptional Salamander profile until
            # an operator chooses an explicit per-node controller.
            finalmask["quicParams"] = {
                "congestion": "reno",
                "disablePathMTUDiscovery": True,
                "keepAlivePeriod": 10,
            }

        if finalmask:
            proxy["streamSettings"]["finalmask"] = finalmask
        return {
            "remarks": unquote(parts.fragment) if parts.fragment else (server.name or "").strip(),
            "dns": _XRAY_CLEAN_DNS,
            "inbounds": _XRAY_CLEAN_INBOUNDS,
            "outbounds": [
                proxy,
                {"tag": "direct", "protocol": "freedom", "settings": {"domainStrategy": "UseIP"}},
                {"tag": "block", "protocol": "blackhole"},
            ],
            "routing": _XRAY_CLEAN_ROUTING,
        }

    @staticmethod
    async def remove_subscription_from_servers(session: AsyncSession, sub: Subscription) -> None:
        result = await session.execute(
            select(Server)
            .join(SubscriptionServer)
            .where(
                SubscriptionServer.subscription_id == sub.id,
            )
        )
        servers = result.scalars().all()

        # The sub's own UUID PLUS every device UUID. sync_subscription_to_servers
        # pushes all of them to each node, and a device connects with its OWN
        # UUID (not the sub's). Removing only sub.client_uuid left every device
        # authenticated, so revoke/expiry didn't actually cut off access. Pull
        # all device UUIDs (regardless of active/suspended) so nothing lingers.
        device_uuids = (
            (await session.execute(select(Device.uuid).where(Device.subscription_id == sub.id))).scalars().all()
        )
        uuids = [sub.client_uuid, *device_uuids]

        async def remove_from_server(server: Server) -> None:
            if not NodeControlService.pushes_to(server):
                return
            client = AgentClient(server.agent_url, server.agent_token)
            for client_uuid in uuids:
                try:
                    await client.remove_client(client_uuid)
                except Exception as exc:
                    logger.error(f"Failed to remove client {client_uuid} from server {server.id}: {exc}")

        await asyncio.gather(*(remove_from_server(server) for server in servers))
        await session.flush()
        await NodeControlService.publish_for_servers(
            session,
            {server.id for server in servers},
        )

    # ------------------------------------------------------------------
    # Device management
    # ------------------------------------------------------------------

    @staticmethod
    def _os_version(raw: str, keep_minor: bool = False) -> str:
        """A plausible OS version from a raw UA token, or '' if implausible.

        Guards against clients (e.g. Happ) that append a long build number after the
        OS name like ``Android/17800541067281831514`` — a real OS major version is a
        small integer, so anything above 99 is rejected.
        """
        parts = raw.replace("_", ".").split(".")
        head = parts[0]
        if not head.isdigit() or not (1 <= int(head) <= 99):
            return ""
        if keep_minor and len(parts) > 1 and parts[1].isdigit():
            return f"{head}.{parts[1]}"
        return head

    @staticmethod
    def _detect_platform(ua: str) -> str:
        ua_lower = ua.lower()
        if "ipad" in ua_lower:
            m = _UA_IOS_VER_RE.search(ua)
            ver = SubscriptionService._os_version(m.group(1)) if m else ""
            return f"iPad · iOS {ver}" if ver else "iPad"
        if "iphone" in ua_lower or "iphone os" in ua_lower:
            m = _UA_IOS_VER_RE.search(ua)
            ver = SubscriptionService._os_version(m.group(1)) if m else ""
            return f"iPhone · iOS {ver}" if ver else "iPhone"
        if "android" in ua_lower:
            m = _UA_AND_VER_RE.search(ua)
            ver = SubscriptionService._os_version(m.group(1)) if m else ""
            return f"Android {ver}" if ver else "Android"
        if "windows" in ua_lower:
            m = _UA_WIN_VER_RE.search(ua)
            ver = _WIN_NT.get(m.group(1), "") if m else ""
            return f"Windows {ver}" if ver else "Windows"
        if "mac os x" in ua_lower or "macos" in ua_lower:
            m = _UA_MAC_VER_RE.search(ua)
            ver = SubscriptionService._os_version(m.group(1), keep_minor=True) if m else ""
            return f"macOS {ver}" if ver else "macOS"
        if "linux" in ua_lower:
            return "Linux"
        return ""

    @staticmethod
    def _header_value(headers: Mapping[str, str] | None, name: str, limit: int) -> str:
        raw = (headers or {}).get(name) or ""
        return " ".join(_HEADER_CTRL_RE.sub(" ", unquote(raw)).split())[:limit]

    @staticmethod
    def reported_device(headers: Mapping[str, str] | None) -> tuple[str, str]:
        """(model, OS) the client self-reports, or empty strings.

        Happ, v2RayTun and other HWID-aware clients send ``x-device-model``
        ("iPhone 14 Pro Max"), ``x-device-os`` ("iOS") and ``x-ver-os`` ("18.3")
        alongside the User-Agent. It is free text from the client, so it is
        only ever a label: never an identity, and escaped wherever it's shown.
        """
        model = SubscriptionService._header_value(headers, "x-device-model", 48)
        os_name = SubscriptionService._header_value(headers, "x-device-os", 24)
        os_ver = SubscriptionService._header_value(headers, "x-ver-os", 16)
        return model, f"{os_name} {os_ver}".strip() if os_name else ""

    @staticmethod
    def make_device_display_name(ua: str, headers: Mapping[str, str] | None = None) -> str:
        m = _UA_PRODUCT_RE.match(ua.strip())
        client = m.group(1)[:40] if m else ""
        model, _ = SubscriptionService.reported_device(headers)
        platform = model or SubscriptionService._detect_platform(ua)
        if client and platform:
            return f"{platform} · {client}"
        if client:
            return client
        if platform:
            return platform
        return "Device"

    @staticmethod
    def device_os_label(ua: str, headers: Mapping[str, str] | None = None) -> str | None:
        _, reported_os = SubscriptionService.reported_device(headers)
        return reported_os or SubscriptionService._detect_platform(ua) or None

    @staticmethod
    def extract_build(ua: str) -> str | None:
        """Client build number from the UA, if present.

        Many clients append a long numeric build as a slash segment, e.g. Happ's
        ``Happ/2.9.1/Android/17800541067281831514``. Return the first all-digit
        segment of 4+ digits (short tokens like an OS major version are ignored).
        """
        for part in ua.split("/"):
            part = part.strip()
            if part.isdigit() and len(part) >= 4:
                return part
        return None

    @staticmethod
    def fingerprint_ua(ua: str) -> str:
        normalized = _UA_VERSION_RE.sub("", ua)
        normalized = _UA_DIGITS_RE.sub("", normalized)
        normalized = " ".join(normalized.split())
        return hashlib.sha256(normalized.encode()).hexdigest()[:32]

    @staticmethod
    async def get_or_create_device(
        session: AsyncSession,
        sub: "Subscription",
        ua: str,
        client_ip: str | None = None,
        headers: Mapping[str, str] | None = None,
    ) -> "Device":
        fingerprint = SubscriptionService.fingerprint_ua(ua)
        now = datetime.now(UTC).replace(tzinfo=None)

        # Concurrent first fetches can leave several active rows for the same
        # UA. Reuse a stable canonical row without deleting any
        # UUIDs or bypassing its suspension state; duplicates must not cause 500s.
        result = await session.execute(
            select(Device)
            .where(
                Device.subscription_id == sub.id,
                Device.ua_fingerprint == fingerprint,
                Device.is_active == True,  # noqa: E712
            )
            .order_by(Device.id)
            .limit(1)
        )
        device = result.scalar_one_or_none()

        if device is not None:
            # Re-derive name/OS/build from the current UA so records created by an
            # older, buggier parser self-heal on the next subscription fetch.
            new_name = SubscriptionService.make_device_display_name(ua, headers)
            new_os = SubscriptionService.device_os_label(ua, headers)
            new_build = SubscriptionService.extract_build(ua)
            if device.display_name != new_name:
                device.display_name = new_name
            if device.os_label != new_os:
                device.os_label = new_os
            if device.build_number != new_build:
                device.build_number = new_build
            if not device.is_suspended:
                device.last_active_at = now
            return device

        # New device: capture OS + build (from UA) and the approximate "added from"
        # location (GeoIP of the requesting IP, resolved once; the IP isn't stored).
        os_label = SubscriptionService.device_os_label(ua, headers)
        build_number = SubscriptionService.extract_build(ua)
        added_location, added_country_code = geoip.lookup(client_ip)

        device = Device(
            subscription_id=sub.id,
            uuid=str(_uuid_mod.uuid4()),
            ua_fingerprint=fingerprint,
            display_name=SubscriptionService.make_device_display_name(ua, headers),
            os_label=os_label,
            build_number=build_number,
            added_location=added_location,
            added_country_code=added_country_code,
            last_active_at=now,
            is_active=True,
        )
        session.add(device)
        await session.flush()

        await SubscriptionService._sync_device_to_servers(session, sub, device)
        return device

    @staticmethod
    async def _sync_device_to_servers(
        session: AsyncSession,
        sub: "Subscription",
        device: "Device",
    ) -> None:
        result = await session.execute(
            select(Server)
            .join(SubscriptionServer)
            .where(
                SubscriptionServer.subscription_id == sub.id,
                Server.is_active == True,  # noqa: E712
                or_(
                    SubscriptionServer.is_synced == True,  # noqa: E712
                    Server.control_mode.in_(("observe", "pull")),
                ),
            )
        )
        servers = result.scalars().all()
        email = f"user_{sub.user_id}_sub_{sub.id}_dev_{device.id}"

        async def _add(server: Server) -> None:
            if not NodeControlService.pushes_to(server):
                return
            try:
                await AgentClient(server.agent_url, server.agent_token).add_client(device.uuid, email)
            except Exception as exc:
                logger.error("device sync to server %s failed: %s", server.id, exc)

        await asyncio.gather(*(_add(s) for s in servers))
        await session.flush()
        await NodeControlService.publish_for_servers(
            session,
            {server.id for server in servers},
        )

    @staticmethod
    async def suspend_device(
        session: AsyncSession,
        sub: "Subscription",
        device: "Device",
    ) -> None:
        result = await session.execute(
            select(Server).join(SubscriptionServer).where(SubscriptionServer.subscription_id == sub.id)
        )
        servers = result.scalars().all()
        device.is_suspended = True
        await session.flush()

        async def _remove(server: Server) -> None:
            if not NodeControlService.pushes_to(server):
                return
            try:
                await AgentClient(server.agent_url, server.agent_token).remove_client(device.uuid)
            except Exception as exc:
                logger.error("device suspend on server %s failed: %s", server.id, exc)

        await asyncio.gather(*(_remove(s) for s in servers))
        await NodeControlService.publish_for_servers(
            session,
            {server.id for server in servers},
        )

    @staticmethod
    async def resume_device(
        session: AsyncSession,
        sub: "Subscription",
        device: "Device",
    ) -> None:
        device.is_suspended = False
        await session.flush()
        await SubscriptionService._sync_device_to_servers(session, sub, device)

    @staticmethod
    async def remove_device(
        session: AsyncSession,
        sub: "Subscription",
        device: "Device",
    ) -> None:
        result = await session.execute(
            select(Server).join(SubscriptionServer).where(SubscriptionServer.subscription_id == sub.id)
        )
        servers = result.scalars().all()
        device.is_active = False
        await session.flush()

        async def _remove(server: Server) -> None:
            if not NodeControlService.pushes_to(server):
                return
            try:
                await AgentClient(server.agent_url, server.agent_token).remove_client(device.uuid)
            except Exception as exc:
                logger.error("device remove from server %s failed: %s", server.id, exc)

        await asyncio.gather(*(_remove(s) for s in servers))
        await NodeControlService.publish_for_servers(
            session,
            {server.id for server in servers},
        )

    @staticmethod
    async def get_active_devices(session: AsyncSession, sub: "Subscription") -> list["Device"]:
        result = await session.execute(
            select(Device)
            .where(Device.subscription_id == sub.id, Device.is_active == True)  # noqa: E712
            .order_by(Device.id)
        )
        return list(result.scalars().all())

    @staticmethod
    async def reissue_subscription(
        session: AsyncSession,
        user_id: int,
        plan_days: int,
    ) -> tuple[str | None, str | None]:
        """Reissue a subscription for a user.

        Deactivates the old active subscription and creates a new one with the
        same client_uuid (so the agent on servers still knows the client).
        Returns (new_sub_token, new_client_uuid) or (None, error_key).
        """
        # Find the active subscription
        result = await session.execute(
            select(Subscription).where(
                Subscription.user_id == user_id,
                Subscription.is_active == True,
            )
        )
        old_sub = result.scalar_one_or_none()

        if not old_sub:
            return None, "no_active"

        # Deactivate old subscription
        old_sub.is_active = False
        await SubscriptionService.remove_subscription_from_servers(session, old_sub)

        # Create new subscription with the SAME client_uuid
        new_token = await SubscriptionService.generate_sub_token(session)
        new_sub = Subscription(
            user_id=user_id,
            sub_token=new_token,
            client_uuid=old_sub.client_uuid,  # same UUID → servers already know this client
            plan_days=plan_days,
            started_at=datetime.now(UTC).replace(tzinfo=None),
            expires_at=SubscriptionService.expiry_after(
                None if old_sub.is_lifetime else datetime.now(UTC).replace(tzinfo=None),
                datetime.now(UTC).replace(tzinfo=None),
                plan_days,
            ),
            is_active=True,
        )
        session.add(new_sub)
        await session.flush()

        # Sync to servers
        servers = await ServerAccessService.get_accessible_servers_for_user(session, user_id)
        await SubscriptionService.sync_subscription_to_servers(session, new_sub, servers)
        await session.commit()

        return new_token, old_sub.client_uuid
