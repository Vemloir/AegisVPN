import hashlib
from datetime import UTC, datetime, timedelta

from httpx import ASGITransport, AsyncClient
from pydantic import SecretStr
from sqlalchemy import event, select

from src.api.main import app
from src.control import router as control_router
from src.control.schemas import NodeSyncRequest
from src.control.state import publish_snapshot
from src.core.config import settings
from src.core.database import async_session_maker, engine
from src.models import Base, NodeSnapshot, NodeTelemetry, Server, Subscription, SubscriptionServer, User

PROXY_SECRET = "proxy-secret"
NODE_TOKEN = "node-token-with-enough-entropy"
NODE_FINGERPRINT = "aabbccddeeff"


def _headers(
    *,
    proxy_secret: str = PROXY_SECRET,
    fingerprint: str = NODE_FINGERPRINT,
    token: str = NODE_TOKEN,
) -> dict[str, str]:
    return {
        "X-Aegis-Proxy-Secret": proxy_secret,
        "X-Aegis-Node-Fingerprint": fingerprint,
        "Authorization": f"Bearer {token}",
    }


async def _seed_control_node() -> tuple[int, int]:
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.drop_all)
        await connection.run_sync(Base.metadata.create_all)

    async with async_session_maker() as session:
        user = User(tg_id=820001)
        node = Server(
            name="Node one",
            flag="1",
            host="203.0.113.41",
            port=443,
            public_key="pk",
            short_id="sid",
            agent_url="http://127.0.0.1:8444",
            agent_token="legacy",
            control_mode="observe",
            control_token_hash=hashlib.sha256(NODE_TOKEN.encode()).hexdigest(),
            control_cert_fingerprint=NODE_FINGERPRINT,
            is_active=True,
        )
        other = Server(
            name="Node two",
            flag="2",
            host="203.0.113.42",
            port=443,
            public_key="pk",
            short_id="sid",
            agent_url="http://127.0.0.1:8444",
            agent_token="legacy",
            control_mode="observe",
            control_token_hash=hashlib.sha256(b"other-token").hexdigest(),
            control_cert_fingerprint="112233445566",
            is_active=True,
        )
        session.add_all([user, node, other])
        await session.flush()
        subscription = Subscription(
            user_id=user.id,
            sub_token="control-api-sub",
            client_uuid="10000000-0000-0000-0000-000000000001",
            plan_days=30,
            expires_at=datetime.now(UTC).replace(tzinfo=None) + timedelta(days=30),
            is_active=True,
        )
        session.add(subscription)
        await session.flush()
        session.add(
            SubscriptionServer(
                subscription_id=subscription.id,
                server_id=node.id,
                is_synced=False,
            )
        )
        await session.commit()
        return node.id, other.id


def _configure_control(monkeypatch, *, telemetry_bytes: int = 4096) -> None:
    monkeypatch.setitem(
        settings.__dict__,
        "node_control_proxy_secret",
        SecretStr(PROXY_SECRET),
    )
    monkeypatch.setitem(settings.__dict__, "node_control_long_poll_seconds", 0.0)
    monkeypatch.setitem(settings.__dict__, "node_control_poll_interval_seconds", 0.01)
    monkeypatch.setitem(settings.__dict__, "node_control_page_size", 1)
    monkeypatch.setitem(
        settings.__dict__,
        "node_control_max_telemetry_bytes",
        telemetry_bytes,
    )


async def test_sync_requires_all_auth_layers_and_returns_manifest(monkeypatch):
    await _seed_control_node()
    _configure_control(monkeypatch)
    body = {
        "applied_generation": 0,
        "applied_digest": None,
        "agent_version": "test-agent",
        "capabilities": ["xray-live-api"],
    }

    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://test",
    ) as client:
        assert (await client.post("/api/node/v1/sync", json=body)).status_code == 401
        assert (
            await client.post(
                "/api/node/v1/sync",
                json=body,
                headers=_headers(proxy_secret="wrong"),
            )
        ).status_code == 401
        assert (
            await client.post(
                "/api/node/v1/sync",
                json=body,
                headers=_headers(fingerprint="wrong"),
            )
        ).status_code == 401
        assert (
            await client.post(
                "/api/node/v1/sync",
                json=body,
                headers=_headers(token="wrong"),
            )
        ).status_code == 401

        response = await client.post(
            "/api/node/v1/sync",
            json=body,
            headers=_headers(),
        )

    assert response.status_code == 200
    assert response.json() == {
        "schema_version": 1,
        "generation": 1,
        "digest": response.json()["digest"],
        "item_count": 1,
        "page_count": 1,
        "page_size": 1,
    }


async def test_repeated_sync_reads_existing_manifest_without_rebuilding(monkeypatch):
    await _seed_control_node()
    _configure_control(monkeypatch)
    calls = 0
    real_publish = control_router.publish_snapshot

    async def counted_publish(*args, **kwargs):
        nonlocal calls
        calls += 1
        return await real_publish(*args, **kwargs)

    monkeypatch.setattr(control_router, "publish_snapshot", counted_publish)
    body = {
        "applied_generation": 0,
        "applied_digest": None,
        "agent_version": "test-agent",
        "capabilities": ["xray-live-api"],
    }

    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://test",
    ) as client:
        first = await client.post("/api/node/v1/sync", json=body, headers=_headers())
        second = await client.post("/api/node/v1/sync", json=body, headers=_headers())

    assert first.status_code == second.status_code == 200
    assert first.json()["generation"] == second.json()["generation"] == 1
    assert calls == 1


