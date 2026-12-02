"""Run inside aegis-bot; invoked over SSH stdin by onboard_location.py."""

import asyncio
import json
import sys
from datetime import UTC, datetime, timedelta
from urllib.parse import parse_qsl, urlsplit

from sqlalchemy import select, update

from src.control.state import build_desired_items, latest_snapshot, publish_snapshot
from src.core.config import settings
from src.core.database import async_session_maker
from src.models import NodeSnapshotPage, Server, ServerAccessGrant, Subscription, SubscriptionServer, User
from src.services.node_control_service import NodeControlService
from src.services.subscription_service import SubscriptionService


async def owner_preview(phase: str, node_id: int, host: str, sni: str, subscription_id: int) -> dict:
    if phase not in {"enroll", "publish"}:
        raise ValueError("invalid phase")
    now = datetime.now(UTC).replace(tzinfo=None)
    async with async_session_maker() as session:
        await session.execute(
            update(Server).where(Server.id == node_id).values(desired_generation=Server.desired_generation)
        )
        node = await session.get(Server, node_id)
        if (
            node is None
            or node.host != host
            or node.port != 443
            or node.tcp_port not in (None, 0)
            or not node.is_active
            or node.access_mode != "restricted"
            or node.control_mode != "pull"
            or node.node_role not in {"both", "exit"}
            or node.subscription_group != "safe"
            or not node.hidden_from_subscription
            and not node.preview_only
        ):
            raise ValueError("node is not a restricted direct XHTTP location")
        snapshot = await latest_snapshot(session, node_id)
        if (
            snapshot is None
            or not 0 < node.applied_generation == node.desired_generation == snapshot.generation
            or node.applied_digest != snapshot.digest
            or node.control_last_error
            or not node.control_last_seen_at
            or now - node.control_last_seen_at > timedelta(seconds=90)
        ):
            raise ValueError("exact current ACK required")
        if len(settings.admin_ids) != 1 or settings.admin_ids[0] not in settings.preview_tg_ids:
            raise ValueError("one configured owner in Preview is required")
        owner = (
            await session.scalars(
                select(User).where(
                    User.tg_id == settings.admin_ids[0],
                    User.is_banned.is_(False),
                )
            )
        ).one()
        eligible = select(Subscription).where(
            Subscription.user_id == owner.id,
            Subscription.is_active.is_(True),
            Subscription.unexpired_at(now),
        )
        if subscription_id:
            eligible = eligible.where(Subscription.id == subscription_id)
        sub = (await session.scalars(eligible)).one()
        grant_ids = list(
            await session.scalars(select(ServerAccessGrant.user_id).where(ServerAccessGrant.server_id == node_id))
        )
        bindings = list(
            await session.scalars(select(SubscriptionServer).where(SubscriptionServer.server_id == node_id))
        )
        owner_binding = grant_ids == [owner.id] and [x.subscription_id for x in bindings] == [sub.id]
        if grant_ids or bindings:
            if not owner_binding or not node.preview_only:
                raise ValueError("unexpected grants or subscription bindings")
        raw = await NodeControlService.build_subscription_uri(session, node, sub.client_uuid, profile="safe")
        if not raw:
            raise ValueError("missing safe template")
        u = urlsplit(raw)
        q = dict(parse_qsl(u.query))
        if u.hostname != host or u.port != 443 or q.get("type") != "xhttp" or q.get("security") != "reality":
            raise ValueError("template is not matching XHTTP/443")
        if q.get("sni") != sni or q.get("pbk") != node.public_key or q.get("sid") != node.short_id or not q.get("path"):
            raise ValueError("template does not match node identity")
        if phase == "enroll":
            if owner_binding:
                return {"status": "already-enrolled", "node_id": node_id}
            if not node.hidden_from_subscription:
                raise ValueError("first enrollment requires a hidden node")
            node.preview_only = True
            session.add(ServerAccessGrant(server_id=node_id, user_id=owner.id))
            session.add(SubscriptionServer(server_id=node_id, subscription_id=sub.id, is_synced=False))
            await session.flush()
            email = f"user_{owner.id}_sub_{sub.id}"
            items = await build_desired_items(session, node_id, now=now)
            clients = [item for item in items if item["kind"] == "client"]
            if not clients or not all(x["email"] == email or x["email"].startswith(email + "_dev_") for x in clients):
                raise ValueError("new snapshot is not restricted to the requested owner")
            await publish_snapshot(session, node_id, page_size=settings.node_control_page_size)
            await session.commit()
            return {"status": "enrolled-hidden", "node_id": node_id}

        if not owner_binding or not bindings[0].is_synced:
            raise ValueError("owner binding must be acknowledged")
        pages = await session.scalars(
            select(NodeSnapshotPage.items).where(
                NodeSnapshotPage.server_id == node_id,
                NodeSnapshotPage.generation == snapshot.generation,
            )
        )
        if not any(
            item.get("kind") == "client" and item.get("uuid") == sub.client_uuid for page in pages for item in page
        ):
            raise ValueError("owner UUID is missing from the acknowledged snapshot")

        async def render():
            kind, raw_json = await SubscriptionService.build_xray_json_subscription(session, sub.sub_token)
            if kind != "json":
                raise ValueError("expected a normal JSON subscription")
            raw_links = await SubscriptionService._collect_links(session, sub.sub_token)
            return json.loads(raw_json) if raw_json else [], [(server.id, link) for server, link in raw_links]

        # Also handle re-running an already successful Preview without a deploy.
        # The temporary hide below is transactional and never committed.
        node.hidden_from_subscription = True
        await session.flush()
        prior, prior_links = await render()
        node.hidden_from_subscription = False
        await session.flush()
        final, final_links = await render()
        hits = [link for node_key, link in final_links if node_key == node_id]
        if len(hits) != 1 or [(k, link) for k, link in final_links if k != node_id] != prior_links:
            raise ValueError("unexpected change to other subscription links")
        found = urlsplit(hits[0])
        if found.hostname != host or found.port != 443 or found.username != sub.client_uuid:
            raise ValueError("published hostname or subscription identity differs")
        if dict(parse_qsl(found.query)).get("sni") != sni:
            raise ValueError("published SNI differs")
        added = [row for row in final if row not in prior]
        if len(added) != 1 or [row for row in final if row not in added] != prior:
            raise ValueError("CDN, Auto-select or unrelated JSON changed")
        saved = settings.preview_tg_ids
        settings.preview_tg_ids = []
        try:
            if any(
                server.id == node_id for server, _ in await SubscriptionService._collect_links(session, sub.sub_token)
            ):
                raise ValueError("node is visible without Preview permission")
        finally:
            settings.preview_tg_ids = saved
        await session.commit()
        return {"status": "owner-preview", "node_id": node_id}


if __name__ == "__main__":
    phase, node_id, host, sni, subscription_id = sys.argv[1:]
    print(json.dumps(asyncio.run(owner_preview(phase, int(node_id), host, sni, int(subscription_id)))))
