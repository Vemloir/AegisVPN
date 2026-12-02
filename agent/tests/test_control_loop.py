import asyncio

from app import control_loop as loop_module
from app import reconcile as reconcile_module
from app.control_models import AppliedState, DesiredSnapshot
from app.reconcile import ReconcileResult


def _snapshot() -> DesiredSnapshot:
    return DesiredSnapshot(
        generation=3,
        digest="3" * 64,
        items=[
            {
                "kind": "client",
                "uuid": "30000000-0000-0000-0000-000000000001",
                "email": "user_1_sub_1",
                "expire_ms": 4_102_444_800_000,
            }
        ],
    )


class FakeClient:
    def __init__(self, *, snapshot=None, stop_event=None, failures=0):
        self.snapshot = snapshot
        self.stop_event = stop_event
        self.failures = failures
        self.sync_calls = 0
        self.acks: list[dict] = []
        self.telemetry: list[dict] = []
        self.closed = False

    async def sync(self, applied):
        self.sync_calls += 1
        if self.sync_calls <= self.failures:
            raise OSError("contains-sensitive-detail")
        if self.stop_event is not None:
            self.stop_event.set()
        return self.snapshot

    async def ack(self, **payload):
        self.acks.append(payload)

    async def send_telemetry(self, **payload):
        self.telemetry.append(payload)

    async def close(self):
        self.closed = True


async def test_observe_compares_without_acknowledging(monkeypatch, tmp_path):
    stop = asyncio.Event()
    client = FakeClient(snapshot=_snapshot(), stop_event=stop)
    reconciliations: list[tuple[int, bool]] = []

    async def fake_reconcile(snapshot, *, observe):
        reconciliations.append((snapshot.generation, observe))
        return ReconcileResult(
            success=True,
            changed=True,
            observed=observe,
            added=1,
            removed=0,
        )

    monkeypatch.setattr(loop_module, "reconcile_snapshot", fake_reconcile)
    monkeypatch.setattr(
        loop_module,
        "_TELEMETRY_SEQUENCE_PATH",
        str(tmp_path / "sequence"),
    )

    await loop_module.control_loop(
        stop,
        client=client,
        mode="observe",
        telemetry_builder=lambda result: _async_value({"result": result.changed}),
    )

    assert reconciliations == [(3, True)]
    assert client.acks == []
    assert client.telemetry[0]["sequence"] == 1
    assert client.closed is True


async def test_apply_acknowledges_only_successful_reconciliation(monkeypatch, tmp_path):
    stop = asyncio.Event()
    client = FakeClient(snapshot=_snapshot(), stop_event=stop)

    async def fake_reconcile(snapshot, *, observe):
        return ReconcileResult(
            success=True,
            changed=True,
            observed=observe,
            added=1,
            removed=0,
        )

    monkeypatch.setattr(loop_module, "reconcile_snapshot", fake_reconcile)
    monkeypatch.setattr(
        loop_module,
        "_TELEMETRY_SEQUENCE_PATH",
        str(tmp_path / "sequence"),
    )

    await loop_module.control_loop(
        stop,
        client=client,
        mode="apply",
        telemetry_builder=lambda result: _async_value({}),
    )

    assert client.acks == [
        {
            "generation": 3,
            "digest": "3" * 64,
            "success": True,
            "error": None,
        }
    ]


async def test_successful_cycle_records_control_activity(monkeypatch, tmp_path):
    stop = asyncio.Event()
    client = FakeClient(snapshot=None, stop_event=stop)
    monkeypatch.setattr(
        loop_module,
        "_runtime_status",
        loop_module.ControlRuntimeStatus(),
        raising=False,
    )
    monkeypatch.setattr(
        loop_module,
        "_TELEMETRY_SEQUENCE_PATH",
        str(tmp_path / "sequence"),
    )

    await loop_module.control_loop(
        stop,
        client=client,
        mode="apply",
        telemetry_builder=lambda result: _async_value({}),
    )

    status = loop_module.control_readiness()
    assert status["last_sync_at"] is not None
    assert status["last_telemetry_at"] is not None
    assert status["last_error_type"] is None


