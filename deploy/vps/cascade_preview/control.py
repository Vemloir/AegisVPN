import asyncio, json, sys, uuid
from datetime import UTC, datetime, timedelta
from urllib.parse import urlsplit, parse_qsl, unquote
from sqlalchemy import select, update
from src.control.state import build_desired_items, latest_snapshot, publish_snapshot
from src.core.config import settings
from src.core.database import async_session_maker
from src.models import (
    CascadeRoute,
    CascadeRouteAck,
    CascadeRouteExit,
    Device,
    NodeTelemetry,
    Server,
    ServerAccessGrant,
    Subscription,
    SubscriptionServer,
    User,
)
from src.services.cascade_service import (
    MULTI_ALIAS_CAPABILITY,
    advertisable_routes,
    current_route_digest,
    shared_entry_alias_uuid,
)
from src.services.subscription_service import SubscriptionService as S

p = json.loads(sys.argv[2])
E, X, R = p["entry_id"], p["exit_id"], p["route_id"]
tag = p["tag"]
site = p["entry_name"]
host = p["hostname"]
flag = "".join(chr(0x1F1E6 + ord(c) - 65) for c in p["country"])
label = f"{flag} {p['name']} | Preview"
policy = {
    "network": "xhttp",
    "inbound_tags": [tag],
    "public_hostname": site,
    "shared_entry_source_tag": p["original_tag"],
    "additional_shared_exit": True,
    "hold_preview": True,
    "fixed_exit_paths_v1": {"manifest_sha256": p["digest"], "exit_id": X},
}
visible = {k: v for k, v in policy.items() if k != "hold_preview"}


async def exact(db, node, now):
    s = await latest_snapshot(db, node.id)
    assert (
        s
        and node.desired_generation == node.applied_generation == s.generation
        and node.applied_digest == s.digest
        and not node.control_last_error
    )
    assert node.control_last_seen_at and (now - node.control_last_seen_at) < timedelta(
        seconds=120
    )


