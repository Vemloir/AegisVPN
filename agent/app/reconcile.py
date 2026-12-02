import asyncio
import json
import os
import tempfile
import time
from dataclasses import dataclass

from . import cascade, connlimit, gemini_admin_proxy, gemini_policy, hysteria
from .config import settings
from .control_models import (
    AppliedState,
    DesiredCascadeRoute,
    DesiredCascadeService,
    DesiredClient,
    DesiredConnLimit,
    DesiredGeminiAdminProxy,
    DesiredGeminiPolicy,
    DesiredScopedClient,
    DesiredSnapshot,
)
from .xray import (
    base_email,
    build_client_record,
    config_lock,
    get_xray_config,
    list_vless_inbounds,
    reload_xray,
    save_xray_config,
    wait_for_xray_ready,
    xray_api_add,
    xray_api_remove,
)

_APPLIED_STATE_PATH = "/data/node-control/applied-state.json"
_PENDING_REVOCATIONS_PATH = "/data/node-control/pending-revocations.json"


class ReconcileError(RuntimeError):
    pass


@dataclass(frozen=True, slots=True)
class ReconcileResult:
    success: bool
    changed: bool
    observed: bool
    added: int
    removed: int


def load_applied_state() -> AppliedState:
    try:
        with open(_APPLIED_STATE_PATH) as file:
            return AppliedState.model_validate_json(file.read())
    except (OSError, ValueError):
        return AppliedState(generation=0, digest=None)