async def test_telemetry_sequence_is_reserved_in_blocks_not_fsynced_per_cycle(monkeypatch):
    stop = asyncio.Event()

    class TwoCycleClient(FakeClient):
        async def sync(self, applied):
            self.sync_calls += 1
            if self.sync_calls == 2:
                stop.set()
            return None

    client = TwoCycleClient()
    persisted: list[int] = []
    monkeypatch.setattr(loop_module, "_load_telemetry_sequence", lambda: 0)
    monkeypatch.setattr(loop_module, "_save_telemetry_sequence", persisted.append)

    await loop_module.control_loop(
        stop,
        client=client,
        mode="observe",
        telemetry_builder=lambda _result: _async_value({}),
    )

    assert [row["sequence"] for row in client.telemetry] == [1, 2]
    assert persisted == [1024]


async def test_errors_back_off_with_jitter_and_do_not_log_details(
    monkeypatch,
    capsys,
    tmp_path,
):
    stop = asyncio.Event()
    client = FakeClient(snapshot=None, stop_event=stop, failures=2)
    sleeps: list[float] = []

    async def fake_sleep(delay):
        sleeps.append(delay)

    monkeypatch.setattr(
        loop_module,
        "_TELEMETRY_SEQUENCE_PATH",
        str(tmp_path / "sequence"),
    )

    await loop_module.control_loop(
        stop,
        client=client,
        mode="apply",
        sleep=fake_sleep,
        jitter=lambda maximum: maximum / 2,
        telemetry_builder=lambda result: _async_value({}),
    )

    assert sleeps == [0.5, 1.0]
    output = capsys.readouterr().out
    assert "OSError" in output
    assert "contains-sensitive-detail" not in output
    assert client.closed is True


async def test_cached_snapshot_is_reconciled_when_control_is_unavailable(
    monkeypatch,
    tmp_path,
):
    stop = asyncio.Event()

    class OfflineClient(FakeClient):
        async def sync(self, applied):
            stop.set()
            raise OSError("offline")

    client = OfflineClient()
    cached = AppliedState(
        generation=5,
        digest="5" * 64,
        items=_snapshot().items,
    )
    reconciled: list[int] = []

    monkeypatch.setattr(loop_module, "load_applied_state", lambda: cached)

    async def fake_reconcile(snapshot, *, observe):
        reconciled.append(snapshot.generation)
        return ReconcileResult(
            success=True,
            changed=True,
            observed=False,
            added=0,
            removed=1,
        )

    monkeypatch.setattr(loop_module, "reconcile_snapshot", fake_reconcile)
    monkeypatch.setattr(
        loop_module,
        "_TELEMETRY_SEQUENCE_PATH",
        str(tmp_path / "sequence"),
    )

    await loop_module.control_loop(
        stop,
        client=client,
        mode="apply",
        sleep=lambda delay: _async_value(None),
        jitter=lambda maximum: 0,
        telemetry_builder=lambda result: _async_value({}),
    )

    assert reconciled == [5]


async def test_cached_applied_state_cannot_reauthorize_pending_revocation(
    monkeypatch,
):
    cached = AppliedState(
        generation=5,
        digest="5" * 64,
        items=_snapshot().items,
    )
    reconciled: list[int] = []
    monkeypatch.setattr(loop_module, "load_applied_state", lambda: cached)
    monkeypatch.setattr(
        loop_module,
        "load_pending_revocations",
        lambda: {"user_1_sub_1"},
        raising=False,
    )

    async def fake_reconcile(snapshot, *, observe):
        reconciled.append(snapshot.generation)
        raise AssertionError("stale applied state must not be reconciled")

    monkeypatch.setattr(loop_module, "reconcile_snapshot", fake_reconcile)

    assert await loop_module._reconcile_cached_state("apply") is None
    assert reconciled == []


async def _async_value(value):
    return value


async def test_off_mode_starts_no_control_task(monkeypatch):
    monkeypatch.setattr(loop_module.settings, "control_mode", "off")
    assert loop_module.start_control_task() is None


