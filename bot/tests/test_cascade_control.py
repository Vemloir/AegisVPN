import json
import uuid
from datetime import UTC, datetime, timedelta
from urllib.parse import parse_qs, urlsplit

from sqlalchemy import update

from src.control.state import build_desired_items, publish_snapshot
from src.core.config import settings
from src.core.database import async_session_maker, engine
from src.models import (
    Base,
    CascadeRoute,
    CascadeRouteAck,
    CascadeRouteExit,
    NodeTelemetry,
    Server,
    ServerAccessGrant,
    Subscription,
    SubscriptionServer,
    User,
)
from src.services.cascade_service import (
    MULTI_ENTRY_CAPABILITY,
    SCOPED_CLIENT_CAPABILITY,
    SHARED_USER_CAPABILITY,
    advertisable_routes,
    current_route_digest,
    shared_entry_alias_uuid,
)
from src.services.node_control_service import NodeControlService
from src.services.subscription_service import SubscriptionService


def _server(name: str, host: str, role: str) -> Server:
    return Server(
        name=name,
        flag="X",
        host=host,
        port=443,
        public_key=f"pk-{name}",
        short_id=f"sid-{name}",
        agent_url="http://127.0.0.1:8444",
        agent_token="legacy",
        control_mode="pull",
        control_capabilities={"features": ["cascade-v2"]},
        node_role=role,
        is_active=True,
    )


async def _seed_route():
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.drop_all)
        await connection.run_sync(Base.metadata.create_all)
    async with async_session_maker() as session:
        entry = _server("entry", "203.0.113.10", "entry")
        exit_one = _server("exit-one", "198.51.100.11", "exit")
        exit_two = _server("exit-two", "198.51.100.12", "exit")
        unrelated = _server("unrelated", "198.51.100.13", "both")
        session.add_all([entry, exit_one, exit_two, unrelated])
        await session.flush()
        route = CascadeRoute(
            label="Russia → Germany | Frankfurt",
            entry_server_id=entry.id,
            enabled=True,
            revision=3,
            health_policy={"strategy": "leastPing", "probe_interval": "10s"},
            transport_policy={"network": "xhttp"},
        )
        session.add(route)
        await session.flush()
        session.add_all(
            [
                CascadeRouteExit(
                    route_id=route.id,
                    exit_server_id=exit_one.id,
                    position=0,
                    service_uuid=str(uuid.uuid4()),
                    server_name="www.cloudflare.com",
                    xhttp_path="/cascade-a",
                    enabled=True,
                ),
                CascadeRouteExit(
                    route_id=route.id,
                    exit_server_id=exit_two.id,
                    position=1,
                    service_uuid=str(uuid.uuid4()),
                    server_name="www.microsoft.com",
                    xhttp_path="/cascade-b",
                    enabled=True,
                ),
            ]
        )
        await session.commit()
        return entry.id, exit_one.id, exit_two.id, unrelated.id, route.id


async def test_v2_snapshots_are_node_scoped_and_v1_ignores_cascade():
    entry_id, exit_one_id, exit_two_id, unrelated_id, route_id = await _seed_route()
    async with async_session_maker() as session:
        entry_items = await build_desired_items(session, entry_id)
        exit_one_items = await build_desired_items(session, exit_one_id)
        exit_two_items = await build_desired_items(session, exit_two_id)
        unrelated_items = await build_desired_items(session, unrelated_id)

        assert [item["kind"] for item in entry_items] == ["cascade_route"]
        assert entry_items[0]["route_id"] == route_id
        assert len(entry_items[0]["exits"]) == 2
        assert [item["kind"] for item in exit_one_items] == ["cascade_service"]
        assert [item["kind"] for item in exit_two_items] == ["cascade_service"]
        assert exit_one_items[0]["uuid"] != exit_two_items[0]["uuid"]
        assert unrelated_items == []

        entry = await session.get(Server, entry_id)
        entry.control_capabilities = {"features": []}
        await session.flush()
        assert await build_desired_items(session, entry_id) == []
        snapshot = await publish_snapshot(session, entry_id, page_size=100)
        assert snapshot.schema_version == 1


