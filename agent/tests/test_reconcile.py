import json

import pytest

from app import connlimit, reconcile, xray
from app.control_models import DesiredSnapshot


def _config() -> dict:
    return {
        "inbounds": [
            {
                "tag": "vless-xhttp",
                "port": 443,
                "protocol": "vless",
                "settings": {
                    "clients": [
                        {"id": "keep", "email": "user_1_sub_1"},
                        {"id": "stale-base", "email": "user_2_sub_2"},
                        {"id": "stale-device", "email": "user_2_sub_2_dev_3"},
                    ]
                },
                "streamSettings": {"network": "xhttp"},
            },
            {
                "tag": "vless-tcp",
                "port": 2053,
                "protocol": "vless",
                "settings": {
                    "clients": [
                        {
                            "id": "keep",
                            "email": "user_1_sub_1",
                            "flow": "xtls-rprx-vision",
                        },
                        {
                            "id": "stale-base",
                            "email": "user_2_sub_2",
                            "flow": "xtls-rprx-vision",
                        },
                        {
                            "id": "stale-device",
                            "email": "user_2_sub_2_dev_3",
                            "flow": "xtls-rprx-vision",
                        },
                    ]
                },
                "streamSettings": {"network": "tcp"},
            },
            {"tag": "api", "protocol": "dokodemo-door", "settings": {}},
        ]
    }


def _snapshot() -> DesiredSnapshot:
    return DesiredSnapshot(
        generation=8,
        digest="8" * 64,
        items=[
            {
                "kind": "client",
                "uuid": "keep",
                "email": "user_1_sub_1",
                "expire_ms": 4_102_444_800_000,
            },
            {
                "kind": "client",
                "uuid": "new-device",
                "email": "user_1_sub_1_dev_4",
                "expire_ms": 4_102_444_800_000,
            },
            {"kind": "conn_limit", "user_id": 1, "limit": 2},
        ],
    )


async def _patch_runtime(monkeypatch, tmp_path):
    config_path = tmp_path / "xray.json"
    config_path.write_text(json.dumps(_config()))
    monkeypatch.setattr(xray.settings, "xray_config_path", str(config_path))
    monkeypatch.setattr(
        reconcile,
        "_APPLIED_STATE_PATH",
        str(tmp_path / "applied-state.json"),
    )
    monkeypatch.setattr(
        reconcile,
        "_PENDING_REVOCATIONS_PATH",
        str(tmp_path / "pending-revocations.json"),
    )
    monkeypatch.setattr(connlimit, "_OVERRIDES_PATH", str(tmp_path / "conn-limits.json"))
    connlimit._overrides.clear()

    additions: list[tuple[str, dict]] = []
    removals: list[tuple[str, str]] = []
    events: list[tuple[str, object]] = []

    async def add(inbound, record):
        additions.append((inbound["tag"], record))
        return True

    async def remove(tag, email):
        removals.append((tag, email))
        return True

    def refresh(config):
        events.append(("refresh", config))

    async def kick(emails):
        events.append(("kick", list(emails)))
        return True

    monkeypatch.setattr(reconcile, "xray_api_add", add)
    monkeypatch.setattr(reconcile, "xray_api_remove", remove)
    monkeypatch.setattr(reconcile.hysteria, "refresh_from_config", refresh)
    monkeypatch.setattr(reconcile.hysteria, "kick", kick)
    monkeypatch.setattr(reconcile, "reload_xray", lambda: None)
    return config_path, additions, removals, events


async def test_preapplied_handoff_rejects_drift_without_changes_or_ack(monkeypatch, tmp_path):
    path, adds, removals, events = await _patch_runtime(monkeypatch, tmp_path)
    initial = path.read_bytes()
    monkeypatch.setattr(xray.settings, "xray_preapplied_through_generation", 8)
    monkeypatch.setattr(reconcile, "reload_xray", lambda: pytest.fail("must not reload"))
    with pytest.raises(reconcile.ReconcileError, match="preapplied"):
        await reconcile.reconcile_snapshot(_snapshot(), observe=False)
    assert path.read_bytes() == initial and not adds and not removals and not events
    assert reconcile.load_applied_state().generation == 0


