from datetime import datetime, timedelta
from types import SimpleNamespace

from src.core.database import async_session_maker, engine
from src.handlers.admin import panel as admin_panel
from src.models import Base, CascadeRoute, CascadeRouteExit, NodeTelemetry, Server
from src.services import admin_service as admin_service_module
from src.services.admin_service import AdminService, AdminStats


async def _reset_db() -> None:
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)
        await conn.run_sync(Base.metadata.create_all)


def _server(
    server_id: int,
    *,
    name: str,
    flag: str,
    host: str,
    control_mode: str = "pull",
    node_role: str = "both",
    access_mode: str = "public",
    hidden_from_subscription: bool = False,
    preview_only: bool = False,
    is_active: bool = True,
) -> Server:
    return Server(
        id=server_id,
        name=name,
        flag=flag,
        host=host,
        port=443,
        public_key="pk",
        short_id="sid",
        agent_url=f"http://{host}:8444",
        agent_token="tok",
        control_mode=control_mode,
        node_role=node_role,
        access_mode=access_mode,
        hidden_from_subscription=hidden_from_subscription,
        preview_only=preview_only,
        is_active=is_active,
    )


async def test_shared_cascade_entry_splits_online_by_location_and_merges_replacement_exit(monkeypatch):
    await _reset_db()
    now = datetime(2026, 12, 2, 12, 0, 0)
    monkeypatch.setattr(admin_service_module.settings, "xhttp_subscription_nodes", {})

    async with async_session_maker() as session:
        entry = _server(
            1,
            name="Russia | Entry",
            flag="🇷🇺",
            host="203.0.113.1",
            node_role="entry",
            access_mode="restricted",
            preview_only=True,
        )
        sweden = _server(10, name="Sweden | Stockholm", flag="🇸🇪", host="203.0.113.10")
        frankfurt_pub = _server(11, name="Germany | Frankfurt", flag="🇩🇪", host="203.0.113.11")
        frankfurt_exit = _server(
            21,
            name="Germany | Frankfurt",
            flag="🇩🇪",
            host="203.0.113.21",
            node_role="exit",
            access_mode="restricted",
            hidden_from_subscription=True,
        )
        new_york = _server(
            22,
            name="USA | New York",
            flag="🇺🇸",
            host="203.0.113.22",
            node_role="exit",
            access_mode="restricted",
            hidden_from_subscription=True,
        )
        session.add_all([entry, sweden, frankfurt_pub, frankfurt_exit, new_york])
        await session.flush()

        # Route 1: ordinary route on entry -> Sweden (promoted to public location 10)
        route_se = CascadeRoute(
            id=1,
            label="🇸🇪 Sweden | Stockholm",
            entry_server_id=1,
            enabled=True,
            transport_policy={
                "inbound_tags": ["vless-in-notes"],
                "subscriber_source_server_id": 10,
                "publish_to_location": True,
            },
        )
        # Route 2: shared route replacing public Frankfurt (11) using hidden exit (21)
        route_de = CascadeRoute(
            id=2,
            label="🇩🇪 Germany | Frankfurt",
            entry_server_id=1,
            enabled=True,
            transport_policy={
                "inbound_tags": ["vless-in-notes-shared"],
                "shared_entry_source_tag": "vless-in-notes",
                "subscriber_source_server_id": 11,
                "publish_to_location": True,
            },
        )
        # Route 3: additional shared location New York (22), inheriting subscribers from Sweden (10)
        route_us = CascadeRoute(
            id=3,
            label="🇺🇸 USA | New York",
            entry_server_id=1,
            enabled=True,
            transport_policy={
                "inbound_tags": ["vless-in-notes-shared"],
                "shared_entry_source_tag": "vless-in-notes",
                "additional_shared_exit": True,
                "subscriber_source_server_id": 10,
                "additional_location": True,
                "publish_to_location": True,
            },
        )
        session.add_all([route_se, route_de, route_us])
        await session.flush()

        session.add_all(
            [
                CascadeRouteExit(
                    route_id=1,
                    exit_server_id=10,
                    position=0,
                    service_uuid="10000000-0000-4000-8000-000000000001",
                    server_name="se.example.test",
                ),
                CascadeRouteExit(
                    route_id=2,
                    exit_server_id=21,
                    position=0,
                    service_uuid="10000000-0000-4000-8000-000000000002",
                    server_name="de.example.test",
                ),
                CascadeRouteExit(
                    route_id=3,
                    exit_server_id=22,
                    position=0,
                    service_uuid="10000000-0000-4000-8000-000000000003",
                    server_name="us.example.test",
                ),
            ]
        )

        # Fresh telemetry. Exits still contain legacy cascade_route_* service emails
        # to verify bot-side filtering works before exit agents are upgraded.
        session.add_all(
            [
                NodeTelemetry(
                    server_id=1,
                    sequence=10,
                    received_at=now - timedelta(seconds=15),
                    payload={
                        # user_1_sub_1 is on both Sweden and New York simultaneously
                        "online_emails": [
                            "user_1_sub_1",
                            "user_2_sub_2",
                            "user_3_sub_3",
                            "user_4_sub_4",
                        ],
                        "online_by_route": {
                            "default": ["user_1_sub_1"],
                            "2": ["user_2_sub_2", "user_3_sub_3"],
                            "3": ["user_1_sub_1", "user_4_sub_4"],
                        },
                    },
                ),
                NodeTelemetry(
                    server_id=10,
                    sequence=10,
                    received_at=now - timedelta(seconds=10),
                    # user_1_sub_1 overlaps with cascade -> deduped; user_5_sub_5 is direct/CDN
                    payload={"online_emails": ["user_1_sub_1", "user_5_sub_5", "cascade_route_1_entry_1"]},
                ),
                NodeTelemetry(
                    server_id=11,
                    sequence=10,
                    received_at=now - timedelta(seconds=10),
                    payload={"online_emails": ["user_6_sub_6"]},
                ),
                NodeTelemetry(
                    server_id=21,
                    sequence=10,
                    received_at=now - timedelta(seconds=10),
                    payload={"online_emails": ["cascade_route_2_entry_1", "cascade_route_2_entry_1_cdn"]},
                ),
                NodeTelemetry(
                    server_id=22,
                    sequence=10,
                    received_at=now - timedelta(seconds=10),
                    payload={"online_emails": ["cascade_route_3_entry_1"]},
                ),
            ]
        )
        await session.commit()

    stats = await AdminService.get_stats(now=now)

    assert stats.entries_online == [("🇷🇺", "Russia | Entry", 4)]
    # Hidden Frankfurt exit (21) is merged into public Frankfurt (11): 1 direct + 2 cascade = 3.
    # Sweden (10): {u1, u5} direct | {u1} cascade = 2.
    # New York (22): standalone additional location, 0 direct + 2 cascade = 2.
    assert stats.nodes_online == [
        ("🇩🇪", "Germany | Frankfurt", 3),
        ("🇸🇪", "Sweden | Stockholm", 2),
        ("🇺🇸", "USA | New York", 2),
    ]