async def test_fixed_transit_pins_the_socket_but_preserves_the_exit_identity():
    entry_id, exit_id, other_exit_id, transit_id, route_id = await _seed_route()
    async with async_session_maker() as session:
        entry = await session.get(Server, entry_id)
        exit_node = await session.get(Server, exit_id)
        transit = await session.get(Server, transit_id)
        route = await session.get(CascadeRoute, route_id)
        entry.control_capabilities = {"features": ["cascade-v2", MULTI_ENTRY_CAPABILITY]}
        transit.host = "8.8.8.8"
        (await session.get(CascadeRouteExit, (route_id, other_exit_id))).enabled = False
        route.transport_policy = {"inbound_tags": ["entry-de"]}
        await session.flush()
        before = (await build_desired_items(session, entry_id))[0]
        assert before["exits"][0]["host"] == exit_node.host

        route.transport_policy = {
            **route.transport_policy, "transit": {"server_id": transit_id, "host": transit.host, "port": 24443},
        }
        await session.flush()
        after = (await build_desired_items(session, entry_id))[0]
        target = after["exits"][0]
        assert target == {**before["exits"][0], "host": transit.host, "port": 24443}
        assert after["config_digest"] != before["config_digest"]
        service, = await build_desired_items(session, exit_id)
        assert service["uuid"] == target["uuid"] and service["config_digest"] == after["config_digest"]
        assert await build_desired_items(session, transit_id) == []
        for node_id in (entry_id, exit_id):
            session.add(CascadeRouteAck(route_id=route_id, server_id=node_id, revision=route.revision,
                                        generation=7, config_digest=after["config_digest"]))
        await session.flush()
        assert await advertisable_routes(session, {entry_id}) == [route]
        transit.host = "8.8.4.4"
        await session.flush()
        assert await build_desired_items(session, entry_id) == []
        assert await advertisable_routes(session, {entry_id}) == []


async def test_scoped_cascade_replaces_only_the_synced_logical_location(monkeypatch):
    entry_id, exit_id, other_exit, source_id, route_id = await _seed_route()
    now = datetime.now(UTC).replace(tzinfo=None)
    async with async_session_maker() as s:
        entry = await s.get(Server, entry_id)
        source = await s.get(Server, source_id)
        entry.preview_only = True
        entry.access_mode = "restricted"
        entry.control_capabilities = {"features": ["cascade-v2", MULTI_ENTRY_CAPABILITY, SCOPED_CLIENT_CAPABILITY]}
        entry.control_last_seen_at = now
        route = await s.get(CascadeRoute, route_id)
        (await s.get(CascadeRouteExit, (route_id, other_exit))).enabled = False
        route.transport_policy = {
            "inbound_tags": ["vless-in-notes"], "public_hostname": "notes.example.net",
            "subscriber_source_server_id": source_id, "publish_to_location": True,
        }
        user = User(tg_id=431, conn_limit=2)
        s.add(user)
        await s.flush()
        sub = Subscription(user_id=user.id, sub_token="scoped-public", client_uuid=str(uuid.uuid4()), plan_days=30,
                           expires_at=now + timedelta(days=3), is_active=True)
        s.add(sub)
        await s.flush()
        s.add(SubscriptionServer(subscription_id=sub.id, server_id=source_id, is_synced=True))
        for node, profile, sni in ((entry, "cascade", "notes.example.net"), (source, "safe", "old.example.net")):
            template = {"profile": profile, "host": node.host, "port": 443, "query": [
                ["type", "xhttp"], ["security", "reality"], ["sni", sni], ["path", "/notes"],
                ["pbk", node.public_key], ["sid", node.short_id],
            ]}
            if profile == "cascade":
                template["inbound_tag"] = "vless-in-notes"
            s.add(NodeTelemetry(server_id=node.id, sequence=1, payload={"subscription_templates": [template]}))
        await s.flush()
        expected = await build_desired_items(s, entry_id)
        client, = [item for item in expected if item["kind"] == "scoped_client"]
        assert client["uuid"] == sub.client_uuid and client["inbound_tags"] == ["vless-in-notes"]
        assert not [item for item in expected if item["kind"] == "client"]
        assert {"kind": "conn_limit", "user_id": user.id, "limit": 2} in expected
        direct, = await SubscriptionService._collect_links(s, sub.sub_token)
        assert urlsplit(direct[1]).hostname == source.host
        snapshot = await publish_snapshot(s, entry_id, page_size=30)
        entry.applied_generation, entry.applied_digest = snapshot.generation, snapshot.digest
        for id_ in (entry_id, exit_id):
            s.add(CascadeRouteAck(route_id=route_id, server_id=id_, revision=route.revision,
                                  config_digest=await current_route_digest(s, route_id), generation=snapshot.generation))
        await s.flush()
        switched, = await SubscriptionService._collect_links(s, sub.sub_token)
        new = urlsplit(switched[1])
        assert switched[0].id == source_id and new.hostname == "notes.example.net"
        assert new.username == sub.client_uuid and new.fragment == urlsplit(direct[1]).fragment
        assert parse_qs(new.query)["pbk"] == [entry.public_key]
        # Even the Preview owner with a binding on the physical entry gets
        # only the logical Stockholm profile, not a duplicate Notes profile.
        monkeypatch.setattr(settings, "preview_tg_ids", [user.tg_id])
        savepoint = await s.begin_nested()
        s.add(SubscriptionServer(subscription_id=sub.id, server_id=entry_id, is_synced=True))
        await s.flush()
        assert await SubscriptionService._collect_links(s, sub.sub_token) == [switched]
        await savepoint.rollback()
        assert await SubscriptionService._collect_links(s, sub.sub_token, device_uuid="unacknowledged-device") != [switched]
        user.is_banned = True
        await s.flush()
        await NodeControlService.publish_for_servers(s, {source_id})
        assert entry.desired_generation == snapshot.generation + 1
        assert not [item for item in await build_desired_items(s, entry_id) if item["kind"] == "scoped_client"]