async def test_preapplied_handoff_records_new_generation_without_live_delta(monkeypatch, tmp_path):
    path, adds, removals, _ = await _patch_runtime(monkeypatch, tmp_path)
    snapshot = _snapshot()
    await reconcile.reconcile_snapshot(snapshot, observe=False)
    initial = path.read_bytes()
    adds.clear()
    removals.clear()
    monkeypatch.setattr(xray.settings, "xray_preapplied_through_generation", 9)
    monkeypatch.setattr(reconcile, "reload_xray", lambda: pytest.fail("must not reload"))
    await reconcile.reconcile_snapshot(snapshot.model_copy(update={"generation": 9}), observe=False)
    assert path.read_bytes() == initial and not adds and not removals
    assert reconcile.load_applied_state().generation == 9


async def test_hot_managed_cascade_withdrawal_does_not_reload_after_ack(monkeypatch, tmp_path):
    path, adds, removals, _ = await _patch_runtime(monkeypatch, tmp_path)
    snapshot = _snapshot()
    await reconcile.reconcile_snapshot(snapshot, observe=False)
    adds.clear()
    removals.clear()
    installed = json.loads(path.read_bytes())
    installed["outbounds"] = [{"tag": "cascade-9-exit-0", "protocol": "vless"}]
    installed["routing"] = {"rules": [{"inboundTag": ["vless-xhttp"], "outboundTag": "cascade-9-exit-0"}]}
    path.write_text(json.dumps(installed))
    monkeypatch.setattr(xray.settings, "xray_preapplied_through_generation", 8)
    monkeypatch.setattr(xray.settings, "xray_require_live_cascade_updates", True)
    monkeypatch.setattr(reconcile, "reload_xray", lambda: pytest.fail("must not reload"))
    with pytest.raises(reconcile.ReconcileError, match="cascade topology change requires live apply"):
        await reconcile.reconcile_snapshot(snapshot.model_copy(update={"generation": 9}), observe=False)
    assert json.loads(path.read_bytes()) == installed and not adds and not removals
    assert reconcile.load_applied_state().generation == 8


async def test_scoped_clients_never_authenticate_on_private_cascade_inbounds(monkeypatch, tmp_path):
    config_path, additions, _, _ = await _patch_runtime(monkeypatch, tmp_path)
    tags = ["vless-in", "vless-in-notes"]
    monkeypatch.setattr(xray.settings, "cascade_entry_tags", tuple(tags))
    config_path.write_text(json.dumps({
        "inbounds": [
            {"tag": tag, "listen": "127.0.0.1", "port": 14443 + i, "protocol": "vless",
             "settings": {"clients": []}, "streamSettings": {
                 "network": "xhttp", "security": "reality", "realitySettings": {"serverNames": [f"n{i}.example.test"]},
                 "sockopt": {"acceptProxyProtocol": True},
             }} for i, tag in enumerate(tags)
        ],
        "outbounds": [{"tag": "block", "protocol": "blackhole"}],
        "routing": {"rules": [{"type": "field", "outboundTag": "block", "inboundTag": tags,
                               "ruleTag": "cascade-entry-default-deny"}]},
    }))
    items = [
        {"kind": "client", "uuid": "owner", "email": "user_1_sub_1", "expire_ms": None},
        {"kind": "scoped_client", "uuid": "subscriber", "email": "user_2_sub_2", "expire_ms": None,
         "inbound_tags": ["vless-in-notes"]},
    ]
    def snapshot():
        return DesiredSnapshot(schema_version=2, generation=8, digest="8" * 64, items=items)

    await reconcile.reconcile_snapshot(snapshot(), observe=False)
    inbounds = json.loads(config_path.read_text())["inbounds"]
    assert [[client["id"] for client in inbound["settings"]["clients"]] for inbound in inbounds] == [
        ["owner"], ["owner", "subscriber"],
    ]
    assert [(tag, record["id"]) for tag, record in additions if record["id"] == "subscriber"] == [
        ("vless-in-notes", "subscriber"),
    ]
    before = config_path.read_bytes()
    items[1]["inbound_tags"] = ["incorrect-tag"]
    with pytest.raises(reconcile.ReconcileError, match="invalid scoped client inbound"):
        await reconcile.reconcile_snapshot(snapshot(), observe=False)
    assert config_path.read_bytes() == before