async def test_stale_telemetry_push_errors_and_xhttp_backend_merge(monkeypatch):
    await _reset_db()
    now = datetime(2026, 12, 2, 12, 0, 0)
    monkeypatch.setattr(admin_service_module.settings, "xhttp_subscription_nodes", {10: 20})

    async with async_session_maker() as session:
        nl_pub = _server(10, name="Netherlands", flag="🇳🇱", host="203.0.113.10")
        nl_hidden = _server(
            20,
            name="Netherlands",
            flag="🇳🇱",
            host="203.0.113.20",
            hidden_from_subscription=True,
        )
        stale_pull = _server(30, name="Finland", flag="🇫🇮", host="203.0.113.30")
        push_ok = _server(40, name="Austria", flag="🇦🇹", host="203.0.113.40", control_mode="push")
        push_down = _server(50, name="Belgium", flag="🇧🇪", host="203.0.113.50", control_mode="push")
        session.add_all([nl_pub, nl_hidden, stale_pull, push_ok, push_down])
        await session.flush()

        session.add_all(
            [
                NodeTelemetry(
                    server_id=10,
                    sequence=1,
                    received_at=now - timedelta(seconds=20),
                    payload={"online_emails": ["user_1_sub_1"]},
                ),
                NodeTelemetry(
                    server_id=20,
                    sequence=1,
                    received_at=now - timedelta(seconds=20),
                    payload={"online_emails": ["user_1_sub_1", "user_2_sub_2"]},
                ),
                NodeTelemetry(
                    server_id=30,
                    sequence=1,
                    received_at=now - timedelta(minutes=10),  # stale
                    payload={"online_emails": ["user_9_sub_9"]},
                ),
            ]
        )
        await session.commit()

    async def fake_get_online_emails(self):
        if "203.0.113.40" in self.base_url:
            return {"user_7_sub_7", "user_8_sub_8", "cascade_route_9_entry_1"}
        return None

    monkeypatch.setattr(admin_service_module.AgentClient, "get_online_emails", fake_get_online_emails)

    stats = await AdminService.get_stats(now=now)

    assert stats.entries_online == []
    assert stats.nodes_online == [
        ("🇦🇹", "Austria", 2),
        ("🇧🇪", "Belgium", -1),
        ("🇫🇮", "Finland", -1),
        ("🇳🇱", "Netherlands", 2),
    ]