async def test_route_is_not_advertisable_until_entry_and_every_exit_ack_revision():
    entry_id, exit_one_id, exit_two_id, _, route_id = await _seed_route()
    async with async_session_maker() as session:
        assert await advertisable_routes(session, {entry_id}) == []
        for server_id in (entry_id, exit_one_id):
            session.add(
                CascadeRouteAck(
                    route_id=route_id,
                    server_id=server_id,
                    revision=3,
                    generation=7,
                    config_digest=await current_route_digest(session, route_id),
                )
            )
        await session.commit()
        assert await advertisable_routes(session, {entry_id}) == []

        session.add(
            CascadeRouteAck(
                route_id=route_id,
                server_id=exit_two_id,
                revision=3,
                generation=8,
                config_digest=await current_route_digest(session, route_id),
            )
        )
        await session.commit()
        routes = await advertisable_routes(session, {entry_id})
        assert [route.label for route in routes] == ["Russia → Germany | Frankfurt"]

        route_exit = await session.get(
            CascadeRouteExit,
            {"route_id": route_id, "exit_server_id": exit_two_id},
        )
        route_exit.xhttp_path = "/rotated-without-ack"
        await session.commit()
        assert await advertisable_routes(session, {entry_id}) == []


def test_additional_shared_exit_needs_advertised_capability_and_single_primary():
    from src.services.cascade_service import MULTI_ALIAS_CAPABILITY, valid_shared_entry

    entry = _server("entry", "203.0.113.1", "entry")
    entry.id, entry.preview_only, entry.access_mode = 35, True, "restricted"
    features = [MULTI_ENTRY_CAPABILITY, SHARED_USER_CAPABILITY]
    entry.control_capabilities = {"features": features}
    host, old, shared = "notes.example.net", "vless-in-notes", "vless-in-shared"

    def route(rid, tag, **policy):
        return CascadeRoute(id=rid, entry_server_id=35, enabled=True, transport_policy={
            "inbound_tags": [tag], "public_hostname": host, **policy,
        })

    stockholm = route(6, old)
    ny = route(8, shared, shared_entry_source_tag=old)
    es = route(9, shared, shared_entry_source_tag=old, additional_shared_exit=True)
    routes = [stockholm, ny, es]
    assert valid_shared_entry(ny, entry, routes) and not valid_shared_entry(es, entry, routes)
    entry.control_capabilities = {"features": [*features, MULTI_ALIAS_CAPABILITY]}
    assert valid_shared_entry(ny, entry, routes) and valid_shared_entry(es, entry, routes)
    assert not valid_shared_entry(es, entry, [stockholm, es])
    assert not valid_shared_entry(es, entry, [*routes, route(10, shared, shared_entry_source_tag=old)])


