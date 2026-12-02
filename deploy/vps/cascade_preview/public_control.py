import asyncio, copy, json, sys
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
    Server,
    ServerAccessGrant,
    Subscription,
    SubscriptionServer,
    User,
)
from src.services.cascade_service import (
    advertisable_routes,
    current_route_digest,
    shared_entry_alias_uuid,
    shared_public_source,
)
from src.services.subscription_service import SubscriptionService as S

P = json.loads(sys.argv[2])
ENTRY, EXIT, SOURCE, RID = (P[k] for k in ("entry", "exit", "source", "route"))
assert len({ENTRY, EXIT, SOURCE}) == 3
INLET = "vless-in-notes-shared"
ORIG = "vless-in-notes"
HOST = P["entry_name"]
NAME = P["name"]
PREVIEW = P["flag"] + " " + NAME + " | Preview"
BASE = {
    "network": "xhttp",
    "inbound_tags": [INLET],
    "shared_entry_source_tag": ORIG,
    "public_hostname": HOST,
    "additional_shared_exit": True,
    "fixed_exit_paths_v1": {"exit_id": EXIT, "manifest_sha256": P["digest"]},
}
ADDITION = "after_route" in P
STAGE = {
    **BASE,
    "subscriber_source_server_id": SOURCE,
    **({"additional_location": True} if ADDITION else {"public_label": NAME}),
}
PUBLIC = {**STAGE, "publish_to_location": True}


def same_route_items(prior, after, nid):
    def unrelated(seq):
        return [
            i
            for i in seq
            if i.get("route_id") != RID
            and not (i.get("inbound_tags") == [INLET] and i["kind"] == "scoped_client")
            and i["kind"] != "conn_limit"
        ]

    assert unrelated(prior) == unrelated(after)
    for x in prior:
        if x.get("route_id") == RID:
            (dest,) = [i for i in after if i.get("route_id") == RID]
            assert {k: v for k, v in dest.items() if k != "config_digest"} == {
                k: v for k, v in x.items() if k != "config_digest"
            }
        elif nid == EXIT:
            assert x in after


async def exact(s, n):
    snap = await latest_snapshot(s, n.id)
    assert (
        snap
        and n.applied_generation == n.desired_generation == snap.generation
        and n.applied_digest == snap.digest
    )
    assert (
        not n.control_last_error
        and n.control_last_seen_at
        and datetime.now(UTC).replace(tzinfo=None) - n.control_last_seen_at
        < timedelta(seconds=145)
    )
    return snap


def validate_addition(prev, prior, after, links, alias, name, anchor, entry):
    def caption(uri):
        return unquote(urlsplit(uri).fragment)

    old = [u for u in prior if caption(u) != PREVIEW]
    names = list(map(caption, links))
    assert PREVIEW not in names and name not in list(map(caption, old))
    assert (
        names.count(name) == names.count(anchor) == 1
        and names.index(name) == names.index(anchor) + 1
    )
    assert (
        names[-1].endswith("USA | New York")
        and [u for u in links if caption(u) != name] == old
    )
    assert [p["remarks"] for p in after[1:]] == names and after[0]["remarks"].endswith(
        "Автовыбор"
    )
    uri = urlsplit(links[names.index(name)])
    q = dict(parse_qsl(uri.query))
    assert (
        uri.scheme,
        uri.hostname,
        uri.port,
        uri.username,
        q["sni"],
        q["type"],
        q["security"],
        q["pbk"],
        q["sid"],
    ) == (
        "vless",
        HOST,
        443,
        alias,
        HOST,
        "xhttp",
        "reality",
        entry.public_key,
        entry.short_id,
    )
    (new,) = [p for p in after if p["remarks"] == name]
    proxy = new["outbounds"][0]
    (srv,) = proxy["settings"]["vnext"]
    assert (srv["address"], srv["port"], srv["users"][0]["id"]) == (HOST, 443, alias)
    old_configs = [p for p in prev if p["remarks"] != PREVIEW]
    rest = [p for p in after if p is not new]
    assert old_configs[1:] == rest[1:]
    auto = copy.deepcopy(rest[0])
    (added,) = [
        o
        for o in auto["outbounds"]
        if any(
            u.get("id") == alias
            for v in o.get("settings", {}).get("vnext", [])
            for u in v.get("users", [])
        )
    ]
    assert added["tag"].startswith("proxy-") and added == {**proxy, "tag": added["tag"]}
    auto["outbounds"].remove(added)
    assert auto == old_configs[0]


