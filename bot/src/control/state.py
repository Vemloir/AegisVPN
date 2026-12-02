import hashlib
import json
from datetime import UTC, datetime

from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from src.models import (
    NodeSnapshot,
    NodeSnapshotPage,
    Server,
    ServerAccessGrant,
    Subscription,
    SubscriptionServer,
)


def _supports_cascade(server: Server) -> bool:
    capabilities = server.control_capabilities or {}
    return "cascade-v2" in set(capabilities.get("features") or [])


def _supports_lifetime(server: Server) -> bool:
    capabilities = server.control_capabilities or {}
    return "lifetime-v1" in set(capabilities.get("features") or [])


# An agent without "lifetime-v1" rejects a null expiry, so until every node
# reports it a lifetime subscription reaches the older ones as the latest
# instant a millisecond timestamp can name (JavaScript's Date maximum).
_PRE_LIFETIME_AGENT_EXPIRE_MS = 8_640_000_000_000_000


def canonical_json(value: object) -> bytes:
    return json.dumps(
        value,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode()


def _expiry_ms(value: datetime | None, *, lifetime_capable: bool) -> int | None:
    if value is None:
        return None if lifetime_capable else _PRE_LIFETIME_AGENT_EXPIRE_MS
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return int(value.timestamp() * 1000)


def _item_sort_key(item: dict) -> tuple[str, str, str]:
    if item["kind"] in {"gemini_policy", "gemini_admin_proxy"}:
        return item["kind"], "", ""
    if item["kind"] in {"client", "scoped_client"}:
        return item["kind"], str(item["email"]), str(item["uuid"])
    if item["kind"] == "conn_limit":
        return "conn_limit", f"{int(item['user_id']):020d}", ""
    return (
        str(item["kind"]),
        f"{int(item['route_id']):020d}",
        str(item.get("position", item.get("uuid", ""))),
    )


async def build_desired_items(
    session: AsyncSession,
    server_id: int,
    *,
    now: datetime | None = None,
) -> list[dict]:
    current_time = now or datetime.now(UTC).replace(tzinfo=None)
    server = await session.get(Server, server_id)
    if server is None:
        raise LookupError(f"server {server_id} does not exist")
    if not server.is_active:
        return []
    eligible = (
        select(Subscription)
        .join(SubscriptionServer, SubscriptionServer.subscription_id == Subscription.id)
        .options(selectinload(Subscription.user), selectinload(Subscription.devices))
        .where(Subscription.is_active.is_(True), Subscription.unexpired_at(current_time))
    )
    subscriptions = (await session.scalars(eligible.where(SubscriptionServer.server_id == server_id))).unique().all()
    authorized = [(subscription, None) for subscription in subscriptions]
    if server.node_role == "entry":
        from src.services.cascade_service import scoped_cascade_source

        scope = await scoped_cascade_source(session, server)
        if scope:
            source, _, tag = scope
            # Entitlement remains on the logical location. Never create a
            # direct binding on the entry for the inherited subscriber.
            owner_ids = {subscription.id for subscription in subscriptions}
            inherited = (await session.scalars(eligible.where(SubscriptionServer.server_id == source.id))).unique().all()
            authorized.extend((sub, tag) for sub in inherited if sub.id not in owner_ids and not sub.user.is_banned)

    lifetime_capable = _supports_lifetime(server)
    items: list[dict] = []
    conn_limits: dict[int, int] = {}
    for subscription, tag in authorized:
        email = f"user_{subscription.user_id}_sub_{subscription.id}"
        expire_ms = _expiry_ms(subscription.expires_at, lifetime_capable=lifetime_capable)
        common = {"kind": "client", "expire_ms": expire_ms}
        if tag is not None:
            common = {"kind": "scoped_client", "expire_ms": expire_ms, "inbound_tags": [tag]}
        items.append({**common, "uuid": subscription.client_uuid, "email": email})
        items.extend({**common, "uuid": d.uuid, "email": f"{email}_dev_{d.id}"}
                     for d in subscription.devices if d.is_active and not d.is_suspended)
        if subscription.user.conn_limit is not None:
            conn_limits[subscription.user_id] = max(
                0,
                int(subscription.user.conn_limit),
            )

    if server.node_role == "entry":
        from src.core.config import settings
        from src.services.cascade_service import (
            route_inbound_tag,
            shared_entry_alias_email,
            shared_entry_alias_uuid,
            shared_entry_routes,
            shared_public_source,
        )

        shared = await shared_entry_routes(session, server)
        if shared:
            permitted = set(await session.scalars(select(ServerAccessGrant.user_id).where(
                ServerAccessGrant.server_id == server.id,
            )))
            for route in shared:
                authorized_subs = {sub.id: sub for sub in subscriptions if sub.user_id in permitted
                                   and not sub.user.is_banned and sub.user.tg_id in settings.admin_ids
                                   and sub.user.tg_id in settings.preview_tg_ids}
                source = await shared_public_source(session, route)
                if source:
                    scoped = await session.scalars(eligible.where(SubscriptionServer.server_id == source.id))
                    authorized_subs.update((sub.id, sub) for sub in scoped.unique() if not sub.user.is_banned)
                for sub in authorized_subs.values():
                    if sub.user.conn_limit is not None:
                        conn_limits[sub.user_id] = max(0, int(sub.user.conn_limit))
                    email = f"user_{sub.user_id}_sub_{sub.id}"
                    identities = [(sub.client_uuid, email), *((d.uuid, f"{email}_dev_{d.id}")
                        for d in sub.devices if d.is_active and not d.is_suspended)]
                    tag = route_inbound_tag(route)
                    for client_uuid, principal in identities:
                        items.append({
                            "kind": "scoped_client", "inbound_tags": [tag],
                            "email": shared_entry_alias_email(route, principal),
                            "uuid": shared_entry_alias_uuid(route, client_uuid),
                            "expire_ms": _expiry_ms(sub.expires_at, lifetime_capable=lifetime_capable),
                        })

    items.extend(
        {
            "kind": "conn_limit",
            "user_id": user_id,
            "limit": limit,
        }
        for user_id, limit in conn_limits.items()
    )
    if _supports_cascade(server):
        # Local import avoids the services package's compatibility exports
        # importing NodeControlService back into this module during startup.
        from src.services.cascade_service import build_cascade_items

        items.extend(await build_cascade_items(session, server))
    if server.gemini_policy is not None:
        from src.services.gemini_policy import supported, validate_policy

        if supported(server):
            items.append({"kind": "gemini_policy", "policy": validate_policy(server.gemini_policy)})
    features = (server.control_capabilities or {}).get("features", [])
    if server.control_mode == "pull" and "gemini-admin-proxy-v1" in features:
        from src.core.config import settings
        from src.services.gemini_policy import DECODO_IP_CAPABILITY, DECODO_PORTS, decodo_port

        admin_users = set()
        if server.gemini_admin_proxy and len(settings.admin_ids) == 1:
            admin_users = {sub.user_id for sub in subscriptions if sub.user.tg_id in settings.admin_ids}
        emails = [
            item["email"]
            for item in items
            if item["kind"] == "client"
            and any(item["email"].startswith(f"user_{user_id}_sub_") for user_id in admin_users)
        ]
        item = {"kind": "gemini_admin_proxy", "users": sorted(emails)}
        port = decodo_port(server)
        if emails and DECODO_IP_CAPABILITY in features and port != DECODO_PORTS.start:
            item["port"] = port
        items.append(item)
    items.sort(key=_item_sort_key)
    return items


async def latest_snapshot(
    session: AsyncSession,
    server_id: int,
) -> NodeSnapshot | None:
    return (
        await session.execute(
            select(NodeSnapshot)
            .where(NodeSnapshot.server_id == server_id)
            .order_by(NodeSnapshot.generation.desc())
            .limit(1)
        )
    ).scalar_one_or_none()


async def prune_acknowledged_snapshots(
    session: AsyncSession,
    server_id: int,
    acknowledged_generation: int,
    *,
    keep_previous: int = 2,
) -> int:
    """Delete history older than the ACK retry window.

    Newer generations are deliberately untouched: a node may ACK generation N
    while N+1 is already published or downloading. Pages are deleted explicitly
    because SQLite deployments do not currently rely on FK cascade pragmas.
    """
    cutoff = int(acknowledged_generation) - max(0, int(keep_previous))
    if cutoff <= 1:
        return 0
    predicate = (
        NodeSnapshotPage.server_id == server_id,
        NodeSnapshotPage.generation < cutoff,
    )
    await session.execute(delete(NodeSnapshotPage).where(*predicate))
    result = await session.execute(
        delete(NodeSnapshot).where(
            NodeSnapshot.server_id == server_id,
            NodeSnapshot.generation < cutoff,
        )
    )
    return int(result.rowcount or 0)


async def publish_snapshot(
    session: AsyncSession,
    server_id: int,
    *,
    page_size: int,
) -> NodeSnapshot:
    if page_size < 1:
        raise ValueError("page_size must be positive")

    # SQLite ignores SELECT ... FOR UPDATE. A no-op UPDATE acquires its single
    # writer lock before generation/digest are read; PostgreSQL takes the row
    # lock as well. This serializes the bot and siteapi publisher processes.
    locked = await session.execute(
        update(Server)
        .where(Server.id == server_id)
        .values(desired_generation=Server.desired_generation)
        .returning(Server.id)
    )
    if locked.scalar_one_or_none() is None:
        raise LookupError(f"server {server_id} does not exist")

    server = (await session.execute(select(Server).where(Server.id == server_id).with_for_update())).scalar_one()
    items = await build_desired_items(session, server_id)
    schema_version = 2 if _supports_cascade(server) else 1
    digest = hashlib.sha256(canonical_json(items)).hexdigest()
    latest = await latest_snapshot(session, server_id)
    if latest is not None and latest.digest == digest and latest.schema_version == schema_version:
        return latest

    generation = (
        max(
            int(server.desired_generation or 0),
            int(latest.generation if latest is not None else 0),
        )
        + 1
    )
    pages = [items[offset : offset + page_size] for offset in range(0, len(items), page_size)]
    snapshot = NodeSnapshot(
        server_id=server_id,
        generation=generation,
        schema_version=schema_version,
        digest=digest,
        item_count=len(items),
        page_count=len(pages),
        page_size=page_size,
    )
    session.add(snapshot)
    await session.flush()
    for page_index, page_items in enumerate(pages):
        session.add(
            NodeSnapshotPage(
                server_id=server_id,
                generation=generation,
                page_index=page_index,
                schema_version=schema_version,
                page_digest=hashlib.sha256(canonical_json(page_items)).hexdigest(),
                items=page_items,
            )
        )
    server.desired_generation = generation
    await session.flush()
    return snapshot
