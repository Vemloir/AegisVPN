"""Business logic for the admin panel.

Pure data access and state mutations — no aiogram / presentation concerns.
Handlers in ``src.handlers.admin`` call into this layer and only build the
Telegram UI (text + keyboards) on top of the returned values.
"""

import asyncio
import uuid
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

from sqlalchemy import func, select

from src.core.config import settings
from src.core.database import async_session_maker
from src.models import CascadeRoute, CascadeRouteExit, NodeTelemetry, Server, Subscription, User
from src.services.agent_client import AgentClient
from src.services.cascade_service import (
    is_additional_location,
    is_cascade_service_email,
    is_shared_entry_route,
    route_subscription_source_id,
    subscriber_online_emails,
)
from src.services.node_control_service import NodeControlService
from src.services.server_access_service import ServerAccessService
from src.services.subscription_service import SubscriptionService


@dataclass(slots=True)
class AdminStats:
    users: int
    active_subscriptions: int
    banned_users: int
    # Logical locations / exits: (flag, name, count) sorted by name; -1 means unavailable
    nodes_online: list[tuple[str, str, int]] = field(default_factory=list)
    # (flag, name, up_bytes, down_bytes) sorted by name; active locations only
    traffic_per_server: list[tuple[str, str, int, int]] = field(default_factory=list)
    traffic_total_up: int = 0
    traffic_total_down: int = 0
    # (flag, name, up_bytes, down_bytes) through each node's CDN resources
    cdn_traffic_per_server: list[tuple[str, str, int, int]] = field(default_factory=list)
    # Cascade entry nodes: (flag, name, count) sorted by name; -1 means unavailable
    entries_online: list[tuple[str, str, int]] = field(default_factory=list)


def _is_telemetry_fresh(telemetry: NodeTelemetry | None, now: datetime) -> bool:
    if telemetry is None or telemetry.received_at is None:
        return False
    received_at = (
        telemetry.received_at.astimezone(UTC).replace(tzinfo=None)
        if telemetry.received_at.tzinfo is not None
        else telemetry.received_at
    )
    max_age = timedelta(seconds=max(1.0, settings.node_control_health_max_age_seconds))
    return now - received_at <= max_age


def _format_online_rows(
    rows: list[tuple[Server, int]],
    *,
    label_overrides: dict[int, str] | None = None,
) -> list[tuple[str, str, int]]:
    overrides = label_overrides or {}
    resolved = [(server, overrides.get(server.id, server.name), count) for server, count in rows]
    name_counts = Counter((server.flag or "", name.casefold()) for server, name, _ in resolved)
    formatted: list[tuple[str, str, int]] = []
    for server, name, count in sorted(resolved, key=lambda item: (item[1].casefold(), item[0].id)):
        if name_counts[(server.flag or "", name.casefold())] > 1:
            name = f"{name} №{server.id}"
        formatted.append((server.flag or "", name, count))
    return formatted