async def test_sync_throttles_last_seen_heartbeat_writes(monkeypatch):
    node_id, _ = await _seed_control_node()
    _configure_control(monkeypatch)
    monkeypatch.setitem(settings.__dict__, "node_control_heartbeat_seconds", 30.0)
    first_seen = datetime(2026, 8, 1, 12, 0, 0)
    times = iter([first_seen, first_seen + timedelta(seconds=1)])
    monkeypatch.setattr(control_router, "_utcnow", lambda: next(times))
    body = {
        "applied_generation": 0,
        "applied_digest": None,
        "agent_version": "test-agent",
        "capabilities": [],
    }

    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://test",
    ) as client:
        assert (await client.post("/api/node/v1/sync", json=body, headers=_headers())).status_code == 200
        assert (await client.post("/api/node/v1/sync", json=body, headers=_headers())).status_code == 200

    async with async_session_maker() as session:
        node = await session.get(Server, node_id)
        assert node.control_last_seen_at == first_seen


async def test_current_sync_tick_reads_one_manifest_without_writes(monkeypatch):
    node_id, _ = await _seed_control_node()
    _configure_control(monkeypatch)
    monkeypatch.setitem(settings.__dict__, "node_control_heartbeat_seconds", 30.0)
    initial = NodeSyncRequest(applied_generation=0, agent_version="test-agent", capabilities=["v1"])
    node = Server(id=node_id)  # authentication is covered by the HTTP tests above
    manifest = await control_router.sync_node(initial, node)
    current = initial.model_copy(update={"applied_generation": manifest.generation, "applied_digest": manifest.digest})
    statements = []

    def record(_conn, _cursor, statement, _params, _context, _many):
        statements.append(statement.lstrip().split()[0].upper())

    event.listen(engine.sync_engine, "before_cursor_execute", record)
    try:
        response = await control_router.sync_node(current, node)
    finally:
        event.remove(engine.sync_engine, "before_cursor_execute", record)
    assert response.status_code == 204
    assert statements == ["SELECT"]


async def test_pages_ack_and_telemetry_are_node_scoped_and_monotonic(monkeypatch):
    node_id, other_id = await _seed_control_node()
    _configure_control(monkeypatch)
    sync_body = {
        "applied_generation": 0,
        "agent_version": "test-agent",
        "capabilities": [],
    }

    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://test",
    ) as client:
        manifest_response = await client.post(
            "/api/node/v1/sync",
            json=sync_body,
            headers=_headers(),
        )
        manifest = manifest_response.json()
        page = await client.get(
            f"/api/node/v1/snapshots/{manifest['generation']}/pages/0",
            headers=_headers(),
        )
        missing_page = await client.get(
            f"/api/node/v1/snapshots/{manifest['generation']}/pages/99",
            headers=_headers(),
        )

        wrong_ack = await client.post(
            "/api/node/v1/ack",
            json={
                "generation": manifest["generation"],
                "digest": "0" * 64,
                "success": True,
            },
            headers=_headers(),
        )
        good_ack = await client.post(
            "/api/node/v1/ack",
            json={
                "generation": manifest["generation"],
                "digest": manifest["digest"],
                "success": True,
            },
            headers=_headers(),
        )
        duplicate_ack = await client.post(
            "/api/node/v1/ack",
            json={
                "generation": manifest["generation"],
                "digest": manifest["digest"],
                "success": True,
            },
            headers=_headers(),
        )
        telemetry_new = await client.post(
            "/api/node/v1/telemetry",
            json={"sequence": 2, "payload": {"online": 4}},
            headers=_headers(),
        )
        telemetry_stale = await client.post(
            "/api/node/v1/telemetry",
            json={"sequence": 1, "payload": {"online": 99}},
            headers=_headers(),
        )

    assert page.status_code == 200
    assert page.json()["items"][0]["kind"] == "client"
    assert missing_page.status_code == 404
    assert wrong_ack.status_code == 409
    assert good_ack.status_code == duplicate_ack.status_code == 200
    assert telemetry_new.status_code == telemetry_stale.status_code == 200

    async with async_session_maker() as session:
        node = await session.get(Server, node_id)
        other = await session.get(Server, other_id)
        telemetry = await session.get(NodeTelemetry, node_id)
        link = (
            await session.execute(select(SubscriptionServer).where(SubscriptionServer.server_id == node_id))
        ).scalar_one()
    assert node.applied_generation == manifest["generation"]
    assert node.applied_digest == manifest["digest"]
    assert other.applied_generation == 0
    assert telemetry.sequence == 2
    assert telemetry.payload == {"online": 4}
    assert link.is_synced is True