async def test_policy_rollback_keeps_prechange_clients_and_sniffing(monkeypatch, tmp_path):
    config_path, additions, removals, _events = await _patch_runtime(monkeypatch, tmp_path)
    before = _config()
    before["inbounds"][0]["sniffing"] = {"enabled": True, "destOverride": ["tls"]}
    config_path.write_text(json.dumps(before))
    snapshot = _snapshot()
    snapshot = DesiredSnapshot(
        generation=snapshot.generation,
        digest=snapshot.digest,
        items=[
            *snapshot.items,
            {"kind": "gemini_policy", "policy": {"mode": "dns", "resolver": "https://example.com/dns-query"}},
        ],
    )
    monkeypatch.setattr(reconcile.gemini_policy, "load_policy", lambda: None)
    monkeypatch.setattr(reconcile.gemini_admin_proxy, "load_selection", lambda: ([], None))

    async def reject(candidate, original, *_args):
        assert original == before
        inbound = candidate["inbounds"][0]
        assert inbound["sniffing"]["destOverride"] == ["tls", "quic"]
        assert {record["id"] for record in inbound["settings"]["clients"]} == {"keep", "new-device"}
        raise reconcile.ReconcileError("test reload failure")

    monkeypatch.setattr(reconcile, "_install_gemini_config", reject)
    with pytest.raises(reconcile.ReconcileError, match="test reload failure"):
        await reconcile.reconcile_snapshot(snapshot, observe=False)
    assert json.loads(config_path.read_text()) == before
    assert not additions and not removals


async def test_reconcile_applies_exact_state_and_is_idempotent(monkeypatch, tmp_path):
    config_path, additions, removals, events = await _patch_runtime(
        monkeypatch,
        tmp_path,
    )

    result = await reconcile.reconcile_snapshot(_snapshot(), observe=False)

    assert result.success is True
    assert result.changed is True
    assert result.added == 2
    assert result.removed == 4
    config = json.loads(config_path.read_text())
    vless = [item for item in config["inbounds"] if item["protocol"] == "vless"]
    assert {client["id"] for client in vless[0]["settings"]["clients"]} == {
        "keep",
        "new-device",
    }
    assert all("flow" not in client for client in vless[0]["settings"]["clients"])
    assert all(client["flow"] == "xtls-rprx-vision" for client in vless[1]["settings"]["clients"])
    assert {(tag, record["id"], record.get("flow")) for tag, record in additions} == {
        ("vless-xhttp", "new-device", None),
        ("vless-tcp", "new-device", "xtls-rprx-vision"),
    }
    assert len(removals) == 4
    assert events[-2][0] == "refresh"
    assert events[-1] == (
        "kick",
        ["user_2_sub_2", "user_2_sub_2_dev_3"],
    )
    assert connlimit._overrides == {1: 2}
    applied = reconcile.load_applied_state()
    assert applied.generation == 8
    assert applied.digest == "8" * 64
    assert len(applied.items) == 3

    additions.clear()
    removals.clear()
    events.clear()
    repeated = await reconcile.reconcile_snapshot(_snapshot(), observe=False)
    assert repeated.success is True
    assert repeated.changed is False
    assert additions == removals == events == []