async def test_preview_entry_outage_does_not_poison_public_location_and_legacy_entry_behavior(monkeypatch):
    await _reset_db()
    now = datetime(2026, 12, 2, 12, 0, 0)
    monkeypatch.setattr(admin_service_module.settings, "xhttp_subscription_nodes", {})

    async with async_session_maker() as session:
        # Stale preview entry with an unpublished route pointing to public Germany
        preview_entry = _server(
            1,
            name="Preview Entry",
            flag="🧪",
            host="203.0.113.1",
            node_role="entry",
            preview_only=True,
            access_mode="restricted",
        )
        # Legacy single-route entry without online_by_route in telemetry
        legacy_entry = _server(
            2,
            name="Legacy Entry",
            flag="🇷🇺",
            host="203.0.113.2",
            node_role="entry",
            access_mode="restricted",
        )
        # Old multi-route entry without online_by_route while users are online
        old_multi_entry = _server(
            3,
            name="Old Multi Entry",
            flag="🇷🇺",
            host="203.0.113.3",
            node_role="entry",
            access_mode="restricted",
        )
        germany = _server(10, name="Germany", flag="🇩🇪", host="203.0.113.10")
        sweden = _server(
            11,
            name="Sweden",
            flag="🇸🇪",
            host="203.0.113.11",
            node_role="exit",
            access_mode="restricted",
            hidden_from_subscription=True,
        )
        poland = _server(
            12,
            name="Poland",
            flag="🇵🇱",
            host="203.0.113.12",
            node_role="exit",
            access_mode="restricted",
            hidden_from_subscription=True,
        )
        czech = _server(
            13,
            name="Czech",
            flag="🇨🇿",
            host="203.0.113.13",
            node_role="exit",
            access_mode="restricted",
            hidden_from_subscription=True,
        )
        session.add_all([preview_entry, legacy_entry, old_multi_entry, germany, sweden, poland, czech])
        await session.flush()

        session.add_all(
            [
                CascadeRoute(id=1, label="Preview DE", entry_server_id=1, enabled=True, transport_policy={}),
                CascadeRoute(id=2, label="Legacy SE", entry_server_id=2, enabled=True, transport_policy={}),
                CascadeRoute(id=3, label="Old PL", entry_server_id=3, enabled=True, transport_policy={}),
                CascadeRoute(
                    id=4,
                    label="Old CZ",
                    entry_server_id=3,
                    enabled=True,
                    transport_policy={"shared_entry_source_tag": "vless-in-pl"},
                ),
            ]
        )
        await session.flush()
        session.add_all(
            [
                CascadeRouteExit(
                    route_id=1, exit_server_id=10, position=0, service_uuid="20000000-0000-4000-8000-000000000001", server_name="de.test"
                ),
                CascadeRouteExit(
                    route_id=2, exit_server_id=11, position=0, service_uuid="20000000-0000-4000-8000-000000000002", server_name="se.test"
                ),
                CascadeRouteExit(
                    route_id=3, exit_server_id=12, position=0, service_uuid="20000000-0000-4000-8000-000000000003", server_name="pl.test"
                ),
                CascadeRouteExit(
                    route_id=4, exit_server_id=13, position=0, service_uuid="20000000-0000-4000-8000-000000000004", server_name="cz.test"
                ),
            ]
        )
        session.add_all(
            [
                NodeTelemetry(
                    server_id=1,
                    sequence=1,
                    received_at=now - timedelta(minutes=10),  # stale preview entry
                    payload={"online_emails": ["user_1_sub_1"]},
                ),
                NodeTelemetry(
                    server_id=2,
                    sequence=1,
                    received_at=now - timedelta(seconds=10),
                    payload={"online_emails": ["user_2_sub_2", "user_3_sub_3"]},  # no online_by_route
                ),
                NodeTelemetry(
                    server_id=3,
                    sequence=1,
                    received_at=now - timedelta(seconds=10),
                    payload={"online_emails": ["user_4_sub_4"]},  # multi-route without online_by_route
                ),
                NodeTelemetry(
                    server_id=10,
                    sequence=1,
                    received_at=now - timedelta(seconds=10),
                    payload={"online_emails": ["user_9_sub_9"]},
                ),
                NodeTelemetry(
                    server_id=11,
                    sequence=1,
                    received_at=now - timedelta(seconds=10),
                    payload={"online_emails": ["cascade_route_2_entry_2"]},
                ),
                NodeTelemetry(
                    server_id=12,
                    sequence=1,
                    received_at=now - timedelta(seconds=10),
                    payload={"online_emails": []},
                ),
                NodeTelemetry(
                    server_id=13,
                    sequence=1,
                    received_at=now - timedelta(seconds=10),
                    payload={"online_emails": []},
                ),
            ]
        )
        await session.commit()

    stats = await AdminService.get_stats(now=now)

    assert stats.entries_online == [
        ("🇷🇺", "Legacy Entry", 2),
        ("🇷🇺", "Old Multi Entry", 1),
        ("🧪", "Preview Entry", -1),
    ]
    assert stats.nodes_online == [
        ("🇨🇿", "Czech", -1),
        ("🇩🇪", "Germany", 1),
        ("🇵🇱", "Poland", -1),
        ("🇸🇪", "Sweden", 2),
    ]