def _atomic_write_json(path: str, payload: dict) -> None:
    directory = os.path.dirname(path) or "."
    os.makedirs(directory, mode=0o700, exist_ok=True)
    fd, temporary_path = tempfile.mkstemp(
        prefix=".control-state-",
        suffix=".tmp",
        dir=directory,
    )
    try:
        with os.fdopen(fd, "w") as file:
            json.dump(
                payload,
                file,
                sort_keys=True,
                separators=(",", ":"),
            )
            file.flush()
            os.fsync(file.fileno())
        os.chmod(temporary_path, 0o600)
        os.replace(temporary_path, path)
        directory_fd = os.open(directory, os.O_RDONLY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    finally:
        try:
            os.remove(temporary_path)
        except FileNotFoundError:
            pass


def save_applied_state(state: AppliedState) -> None:
    _atomic_write_json(
        _APPLIED_STATE_PATH,
        state.model_dump(mode="json"),
    )


def load_pending_revocations() -> set[str]:
    try:
        with open(_PENDING_REVOCATIONS_PATH) as file:
            payload = json.load(file)
    except FileNotFoundError:
        return set()
    except (OSError, ValueError, TypeError) as exc:
        raise ReconcileError("invalid pending revocations journal") from exc
    emails = payload.get("emails") if isinstance(payload, dict) else None
    if not isinstance(emails, list) or not all(isinstance(email, str) and email for email in emails):
        raise ReconcileError("invalid pending revocations journal")
    # Kept in subscriber emails. An entry written with the CDN inbound's suffix
    # could never clear (the subscriber stays configured under the bare email,
    # the desired state never names the suffixed one) and blocked every later
    # reconcile; read it as the subscriber it stands for.
    return {base_email(email) for email in emails}


def save_pending_revocations(values: set[str]) -> None:
    _atomic_write_json(
        _PENDING_REVOCATIONS_PATH,
        {"emails": sorted(values)},
    )


def _configured_emails(config: dict) -> set[str]:
    """Subscribers still authorized somewhere, by their bare email."""
    return {
        base_email(str(email))
        for inbound in list_vless_inbounds(config)
        for record in inbound.get("settings", {}).get("clients", [])
        if (email := record.get("email"))
    }


async def retry_pending_revocations(config: dict | None = None) -> bool:
    """Retry durable Hysteria kicks that are safe under current auth state.

    An email still present in the current Xray config is authorized and must not
    be cleared from the journal by a kick: it could immediately reconnect. Such
    entries remain pending until an authoritative reconcile removes them or a
    newer desired state explicitly re-authorizes them.
    """
    pending = load_pending_revocations()
    if not pending:
        return True
    current = config if config is not None else await get_xray_config()
    hysteria.refresh_from_config(current)
    safe_to_kick = pending - _configured_emails(current)
    if safe_to_kick and not await hysteria.kick(sorted(safe_to_kick)):
        return False
    remaining = pending - safe_to_kick
    save_pending_revocations(remaining)
    return not remaining


def _record_projection(record: dict) -> dict:
    projected = {
        "id": record.get("id"),
        "email": record.get("email"),
    }
    if record.get("flow"):
        projected["flow"] = record["flow"]
    return projected


def _desired_parts(
    snapshot: DesiredSnapshot,
    *,
    now_ms: int,
) -> tuple[list[DesiredClient | DesiredScopedClient], dict[int, int], list[DesiredCascadeRoute]]:
    clients: list[DesiredClient | DesiredScopedClient] = []
    routes: list[DesiredCascadeRoute] = []
    for item in snapshot.items:
        if isinstance(item, (DesiredClient, DesiredScopedClient)) and (item.expire_ms is None or item.expire_ms > now_ms):
            if isinstance(item, DesiredScopedClient) and (
                snapshot.schema_version < 2 or not settings.cascade_entry_tags
                or not set(item.inbound_tags).issubset(settings.cascade_entry_tags)
                or len(item.inbound_tags) != len(set(item.inbound_tags))
            ):
                raise ReconcileError("invalid scoped client inbound")
            clients.append(item)
        elif isinstance(item, DesiredCascadeService):
            clients.append(
                DesiredClient(
                    kind="client",
                    uuid=item.uuid,
                    email=item.email,
                    expire_ms=None,  # a cascade service link never expires
                )
            )
        elif isinstance(item, DesiredCascadeRoute):
            routes.append(item)
    aliases = {
        route.route_id: route.inbound_tags
        for route in routes
        if len(route.inbound_tags) == 1 and route.inbound_tags[0] in settings.cascade_shared_inbounds.values()
    }
    for client in clients:
        if client.email.startswith("route_"):
            match = cascade.ALIAS_EMAIL.fullmatch(client.email)
            if (not match or not isinstance(client, DesiredScopedClient)
                    or client.inbound_tags != aliases.get(int(match[1]))):
                raise ReconcileError("invalid shared cascade credential scope")
    overrides = {item.user_id: item.limit for item in snapshot.items if isinstance(item, DesiredConnLimit)}
    return clients, overrides, routes


async def _install_gemini_config(
    config: dict, original: dict, policy: dict | None, admin_users: list[str] | None = None,
    admin_port: int | None = None,
) -> None:
    # Validate the entire candidate before changing the live file. Never expose
    # config contents (keys, relay credentials) in control-plane errors.
    fd, path = tempfile.mkstemp(prefix=".gemini-test-", suffix=".json", dir=os.path.dirname(settings.xray_config_path))
    try:
        with os.fdopen(fd, "w") as file:
            json.dump(config, file)
        process = await asyncio.create_subprocess_exec(
            "xray", "run", "-test", "-config", path,
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
        )
        try:
            code = await asyncio.wait_for(process.wait(), timeout=15)
        except BaseException:
            if process.returncode is None:
                process.kill()
            await process.wait()
            raise
        if code:
            raise ReconcileError("Gemini candidate rejected by Xray")
    finally:
        os.unlink(path)
    previous_policy = gemini_policy.load_policy()
    previous_selection_exists = gemini_admin_proxy.USERS_PATH.exists()
    previous_users, previous_port = gemini_admin_proxy.load_selection()
    try:
        if policy is not None:
            _atomic_write_json(str(gemini_policy.POLICY_PATH), policy)
        if admin_users is not None:
            _atomic_write_json(str(gemini_admin_proxy.USERS_PATH), {"users": admin_users, "port": admin_port})
        await save_xray_config(config)
        reload_xray()
        if not await wait_for_xray_ready():
            raise ReconcileError("Gemini apply readiness failed")
    except BaseException:
        if admin_users is not None:
            if previous_selection_exists:
                _atomic_write_json(str(gemini_admin_proxy.USERS_PATH), {"users": previous_users, "port": previous_port})
            else:
                gemini_admin_proxy.USERS_PATH.unlink(missing_ok=True)
        if previous_policy is None:
            gemini_policy.POLICY_PATH.unlink(missing_ok=True)
        else:
            _atomic_write_json(str(gemini_policy.POLICY_PATH), previous_policy)
        await save_xray_config(original)
        reload_xray()
        if not await wait_for_xray_ready():
            raise ReconcileError("Gemini rollback readiness failed") from None
        raise


async def reconcile_snapshot(
    snapshot: DesiredSnapshot,
    *,
    observe: bool,
    now_ms: int | None = None,
) -> ReconcileResult:
    effective_now_ms = now_ms if now_ms is not None else time.time_ns() // 1_000_000
    desired_clients, desired_overrides, desired_routes = _desired_parts(
        snapshot,
        now_ms=effective_now_ms,
    )

    async with config_lock:
        config = await get_xray_config()
        # Policy overlays replace the sections they change. Client updates
        # below do the same so rollback can retain the original by reference.
        original = config.copy()
        policies = [item.policy for item in snapshot.items if isinstance(item, DesiredGeminiPolicy)]
        if len(policies) > 1:
            raise ReconcileError("Duplicate Gemini policy")
        admin_items = [item for item in snapshot.items if isinstance(item, DesiredGeminiAdminProxy)]
        if len(admin_items) > 1:
            raise ReconcileError("Duplicate admin Gemini proxy policy")
        # Restrict to currently authorized, non-expired identities even when
        # replaying a cached snapshot during a control-plane outage.
        active_emails = {client.email for client in desired_clients}
        admin_users = sorted(set(admin_items[0].users) & active_emails) if admin_items else []
        admin_port = admin_items[0].port if admin_users else None
        if settings.cascade_limit_tags:
            if settings.cascade_direct_entry:
                cascade.direct_entry_inbounds(config)
            else:
                cascade.entry_inbounds(config, settings.cascade_entry_tags, settings.cascade_shared_inbounds)
            if policies or admin_users:
                raise ReconcileError("node-wide Gemini policy is not allowed on a cascade entry")
        if policies:
            gemini_policy.apply_policy(config, policies[0])
        gemini_admin_proxy.apply(config, admin_users, admin_port)
        gemini_changed = config != original
        policy_changed = (gemini_changed
                          or (bool(policies) and gemini_policy.load_policy() != policies[0])
                          or gemini_admin_proxy.load_selection() != (admin_users, admin_port))
        desired_emails = {client.email for client in desired_clients}
        pending_revocations = load_pending_revocations()
        effective_pending = pending_revocations - desired_emails
        cascade_changed = cascade.apply_cascade_routes(config, desired_routes, shared=settings.cascade_shared_inbounds)
        additions: list[tuple[dict, dict]] = []
        removals: list[tuple[str, str]] = []
        removed_emails: set[str] = set()
        config_changed = cascade_changed or gemini_changed

        inbounds = config.get("inbounds", [])
        updated_inbounds = None
        original_by_prepared = {new: old for old, new in settings.cascade_shared_inbounds.items()}
        for index, inbound in enumerate(inbounds):
            if inbound.get("protocol") != "vless":
                continue
            inbound_settings = inbound.get("settings", {})
            existing = inbound_settings.get("clients", [])
            desired_records = [
                build_client_record(item.uuid, item.email, inbound)
                for item in desired_clients
                if (
                    not isinstance(item, DesiredScopedClient) or inbound.get("tag") in item.inbound_tags
                    or original_by_prepared.get(inbound.get("tag")) in item.inbound_tags
                )
            ]
            identical = existing == desired_records
            if not identical or "clients" not in inbound_settings:
                if updated_inbounds is None:
                    updated_inbounds = inbounds.copy()
                updated_inbounds[index] = {
                    **inbound,
                    "settings": {**inbound_settings, "clients": desired_records},
                }
            if identical:
                continue
            config_changed = True
            existing_by_uuid = {record.get("id"): record for record in existing if record.get("id")}
            desired_by_uuid = {record["id"]: record for record in desired_records}

            for uuid, record in existing_by_uuid.items():
                desired_record = desired_by_uuid.get(uuid)
                if desired_record is not None and _record_projection(record) == desired_record:
                    continue
                email = record.get("email")
                tag = inbound.get("tag")
                if tag and email:
                    removals.append((tag, email))
                    # Compared with the desired (bare) emails below.
                    removed_emails.add(base_email(email))

            for uuid, desired_record in desired_by_uuid.items():
                existing_record = existing_by_uuid.get(uuid)
                if existing_record is not None and _record_projection(existing_record) == desired_record:
                    continue
                additions.append((inbound, desired_record))

        if updated_inbounds is not None:
            config["inbounds"] = updated_inbounds

        override_changed = dict(connlimit._overrides) != desired_overrides
        previous = load_applied_state()
        state_changed = (
            previous.generation != snapshot.generation
            or previous.digest != snapshot.digest
            or previous.items != snapshot.items
        )
        changed = (
            config_changed
            or policy_changed
            or override_changed
            or state_changed
            or bool(effective_pending)
            or effective_pending != pending_revocations
        )
        result = ReconcileResult(
            success=True,
            changed=changed,
            observed=observe,
            added=len(additions),
            removed=len(removals),
        )
        if observe or not changed:
            return result
        if settings.xray_require_live_cascade_updates and cascade_changed:
            raise ReconcileError("cascade topology change requires live apply; Xray left running")
        if previous.generation < settings.xray_preapplied_through_generation and (config_changed or policy_changed):
            raise ReconcileError("preapplied configuration differs; Xray left running")

        newly_revoked = removed_emails - desired_emails
        pending_revocations = effective_pending | newly_revoked
        if pending_revocations != load_pending_revocations():
            save_pending_revocations(pending_revocations)

        if policy_changed:
            await _install_gemini_config(config, original, policies[0] if policies else None, admin_users, admin_port)
        elif config_changed:
            await save_xray_config(config)
        if config_changed:
            hysteria.refresh_from_config(config)

        live_delta_size = len(removals) + len(additions)
        use_live_api = not policy_changed and not cascade_changed and live_delta_size <= max(0, settings.xray_live_delta_limit)
        api_ok = use_live_api
        if use_live_api:
            for tag, email in removals:
                if not await xray_api_remove(tag, email):
                    api_ok = False
            for inbound, record in additions:
                if not await xray_api_add(inbound, record):
                    api_ok = False
        if not api_ok and not policy_changed:
            reload_xray()
            if not await wait_for_xray_ready():
                raise ReconcileError("live Xray reconciliation failed")

        if pending_revocations and not await retry_pending_revocations(config):
            raise ReconcileError("Hysteria session removal failed")

        try:
            if override_changed:
                connlimit.replace_overrides(desired_overrides)
            save_applied_state(
                AppliedState(
                    schema_version=snapshot.schema_version,
                    generation=snapshot.generation,
                    digest=snapshot.digest,
                    items=snapshot.items,
                )
            )
        except OSError as exc:
            raise ReconcileError("failed to persist applied control state") from exc
        return result