async def test_add_only_refreshes_hysteria_auth_without_restart(monkeypatch, tmp_path):
    config_path, additions, removals, events = await _patch_runtime(
        monkeypatch,
        tmp_path,
    )
    config = json.loads(config_path.read_text())
    for inbound in config["inbounds"]:
        if inbound.get("protocol") == "vless":
            inbound["settings"]["clients"] = [
                client for client in inbound["settings"]["clients"] if client["id"] == "keep"
            ]
    config_path.write_text(json.dumps(config))

    result = await reconcile.reconcile_snapshot(_snapshot(), observe=False)

    assert result.added == 2
    assert result.removed == 0
    assert len(additions) == 2
    assert removals == []
    refreshes = [payload for kind, payload in events if kind == "refresh"]
    assert len(refreshes) == 1
    assert {
        client["id"]
        for inbound in refreshes[0]["inbounds"]
        if inbound.get("protocol") == "vless"
        for client in inbound["settings"]["clients"]
    } == {"keep", "new-device"}
    assert all(kind != "kick" for kind, _ in events)

    events.clear()
    repeated = await reconcile.reconcile_snapshot(_snapshot(), observe=False)
    assert repeated.changed is False
    assert events == []


async def test_large_client_delta_uses_one_verified_reload(monkeypatch, tmp_path):
    _, additions, removals, _ = await _patch_runtime(monkeypatch, tmp_path)
    reloads: list[bool] = []
    monkeypatch.setattr(reconcile.settings, "xray_live_delta_limit", 1)
    monkeypatch.setattr(reconcile, "reload_xray", lambda: reloads.append(True))
    monkeypatch.setattr(reconcile, "wait_for_xray_ready", _true)

    result = await reconcile.reconcile_snapshot(_snapshot(), observe=False)

    assert result.success is True
    assert result.added + result.removed == 6
    assert additions == []
    assert removals == []
    assert reloads == [True]


async def test_observe_reports_diff_without_mutating(monkeypatch, tmp_path):
    config_path, additions, removals, events = await _patch_runtime(
        monkeypatch,
        tmp_path,
    )
    before = config_path.read_bytes()

    result = await reconcile.reconcile_snapshot(_snapshot(), observe=True)

    assert result.success is True
    assert result.observed is True
    assert result.changed is True
    assert config_path.read_bytes() == before
    assert additions == removals == events == []
    assert reconcile.load_applied_state().generation == 0


async def test_failed_live_apply_never_advances_applied_state(monkeypatch, tmp_path):
    _, _, _, _ = await _patch_runtime(monkeypatch, tmp_path)

    async def fail_add(inbound, record):
        return False

    monkeypatch.setattr(reconcile, "xray_api_add", fail_add)
    monkeypatch.setattr(reconcile, "wait_for_xray_ready", _false)

    with pytest.raises(reconcile.ReconcileError, match="live Xray"):
        await reconcile.reconcile_snapshot(_snapshot(), observe=False)

    assert reconcile.load_applied_state().generation == 0


async def test_failed_hysteria_kick_is_retried_for_identical_snapshot(
    monkeypatch,
    tmp_path,
):
    _, _, _, events = await _patch_runtime(monkeypatch, tmp_path)
    monkeypatch.setattr(
        reconcile,
        "_PENDING_REVOCATIONS_PATH",
        str(tmp_path / "pending-revocations.json"),
        raising=False,
    )
    kick_attempts = 0

    async def flaky_kick(emails):
        nonlocal kick_attempts
        kick_attempts += 1
        events.append(("kick", list(emails)))
        return kick_attempts > 1

    monkeypatch.setattr(reconcile.hysteria, "kick", flaky_kick)

    with pytest.raises(reconcile.ReconcileError, match="Hysteria"):
        await reconcile.reconcile_snapshot(_snapshot(), observe=False)

    assert reconcile.load_pending_revocations() == {
        "user_2_sub_2",
        "user_2_sub_2_dev_3",
    }
    assert reconcile.load_applied_state().generation == 0

    result = await reconcile.reconcile_snapshot(_snapshot(), observe=False)

    assert result.success is True
    assert kick_attempts == 2
    assert reconcile.load_pending_revocations() == set()
    assert reconcile.load_applied_state().generation == 8


