from __future__ import annotations

import hashlib
import hmac
import json
import re
from collections import defaultdict
from ipaddress import IPv4Address
from uuid import UUID

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from src.models import (
    CascadeRoute,
    CascadeRouteAck,
    CascadeRouteExit,
    NodeSnapshotPage,
    Server,
)

CASCADE_CAPABILITY = "cascade-v2"
MULTI_ENTRY_CAPABILITY = "multi-cascade-entry-v1"
SCOPED_CLIENT_CAPABILITY = "scoped-cascade-clients-v1"
SHARED_USER_CAPABILITY = "shared-cascade-users-v1"
MULTI_ALIAS_CAPABILITY = "multi-exit-shared-users-v1"
SHARED_SOURCE_KEY = "shared_entry_source_tag"
CASCADE_SERVICE_EMAIL_RE = re.compile(r"cascade_route_[1-9][0-9]*_entry_[1-9][0-9]*(?:_cdn)?")


def is_cascade_service_email(email: str) -> bool:
    return bool(CASCADE_SERVICE_EMAIL_RE.fullmatch(email))


def subscriber_online_emails(raw_emails: object) -> set[str] | None:
    if not isinstance(raw_emails, list):
        return None
    return {
        email
        for email in raw_emails
        if isinstance(email, str) and email and not is_cascade_service_email(email)
    }


def shared_entry_alias_uuid(route: CascadeRoute, owner_uuid: str) -> str:
    """Deterministic per-route credential; never rotate the owner's usual UUID."""
    context = f"aegis:shared-entry:v1:{route.entry_server_id}:{route.id}".encode()
    return str(UUID(bytes=hmac.digest(UUID(owner_uuid).bytes, context, "sha256")[:16], version=4))


def shared_entry_alias_email(route: CascadeRoute, email: str) -> str:
    return f"route_{route.id}_{email}"


def shared_entry_source_tag(route: CascadeRoute) -> str | None:
    reference = (route.transport_policy or {}).get(SHARED_SOURCE_KEY)
    if isinstance(reference, str) and re.fullmatch(r"vless-in-[a-z0-9-]{1,40}", reference):
        return reference
    return None


def is_shared_entry_route(route: CascadeRoute) -> bool:
    return SHARED_SOURCE_KEY in (route.transport_policy or {})


def valid_shared_entry(route: CascadeRoute, entry: Server, routes: list[CascadeRoute]) -> bool:
    tag, source = route_inbound_tag(route), shared_entry_source_tag(route)
    name = route_public_hostname(route)
    policy = route.transport_policy or {}
    if (
        not tag or not source or source == tag or not name or entry.id != route.entry_server_id
        or not entry.preview_only or entry.access_mode != "restricted" or entry.node_role != "entry"
        or entry.control_mode != "pull" or not supports_multi_entry(entry)
        or SHARED_USER_CAPABILITY not in ((entry.control_capabilities or {}).get("features") or [])
        or "transit" in policy
        or ("subscriber_source_server_id" in policy and not route_subscription_source_id(route))
        or ("publish_to_location" in policy and not route_subscription_source_id(route))
    ):
        return False
    extra = policy.get("additional_shared_exit") is True
    if extra and MULTI_ALIAS_CAPABILITY not in ((entry.control_capabilities or {}).get("features") or []):
        return False
    siblings = [r for r in routes if r.entry_server_id == entry.id and r.enabled and r.id != route.id]
    reference = [r for r in siblings if route_inbound_tag(r) == source and not is_shared_entry_route(r)]
    if len(reference) != 1 or route_public_hostname(reference[0]) != name:
        return False
    primary = []
    for sibling in siblings:
        other_tag, other_source = route_inbound_tag(sibling), shared_entry_source_tag(sibling)
        if other_tag != tag and other_source != source:
            continue
        if other_tag != tag or other_source != source or route_public_hostname(sibling) != name:
            return False
        if (sibling.transport_policy or {}).get("additional_shared_exit") is not True:
            primary.append(sibling)
    # Downgrading capabilities hides only additional exits; the existing
    # primary (e.g. New York) and the ordinary Stockholm reference stay valid.
    return len(primary) == (1 if extra else 0)