class AdminService:
    @staticmethod
    async def get_stats(*, now: datetime | None = None) -> AdminStats:
        current_time = now or datetime.now(UTC).replace(tzinfo=None)
        async with async_session_maker() as session:
            users_count = await session.scalar(select(func.count(User.id))) or 0
            active_subs = (
                await session.scalar(
                    select(func.count(Subscription.id)).where(Subscription.is_active == True)  # noqa: E712
                )
                or 0
            )
            banned_users = (
                await session.scalar(
                    select(func.count(User.id)).where(User.is_banned == True)  # noqa: E712
                )
                or 0
            )
            all_servers = (
                (
                    await session.execute(select(Server).where(Server.is_active == True))  # noqa: E712
                )
                .scalars()
                .all()
            )
            active_ids = [server.id for server in all_servers]
            telemetry_by_server: dict[int, NodeTelemetry] = {}
            if active_ids:
                telemetry_by_server = {
                    telemetry.server_id: telemetry
                    for telemetry in (
                        await session.execute(
                            select(NodeTelemetry).where(NodeTelemetry.server_id.in_(active_ids))
                        )
                    )
                    .scalars()
                    .all()
                }
            enabled_routes = (
                (
                    await session.execute(
                        select(CascadeRoute).where(CascadeRoute.enabled == True).order_by(CascadeRoute.id)  # noqa: E712
                    )
                )
                .scalars()
                .all()
            )
            route_exits_by_route: dict[int, list[CascadeRouteExit]] = defaultdict(list)
            if enabled_routes:
                exit_rows = (
                    (
                        await session.execute(
                            select(CascadeRouteExit)
                            .where(
                                CascadeRouteExit.route_id.in_([route.id for route in enabled_routes]),
                                CascadeRouteExit.enabled == True,  # noqa: E712
                            )
                            .order_by(CascadeRouteExit.position, CascadeRouteExit.exit_server_id)
                        )
                    )
                    .scalars()
                    .all()
                )
                for route_exit in exit_rows:
                    route_exits_by_route[route_exit.route_id].append(route_exit)

        # Per-location traffic, read straight off the server row (accumulated by
        # poll_traffic). Only active locations are shown — disabled ones carry a
        # frozen, and for older locations understated, total that would mislead.
        traffic_per_server = sorted(
            (
                (s.flag or "", s.name, int(s.traffic_up_bytes or 0), int(s.traffic_down_bytes or 0))
                for s in all_servers
                if (s.traffic_up_bytes or 0) + (s.traffic_down_bytes or 0) > 0
            ),
            key=lambda r: r[1],
        )
        traffic_total_up = sum(r[2] for r in traffic_per_server)
        traffic_total_down = sum(r[3] for r in traffic_per_server)
        cdn_traffic_per_server = sorted(
            (
                (s.flag or "", s.name, int(s.cdn_traffic_up_bytes or 0), int(s.cdn_traffic_down_bytes or 0))
                for s in all_servers
                if (s.cdn_traffic_up_bytes or 0) + (s.cdn_traffic_down_bytes or 0) > 0
            ),
            key=lambda r: r[1],
        )

        async def fetch_direct_online(server: Server) -> tuple[int, set[str] | None]:
            if server.control_mode == "pull":
                telemetry = telemetry_by_server.get(server.id)
                if not _is_telemetry_fresh(telemetry, current_time):
                    return server.id, None
                return server.id, subscriber_online_emails((telemetry.payload or {}).get("online_emails"))
            try:
                emails = await AgentClient(server.agent_url, server.agent_token).get_online_emails()
            except Exception:
                return server.id, None
            if emails is None:
                return server.id, None
            return server.id, {
                email for email in emails if isinstance(email, str) and email and not is_cascade_service_email(email)
            }

        direct_online = dict(await asyncio.gather(*(fetch_direct_online(s) for s in all_servers)))

        active_by_id = {server.id: server for server in all_servers}
        entries = [server for server in all_servers if server.node_role == "entry"]
        non_entries = [server for server in all_servers if server.node_role != "entry"]

        active_routes: list[CascadeRoute] = []
        active_exits_by_route: dict[int, list[Server]] = {}
        for route in enabled_routes:
            if route.entry_server_id not in active_by_id:
                continue
            route_exits = route_exits_by_route.get(route.id, [])
            if not route_exits or any(route_exit.exit_server_id not in active_by_id for route_exit in route_exits):
                continue
            active_routes.append(route)
            active_exits_by_route[route.id] = [active_by_id[route_exit.exit_server_id] for route_exit in route_exits]

        # Extract per-route online subscriber sets from each cascade entry.
        route_online: dict[int, set[str] | None] = {}
        routes_by_entry: dict[int, list[CascadeRoute]] = defaultdict(list)
        for route in active_routes:
            routes_by_entry[route.entry_server_id].append(route)

        for entry_id, entry_routes in routes_by_entry.items():
            entry_emails = direct_online.get(entry_id)
            if entry_emails is None:
                for route in entry_routes:
                    route_online[route.id] = None
                continue
            telemetry = telemetry_by_server.get(entry_id)
            raw_by_route = (telemetry.payload or {}).get("online_by_route") if telemetry is not None else None
            if isinstance(raw_by_route, dict):
                ordinary = [route for route in entry_routes if not is_shared_entry_route(route)]
                shared = [route for route in entry_routes if is_shared_entry_route(route)]
                for route in shared:
                    route_online[route.id] = subscriber_online_emails(raw_by_route.get(str(route.id), []))
                default_emails = subscriber_online_emails(raw_by_route.get("default", []))
                published_ordinary = [
                    route for route in ordinary if (route.transport_policy or {}).get("publish_to_location") is True
                ]
                if len(ordinary) == 1:
                    route = ordinary[0]
                    explicit_emails = subscriber_online_emails(raw_by_route.get(str(route.id), []))
                    if default_emails is None or explicit_emails is None:
                        route_online[route.id] = None
                    else:
                        route_online[route.id] = default_emails | explicit_emails
                elif len(published_ordinary) == 1:
                    # On an entry that still carries older unpublished preview inbounds alongside
                    # one published ordinary route, public subscribers are scoped to the published
                    # route while the older inbounds remain optional preview paths.
                    published_route = published_ordinary[0]
                    explicit_emails = subscriber_online_emails(raw_by_route.get(str(published_route.id), []))
                    if default_emails is None or explicit_emails is None:
                        route_online[published_route.id] = None
                    else:
                        route_online[published_route.id] = default_emails | explicit_emails
                    for route in ordinary:
                        if route.id == published_route.id:
                            continue
                        route_online[route.id] = set() if default_emails == set() else None
                else:
                    for route in ordinary:
                        explicit_emails = subscriber_online_emails(raw_by_route.get(str(route.id), []))
                        if default_emails == set() and explicit_emails is not None:
                            route_online[route.id] = explicit_emails
                        else:
                            route_online[route.id] = None
            elif len(entry_routes) == 1:
                route_online[entry_routes[0].id] = set(entry_emails)
            elif not entry_emails:
                for route in entry_routes:
                    route_online[route.id] = set()
            else:
                for route in entry_routes:
                    route_online[route.id] = None

        # Additional cascade locations are standalone locations (e.g. hidden exit
        # carrying its own city/flag) and must never be merged into the source
        # location whose subscriber list they inherit.
        additional_exit_ids: set[int] = {
            exits[0].id
            for route in active_routes
            if is_additional_location(route) and len(exits := active_exits_by_route[route.id]) == 1
        }

        # Merge hidden replacement backends/exits into the public location they serve.
        merge_into: dict[int, int] = {}
        for location_id, backend_id in settings.xhttp_subscription_nodes.items():
            location = active_by_id.get(location_id)
            backend = active_by_id.get(backend_id)
            if (
                location is not None
                and backend is not None
                and location.id != backend.id
                and location.node_role != "entry"
                and backend.node_role != "entry"
                and not location.hidden_from_subscription
                and backend.hidden_from_subscription
                and backend.id not in additional_exit_ids
            ):
                merge_into[backend.id] = location.id

        label_overrides: dict[int, str] = {}
        for route in active_routes:
            policy = route.transport_policy or {}
            if policy.get("publish_to_location") is not True or is_additional_location(route):
                continue
            source_id = route_subscription_source_id(route)
            source = active_by_id.get(source_id) if source_id else None
            exits = active_exits_by_route[route.id]
            if source is None or source.node_role == "entry" or source.hidden_from_subscription or len(exits) != 1:
                continue
            public_label = policy.get("public_label")
            if isinstance(public_label, str) and public_label.strip():
                label_overrides[source.id] = public_label.strip()
            exit_server = exits[0]
            if (
                exit_server.id != source.id
                and exit_server.node_role != "entry"
                and exit_server.hidden_from_subscription
                and exit_server.id not in additional_exit_ids
                and exit_server.id not in merge_into
            ):
                merge_into[exit_server.id] = source.id

        route_target: dict[int, int] = {}
        for route in active_routes:
            policy = route.transport_policy or {}
            exits = active_exits_by_route[route.id]
            source_id = route_subscription_source_id(route)
            if (
                policy.get("publish_to_location") is True
                and not is_additional_location(route)
                and source_id in active_by_id
                and active_by_id[source_id].node_role != "entry"
            ):
                route_target[route.id] = merge_into.get(source_id, source_id)
            elif len(exits) == 1:
                exit_id = exits[0].id
                route_target[route.id] = merge_into.get(exit_id, exit_id)

        merged_children: dict[int, list[int]] = defaultdict(list)
        for hidden_id, target_id in merge_into.items():
            merged_children[target_id].append(hidden_id)

        incoming_by_location: dict[int, list[CascadeRoute]] = defaultdict(list)
        for route in active_routes:
            target_id = route_target.get(route.id)
            if target_id is not None:
                incoming_by_location[target_id].append(route)

        location_rows: list[tuple[Server, int]] = []
        for location in non_entries:
            if location.id in merge_into:
                continue
            incoming_routes = incoming_by_location.get(location.id, [])
            published_routes = [
                route for route in incoming_routes if (route.transport_policy or {}).get("publish_to_location") is True
            ]
            required_routes = published_routes or (
                incoming_routes
                if location.hidden_from_subscription and location.access_mode == "restricted"
                else []
            )
            required_route_ids = {route.id for route in required_routes}
            optional_routes = [route for route in incoming_routes if route.id not in required_route_ids]

            required_sets: list[set[str] | None] = [
                direct_online.get(location.id),
                *(direct_online.get(child_id) for child_id in merged_children.get(location.id, [])),
                *(route_online.get(route.id) for route in required_routes),
            ]
            optional_sets: list[set[str] | None] = [route_online.get(route.id) for route in optional_routes]

            if any(item is None for item in required_sets):
                count = -1
            else:
                combined: set[str] = set()
                for item in required_sets:
                    assert item is not None
                    combined.update(item)
                for item in optional_sets:
                    if item is not None:
                        combined.update(item)
                count = len(combined)
            location_rows.append((location, count))

        entry_rows = [
            (entry, len(emails) if (emails := direct_online.get(entry.id)) is not None else -1) for entry in entries
        ]

        nodes_online = _format_online_rows(location_rows, label_overrides=label_overrides)
        entries_online = _format_online_rows(entry_rows)

        return AdminStats(
            users=users_count,
            active_subscriptions=active_subs,
            banned_users=banned_users,
            nodes_online=nodes_online,
            traffic_per_server=traffic_per_server,
            traffic_total_up=traffic_total_up,
            traffic_total_down=traffic_total_down,
            cdn_traffic_per_server=cdn_traffic_per_server,
            entries_online=entries_online,
        )

    @staticmethod
    async def count_active_non_lifetime_subscriptions() -> int:
        async with async_session_maker() as session:
            now = datetime.now(UTC).replace(tzinfo=None)
            result = await session.execute(
                select(Subscription).where(
                    Subscription.is_active == True,  # noqa: E712
                    Subscription.expires_at > now,  # lifetime (NULL) never matches
                )
            )
            subscriptions = result.scalars().all()
            return sum(1 for sub in subscriptions if not SubscriptionService.is_lifetime_subscription(sub))

    @staticmethod
    async def extend_active_non_lifetime_subscriptions(days: int) -> int:
        if days <= 0:
            return 0
        async with async_session_maker() as session:
            now = datetime.now(UTC).replace(tzinfo=None)
            result = await session.execute(
                select(Subscription).where(
                    Subscription.is_active == True,  # noqa: E712
                    Subscription.expires_at > now,  # lifetime (NULL) never matches
                )
            )
            subscriptions = result.scalars().all()

            updated = 0
            for sub in subscriptions:
                if SubscriptionService.is_lifetime_subscription(sub):
                    continue
                sub.expires_at = max(sub.expires_at, now) + timedelta(days=days)
                sub.plan_days = days
                updated += 1

            await session.commit()
            return updated

    @staticmethod
    async def resolve_user_tg_id(query: str) -> int | None:
        """Resolve an admin lookup query (numeric Telegram ID or @username) to a
        tg_id. Username match is case-insensitive and ignores a leading '@'."""
        query = query.strip()
        if not query:
            return None
        if query.lstrip("-").isdigit():
            return int(query)
        uname = query.lstrip("@").lower()
        async with async_session_maker() as session:
            result = await session.execute(select(User.tg_id).where(func.lower(User.username) == uname))
            return result.scalar_one_or_none()

    @staticmethod
    async def grant_subscription(tg_id: int, days: int) -> Subscription | None:
        async with async_session_maker() as session:
            user_result = await session.execute(select(User).where(User.tg_id == tg_id))
            user = user_result.scalar_one_or_none()
            if user is None or days <= 0:
                return None

            now = datetime.now(UTC).replace(tzinfo=None)
            sub = await SubscriptionService.find_latest_subscription(session, user.id)

            if sub and sub.is_active and sub.is_lifetime:
                pass  # already never expires; extra days change nothing
            elif sub and sub.is_active and not sub.is_expired(now):
                sub.expires_at = max(sub.expires_at, now) + timedelta(days=days)
                sub.plan_days = days
            elif sub:
                sub.is_active = True
                sub.started_at = now
                sub.expires_at = now + timedelta(days=days)
                sub.plan_days = days
                if not sub.sub_token:
                    sub.sub_token = await SubscriptionService.generate_sub_token(session)
                if not sub.client_uuid:
                    sub.client_uuid = str(uuid.uuid4())
            else:
                sub = Subscription(
                    user_id=user.id,
                    sub_token=await SubscriptionService.generate_sub_token(session),
                    client_uuid=str(uuid.uuid4()),
                    plan_days=days,
                    started_at=now,
                    expires_at=now + timedelta(days=days),
                    is_active=True,
                )
                session.add(sub)

            await session.flush()
            servers = await ServerAccessService.get_accessible_servers_for_user(session, user.id)
            await SubscriptionService.sync_subscription_to_servers(session, sub, servers)
            await session.commit()
            await session.refresh(sub)
            return sub

    @staticmethod
    async def grant_lifetime_subscription(tg_id: int) -> Subscription | None:
        async with async_session_maker() as session:
            user_result = await session.execute(select(User).where(User.tg_id == tg_id))
            user = user_result.scalar_one_or_none()
            if user is None:
                return None

            now = datetime.now(UTC).replace(tzinfo=None)
            sub = await SubscriptionService.find_latest_subscription(session, user.id)

            if sub:
                sub.is_active = True
                if sub.is_expired(now):
                    sub.started_at = now
                sub.expires_at = None
                sub.plan_days = SubscriptionService.LIFETIME_PLAN_DAYS
                if not sub.sub_token:
                    sub.sub_token = await SubscriptionService.generate_sub_token(session)
                if not sub.client_uuid:
                    sub.client_uuid = str(uuid.uuid4())
            else:
                sub = Subscription(
                    user_id=user.id,
                    sub_token=await SubscriptionService.generate_sub_token(session),
                    client_uuid=str(uuid.uuid4()),
                    plan_days=SubscriptionService.LIFETIME_PLAN_DAYS,
                    started_at=now,
                    expires_at=None,
                    is_active=True,
                )
                session.add(sub)

            await session.flush()
            servers = await ServerAccessService.get_accessible_servers_for_user(session, user.id)
            await SubscriptionService.sync_subscription_to_servers(session, sub, servers)
            await session.commit()
            await session.refresh(sub)
            return sub

    @staticmethod
    async def revoke_subscription(tg_id: int) -> bool:
        async with async_session_maker() as session:
            user_result = await session.execute(select(User).where(User.tg_id == tg_id))
            user = user_result.scalar_one_or_none()
            if user is None:
                return False

            sub_result = await session.execute(
                select(Subscription).where(
                    Subscription.user_id == user.id,
                    Subscription.is_active == True,  # noqa: E712
                )
            )
            sub = sub_result.scalar_one_or_none()
            if sub is None:
                return False

            sub.is_active = False
            sub.expires_at = datetime.now(UTC).replace(tzinfo=None)
            await SubscriptionService.remove_subscription_from_servers(session, sub)
            await session.commit()
            return True

    @staticmethod
    async def set_user_ban_status(tg_id: int, is_banned: bool) -> User | None:
        async with async_session_maker() as session:
            user_result = await session.execute(select(User).where(User.tg_id == tg_id))
            user = user_result.scalar_one_or_none()
            if user is None:
                return None

            user.is_banned = is_banned
            if is_banned:
                sub_result = await session.execute(
                    select(Subscription).where(
                        Subscription.user_id == user.id,
                        Subscription.is_active == True,  # noqa: E712
                    )
                )
                sub = sub_result.scalar_one_or_none()
                if sub:
                    sub.is_active = False
                    sub.expires_at = datetime.now(UTC).replace(tzinfo=None)
                    await SubscriptionService.remove_subscription_from_servers(session, sub)

            await session.commit()
            return user

    @staticmethod
    async def set_user_conn_limit(tg_id: int, limit: int | None) -> tuple[User | None, int, int]:
        """Set a user's connection-limit override and push it to every node.

        ``limit``: None → node default; 0 → unlimited; N>0 → at most N
        protocol-specific concurrent sources/sessions.
        Returns ``(user, pushed_ok, total_nodes)``; user is None if not found.
        """
        async with async_session_maker() as session:
            user = (await session.execute(select(User).where(User.tg_id == tg_id))).scalar_one_or_none()
            if user is None:
                return None, 0, 0
            user.conn_limit = limit
            await session.commit()
            user_id = user.id

            servers = (
                (
                    await session.execute(
                        select(Server).where(Server.is_active == True)  # noqa: E712
                    )
                )
                .scalars()
                .all()
            )
            await NodeControlService.publish_for_servers(
                session,
                {server.id for server in servers},
            )
            await session.commit()

        async def _push(server: Server) -> bool:
            if not NodeControlService.pushes_to(server):
                return True
            try:
                return await AgentClient(server.agent_url, server.agent_token).set_conn_limit(user_id, limit)
            except Exception:
                return False

        results = await asyncio.gather(*(_push(s) for s in servers))
        return user, sum(1 for r in results if r), len(servers)