async def test_shared_entry_alias_is_owner_bound_and_never_replaces_stockholm(monkeypatch):
    entry_id, se_exit, us_exit, _, route_id = await _seed_route()
    monkeypatch.setattr(settings, "admin_ids", [101])
    monkeypatch.setattr(settings, "preview_tg_ids", [101, 102])
    now = datetime.now(UTC).replace(tzinfo=None)
    hostname = "notes.example.net"
    source, prepared = "vless-in-notes", "vless-in-notes-shared"
    async with async_session_maker() as s:
        entry = await s.get(Server, entry_id)
        entry.preview_only = True
        entry.access_mode = "restricted"
        entry.control_last_seen_at = now
        entry.control_capabilities = {"features": ["cascade-v2", MULTI_ENTRY_CAPABILITY, SHARED_USER_CAPABILITY]}
        stock = await s.get(CascadeRoute, route_id)
        stock.label = "Stockholm"
        stock.transport_policy = {"inbound_tags": [source], "public_hostname": hostname}
        (await s.get(CascadeRouteExit, (route_id, us_exit))).enabled = False
        ny = CascadeRoute(label="New York | Preview", entry_server_id=entry_id, enabled=True, revision=1,
                          transport_policy={"inbound_tags": [prepared], "public_hostname": hostname,
                                            "shared_entry_source_tag": source})
        users = [User(tg_id=101), User(tg_id=102)]
        s.add_all([*users, ny])
        await s.flush()
        s.add(CascadeRouteExit(route_id=ny.id, exit_server_id=us_exit, position=0, service_uuid=str(uuid.uuid4()),
                               server_name="us.notes.example.net", enabled=True))
        subs = []
        for u in users:
            sub = Subscription(user_id=u.id, sub_token=f"shared-preview-{u.tg_id}", client_uuid=str(uuid.uuid4()),
                               plan_days=30, expires_at=now + timedelta(days=30), is_active=True)
            subs.append(sub)
            s.add(sub)
            await s.flush()
            s.add(ServerAccessGrant(server_id=entry_id, user_id=u.id))
            s.add(SubscriptionServer(subscription_id=sub.id, server_id=entry_id, is_synced=True))
        templates = [{"profile": "cascade", "inbound_tag": tag, "host": entry.host, "port": 443, "query": [
            ["type", "xhttp"], ["security", "reality"], ["sni", hostname], ["path", "/notes"],
            ["pbk", entry.public_key], ["sid", entry.short_id],
        ]} for tag in (source, prepared)]
        s.add(NodeTelemetry(server_id=entry_id, sequence=1, payload={"subscription_templates": templates}))
        await s.flush()
        owner, other = subs
        alias = shared_entry_alias_uuid(ny, owner.client_uuid)
        assert alias not in {owner.client_uuid, other.client_uuid, shared_entry_alias_uuid(ny, other.client_uuid)}
        desired = await build_desired_items(s, entry_id)
        scoped, = [item for item in desired if item["kind"] == "scoped_client"]
        ny_item, = [item for item in desired if item["kind"] == "cascade_route" and item["route_id"] == ny.id]
        assert ny_item["exits"][0]["host"] == ny_item["exits"][0]["server_name"] == "us.notes.example.net"
        assert scoped["uuid"] == alias and scoped["inbound_tags"] == [prepared]
        assert scoped["email"] == f"route_{ny.id}_user_{owner.user_id}_sub_{owner.id}"
        assert {item["uuid"] for item in desired if item["kind"] == "client"} == {owner.client_uuid, other.client_uuid}
        snap = await publish_snapshot(s, entry_id, page_size=50)
        entry.applied_generation, entry.applied_digest = snap.generation, snap.digest

        async def ack(route, exit_id):
            for nid in (entry_id, exit_id):
                s.add(CascadeRouteAck(route_id=route.id, server_id=nid, revision=route.revision,
                                      generation=snap.generation, config_digest=await current_route_digest(s, route.id)))
            await s.flush()

        await ack(stock, se_exit)
        baseline, = await SubscriptionService._collect_links(s, owner.sub_token)
        assert urlsplit(baseline[1]).username == owner.client_uuid
        await ack(ny, us_exit)
        pairs = await SubscriptionService._collect_links(s, owner.sub_token)
        assert len(pairs) == 2 and pairs[0] == baseline
        new = urlsplit(pairs[1][1])
        assert new.hostname == hostname and new.port == 443 and new.username == alias
        assert parse_qs(new.query)["sni"] == [hostname]
        only_stock, = await SubscriptionService._collect_links(s, other.sub_token)
        assert urlsplit(only_stock[1]).username == other.client_uuid
        # Inherit NY access from an existing public location, not from a
        # blanket grant to the shared entry. Staging must retain the owner's
        # Preview and the logical source's original primary until publication.
        source_node = await s.get(Server, us_exit)
        s.add(SubscriptionServer(subscription_id=other.id, server_id=us_exit, is_synced=True))
        s.add(NodeTelemetry(server_id=us_exit, sequence=1, payload={"subscription_templates": [{
            "profile": "safe", "host": source_node.host, "port": 443, "query": [
                ["type", "xhttp"], ["sni", "old.test"], ["path", "/old"], ["security", "reality"],
            ],
        }]}))
        ny.transport_policy = {**ny.transport_policy, "subscriber_source_server_id": us_exit, "public_label": "USA | New York"}
        await s.flush()
        staged = await build_desired_items(s, entry_id)
        other_alias = shared_entry_alias_uuid(ny, other.client_uuid)
        assert [(i["kind"], i["inbound_tags"]) for i in staged if i.get("uuid") == other_alias] == [("scoped_client", [prepared])]
        next_snap = await publish_snapshot(s, entry_id, page_size=50)
        entry.applied_generation, entry.applied_digest = next_snap.generation, next_snap.digest
        await s.execute(update(CascadeRouteAck).where(CascadeRouteAck.route_id == ny.id).values(
            config_digest=await current_route_digest(s, ny.id), generation=next_snap.generation))
        staged_links = await SubscriptionService._collect_links(s, other.sub_token)
        assert any(n.id == us_exit and urlsplit(raw).hostname == source_node.host for n, raw in staged_links)
        ny.transport_policy = {**ny.transport_policy, "publish_to_location": True}
        await s.flush()
        switched = await SubscriptionService._collect_links(s, other.sub_token)
        logical, = [urlsplit(raw) for n, raw in switched if n.id == us_exit]
        assert logical.hostname == hostname and logical.username == other_alias and "New York" in logical.fragment
        assert [l for n, l in switched if n.id == entry_id] == [only_stock[1]]
        # A promoted additional exit appends a location, never replaces its
        # entitlement source, even when that source already publishes NY.
        from src.services.cascade_service import MULTI_ALIAS_CAPABILITY

        nested = await s.begin_nested()
        features = entry.control_capabilities["features"]
        entry.control_capabilities = {"features": [*features, MULTI_ALIAS_CAPABILITY]}
        es = _server("Spain | Madrid", "es.notes.example.net", "exit")
        es.hidden_from_subscription, es.access_mode, es.subscription_group = True, "restricted", "safe"
        madrid = CascadeRoute(entry_server_id=entry.id, label="Madrid Preview", enabled=True, revision=1,
                              transport_policy={**ny.transport_policy, "additional_shared_exit": True,
                                                "additional_location": True})
        s.add_all([es, madrid])
        await s.flush()
        s.add(CascadeRouteExit(route_id=madrid.id, exit_server_id=es.id, position=0, enabled=True,
                               server_name=es.host, service_uuid=str(uuid.uuid4())))
        await s.flush()
        snapshot = await publish_snapshot(s, entry.id, page_size=50)
        entry.applied_generation, entry.applied_digest = snapshot.generation, snapshot.digest
        assert await SubscriptionService._collect_links(s, other.sub_token) == sorted(switched, key=lambda p: p[0].preview_only)
        await ack(madrid, es.id)
        result = await SubscriptionService._collect_links(s, other.sub_token)
        assert [p for p in result if p[0].id != es.id] == sorted(switched, key=lambda p: p[0].preview_only)
        assert [p[0].id for p in result] == [us_exit, es.id, entry_id]
        addr = urlsplit(result[1][1])
        assert addr.hostname == hostname and addr.username == shared_entry_alias_uuid(madrid, other.client_uuid)
        assert [i["kind"] for i in await build_desired_items(s, es.id)] == ["cascade_service"]
        def route_target(items):
            return next(i["exits"][0] for i in items if i.get("route_id") == madrid.id and i["kind"] == "cascade_route")

        direct = route_target(await build_desired_items(s, entry_id))
        digest = await current_route_digest(s, madrid.id)
        receipt = {"manifest_sha256": "1" * 64, "exit_id": es.id}
        madrid.transport_policy = {**madrid.transport_policy, "fixed_exit_paths_v1": receipt}
        await s.flush()
        assert await current_route_digest(s, madrid.id) != digest
        assert route_target(await build_desired_items(s, entry_id)) == {
            **direct, "host": "127.0.0.1", "port": 38000 + madrid.id,
        }
        assert madrid not in await advertisable_routes(s, {entry_id})  # old route ACKs insufficient
        madrid.transport_policy = {**madrid.transport_policy, "fixed_exit_paths_v1": {**receipt, "exit_id": us_exit}}
        await s.flush()
        assert not any(i.get("route_id") == madrid.id for i in await build_desired_items(s, entry_id))
        # Primary shared route (without additional_shared_exit) also supports fixed_exit_paths_v1.
        ny_direct = next(i["exits"][0] for i in await build_desired_items(s, entry_id) if i.get("route_id") == ny.id and i["kind"] == "cascade_route")
        ny.transport_policy = {**ny.transport_policy, "fixed_exit_paths_v1": {"manifest_sha256": "2" * 64, "exit_id": us_exit}}
        await s.flush()
        assert next(i["exits"][0] for i in await build_desired_items(s, entry_id) if i.get("route_id") == ny.id and i["kind"] == "cascade_route") == {
            **ny_direct, "host": "127.0.0.1", "port": 38000 + ny.id,
        }
        await nested.rollback()
        await s.refresh(entry)
        entry.applied_digest = "0" * 64
        assert not [n for n, _ in await SubscriptionService._collect_links(s, other.sub_token) if n.id == us_exit]
        assert await SubscriptionService._collect_links(s, owner.sub_token) == [baseline]
        await s.flush()
        entry.control_capabilities = {"features": ["cascade-v2", MULTI_ENTRY_CAPABILITY]}
        assert [r.id for r in await advertisable_routes(s, {entry_id})] == [stock.id]
        assert not [i for i in await build_desired_items(s, entry_id) if i["kind"] == "scoped_client"]