async def shared_entry_routes(session: AsyncSession, entry: Server) -> list[CascadeRoute]:
    if SHARED_USER_CAPABILITY not in ((entry.control_capabilities or {}).get("features") or []):
        return []
    routes = list(await session.scalars(select(CascadeRoute).where(
        CascadeRoute.entry_server_id == entry.id, CascadeRoute.enabled.is_(True),
    ).order_by(CascadeRoute.id)))
    return [r for r in routes if is_shared_entry_route(r) and valid_shared_entry(r, entry, routes)
            and _shared_exit_address(r, await _route_exits(session, r.id))]


def supports_multi_entry(server: Server) -> bool:
    return MULTI_ENTRY_CAPABILITY in ((server.control_capabilities or {}).get("features") or [])


def route_inbound_tag(route: CascadeRoute) -> str | None:
    tags = (route.transport_policy or {}).get("inbound_tags")
    if isinstance(tags, list) and len(tags) == 1 and isinstance(tags[0], str) and tags[0]:
        return tags[0]
    return None


def _hostname(raw: object) -> str | None:
    if not isinstance(raw, str) or not 1 <= len(raw) <= 253:
        return None
    labels = raw.lower().split(".")
    if len(labels) < 2 or not labels[-1][0:1].isalpha():
        return None
    if not all(re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label) for label in labels):
        return None
    return ".".join(labels)


def route_public_hostname(route: CascadeRoute) -> str | None:
    """An optional tagged Preview route can dial the same name it presents in TLS."""
    return _hostname((route.transport_policy or {}).get("public_hostname"))


def _shared_exit_address(route: CascadeRoute, exits: list[tuple[CascadeRouteExit, Server]]) -> str | None:
    if len(exits) != 1 or exits[0][0].position != 0 or exits[0][1].port != 443:
        return None
    entry_name = route_public_hostname(route)
    exit_name = _hostname(exits[0][0].server_name)
    if not exit_name or not entry_name or not exit_name.endswith("." + entry_name):
        return None
    return exit_name


def route_subscription_source_id(route: CascadeRoute) -> int | None:
    value = (route.transport_policy or {}).get("subscriber_source_server_id")
    return value if type(value) is int and value > 0 and value != route.entry_server_id else None


def is_additional_location(route: CascadeRoute) -> bool:
    return (route.transport_policy or {}).get("additional_location") is True


async def additional_location_exit(session: AsyncSession, route: CascadeRoute) -> Server | None:
    """Use the hidden exit as display metadata, never as a direct client endpoint."""
    if (not is_additional_location(route) or not is_shared_entry_route(route)
            or (route.transport_policy or {}).get("additional_shared_exit") is not True):
        return None
    exits = await _route_exits(session, route.id)
    address = _shared_exit_address(route, exits)
    if not address:
        return None
    node = exits[0][1]
    if (node.id in (route.entry_server_id, route_subscription_source_id(route)) or not node.is_active
            or not node.hidden_from_subscription or node.preview_only or node.access_mode != "restricted"
            or node.host != address or node.control_mode != "pull" or node.node_role not in {"both", "exit"}
            or node.subscription_group != "safe"):
        return None
    return node


async def shared_public_source(session: AsyncSession, route: CascadeRoute) -> Server | None:
    source_id = route_subscription_source_id(route)
    if not is_shared_entry_route(route) or not source_id:
        return None
    source = await session.get(Server, source_id)
    if (not source or not source.is_active or source.access_mode != "public" or source.preview_only
            or source.hidden_from_subscription or source.node_role == "entry" or source.control_mode != "pull"):
        return None
    if is_additional_location(route):
        return source if await additional_location_exit(session, route) else None
    claims = [r for r in await cascade_subscription_routes(session, {source.id}) if not is_additional_location(r)]
    return source if len(claims) == 1 and claims[0].id == route.id else None


async def cascade_subscription_routes(session: AsyncSession, source_ids: set[int]) -> list[CascadeRoute]:
    if not source_ids:
        return []
    return list(await session.scalars(select(CascadeRoute).where(
        CascadeRoute.enabled.is_(True),
        CascadeRoute.transport_policy["subscriber_source_server_id"].as_integer().in_(source_ids),
    )))