async def test_supervisor_restarts_after_unexpected_control_loop_failure(
    monkeypatch,
):
    stop = asyncio.Event()
    calls = 0
    sleeps: list[float] = []

    async def runner(*args, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise ValueError("invalid control credentials")
        stop.set()

    async def sleep(delay):
        sleeps.append(delay)

    monkeypatch.setattr(
        loop_module,
        "_runtime_status",
        loop_module.ControlRuntimeStatus(),
        raising=False,
    )

    await loop_module.supervise_control_loop(
        stop,
        mode="apply",
        sleep=sleep,
        runner=runner,
    )

    assert calls == 2
    assert sleeps == [1.0]
    assert loop_module.control_readiness()["last_error_type"] == "ValueError"


def test_runtime_state_is_outside_read_only_credential_mount():
    assert loop_module._TELEMETRY_SEQUENCE_PATH.startswith("/data/node-control/")
    assert reconcile_module._APPLIED_STATE_PATH.startswith("/data/node-control/")


async def test_telemetry_carries_safe_and_fast_subscription_templates(monkeypatch):
    async def empty_list():
        return []

    async def empty_dict():
        return {}

    async def config():
        return {
            "inbounds": [
                {
                    "tag": "safe",
                    "port": 443,
                    "protocol": "vless",
                    "settings": {"clients": []},
                    "streamSettings": {
                        "network": "xhttp",
                        "xhttpSettings": {"path": "/", "mode": "auto"},
                        "realitySettings": {"serverNames": ["safe.example"]},
                    },
                },
                {
                    "tag": "fast",
                    "port": 2053,
                    "protocol": "vless",
                    "settings": {"clients": []},
                    "streamSettings": {
                        "network": "tcp",
                        "realitySettings": {"serverNames": ["fast.example"]},
                    },
                },
            ]
        }

    monkeypatch.setattr(loop_module, "get_online_identities", empty_list)
    monkeypatch.setattr(loop_module.hysteria, "online", empty_list)
    monkeypatch.setattr(loop_module, "query_traffic_stats", empty_dict)
    monkeypatch.setattr(loop_module.hysteria, "traffic", empty_dict)
    monkeypatch.setattr(loop_module, "get_xray_config", config)
    monkeypatch.setattr(
        loop_module,
        "load_applied_state",
        lambda: AppliedState(generation=1, digest="1" * 64),
    )

    payload = await loop_module._build_telemetry(None)

    templates = {template["profile"]: template for template in payload["subscription_templates"]}
    assert templates["safe"]["port"] == 443
    assert ["type", "xhttp"] in templates["safe"]["query"]
    assert templates["fast"]["port"] == 2053
    assert ["flow", "xtls-rprx-vision"] in templates["fast"]["query"]


async def test_telemetry_collects_independent_sources_concurrently(monkeypatch):
    active = 0
    peak = 0

    async def empty_source():
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        await asyncio.sleep(0)
        active -= 1
        return {}

    async def empty_config():
        return {"inbounds": []}

    monkeypatch.setattr(loop_module, "get_online_identities", empty_source)
    monkeypatch.setattr(loop_module.hysteria, "online", empty_source)
    monkeypatch.setattr(loop_module, "query_traffic_stats", empty_source)
    monkeypatch.setattr(loop_module.hysteria, "traffic", empty_source)
    monkeypatch.setattr(loop_module, "get_xray_config", empty_config)
    monkeypatch.setattr(
        loop_module,
        "load_applied_state",
        lambda: AppliedState(generation=1, digest="1" * 64),
    )

    await loop_module._build_telemetry(None)

    assert peak == 4


async def test_telemetry_caches_subscription_templates_until_config_changes(monkeypatch):
    config_reads = 0

    async def empty_list():
        return []

    async def empty_dict():
        return {}

    async def config():
        nonlocal config_reads
        config_reads += 1
        return {"inbounds": []}

    class Stat:
        st_mtime_ns = 123

    monkeypatch.setattr(loop_module, "get_online_identities", empty_list)
    monkeypatch.setattr(loop_module.hysteria, "online", empty_list)
    monkeypatch.setattr(loop_module, "query_traffic_stats", empty_dict)
    monkeypatch.setattr(loop_module.hysteria, "traffic", empty_dict)
    monkeypatch.setattr(loop_module, "get_xray_config", config)
    monkeypatch.setattr(loop_module.os, "stat", lambda _path: Stat())
    monkeypatch.setattr(loop_module, "_subscription_template_cache_key", None)
    monkeypatch.setattr(loop_module, "_subscription_template_cache", [])
    monkeypatch.setattr(
        loop_module,
        "load_applied_state",
        lambda: AppliedState(generation=1, digest="1" * 64),
    )

    await loop_module._build_telemetry(None)
    await loop_module._build_telemetry(None)

    assert config_reads == 1


async def test_tagged_cascade_templates_advertise_public_443_not_internal_ports(monkeypatch, tmp_path):
    path = tmp_path / "xray.json"
    path.write_text("{}")
    monkeypatch.setattr(loop_module.settings, "xray_config_path", str(path))
    monkeypatch.setattr(loop_module.settings, "host_ip", "203.0.113.12")
    monkeypatch.setattr(loop_module.settings, "cascade_entry_tags", ("de", "us", "unsafe"))

    def inbound(tag, port, address):
        return {
            "tag": tag, "protocol": "vless", "listen": address, "port": port,
            "streamSettings": {
                "network": "xhttp", "security": "reality",
                "realitySettings": {"serverNames": [tag + ".example.com"]},
                "xhttpSettings": {"path": "/" + tag},
                "sockopt": {"acceptProxyProtocol": True},
            },
        }

    async def config():
        return {"inbounds": [
            inbound("de", 14443, "127.0.0.1"),
            inbound("us", 14444, "127.0.0.1"),
            inbound("unsafe", 14445, "0.0.0.0"),
        ]}

    monkeypatch.setattr(loop_module, "get_xray_config", config)
    rows = await loop_module._subscription_templates()
    tagged = [r for r in rows if r["profile"] == "cascade"]
    assert [r["inbound_tag"] for r in tagged] == ["de", "us"]
    for r in tagged:
        assert (r["host"], r["port"]) == ("203.0.113.12", 443)
        assert dict(r["query"])["path"] == "/" + r["inbound_tag"]


async def test_telemetry_emits_online_by_route_on_cascade_entry(monkeypatch):
    async def online_identities():
        return [
            "user_1_sub_1",
            "route_5_user_1_sub_1",
            "route_5_user_2_sub_2_dev_3",
            "route_6_user_3_sub_3",
        ]

    async def empty_list():
        return []

    async def empty_dict():
        return {}

    async def empty_config():
        return {"inbounds": []}

    monkeypatch.setattr(loop_module.settings, "cascade_entry_tags", ("vless-in-notes", "vless-in-notes-shared"))
    monkeypatch.setattr(loop_module, "get_online_identities", online_identities)
    monkeypatch.setattr(loop_module.hysteria, "online", empty_list)
    monkeypatch.setattr(loop_module, "query_traffic_stats", empty_dict)
    monkeypatch.setattr(loop_module.hysteria, "traffic", empty_dict)
    monkeypatch.setattr(loop_module, "get_xray_config", empty_config)
    monkeypatch.setattr(
        loop_module,
        "load_applied_state",
        lambda: AppliedState(generation=1, digest="1" * 64),
    )

    payload = await loop_module._build_telemetry(None)

    assert payload["online_emails"] == ["user_1_sub_1", "user_2_sub_2_dev_3", "user_3_sub_3"]
    assert payload["online_by_route"] == {
        "5": ["user_1_sub_1", "user_2_sub_2_dev_3"],
        "6": ["user_3_sub_3"],
        "default": ["user_1_sub_1"],
    }


async def test_telemetry_emits_empty_online_by_route_on_idle_cascade_entry_and_omits_on_plain_node(monkeypatch):
    async def empty_list():
        return []

    async def empty_dict():
        return {}

    async def empty_config():
        return {"inbounds": []}

    monkeypatch.setattr(loop_module, "get_online_identities", empty_list)
    monkeypatch.setattr(loop_module.hysteria, "online", empty_list)
    monkeypatch.setattr(loop_module, "query_traffic_stats", empty_dict)
    monkeypatch.setattr(loop_module.hysteria, "traffic", empty_dict)
    monkeypatch.setattr(loop_module, "get_xray_config", empty_config)
    monkeypatch.setattr(
        loop_module,
        "load_applied_state",
        lambda: AppliedState(generation=1, digest="1" * 64),
    )

    monkeypatch.setattr(loop_module.settings, "cascade_entry_tags", ())
    monkeypatch.setattr(loop_module.settings, "cascade_direct_entry", False)
    plain_payload = await loop_module._build_telemetry(None)
    assert "online_by_route" not in plain_payload

    monkeypatch.setattr(loop_module.settings, "cascade_direct_entry", True)
    entry_payload = await loop_module._build_telemetry(None)
    assert entry_payload["online_by_route"] == {}