async def main(phase):
    now = datetime.now(UTC).replace(tzinfo=None)
    async with async_session_maker() as db:
        await db.execute(
            update(Server)
            .where(Server.id == E)
            .values(desired_generation=Server.desired_generation)
        )
        en, ex = await db.get(Server, E), await db.get(Server, X)
        assert (
            en.node_role == "entry"
            and en.preview_only
            and en.access_mode == "restricted"
            and en.is_active
        )
        assert (
            ex.host == host
            and ex.name == p["name"]
            and ex.country_code == p["country"]
            and ex.agent_url == f"http://{p['exit_ip']}:8444"
            and ex.hidden_from_subscription
            and ex.is_active
            and ex.access_mode == "restricted"
            and ex.control_mode == "pull"
            and ex.port == 443
        )
        assert (
            en.control_mode == "pull"
            and MULTI_ALIAS_CAPABILITY in en.control_capabilities["features"]
        )
        assert (
            en.host == p["entry_ip"]
            and en.control_mode == "pull"
            and ex.hidden_from_subscription
            and not ex.preview_only
        )
        routes = list(
            await db.scalars(
                select(CascadeRoute)
                .where(CascadeRoute.entry_server_id == E)
                .order_by(CascadeRoute.id)
            )
        )
        matched = [r for r in routes if r.label == label]
        assert len(matched) <= 1
        r = matched[0] if matched else None
        assert (await db.get(CascadeRoute, R)) is r
        if r:
            assert (
                r.id == R
                and r.revision == 1
                and r.transport_policy in (policy, visible)
            )
            (saved,) = (
                await db.scalars(
                    select(CascadeRouteExit).where(CascadeRouteExit.route_id == R)
                )
            ).all()
            assert (
                saved.exit_server_id == X
                and saved.server_name == host
                and saved.position == 0
                and saved.enabled
            )
        if phase == "status":
            if r and r.enabled and r.transport_policy == visible:
                for n in (en, ex):
                    await exact(db, n, now)
                assert r in await advertisable_routes(db, {E})
                assert not (
                    await db.scalars(
                        select(SubscriptionServer).where(
                            SubscriptionServer.server_id == X
                        )
                    )
                ).all()
                print("published")
            else:
                print("held" if r and r.enabled else "unpublished")
            return
        assert not r or r.transport_policy == policy
        if phase == "guard":
            return
        if phase == "acks":
            assert r and r.enabled
            dg = await current_route_digest(db, R)
            rows = await db.scalars(
                select(CascadeRouteAck).where(CascadeRouteAck.route_id == R)
            )
            ack = {
                a.server_id: a.generation
                for a in rows
                if a.revision == r.revision and a.config_digest == dg
            }
            for n in (en, ex):
                snap = await latest_snapshot(db, n.id)
                if (
                    not snap
                    or ack.get(n.id) != snap.generation
                    or n.desired_generation != snap.generation
                    or n.applied_generation != snap.generation
                    or n.applied_digest != snap.digest
                    or n.control_last_error
                    or not n.control_last_seen_at
                    or (now - n.control_last_seen_at) >= timedelta(seconds=120)
                ):
                    print("waiting")
                    return
            print("ready")
            return
        if phase == "undo":
            if not r or not r.enabled:
                return
            r.enabled = False
            await db.flush()
            for nid in (E, X):
                await publish_snapshot(
                    db, nid, page_size=settings.node_control_page_size
                )
            await db.commit()
            print("Held Preview route disabled, previous routes untouched.")
            return
        for n in (en, ex):
            await exact(db, n, now)
        (owner_id,) = (
            await db.scalars(
                select(ServerAccessGrant.user_id).where(
                    ServerAccessGrant.server_id == E
                )
            )
        ).all()
        owner = await db.get(User, owner_id)
        assert (
            settings.admin_ids == [owner.tg_id]
            and owner.tg_id in settings.preview_tg_ids
            and not owner.is_banned
        )
        sub = (
            await db.scalars(
                select(Subscription)
                .join(SubscriptionServer)
                .where(
                    SubscriptionServer.server_id == E,
                    SubscriptionServer.is_synced.is_(True),
                    Subscription.is_active.is_(True),
                    Subscription.unexpired_at(now),
                )
            )
        ).one()
        assert sub.user_id == owner_id
        assert not (
            await db.scalars(
                select(SubscriptionServer).where(SubscriptionServer.server_id == X)
            )
        ).all()
        assert R not in [z.id for z in await advertisable_routes(db, {E})]
        devs = list(
            await db.scalars(
                select(Device.uuid)
                .where(
                    Device.subscription_id == sub.id,
                    Device.is_active.is_(True),
                    Device.is_suspended.is_(False),
                )
                .order_by(Device.id)
            )
        )
        if phase == "stage":
            assert not r or not r.enabled
            assert ex.flag in ("", flag)
            ex.flag = flag
            await db.flush()
            old = {nid: await build_desired_items(db, nid, now=now) for nid in (E, X)}
            tel = await db.get(NodeTelemetry, X)
            (tpl,) = [
                v
                for v in tel.payload["subscription_templates"]
                if v["profile"] == "safe"
            ]
            q = dict(tpl["query"])
            assert (
                tpl["port"] == 443
                and q["sni"] == host
                and q["path"].startswith("/")
                and q["type"] == "xhttp"
                and q["pbk"] == ex.public_key
            )
            if not r:
                r = CascadeRoute(
                    id=R,
                    entry_server_id=E,
                    label=label,
                    enabled=True,
                    revision=1,
                    health_policy={},
                    transport_policy=policy,
                )
                db.add(r)
                await db.flush()
                db.add(
                    CascadeRouteExit(
                        route_id=r.id,
                        exit_server_id=X,
                        position=0,
                        server_name=host,
                        xhttp_path=q["path"],
                        service_uuid=str(uuid.uuid4()),
                        enabled=True,
                    )
                )
            else:
                saved = await db.get(CascadeRouteExit, (r.id, X))
                assert (
                    saved.enabled
                    and saved.server_name == host
                    and saved.position == 0
                    and saved.xhttp_path == q["path"]
                )
                r.enabled = True
            await db.flush()
            exp = {shared_entry_alias_uuid(r, z) for z in (sub.client_uuid, *devs)}
            for nid in (E, X):
                items = await build_desired_items(db, nid, now=now)
                added = [
                    i
                    for i in items
                    if i.get("route_id") == r.id or i.get("uuid") in exp
                ]
                assert [i for i in items if i not in added] == old[nid]
                if nid == E:
                    aliases = [i for i in added if i.get("kind") == "scoped_client"]
                    assert (
                        {i["uuid"] for i in aliases} == exp
                        and all(i["inbound_tags"] == [tag] for i in aliases)
                        and len(added) == len(exp) + 1
                    )
                    (fixed,) = [i for i in added if i.get("kind") == "cascade_route"]
                    (target,) = fixed["exits"]
                    assert fixed["inbound_tags"] == [tag] and (
                        target["host"],
                        target["port"],
                        target["server_name"],
                    ) == ("127.0.0.1", 38000 + R, host)
                else:
                    assert len(added) == 1 and added[0]["kind"] == "cascade_service"
                snap = await publish_snapshot(
                    db, nid, page_size=settings.node_control_page_size
                )
                if nid == E:
                    stage = {
                        "generation": snap.generation,
                        "rid": r.id,
                        "route": fixed,
                        "users": [
                            {"email": i["email"], "id": i["uuid"]} for i in aliases
                        ],
                        "items": items,
                    }
            await db.commit()
            print(json.dumps(stage, separators=(",", ":")))
            return
        assert phase == "publish" and r and r.enabled
        digest = await current_route_digest(db, r.id)
        acks = list(
            await db.scalars(
                select(CascadeRouteAck).where(CascadeRouteAck.route_id == r.id)
            )
        )
        assert {
            a.server_id: a.generation
            for a in acks
            if a.revision == r.revision and a.config_digest == digest
        } == {E: en.applied_generation, X: ex.applied_generation}

        async def render(s, dev):
            k, b = await S.build_xray_json_subscription(
                db, s.sub_token, device_uuid=dev
            )
            assert k == "json"
            return json.loads(b), [
                (n.id, l)
                for n, l in await S._collect_links(db, s.sub_token, device_uuid=dev)
            ]

        samples = [(sub, d) for d in (None, *devs)]
        others = list(
            await db.scalars(
                select(Subscription)
                .join(User)
                .where(
                    User.is_banned.is_(False),
                    Subscription.is_active.is_(True),
                    Subscription.unexpired_at(now),
                    Subscription.user_id != owner_id,
                )
            )
        )
        samples.extend((s, None) for s in others)
        before = [await render(s, d) for s, d in samples]
        r.transport_policy = {k: v for k, v in policy.items() if k != "hold_preview"}
        await db.flush()
        assert await current_route_digest(db, r.id) == digest
        for (s, d), (profiles, links) in zip(samples, before, strict=True):
            after, current = await render(s, d)
            if s.id != sub.id:
                assert (after, current) == (profiles, links)
                continue
            (new,) = [row for row in after if row["remarks"] == label]
            assert [row for row in after if row is not new] == profiles
            (uri,) = [
                u
                for n, u in current
                if n == E and unquote(urlsplit(u).fragment) == label
            ]
            assert [(n, u) for n, u in current if u != uri] == links
            parts = urlsplit(uri)
            alias = shared_entry_alias_uuid(r, d or sub.client_uuid)
            assert (parts.username, parts.hostname, parts.port) == (
                alias,
                site,
                443,
            ) and dict(parse_qsl(parts.query))["sni"] == site
        await db.commit()
        print(
            f"{label} published in owner Preview only; {len(devs) + 1} owner and {len(others)} other renders checked."
        )


asyncio.run(main(sys.argv[1]))
