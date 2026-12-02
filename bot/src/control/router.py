import asyncio
from datetime import UTC, datetime, timedelta
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Response, status
from sqlalchemy import and_, bindparam, select, update
from sqlalchemy.orm import load_only

from src.control.auth import authenticate_node
from src.control.certificates import load_cdn_certificate_bundle, load_hy2_certificate_bundle
from src.control.schemas import (
    NodeAckRequest,
    NodeControlResult,
    NodeSyncRequest,
    NodeTelemetryRequest,
    SnapshotManifest,
    SnapshotPage,
)
from src.control.state import (
    canonical_json,
    prune_acknowledged_snapshots,
    publish_snapshot,
)
from src.core.config import settings
from src.core.database import async_session_maker
from src.models import (
    NodeSnapshot,
    NodeSnapshotPage,
    NodeTelemetry,
    Server,
    SubscriptionServer,
)
from src.services.cascade_service import record_cascade_ack

router = APIRouter(prefix="/api/node/v1", tags=["node-control"])


def _utcnow() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


@router.get("/hy2-certificate")
async def get_hy2_certificate(
    response: Response,
    node: Server = Depends(authenticate_node),
) -> dict:
    response.headers["Cache-Control"] = "no-store"
    if not node.hy2_capable:
        raise HTTPException(
            status_code=404,
            detail="Hy2 is disabled",
            headers={"Cache-Control": "no-store"},
        )
    certificate_root = Path(settings.node_hy2_certificate_dir)
    node_certificate_root = certificate_root / f"node-{node.id}"
    async with async_session_maker() as session:
        other_nodes = (
            await session.execute(
                select(Server.id, Server.hy2_sni).where(
                    Server.id != node.id,
                    Server.is_active.is_(True),
                    Server.hy2_enabled.is_(True),
                )
            )
        ).all()
    matching_node_ids = [server_id for server_id, hy2_sni in other_nodes if hy2_sni == node.hy2_sni]
    if matching_node_ids and not node_certificate_root.is_dir():
        raise HTTPException(
            status_code=409,
            detail="Per-node Hy2 certificate required",
            headers={"Cache-Control": "no-store"},
        )
    bundle_root = node_certificate_root if node_certificate_root.is_dir() else certificate_root
    try:
        bundle = load_hy2_certificate_bundle(bundle_root)
    except (OSError, ValueError, UnicodeDecodeError):
        raise HTTPException(
            status_code=503,
            detail="Hy2 certificate is unavailable",
            headers={"Cache-Control": "no-store"},
        ) from None
    if bundle.hostname != (node.hy2_sni or "").strip().lower():
        raise HTTPException(
            status_code=409,
            detail="Hy2 hostname mismatch",
            headers={"Cache-Control": "no-store"},
        )
    for other_node_id, _ in other_nodes:
        other_root = certificate_root / f"node-{other_node_id}"
        if not other_root.is_dir():
            continue
        try:
            other_bundle = load_hy2_certificate_bundle(other_root)
        except (OSError, ValueError, UnicodeDecodeError):
            continue
        if other_bundle.fingerprint == bundle.fingerprint:
            raise HTTPException(
                status_code=409,
                detail="Hy2 certificate is shared by multiple nodes",
                headers={"Cache-Control": "no-store"},
            )
    return {
        "certificate": bundle.certificate,
        "private_key": bundle.private_key,
        "hostname": bundle.hostname,
        "fingerprint": bundle.fingerprint,
        "not_after": bundle.not_after.isoformat(),
    }


# The primary key of node_snapshots covers the latest-generation lookup.
# Read only heartbeat fields and the manifest; never load the snapshot pages
# or the full server row on every idle long-poll tick.
_LATEST_GENERATION = (
    select(NodeSnapshot.generation)
    .where(NodeSnapshot.server_id == Server.id)
    .order_by(NodeSnapshot.generation.desc())
    .limit(1)
    .correlate(Server)
    .scalar_subquery()
)
_SYNC_STATE = (
    select(Server, NodeSnapshot)
    .options(
        load_only(Server.control_mode, Server.control_last_seen_at, Server.control_agent_version,
                  Server.control_capabilities)
    )
    .outerjoin(NodeSnapshot, and_(NodeSnapshot.server_id == Server.id, NodeSnapshot.generation == _LATEST_GENERATION))
    .where(Server.id == bindparam("node_id"))
)


@router.post("/sync", response_model=SnapshotManifest)
async def sync_node(
    request: NodeSyncRequest,
    node: Server = Depends(authenticate_node),
) -> SnapshotManifest | Response:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + max(0.0, settings.node_control_long_poll_seconds)
    capabilities = {"features": sorted(set(request.capabilities))}

    while True:
        async with async_session_maker() as session:
            row = (await session.execute(_SYNC_STATE, {"node_id": node.id})).one_or_none()
            if row is None or row[0].control_mode not in {"observe", "pull"}:
                raise HTTPException(status_code=401, detail="Inactive node")
            current, snapshot = row
            now = _utcnow()
            heartbeat_due = current.control_last_seen_at is None or (
                now - current.control_last_seen_at
                >= timedelta(seconds=max(1.0, settings.node_control_heartbeat_seconds))
            )
            if heartbeat_due:
                current.control_last_seen_at = now
            version_changed = current.control_agent_version != request.agent_version
            if version_changed:
                current.control_agent_version = request.agent_version
            capabilities_changed = current.control_capabilities != capabilities
            if capabilities_changed:
                current.control_capabilities = capabilities

            publish = snapshot is None or capabilities_changed
            if publish:
                snapshot = await publish_snapshot(
                    session,
                    current.id,
                    page_size=settings.node_control_page_size,
                )
            if heartbeat_due or version_changed or publish:
                await session.commit()

        if snapshot.generation > request.applied_generation or request.applied_digest != snapshot.digest:
            return SnapshotManifest(
                schema_version=snapshot.schema_version,
                generation=snapshot.generation,
                digest=snapshot.digest,
                item_count=snapshot.item_count,
                page_count=snapshot.page_count,
                page_size=snapshot.page_size,
            )

        remaining = deadline - loop.time()
        if remaining <= 0:
            return Response(status_code=status.HTTP_204_NO_CONTENT)
        await asyncio.sleep(min(settings.node_control_poll_interval_seconds, remaining))