async def test_startup_retries_only_revocations_absent_from_current_config(
    monkeypatch,
    tmp_path,
):
    config_path = tmp_path / "xray.json"
    config = _config()
    for inbound in config["inbounds"]:
        if inbound.get("protocol") == "vless":
            inbound["settings"]["clients"] = [
                client for client in inbound["settings"]["clients"] if client.get("email") != "user_2_sub_2"
            ]
    config_path.write_text(json.dumps(config))
    monkeypatch.setattr(xray.settings, "xray_config_path", str(config_path))
    monkeypatch.setattr(
        reconcile,
        "_PENDING_REVOCATIONS_PATH",
        str(tmp_path / "pending-revocations.json"),
        raising=False,
    )
    reconcile.save_pending_revocations({"user_2_sub_2"})
    events: list[tuple[str, object]] = []

    monkeypatch.setattr(
        reconcile.hysteria,
        "refresh_from_config",
        lambda current: events.append(("refresh", current)),
    )

    async def kick(emails):
        events.append(("kick", list(emails)))
        return True

    monkeypatch.setattr(reconcile.hysteria, "kick", kick)

    assert await reconcile.retry_pending_revocations() is True
    assert events[0][0] == "refresh"
    assert events[1] == ("kick", ["user_2_sub_2"])
    assert reconcile.load_pending_revocations() == set()


async def _false():
    return False


async def _true():
    return True


async def test_verified_reload_fallback_can_advance_applied_state(
    monkeypatch,
    tmp_path,
):
    _, _, _, _ = await _patch_runtime(monkeypatch, tmp_path)

    async def fail_add(inbound, record):
        return False

    reloads: list[bool] = []
    monkeypatch.setattr(reconcile, "xray_api_add", fail_add)
    monkeypatch.setattr(
        reconcile,
        "reload_xray",
        lambda: reloads.append(True),
    )
    monkeypatch.setattr(reconcile, "wait_for_xray_ready", _true)

    result = await reconcile.reconcile_snapshot(_snapshot(), observe=False)

    assert result.success is True
    assert reloads == [True]
    assert reconcile.load_applied_state().generation == 8


async def test_cached_snapshot_expires_clients_without_new_generation(
    monkeypatch,
    tmp_path,
):
    config_path, _, _, _ = await _patch_runtime(monkeypatch, tmp_path)
    snapshot = DesiredSnapshot(
        generation=9,
        digest="9" * 64,
        items=[
            {
                "kind": "client",
                "uuid": "keep",
                "email": "user_1_sub_1",
                "expire_ms": 2_000,
            }
        ],
    )
    monkeypatch.setattr(reconcile, "wait_for_xray_ready", _true)

    await reconcile.reconcile_snapshot(
        snapshot,
        observe=False,
        now_ms=1_000,
    )
    await reconcile.reconcile_snapshot(
        snapshot,
        observe=False,
        now_ms=3_000,
    )

    config = json.loads(config_path.read_text())
    clients = config["inbounds"][0]["settings"]["clients"]
    assert clients == []


async def test_lifetime_client_without_expiry_is_never_expired(monkeypatch, tmp_path):
    config_path, _, _, _ = await _patch_runtime(monkeypatch, tmp_path)
    snapshot = DesiredSnapshot(
        generation=10,
        digest="a" * 64,
        items=[{"kind": "client", "uuid": "forever", "email": "user_1_sub_1", "expire_ms": None}],
    )
    monkeypatch.setattr(reconcile, "wait_for_xray_ready", _true)

    await reconcile.reconcile_snapshot(snapshot, observe=False, now_ms=1_000)
    # Arbitrarily far in the future: still authorized.
    await reconcile.reconcile_snapshot(snapshot, observe=False, now_ms=10**18)

    config = json.loads(config_path.read_text())
    clients = config["inbounds"][0]["settings"]["clients"]
    assert [client["id"] for client in clients] == ["forever"]


