import importlib.util
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from src.control.state import latest_snapshot, publish_snapshot
from src.core.config import settings
from src.models import Base, NodeTelemetry, Server, Subscription, SubscriptionServer, User
from src.services.subscription_service import SubscriptionService


async def test_owner_preview_is_ack_gated_and_private(monkeypatch):
    path = Path(__file__).resolve().parents[2] / "deploy/vps/onboard_location_preview.py"
    spec = importlib.util.spec_from_file_location("onboard_location_preview_worker", path)
    assert spec and spec.loader
    worker = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(worker)
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(worker, "async_session_maker", sessions)
    monkeypatch.setattr(settings, "admin_ids", [41])
    monkeypatch.setattr(settings, "preview_tg_ids", [41, 42])
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        now = datetime.now(UTC).replace(tzinfo=None)
        async with sessions() as s:
            first, other = User(tg_id=41), User(tg_id=42)
            node = Server(
                name="Japan | Tokyo",
                flag="",
                host="jp.notes.example.com",
                port=443,
                public_key="pub",
                short_id="sid",
                agent_url="http://203.0.113.10:8444",
                agent_token="x",
                hidden_from_subscription=True,
                access_mode="restricted",
                control_mode="pull",
                control_last_seen_at=now,
            )
            s.add_all([first, other, node])
            await s.flush()
            start = {"plan_days": 30, "is_active": True, "started_at": now, "expires_at": now + timedelta(days=1)}
            a = Subscription(user_id=first.id, sub_token="owner-token", client_uuid="owner-uuid", **start)
            b = Subscription(user_id=other.id, sub_token="another-tester", client_uuid="other-uuid", **start)
            s.add_all(
                [
                    a,
                    b,
                    NodeTelemetry(
                        server_id=node.id,
                        sequence=1,
                        payload={
                            "subscription_templates": [
                                {
                                    "profile": "safe",
                                    "host": node.host,
                                    "port": 443,
                                    "query": [
                                        ["type", "xhttp"],
                                        ["security", "reality"],
                                        ["sni", node.host],
                                        ["pbk", node.public_key],
                                        ["sid", node.short_id],
                                        ["path", "/notes"],
                                    ],
                                }
                            ]
                        },
                    ),
                ]
            )
            await s.flush()
            snap = await publish_snapshot(s, node.id, page_size=20)
            node.applied_generation, node.applied_digest = snap.generation, snap.digest
            await s.commit()
            params = (node.id, node.host, node.host, a.id)
        assert (await worker.owner_preview("enroll", *params))["status"] == "enrolled-hidden"
        with pytest.raises(ValueError, match="exact current ACK"):
            await worker.owner_preview("publish", *params)
        async with sessions() as s:
            n = await s.get(Server, node.id)
            assert n.hidden_from_subscription and n.preview_only
            assert await SubscriptionService._collect_links(s, a.sub_token) == []
            snap = await latest_snapshot(s, node.id)
            n.applied_generation, n.applied_digest = snap.generation, snap.digest
            (await s.get(SubscriptionServer, (a.id, node.id))).is_synced = True
            await s.commit()
        assert (await worker.owner_preview("publish", *params))["status"] == "owner-preview"
        assert (await worker.owner_preview("publish", *params))["status"] == "owner-preview"
        async with sessions() as s:
            (actual,) = await SubscriptionService._collect_links(s, a.sub_token)
            assert actual[0].id == node.id
            assert await SubscriptionService._collect_links(s, b.sub_token) == []
    finally:
        await engine.dispose()