async def scoped_cascade_source(session: AsyncSession, entry: Server) -> tuple[Server, CascadeRoute, str] | None:
    if (
        entry.node_role != "entry" or entry.control_mode != "pull" or not entry.is_active
        or not entry.preview_only or entry.access_mode != "restricted" or not supports_multi_entry(entry)
        or SCOPED_CLIENT_CAPABILITY not in ((entry.control_capabilities or {}).get("features") or [])
    ):
        return None
    routes = list(await session.scalars(select(CascadeRoute).where(
        CascadeRoute.entry_server_id == entry.id, CascadeRoute.enabled.is_(True),
    )))
    inherited = [route for route in routes if not is_shared_entry_route(route)
                 and "subscriber_source_server_id" in (route.transport_policy or {})]
    if len(inherited) != 1:
        return None
    route = inherited[0]
    tag = route_inbound_tag(route)
    source_id = route_subscription_source_id(route)
    if not source_id or not tag or not route_public_hostname(route):
        return None
    if any(other.id != route.id and route_inbound_tag(other) == tag for other in routes):
        return None
    source = await session.get(Server, source_id)
    if not source or not source.is_active or source.preview_only or source.hidden_from_subscription or source.node_role == "entry":
        return None
    if source.access_mode != "public" or source.control_mode != "pull":
        return None
    return source, route, tag


def supports_cascade(server: Server) -> bool:
    capabilities = server.control_capabilities or {}
    return CASCADE_CAPABILITY in set(capabilities.get("features") or [])


def _role_allows(server: Server, role: str) -> bool:
    return server.node_role in {role, "both"}


async def _route_exits(
    session: AsyncSession,
    route_id: int,
) -> list[tuple[CascadeRouteExit, Server]]:
    rows = (
        await session.execute(
            select(CascadeRouteExit, Server)
            .join(Server, Server.id == CascadeRouteExit.exit_server_id)
            .where(
                CascadeRouteExit.route_id == route_id,
                CascadeRouteExit.enabled == True,  # noqa: E712
            )
            .order_by(CascadeRouteExit.position, CascadeRouteExit.exit_server_id)
        )
    ).all()
    return list(rows)


def _fixed_path_socket(route: CascadeRoute, exits: list[tuple[CascadeRouteExit, Server]]) -> tuple[str, int] | None:
    """Opt-in for an individually staged shared exit; never substitute another exit."""
    policy = route.transport_policy or {}
    receipt = policy.get("fixed_exit_paths_v1")
    if (not isinstance(receipt, dict) or set(receipt) != {"manifest_sha256", "exit_id"}
            or not isinstance(receipt["manifest_sha256"], str)
            or not re.fullmatch(r"[0-9a-f]{64}", receipt["manifest_sha256"])
            or not 1 <= route.id <= 999 or not is_shared_entry_route(route)
            or policy.get("additional_shared_exit") is not True or "transit" in policy
            or not _shared_exit_address(route, exits) or type(receipt["exit_id"]) is not int
            or receipt["exit_id"] != exits[0][1].id):
        return None
    return "127.0.0.1", 38000 + route.id


async def _transit_endpoint(
    session: AsyncSession,
    route: CascadeRoute,
    entry: Server,
    exits: list[tuple[CascadeRouteExit, Server]],
) -> tuple[str, int] | None:
    """An opt-in TCP transit changes the dial socket, never the exit identity.

    Keep the pinned IPv4 in the route digest. If the transit node changes its
    address or is taken offline, suppress the route instead of dialing direct.
    """
    policy = (route.transport_policy or {}).get("transit")
    if not isinstance(policy, dict) or set(policy) != {"server_id", "host", "port"}:
        return None
    transit_id, host, port = policy["server_id"], policy["host"], policy["port"]
    if (
        not supports_multi_entry(entry) or entry.node_role != "entry" or route_inbound_tag(route) is None
        or len(exits) != 1 or type(transit_id) is not int or transit_id in {entry.id, exits[0][1].id}
        or not isinstance(host, str) or type(port) is not int or not 1024 <= port <= 65535
    ):
        return None
    try:
        if not IPv4Address(host).is_global:
            return None
    except ValueError:
        return None
    transit = await session.get(Server, transit_id)
    if transit is None or not transit.is_active or transit.host != host or not _role_allows(transit, "exit"):
        return None
    return host, port