async def test_preview_entry_emits_two_distinct_routes_only_after_all_acks_and_templates(monkeypatch):
    entry_id, exit_one, exit_two, _, route_id = await _seed_route()
    monkeypatch.setattr(settings, "preview_tg_ids", [101])
    async with async_session_maker() as session:
        entry = await session.get(Server, entry_id)
        entry.control_capabilities = {"features": ["cascade-v2", MULTI_ENTRY_CAPABILITY]}
        entry.preview_only = True
        one = await session.get(CascadeRoute, route_id)
        one.label = "Germany via Sweden"
        one.transport_policy = {"inbound_tags": ["entry-de"]}
        two = CascadeRoute(label="USA via Sweden", entry_server_id=entry_id, enabled=True, revision=1,
                           transport_policy={"inbound_tags": ["entry-us"]})
        u = User(tg_id=101)
        session.add_all([two, u])
        await session.flush()
        sub = Subscription(user_id=u.id, sub_token="cascade-preview", client_uuid=str(uuid.uuid4()), plan_days=30,
                           expires_at=(datetime.now(UTC) + timedelta(days=30)).replace(tzinfo=None), is_active=True)
        session.add(sub)
        session.add(CascadeRouteExit(route_id=two.id, exit_server_id=exit_two, position=0,
                                     service_uuid=str(uuid.uuid4()), server_name="www.example.com", enabled=True))
        await session.flush()
        session.add(SubscriptionServer(subscription_id=sub.id, server_id=entry_id, is_synced=True))

        async def acknowledge(route, participants):
            digest = await current_route_digest(session, route.id)
            session.add_all(CascadeRouteAck(route_id=route.id, server_id=sid, revision=route.revision,
                                           generation=5, config_digest=digest) for sid in participants)
            await session.commit()

        def template(tag, name):
            return {"profile": "cascade", "inbound_tag": tag, "host": entry.host, "port": 443,
                    "query": [["type", "xhttp"], ["security", "reality"], ["sni", name], ["path", "/"+tag]]}

        await acknowledge(one, (entry_id, exit_one, exit_two))
        assert await advertisable_routes(session, {entry_id}) == []
        digest = await current_route_digest(session, two.id)
        two.transport_policy = {**two.transport_policy, "hold_preview": True}
        await session.flush()
        assert await advertisable_routes(session, {entry_id}) == [one]
        await acknowledge(two, (entry_id, exit_two))
        assert await current_route_digest(session, two.id) == digest
        assert await advertisable_routes(session, {entry_id}) == [one]
        two.transport_policy = {"inbound_tags": ["entry-us"]}
        await session.flush()
        assert len(await advertisable_routes(session, {entry_id})) == 2
        de = template("entry-de", "de.example.com")
        us = template("entry-us", "us.example.com")
        telemetry = NodeTelemetry(server_id=entry_id, sequence=1, payload={"subscription_templates": [de]})
        session.add(telemetry)
        await session.commit()
        assert await SubscriptionService._collect_links(session, sub.sub_token) == []
        telemetry.payload = {"subscription_templates": [de, template("entry-us", "de.example.com")]}
        await session.commit()
        assert await SubscriptionService._collect_links(session, sub.sub_token) == []
        telemetry.payload = {"subscription_templates": [de, us]}
        await session.commit()
        pairs = await SubscriptionService._collect_links(session, sub.sub_token)
        assert len(pairs) == 2
        for (_, raw), expected in zip(pairs, ("de.example.com", "us.example.com"), strict=True):
            parsed = urlsplit(raw)
            assert parsed.username == sub.client_uuid and parsed.hostname == entry.host and parsed.port == 443
            assert parse_qs(parsed.query)["sni"] == [expected]
        kind, data = await SubscriptionService.build_xray_json_subscription(session, sub.sub_token)
        assert kind == "json"
        assert [d["remarks"] for d in json.loads(data)] == [one.label, two.label]

        async def change_public_hostname(hostname):
            two.transport_policy = {**two.transport_policy, "public_hostname": hostname}
            await session.flush()
            digest = await current_route_digest(session, two.id)
            await session.execute(update(CascadeRouteAck).where(CascadeRouteAck.route_id == two.id).values(config_digest=digest))
            await session.commit()

        await change_public_hostname("US.EXAMPLE.COM")
        named = await SubscriptionService._collect_links(session, sub.sub_token)
        assert named[0][1] == pairs[0][1]
        assert urlsplit(named[1][1]) == urlsplit(pairs[1][1])._replace(netloc=f"{sub.client_uuid}@us.example.com:443")
        for invalid in ("other.example.com", "us.example.com:443", "us.example.com/", "8.8.8.8"):
            await change_public_hostname(invalid)
            assert await SubscriptionService._collect_links(session, sub.sub_token) == []
        await change_public_hostname("us.example.com")
        monkeypatch.setattr(settings, "preview_tg_ids", [])
        assert await SubscriptionService._collect_links(session, sub.sub_token) == []