async def main(phase):
    now = datetime.now(UTC).replace(tzinfo=None)
    async with async_session_maker() as s:
        await s.execute(
            update(Server)
            .where(Server.id == ENTRY)
            .values(desired_generation=Server.desired_generation)
        )
        entry, ex, loc = [await s.get(Server, k) for k in (ENTRY, EXIT, SOURCE)]
        route = await s.get(CascadeRoute, RID)
        assert (
            route.enabled and route.label == PREVIEW and route.entry_server_id == ENTRY
        )
        assert (
            ex.host == P["hostname"]
            and ex.name == NAME
            and ex.flag == P["flag"]
            and (ADDITION or loc.flag == ex.flag)
            and ex.hidden_from_subscription
            and not ex.preview_only
            and ex.access_mode == "restricted"
        )
        assert not (
            await s.scalars(
                select(SubscriptionServer).where(SubscriptionServer.server_id == EXIT)
            )
        ).all()
        assert (
            entry.node_role == "entry"
            and entry.preview_only
            and entry.access_mode == "restricted"
            and entry.host == P["entry_ip"]
        )
        assert (
            loc.access_mode == "public"
            and not loc.preview_only
            and not loc.hidden_from_subscription
            and (ADDITION or loc.name == NAME)
            and loc.host == P["old_host"]
        )
        if ADDITION:
            anchor = await s.get(CascadeRoute, P["after_route"])
            anchor_server = await s.get(Server, P["anchor_exit"])
            anchor_name = S.format_server_label(anchor_server)
            assert (
                anchor.enabled
                and anchor.entry_server_id == ENTRY
                and anchor.id < RID
                and anchor_server.id not in {ENTRY, EXIT, SOURCE}
            )
            assert (
                anchor.transport_policy.get("publish_to_location") is True
                and anchor.transport_policy.get("additional_location") is True
                and await shared_public_source(s, anchor) is loc
            )
            assert (
                await s.get(CascadeRouteExit, (anchor.id, anchor_server.id))
            ).enabled
        assert all(n.is_active and n.control_mode == "pull" for n in (entry, ex, loc))
        (link,) = (
            await s.scalars(
                select(CascadeRouteExit).where(CascadeRouteExit.route_id == RID)
            )
        ).all()
        assert (
            link.enabled
            and link.position == 0
            and link.exit_server_id == EXIT
            and link.server_name == ex.host
        )
        (owner,) = (
            await s.scalars(
                select(ServerAccessGrant.user_id).where(
                    ServerAccessGrant.server_id == ENTRY
                )
            )
        ).all()
        ou = await s.get(User, owner)
        assert settings.admin_ids == [ou.tg_id] and ou.tg_id in settings.preview_tg_ids
        if phase == "status":
            assert route.transport_policy in (BASE, STAGE, PUBLIC)
            if route.transport_policy == PUBLIC:
                assert await shared_public_source(
                    s, route
                ) is loc and route in await advertisable_routes(s, {ENTRY})
                await exact(s, entry)
                await exact(s, ex)
            print(
                "public"
                if route.transport_policy == PUBLIC
                else "staged"
                if route.transport_policy == STAGE
                else "preview"
            )
            return
        if phase == "guard":
            assert route.transport_policy in (BASE, STAGE)
            return
        if phase == "acks":
            assert route.transport_policy == STAGE
            dg = await current_route_digest(s, RID)
            ack = {
                a.server_id: a.generation
                for a in await s.scalars(
                    select(CascadeRouteAck).where(CascadeRouteAck.route_id == RID)
                )
                if a.revision == route.revision and a.config_digest == dg
            }
            for n in (entry, ex):
                snap = await latest_snapshot(s, n.id)
                if (
                    not snap
                    or ack.get(n.id) != snap.generation
                    or n.applied_generation != n.desired_generation
                    or n.applied_generation != snap.generation
                    or n.applied_digest != snap.digest
                    or n.control_last_error
                ):
                    print("wait")
                    return
            print("ready")
            return
        if phase == "undo":
            if route.transport_policy == BASE:
                return
            assert route.transport_policy == STAGE
            route.transport_policy = BASE
            await s.flush()
            for n in (entry, ex):
                await publish_snapshot(
                    s, n.id, page_size=settings.node_control_page_size
                )
            await s.commit()
            print("Authorization expansion withdrawn; original owner Preview restored.")
            return
        if phase == "stage":
            for n in (entry, ex, loc):
                await exact(s, n)
            assert route.transport_policy == BASE
            before = {
                nid: await build_desired_items(s, nid, now=now)
                for nid in (ENTRY, EXIT, SOURCE)
            }
            route.transport_policy = STAGE
            await s.flush()
            assert await shared_public_source(s, route) is loc
            after = {nid: await build_desired_items(s, nid, now=now) for nid in before}
            assert before[SOURCE] == after[SOURCE]
            for nid in (ENTRY, EXIT):
                same_route_items(before[nid], after[nid], nid)
            aliases = {
                i["uuid"]: i["email"]
                for i in after[ENTRY]
                if i["kind"] == "scoped_client"
                and i["inbound_tags"] == [INLET]
                and i["email"].startswith(f"route_{RID}_")
            }
            authorized = [i for i in before[SOURCE] if i["kind"] == "client"]
            expected = {
                shared_entry_alias_uuid(route, i["uuid"]): f"route_{RID}_{i['email']}"
                for i in authorized
            }
            # A banned client's existing VA data, if any, must never be inherited.
            assert aliases and aliases == expected
            previous = {
                i["uuid"]
                for i in before[ENTRY]
                if i.get("email", "").startswith(f"route_{RID}_")
            }
            extra = set(aliases) - previous
            assert all(
                i.get("route_id") == RID
                or i in before[ENTRY]
                or (i.get("uuid") in extra and i["kind"] == "scoped_client")
                for i in after[ENTRY]
            )
            assert all(
                i in after[ENTRY] for i in before[ENTRY] if i.get("route_id") != RID
            )
            snaps = {
                nid: await publish_snapshot(
                    s, nid, page_size=settings.node_control_page_size
                )
                for nid in (ENTRY, EXIT)
            }
            await s.commit()
            print(
                json.dumps(
                    {
                        "generation": snaps[ENTRY].generation,
                        "digest": snaps[ENTRY].digest,
                        "items": after[ENTRY],
                    },
                    separators=(",", ":"),
                )
            )
            return
        assert phase == "publish" and route.transport_policy == STAGE
        for n in (entry, ex, loc):
            await exact(s, n)
        digest = await current_route_digest(s, RID)
        acks = list(
            await s.scalars(
                select(CascadeRouteAck).where(CascadeRouteAck.route_id == RID)
            )
        )
        assert {
            a.server_id: a.generation
            for a in acks
            if a.revision == route.revision and a.config_digest == digest
        } == {ENTRY: entry.applied_generation, EXIT: ex.applied_generation}
        assert route in await advertisable_routes(s, {ENTRY})
        subs = list(
            await s.scalars(
                select(Subscription)
                .join(User, User.id == Subscription.user_id)
                .where(
                    Subscription.is_active.is_(True),
                    Subscription.unexpired_at(now),
                    User.is_banned.is_(False),
                )
                .order_by(Subscription.id)
            )
        )
        samples = []
        for sub in subs:
            devs = list(
                await s.scalars(
                    select(Device.uuid)
                    .where(
                        Device.subscription_id == sub.id,
                        Device.is_active.is_(True),
                        Device.is_suspended.is_(False),
                    )
                    .order_by(Device.id)
                )
            )
            for d in [None, *(devs if sub.user_id == owner else devs[:1])]:
                samples.append((sub, d))

        async def render(sub, d):
            k, b = await S.build_xray_json_subscription(s, sub.sub_token, device_uuid=d)
            assert k == "json"
            if ADDITION:
                import base64

                flat = await S.get_subscription_vless_links(
                    s, sub.sub_token, device_uuid=d
                )
                return json.loads(b), base64.b64decode(
                    flat, validate=True
                ).decode().splitlines()
            return json.loads(b), [
                (n.id, l)
                for n, l in await S._collect_links(s, sub.sub_token, device_uuid=d)
            ]

        before = [await render(sub, d) for sub, d in samples]
        route.transport_policy = {**STAGE, "publish_to_location": True}
        await s.flush()
        assert await current_route_digest(s, RID) == digest
        changed = 0
        replaced_subs = set()
        name = f"{loc.flag} {NAME}".strip()
        for (sub, d), (prev, prev_links) in zip(samples, before, strict=True):
            after, links = await render(sub, d)
            alias = shared_entry_alias_uuid(route, d or sub.client_uuid)
            if ADDITION:
                validate_addition(
                    prev,
                    prev_links,
                    after,
                    links,
                    alias,
                    S.format_server_label(ex),
                    anchor_name,
                    entry,
                )
                changed += 1
                replaced_subs.add(sub.id)
                continue
            prior = [l for n, l in prev_links if n == SOURCE]
            current = [l for n, l in links if n == SOURCE]
            assert len(prior) == len(current) <= 1

            def unrelated(rows):
                return [
                    (n, l)
                    for n, l in rows
                    if n != SOURCE
                    and not (n == ENTRY and unquote(urlsplit(l).fragment) == PREVIEW)
                ]

            assert unrelated(prev_links) == unrelated(links) and not any(
                n == ENTRY and unquote(urlsplit(l).fragment) == PREVIEW
                for n, l in links
            )
            prev = [p for p in prev if p.get("remarks") != PREVIEW]
            assert len(after) == len(prev)
            if not prior:
                assert after == prev
                continue
            old, cur = urlsplit(prior[0]), urlsplit(current[0])
            if (
                old.scheme != "vless"
                or dict(parse_qsl(old.query)).get("type") != "xhttp"
            ):
                assert prior == current and after == prev
                continue
            assert (
                old.hostname in {loc.host, *(loc.xhttp_ipv4_pool or [])}
                and old.port == 443
            )
            assert (cur.hostname, cur.port, cur.username, unquote(cur.fragment)) == (
                HOST,
                443,
                alias,
                name,
            )
            q = dict(parse_qsl(cur.query))
            assert (q["sni"], q["security"], q["type"], q["pbk"], q["sid"]) == (
                HOST,
                "reality",
                "xhttp",
                entry.public_key,
                entry.short_id,
            )
            assert not any(p["remarks"] == PREVIEW for p in after)
            patches = 0
            for a, b in zip(prev, after, strict=True):
                expected = copy.deepcopy(a)
                if a["remarks"] == unquote(old.fragment):
                    expected["remarks"] = name
                for idx, o in enumerate(a["outbounds"]):
                    v = o.get("settings", {}).get("vnext", [])
                    if (
                        len(v) != 1
                        or v[0]["address"] != old.hostname
                        or v[0]["port"] != old.port
                        or o.get("streamSettings", {}).get("network") != "xhttp"
                        or not o["tag"].startswith("proxy")
                    ):
                        continue
                    assert v[0]["users"][0]["id"] == (d or sub.client_uuid)
                    target = b["outbounds"][idx]
                    (peer,) = target["settings"]["vnext"]
                    stream = target["streamSettings"]
                    assert (
                        peer["address"],
                        peer["port"],
                        peer["users"][0]["id"],
                        target["tag"],
                        stream["network"],
                        stream["realitySettings"]["serverName"],
                    ) == (HOST, 443, alias, o["tag"], "xhttp", HOST)
                    expected["outbounds"][idx] = target
                    patches += 1
                assert expected == b, (
                    "Unrelated profile, CDN, routing or Auto-select setting changed"
                )
            assert patches >= 1
            changed += 1
            replaced_subs.add(sub.id)
        assert len(replaced_subs) > 1
        if ADDITION:
            assert len(replaced_subs) == len(subs) and changed == len(samples)
            await s.commit()
            print(
                f"{NAME} added immediately after {anchor_name} in {len(subs)} active subscriptions ({changed} renders); flat lists, JSON, Auto-select addition and owner deduplication verified."
            )
            return
        await s.commit()
        print(
            f"{NAME}: {len(replaced_subs)}/{len(subs)} active subscriptions switched (XHTTP only), {changed}/{len(samples)} renders switched. Owner Preview deduplicated, unrelated profiles and CDN unchanged."
        )


asyncio.run(main(sys.argv[1]))