async def current_route_digest(
    session: AsyncSession,
    route_id: int,
) -> str:
    route = await session.get(CascadeRoute, route_id)
    if route is None:
        raise LookupError(f"cascade route {route_id} does not exist")
    exits = await _route_exits(session, route_id)
    transport_policy = dict(route.transport_policy or {})
    # Publication is independent of applied state: an operator can stage a
    # route, verify its ACK, and then publish without changing the snapshot.
    transport_policy.pop("hold_preview", None)
    transport_policy.pop("publish_to_location", None)
    payload = {
        "route_id": route.id,
        "revision": route.revision,
        "label": route.label,
        "entry_server_id": route.entry_server_id,
        "health_policy": route.health_policy or {},
        "transport_policy": transport_policy,
        "exits": [
            {
                "exit_server_id": route_exit.exit_server_id,
                "position": route_exit.position,
                "service_uuid": route_exit.service_uuid,
                "server_name": route_exit.server_name,
                "xhttp_path": route_exit.xhttp_path or "/",
                "host": exit_server.host,
                "port": exit_server.port,
                "public_key": exit_server.public_key,
                "short_id": exit_server.short_id,
            }
            for route_exit, exit_server in exits
        ],
    }
    encoded = json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode()
    return hashlib.sha256(encoded).hexdigest()


async def build_cascade_items(
    session: AsyncSession,
    server: Server,
) -> list[dict]:
    if not supports_cascade(server):
        return []
    routes = (
        (
            await session.execute(
                select(CascadeRoute)
                .where(CascadeRoute.enabled == True)  # noqa: E712
                .order_by(CascadeRoute.id)
            )
        )
        .scalars()
        .all()
    )
    items: list[dict] = []
    for route in routes:
        entry = await session.get(Server, route.entry_server_id)
        exits = await _route_exits(session, route.id)
        config_digest = await current_route_digest(session, route.id)
        if (
            entry is None
            or not entry.is_active
            or (is_shared_entry_route(route) and not valid_shared_entry(route, entry, routes))
            or not supports_cascade(entry)
            or not _role_allows(entry, "entry")
            or not exits
            or any(
                not exit_server.is_active or not supports_cascade(exit_server) or not _role_allows(exit_server, "exit")
                for _, exit_server in exits
            )
        ):
            continue

        endpoint = None
        if is_shared_entry_route(route):
            host = _shared_exit_address(route, exits)
            if not host:
                continue
            endpoint = (host, 443)
        if "fixed_exit_paths_v1" in (route.transport_policy or {}):
            endpoint = _fixed_path_socket(route, exits)
            if endpoint is None:
                continue
        if "transit" in (route.transport_policy or {}):
            endpoint = await _transit_endpoint(session, route, entry, exits)
            if endpoint is None:
                continue

        if server.id == entry.id:
            inbound_tags = list((route.transport_policy or {}).get("inbound_tags") or ["vless-in"])
            items.append(
                {
                    "kind": "cascade_route",
                    "route_id": route.id,
                    "revision": route.revision,
                    "config_digest": config_digest,
                    "label": route.label,
                    "inbound_tags": inbound_tags,
                    "exits": [
                        {
                            "position": route_exit.position,
                            "host": endpoint[0] if endpoint else exit_server.host,
                            "port": endpoint[1] if endpoint else exit_server.port,
                            "uuid": route_exit.service_uuid,
                            "public_key": exit_server.public_key,
                            "short_id": exit_server.short_id,
                            "server_name": route_exit.server_name,
                            "xhttp_path": route_exit.xhttp_path or "/",
                        }
                        for route_exit, exit_server in exits
                    ],
                    "health_policy": route.health_policy or {},
                }
            )
        for route_exit, exit_server in exits:
            if server.id != exit_server.id:
                continue
            items.append(
                {
                    "kind": "cascade_service",
                    "route_id": route.id,
                    "revision": route.revision,
                    "config_digest": config_digest,
                    "uuid": route_exit.service_uuid,
                    "email": f"cascade_route_{route.id}_entry_{entry.id}",
                }
            )
    return items