async def test_admin_stats_handler_renders_entries_and_locations_sections(monkeypatch):
    rendered: list[str] = []

    async def fake_get_stats():
        return AdminStats(
            users=10,
            active_subscriptions=7,
            banned_users=1,
            entries_online=[("🇷🇺", "Entry", 5)],
            nodes_online=[("🇩🇪", "Germany", 3), ("🇺🇸", "USA", -1)],
        )

    async def fake_edit_text(text, **_kwargs):
        rendered.append(text)

    async def fake_answer(*_args, **_kwargs):
        return None

    monkeypatch.setattr(admin_panel, "is_admin", lambda _uid: True)
    monkeypatch.setattr(admin_panel.AdminService, "get_stats", staticmethod(fake_get_stats))
    call = SimpleNamespace(
        from_user=SimpleNamespace(id=1),
        message=SimpleNamespace(edit_text=fake_edit_text),
        answer=fake_answer,
    )

    await admin_panel.cq_admin_stats(call)

    assert len(rendered) == 1
    assert "Онлайн (вход):\n  🇷🇺 Entry: 5" in rendered[0]
    assert "Онлайн по локациям:\n  🇩🇪 Germany: 3\n  🇺🇸 USA: н/д" in rendered[0]


async def test_multi_ordinary_preview_routes_and_public_label_override(monkeypatch):
    await _reset_db()
    now = datetime(2026, 12, 2, 12, 0, 0)
    monkeypatch.setattr(admin_service_module.settings, "xhttp_subscription_nodes", {})

    async with async_session_maker() as session:
        entry = _server(
            35,
            name="Russia | Cascade Entry",
            flag="",
            host="203.0.113.35",
            node_role="entry",
            access_mode="restricted",
            preview_only=True,
        )
        sweden_pub = _server(33, name="Sweden | Stockholm", flag="🇸🇪", host="203.0.113.33")
        sweden_exit = _server(
            36,
            name="Sweden | SE Notes",
            flag="",
            host="203.0.113.36",
            node_role="exit",
            access_mode="restricted",
            hidden_from_subscription=True,
            preview_only=True,
        )
        usa_pub = _server(31, name="USA | Vint Hill", flag="🇺🇸", host="203.0.113.31")
        usa_exit = _server(
            37,
            name="USA | New York",
            flag="",
            host="203.0.113.37",
            node_role="both",
            access_mode="restricted",
            hidden_from_subscription=True,
            preview_only=True,
        )
        session.add_all([entry, sweden_pub, sweden_exit, usa_pub, usa_exit])
        await session.flush()

        # Unpublished legacy preview ordinary routes alongside one published ordinary route (6)
        session.add_all(
            [
                CascadeRoute(id=3, label="Sweden old preview", entry_server_id=35, enabled=True, transport_policy={"inbound_tags": ["vless-in"]}),
                CascadeRoute(id=5, label="USA old preview", entry_server_id=35, enabled=True, transport_policy={"inbound_tags": ["vless-in-us"]}),
                CascadeRoute(
                    id=6,
                    label="Sweden via Russia (Notes)",
                    entry_server_id=35,
                    enabled=True,
                    transport_policy={
                        "inbound_tags": ["vless-in-notes"],
                        "subscriber_source_server_id": 33,
                        "publish_to_location": True,
                    },
                ),
                CascadeRoute(
                    id=8,
                    label="USA | New York | Preview",
                    entry_server_id=35,
                    enabled=True,
                    transport_policy={
                        "inbound_tags": ["vless-in-notes-shared"],
                        "shared_entry_source_tag": "vless-in-notes",
                        "subscriber_source_server_id": 31,
                        "public_label": "USA | New York",
                        "publish_to_location": True,
                    },
                ),
            ]
        )
        await session.flush()
        session.add_all(
            [
                CascadeRouteExit(route_id=3, exit_server_id=33, position=0, service_uuid="30000000-0000-4000-8000-000000000003", server_name="se1.test"),
                CascadeRouteExit(route_id=5, exit_server_id=31, position=0, service_uuid="30000000-0000-4000-8000-000000000005", server_name="us1.test"),
                CascadeRouteExit(route_id=6, exit_server_id=36, position=0, service_uuid="30000000-0000-4000-8000-000000000006", server_name="se2.test"),
                CascadeRouteExit(route_id=8, exit_server_id=37, position=0, service_uuid="30000000-0000-4000-8000-000000000008", server_name="us2.test"),
            ]
        )
        session.add_all(
            [
                NodeTelemetry(
                    server_id=35,
                    sequence=1,
                    received_at=now - timedelta(seconds=10),
                    payload={
                        "online_emails": ["user_1_sub_1", "user_2_sub_2", "user_3_sub_3"],
                        "online_by_route": {
                            "default": ["user_1_sub_1", "user_2_sub_2"],
                            "8": ["user_3_sub_3"],
                        },
                    },
                ),
                NodeTelemetry(server_id=33, sequence=1, received_at=now - timedelta(seconds=10), payload={"online_emails": ["user_4_sub_4"]}),
                NodeTelemetry(server_id=36, sequence=1, received_at=now - timedelta(seconds=10), payload={"online_emails": ["cascade_route_6_entry_35"]}),
                NodeTelemetry(server_id=31, sequence=1, received_at=now - timedelta(seconds=10), payload={"online_emails": []}),
                NodeTelemetry(server_id=37, sequence=1, received_at=now - timedelta(seconds=10), payload={"online_emails": ["cascade_route_8_entry_35"]}),
            ]
        )
        await session.commit()

    stats = await AdminService.get_stats(now=now)

    assert stats.entries_online == [("", "Russia | Cascade Entry", 3)]
    assert stats.nodes_online == [
        ("🇸🇪", "Sweden | Stockholm", 3),
        ("🇺🇸", "USA | New York", 1),
    ]