@router.get(
    "/snapshots/{generation}/pages/{page_index}",
    response_model=SnapshotPage,
)
async def get_snapshot_page(
    generation: int,
    page_index: int,
    node: Server = Depends(authenticate_node),
) -> SnapshotPage:
    async with async_session_maker() as session:
        page = await session.get(
            NodeSnapshotPage,
            {
                "server_id": node.id,
                "generation": generation,
                "page_index": page_index,
            },
        )
    if page is None:
        raise HTTPException(status_code=404, detail="Snapshot page not found")
    return SnapshotPage(
        schema_version=page.schema_version,
        generation=page.generation,
        page_index=page.page_index,
        page_digest=page.page_digest,
        items=page.items,
    )


@router.get("/cdn-certificate")
async def get_cdn_certificate(
    response: Response,
    node: Server = Depends(authenticate_node),
) -> dict:
    """The certificate for this node's CDN origin hostname.

    Looked up in ``node-<id>/`` first, then in the shared root, so one wildcard
    for the origin domain can serve every node while a node can still be given
    its own pair.
    """
    response.headers["Cache-Control"] = "no-store"
    no_store = {"Cache-Control": "no-store"}
    hostname = (node.cdn_origin_host or "").strip().lower()
    if not node.cdn_port or not hostname:
        raise HTTPException(status_code=404, detail="CDN origin is disabled", headers=no_store)
    certificate_root = Path(settings.node_cdn_certificate_dir)
    node_root = certificate_root / f"node-{node.id}"
    bundle_root = node_root if node_root.is_dir() else certificate_root
    try:
        bundle = load_cdn_certificate_bundle(bundle_root, hostname)
    except (OSError, ValueError, UnicodeDecodeError):
        raise HTTPException(status_code=503, detail="CDN certificate is unavailable", headers=no_store) from None
    return {
        "certificate": bundle.certificate,
        "private_key": bundle.private_key,
        "hostname": bundle.hostname,
        "fingerprint": bundle.fingerprint,
        "not_after": bundle.not_after.isoformat(),
    }


@router.post("/ack", response_model=NodeControlResult)
async def acknowledge_snapshot(
    request: NodeAckRequest,
    node: Server = Depends(authenticate_node),
) -> NodeControlResult:
    async with async_session_maker() as session:
        snapshot = await session.get(
            NodeSnapshot,
            {"server_id": node.id, "generation": request.generation},
        )
        current = await session.get(Server, node.id)
        if snapshot is None or current is None:
            raise HTTPException(status_code=404, detail="Snapshot not found")
        if not hmac_digest_matches(snapshot.digest, request.digest):
            raise HTTPException(status_code=409, detail="Snapshot digest mismatch")

        current.control_last_seen_at = _utcnow()
        if not request.success:
            current.control_last_error = request.error or "reconciliation failed"
            await session.commit()
            return NodeControlResult(status="error-recorded")

        if request.generation < int(current.applied_generation or 0):
            await session.commit()
            return NodeControlResult(status="duplicate")
        if request.generation == int(current.applied_generation or 0):
            await session.commit()
            return NodeControlResult(status="duplicate")

        current.applied_generation = request.generation
        current.applied_digest = request.digest
        current.control_last_reconciled_at = _utcnow()
        current.control_last_error = None
        await record_cascade_ack(
            session,
            server_id=node.id,
            generation=request.generation,
        )
        await prune_acknowledged_snapshots(
            session,
            node.id,
            request.generation,
        )
        await session.execute(
            update(SubscriptionServer).where(SubscriptionServer.server_id == node.id).values(is_synced=True)
        )
        await session.commit()
    return NodeControlResult(status="ok")


def hmac_digest_matches(expected: str, actual: str) -> bool:
    import hmac

    return hmac.compare_digest(expected, actual)


@router.post("/telemetry", response_model=NodeControlResult)
async def receive_telemetry(
    request: NodeTelemetryRequest,
    node: Server = Depends(authenticate_node),
) -> NodeControlResult:
    if len(canonical_json(request.payload)) > settings.node_control_max_telemetry_bytes:
        raise HTTPException(status_code=413, detail="Telemetry payload too large")

    async with async_session_maker() as session:
        current = await session.get(Server, node.id)
        if current is None:
            raise HTTPException(status_code=401, detail="Inactive node")
        current.control_last_seen_at = _utcnow()
        telemetry = await session.get(NodeTelemetry, node.id)
        if telemetry is not None and request.sequence <= telemetry.sequence:
            await session.commit()
            return NodeControlResult(status="duplicate")
        if telemetry is None:
            telemetry = NodeTelemetry(
                server_id=node.id,
                sequence=request.sequence,
                payload=request.payload,
                received_at=_utcnow(),
            )
            session.add(telemetry)
        else:
            telemetry.sequence = request.sequence
            telemetry.payload = request.payload
            telemetry.received_at = _utcnow()
        await session.commit()
    return NodeControlResult(status="ok")