async def record_cascade_ack(
    session: AsyncSession,
    *,
    server_id: int,
    generation: int,
) -> None:
    pages = (
        (
            await session.execute(
                select(NodeSnapshotPage).where(
                    NodeSnapshotPage.server_id == server_id,
                    NodeSnapshotPage.generation == generation,
                )
            )
        )
        .scalars()
        .all()
    )
    revisions: dict[int, tuple[int, str]] = {}
    for page in pages:
        if page.schema_version < 2:
            continue
        for item in page.items:
            if item.get("kind") in {"cascade_route", "cascade_service"}:
                revisions[int(item["route_id"])] = (
                    int(item["revision"]),
                    str(item["config_digest"]),
                )
    await session.execute(delete(CascadeRouteAck).where(CascadeRouteAck.server_id == server_id))
    session.add_all(
        CascadeRouteAck(
            route_id=route_id,
            server_id=server_id,
            revision=revision,
            config_digest=config_digest,
            generation=generation,
        )
        for route_id, (revision, config_digest) in revisions.items()
    )


async def advertisable_routes(
    session: AsyncSession,
    entry_server_ids: set[int],
) -> list[CascadeRoute]:
    if not entry_server_ids:
        return []
    routes = (
        (
            await session.execute(
                select(CascadeRoute)
                .where(
                    CascadeRoute.enabled == True,  # noqa: E712
                    CascadeRoute.entry_server_id.in_(entry_server_ids),
                )
                .order_by(CascadeRoute.id)
            )
        )
        .scalars()
        .all()
    )
    ready: list[CascadeRoute] = []
    by_entry: dict[int, list[CascadeRoute]] = defaultdict(list)
    for route in routes:
        if (route.transport_policy or {}).get("hold_preview") is not True:
            by_entry[route.entry_server_id].append(route)
    for entry_id, entry_routes in by_entry.items():
        entry = await session.get(Server, entry_id)
        if entry is None or not entry.is_active or not supports_cascade(entry) or not _role_allows(entry, "entry"):
            continue
        ordinary = [route for route in entry_routes if not is_shared_entry_route(route)]
        shared = [route for route in entry_routes if is_shared_entry_route(route) and valid_shared_entry(route, entry, entry_routes)]
        if supports_multi_entry(entry):
            tags = {route_inbound_tag(route) for route in ordinary}
            if entry.control_mode != "pull" or None in tags or len(tags) != len(ordinary):
                continue
        elif len(ordinary) != 1:
            continue

        acknowledged = []
        for route in (*ordinary, *shared):
            config_digest = await current_route_digest(session, route.id)
            exits = await _route_exits(session, route.id)
            if not exits or any(
                not exit_server.is_active or not supports_cascade(exit_server) or not _role_allows(exit_server, "exit")
                for _, exit_server in exits
            ):
                continue
            if is_shared_entry_route(route) and not _shared_exit_address(route, exits):
                continue
            if "fixed_exit_paths_v1" in (route.transport_policy or {}) and not _fixed_path_socket(route, exits):
                continue
            if "transit" in (route.transport_policy or {}) and await _transit_endpoint(session, route, entry, exits) is None:
                continue
            participants = {entry.id, *(exit_server.id for _, exit_server in exits)}
            acks = (
                (await session.execute(
                    select(CascadeRouteAck).where(
                        CascadeRouteAck.route_id == route.id,
                        CascadeRouteAck.server_id.in_(participants),
                    )
                ))
                .scalars()
                .all()
            )
            if {
                ack.server_id for ack in acks if ack.revision == route.revision and ack.config_digest == config_digest
            } != participants:
                continue
            acknowledged.append(route)
        if all(route in acknowledged for route in ordinary):
            ready.extend(acknowledged)
    return ready