async def test_ack_prunes_old_history_but_keeps_newer_unacknowledged_snapshots(
    monkeypatch,
):
    node_id, _ = await _seed_control_node()
    _configure_control(monkeypatch)
    async with async_session_maker() as session:
        node = await session.get(Server, node_id)
        for generation in range(1, 8):
            session.add(
                NodeSnapshot(
                    server_id=node_id,
                    generation=generation,
                    schema_version=1,
                    digest=str(generation) * 64,
                    item_count=0,
                    page_count=0,
                    page_size=1,
                )
            )
        node.desired_generation = 7
        await session.commit()

    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://test",
    ) as client:
        response = await client.post(
            "/api/node/v1/ack",
            json={
                "generation": 6,
                "digest": "6" * 64,
                "success": True,
            },
            headers=_headers(),
        )

    assert response.status_code == 200
    async with async_session_maker() as session:
        generations = list(
            (
                await session.execute(
                    select(NodeSnapshot.generation)
                    .where(NodeSnapshot.server_id == node_id)
                    .order_by(NodeSnapshot.generation)
                )
            ).scalars()
        )
    assert generations == [4, 5, 6, 7]


async def test_telemetry_payload_is_bounded(monkeypatch):
    await _seed_control_node()
    _configure_control(monkeypatch, telemetry_bytes=32)

    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://test",
    ) as client:
        response = await client.post(
            "/api/node/v1/telemetry",
            json={"sequence": 1, "payload": {"value": "x" * 128}},
            headers=_headers(),
        )

    assert response.status_code == 413


async def test_credential_rotation_overlap_accepts_only_matching_pairs(monkeypatch):
    node_id, _ = await _seed_control_node()
    _configure_control(monkeypatch)
    new_token = "replacement-node-token-with-enough-entropy"
    new_fingerprint = "ffeeddccbbaa"
    async with async_session_maker() as session:
        node = await session.get(Server, node_id)
        node.control_previous_token_hash = node.control_token_hash
        node.control_previous_cert_fingerprint = node.control_cert_fingerprint
        node.control_previous_credential_expires_at = datetime.now(UTC).replace(tzinfo=None) + timedelta(minutes=10)
        node.control_token_hash = hashlib.sha256(new_token.encode()).hexdigest()
        node.control_cert_fingerprint = new_fingerprint
        await session.commit()

    body = {
        "applied_generation": 0,
        "agent_version": "rotation-test",
        "capabilities": [],
    }
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://test",
    ) as client:
        old_pair = await client.post(
            "/api/node/v1/sync",
            json=body,
            headers=_headers(),
        )
        new_pair = await client.post(
            "/api/node/v1/sync",
            json=body,
            headers=_headers(
                fingerprint=new_fingerprint,
                token=new_token,
            ),
        )
        mixed_pair = await client.post(
            "/api/node/v1/sync",
            json=body,
            headers=_headers(
                fingerprint=new_fingerprint,
                token=NODE_TOKEN,
            ),
        )

    assert old_pair.status_code == new_pair.status_code == 200
    assert mixed_pair.status_code == 401

    async with async_session_maker() as session:
        node = await session.get(Server, node_id)
        node.control_previous_credential_expires_at = datetime.now(UTC).replace(tzinfo=None) - timedelta(seconds=1)
        await session.commit()

    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://test",
    ) as client:
        expired_old_pair = await client.post(
            "/api/node/v1/sync",
            json=body,
            headers=_headers(),
        )

    assert expired_old_pair.status_code == 401


async def test_clearing_certificate_identity_deactivates_node(monkeypatch):
    node_id, _ = await _seed_control_node()
    _configure_control(monkeypatch)
    async with async_session_maker() as session:
        node = await session.get(Server, node_id)
        node.control_cert_fingerprint = None
        node.control_previous_cert_fingerprint = None
        await session.commit()

    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://test",
    ) as client:
        response = await client.post(
            "/api/node/v1/sync",
            json={
                "applied_generation": 0,
                "agent_version": "deactivated",
                "capabilities": [],
            },
            headers=_headers(),
        )

    assert response.status_code == 401


async def test_stale_generation_ack_cannot_roll_back_applied_state(monkeypatch):
    node_id, _ = await _seed_control_node()
    _configure_control(monkeypatch)
    async with async_session_maker() as session:
        first = await publish_snapshot(session, node_id, page_size=1)
        await session.commit()
        subscription = (await session.execute(select(Subscription))).scalar_one()
        subscription.is_active = False
        await session.flush()
        second = await publish_snapshot(session, node_id, page_size=1)
        await session.commit()

    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://test",
    ) as client:
        newest = await client.post(
            "/api/node/v1/ack",
            json={
                "generation": second.generation,
                "digest": second.digest,
                "success": True,
            },
            headers=_headers(),
        )
        stale = await client.post(
            "/api/node/v1/ack",
            json={
                "generation": first.generation,
                "digest": first.digest,
                "success": True,
            },
            headers=_headers(),
        )

    assert newest.status_code == stale.status_code == 200
    assert stale.json() == {"status": "duplicate"}
    async with async_session_maker() as session:
        node = await session.get(Server, node_id)
    assert node.applied_generation == second.generation
    assert node.applied_digest == second.digest