def test_replace_overrides_replaces_and_persists_complete_map(monkeypatch, tmp_path):
    path = tmp_path / "conn-limits.json"
    monkeypatch.setattr(connlimit, "_OVERRIDES_PATH", str(path))
    connlimit._overrides = {99: 9}

    connlimit.replace_overrides({1: 2, 2: 0})

    assert connlimit._overrides == {1: 2, 2: 0}
    assert json.loads(path.read_text()) == {"1": 2, "2": 0}


def test_corrupt_applied_state_recovers_as_unapplied(monkeypatch, tmp_path):
    path = tmp_path / "applied-state.json"
    path.write_text("{truncated")
    monkeypatch.setattr(reconcile, "_APPLIED_STATE_PATH", str(path))

    state = reconcile.load_applied_state()

    assert state.generation == 0
    assert state.digest is None
    assert state.items == []


def test_interrupted_atomic_state_write_preserves_previous_file(
    monkeypatch,
    tmp_path,
):
    path = tmp_path / "applied-state.json"
    previous = b'{"generation":1,"digest":null,"items":[]}'
    path.write_bytes(previous)

    def interrupted(_source, _target):
        raise OSError("simulated interruption")

    monkeypatch.setattr(reconcile.os, "replace", interrupted)

    with pytest.raises(OSError, match="simulated"):
        reconcile._atomic_write_json(
            str(path),
            {"generation": 2, "digest": "2" * 64, "items": []},
        )

    assert path.read_bytes() == previous
    assert list(tmp_path.glob(".control-state-*.tmp")) == []


def _config_with_cdn() -> dict:
    config = _config()
    config["inbounds"].insert(
        2,
        {
            "tag": xray.CDN_INBOUND_TAG,
            "port": 8443,
            "protocol": "vless",
            "settings": {"clients": [{"id": "keep", "email": "user_1_sub_1_cdn"}]},
            "streamSettings": {"network": "xhttp", "security": "tls"},
        },
    )
    return config


async def test_rekeyed_subscriber_on_the_cdn_inbound_is_not_revoked(monkeypatch, tmp_path):
    # A subscriber whose key changes is removed and re-added on every inbound,
    # including the CDN one under "<email>_cdn". That must not journal a
    # revocation: the subscriber is still authorized, so it could never clear.
    config_path, _additions, _removals, events = await _patch_runtime(monkeypatch, tmp_path)
    config_path.write_text(json.dumps(_config_with_cdn()))
    snapshot = DesiredSnapshot(
        generation=9,
        digest="9" * 64,
        items=[{"kind": "client", "uuid": "rekeyed", "email": "user_1_sub_1", "expire_ms": None}],
    )

    result = await reconcile.reconcile_snapshot(snapshot, observe=False)

    assert result.success is True
    assert reconcile.load_pending_revocations() == set()
    assert reconcile.load_applied_state().generation == 9
    # Only the subscriber that really lost access is kicked.
    assert events[-1] == ("kick", ["user_2_sub_2", "user_2_sub_2_dev_3"])
    cdn = next(i for i in json.loads(config_path.read_text())["inbounds"] if i["tag"] == xray.CDN_INBOUND_TAG)
    assert cdn["settings"]["clients"] == [{"id": "rekeyed", "email": "user_1_sub_1_cdn"}]


async def test_a_suffixed_journal_entry_no_longer_blocks_reconcile(monkeypatch, tmp_path):
    # The state a node was left in by the old bookkeeping: the CDN variant of
    # an authorized subscriber stuck in the journal, failing every reconcile.
    config_path, _additions, _removals, _events = await _patch_runtime(monkeypatch, tmp_path)
    config_path.write_text(json.dumps(_config_with_cdn()))
    reconcile.save_pending_revocations({"user_1_sub_1_cdn"})

    result = await reconcile.reconcile_snapshot(_snapshot(), observe=False)

    assert result.success is True
    assert reconcile.load_applied_state().generation == 8
    assert reconcile.load_pending_revocations() == set()
