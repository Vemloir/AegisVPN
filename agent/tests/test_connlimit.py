import asyncio
import json
from pathlib import Path

import pytest

from app import connlimit


def test_user_id_from_email():
    assert connlimit._user_id_from_email("user_42_sub_7") == 42
    assert connlimit._user_id_from_email("user_42_sub_7_dev_3") == 42
    assert connlimit._user_id_from_email("garbage") is None
    assert connlimit._user_id_from_email("user_x_sub_1") is None


def test_override_set_and_limit_for(monkeypatch, tmp_path):
    monkeypatch.setattr(connlimit, "_OVERRIDES_PATH", str(tmp_path / "cl.json"))
    monkeypatch.setattr(connlimit.settings, "conn_limit", 5)
    connlimit._overrides.clear()

    # default falls back to node setting
    assert connlimit._limit_for("user_1_sub_1") == 5
    # per-user override
    connlimit.set_override(1, 2)
    assert connlimit._limit_for("user_1_sub_1") == 2
    assert connlimit._limit_for("user_1_sub_1_dev_9") == 2  # devices share the user's limit
    # unlimited
    connlimit.set_override(1, 0)
    assert connlimit._limit_for("user_1_sub_1") == 0
    # clear → back to default
    connlimit.set_override(1, None)
    assert connlimit._limit_for("user_1_sub_1") == 5


async def test_entry_limit_rule_is_before_managed_routes_and_only_for_entry_inbounds(monkeypatch):
    monkeypatch.setattr(connlimit.settings, "cascade_entry_tags", ("entry-de", "entry-us"))
    original = {
        "rules": [{"inboundTag": ["entry-de"], "balancerTag": "frankfurt"}],
        "balancers": [{"tag": "frankfurt", "selector": ["exit"], "fallbackTag": "block"}],
    }
    installed = []
    calls = []
    live = []

    async def config():
        return {"routing": original}

    async def api(args):
        verb = args[0]
        calls.append(verb)
        if verb == "lsrules":
            return 0, json.dumps({"rules": live})
        if verb == "rmrules":
            assert args[-1] == "conn-limit"
            live[:] = [rule for rule in live if rule.get("ruleTag") != "conn-limit"]
        else:
            assert verb == "adrules" and "-append" not in args
            installed.append(json.loads(Path(args[-1]).read_text())["routing"])
            live[:] = installed[-1]["rules"]
        return 0, ""

    monkeypatch.setattr(connlimit, "get_xray_config", config)
    monkeypatch.setattr(connlimit, "run_xray_api", api)
    await connlimit._apply_entry_blocks([])
    await connlimit._apply_entry_blocks(["198.51.100.10", "198.51.100.10"])
    await connlimit._apply_entry_blocks([])
    assert calls == ["lsrules", "adrules", "lsrules", "rmrules"]
    block, *rest = installed[0]["rules"]
    assert block["source"] == ["198.51.100.10"]
    assert block["inboundTag"] == ["entry-de", "entry-us"]
    assert block["outboundTag"] == "block"
    assert rest == original["rules"] and installed[0]["balancers"] == original["balancers"]
    assert live == original["rules"]


# --- combined xray + Hy2 enforcement -----------------------------------------


def _patch_enforce(
    monkeypatch,
    *,
    xray_users,
    xray_ips,
    hy2_counts,
    limit=5,
):
    """Wire enforce_conn_limit_once to in-memory state and capture sib + Hy2
    kick calls. Returns (blocked_ips_list, hy2_kicked_list)."""
    monkeypatch.setattr(connlimit.settings, "conn_limit", limit)
    connlimit._overrides.clear()
    connlimit._prev_had_excess = False

    async def fake_online_users():
        return list(xray_users)

    async def fake_online_ips(email):
        return xray_ips.get(email, {})

    async def fake_hy2_counts():
        return dict(hy2_counts)

    kicked: list[list[str]] = []

    async def fake_kick(ids):
        kicked.append(list(ids))
        return True

    blocked: list[list[str]] = []

    async def fake_run_xray_api(args):
        # The sib invocation carries the excess IPs after the flags.
        ips = [a for a in args if "." in a and not a.startswith("--")]
        blocked.append(ips)
        return 0, ""

    monkeypatch.setattr(connlimit, "online_users", fake_online_users)
    monkeypatch.setattr(connlimit, "online_ips", fake_online_ips)
    monkeypatch.setattr(connlimit.hysteria, "online_counts", fake_hy2_counts)
    monkeypatch.setattr(connlimit.hysteria, "kick", fake_kick)
    monkeypatch.setattr(connlimit, "run_xray_api", fake_run_xray_api)
    return blocked, kicked


async def test_shared_route_credential_cannot_double_the_ip_allowance(monkeypatch):
    primary, alias = "user_1_sub_2_dev_3", "route_8_user_1_sub_2_dev_3"
    blocked, kicked = _patch_enforce(
        monkeypatch, xray_users=[primary, alias], hy2_counts={}, limit=2,
        xray_ips={primary: {"192.0.2.1": 100, "192.0.2.2": 200},
                  alias: {"192.0.2.2": 250, "192.0.2.3": 300}},
    )
    assert await connlimit.enforce_conn_limit_once() == 1
    assert blocked == [["192.0.2.1"]] and not kicked


async def test_hy2_counts_toward_combined_limit(monkeypatch):
    # limit 5: 3 xray IPs + 3 Hy2 sessions = 6 > 5. xray is capped to
    # max(0, 5-3)=2 newest IPs, so the oldest 1 xray IP is blocked AND Hy2 is
    # kicked (it's contributing to the overage).
    blocked, kicked = _patch_enforce(
        monkeypatch,
        xray_users=["user_1_sub_1"],
        xray_ips={"user_1_sub_1": {"10.0.0.1": 100, "10.0.0.2": 200, "10.0.0.3": 300}},
        hy2_counts={"user_1_sub_1": 3},
        limit=5,
    )
    n = await connlimit.enforce_conn_limit_once()
    # Oldest xray IP (10.0.0.1, ts 100) blocked; the 2 newest kept.
    assert blocked[-1] == ["10.0.0.1"]
    assert n == 1
    assert kicked == [["user_1_sub_1"]]


async def test_hy2_only_user_over_limit_is_kicked(monkeypatch):
    # No xray session, 6 Hy2 sessions, limit 5 -> over -> Hy2 kicked, no xray IPs.
    blocked, kicked = _patch_enforce(
        monkeypatch,
        xray_users=[],
        xray_ips={},
        hy2_counts={"user_2_sub_2": 6},
        limit=5,
    )
    await connlimit.enforce_conn_limit_once()
    assert kicked == [["user_2_sub_2"]]
    # No xray IPs to block; sib runs with an empty set only if prev had excess.
    assert blocked == [] or blocked[-1] == []


async def test_combined_within_limit_no_action(monkeypatch):
    # 2 xray IPs + 2 Hy2 sessions = 4 <= 5 -> nothing blocked, nobody kicked.
    blocked, kicked = _patch_enforce(
        monkeypatch,
        xray_users=["user_3_sub_3"],
        xray_ips={"user_3_sub_3": {"10.0.0.1": 100, "10.0.0.2": 200}},
        hy2_counts={"user_3_sub_3": 2},
        limit=5,
    )
    n = await connlimit.enforce_conn_limit_once()
    assert n == 0
    assert kicked == []  # Hy2 not touched when under the limit
    assert blocked == []  # sib skipped entirely (no excess, no prior excess)


async def test_unlimited_user_never_kicked_or_blocked(monkeypatch):
    blocked, kicked = _patch_enforce(
        monkeypatch,
        xray_users=["user_4_sub_4"],
        xray_ips={"user_4_sub_4": {"10.0.0.1": 1, "10.0.0.2": 2, "10.0.0.3": 3}},
        hy2_counts={"user_4_sub_4": 4},
        limit=5,
    )
    connlimit.set_override(4, 0)  # 0 = unlimited
    await connlimit.enforce_conn_limit_once()
    assert kicked == []
    assert blocked == []


async def test_online_user_stats_error_preserves_previous_block_rule(monkeypatch):
    connlimit._prev_had_excess = True
    sib_calls: list[list[str]] = []

    async def empty_hy2_counts():
        return {}

    async def failing_xray(args):
        if args[0] == "statsgetallonlineusers":
            return 1, "local api unavailable"
        if args[0] == "sib":
            sib_calls.append(args)
            return 0, ""
        raise AssertionError(args)

    monkeypatch.setattr(connlimit.hysteria, "online_counts", empty_hy2_counts)
    monkeypatch.setattr(connlimit, "run_xray_api", failing_xray)

    with pytest.raises(connlimit.StatsQueryError):
        await connlimit.enforce_conn_limit_once()

    assert sib_calls == []
    assert connlimit._prev_had_excess is True


async def test_online_ip_queries_use_bounded_parallelism(monkeypatch):
    emails = [f"user_{index}_sub_{index}" for index in range(12)]
    active = 0
    peak = 0

    async def fake_online_users():
        return emails

    async def fake_online_ips(_email):
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        await asyncio.sleep(0.01)
        active -= 1
        return {"192.0.2.1": 1}

    async def empty_hy2_counts():
        return {}

    monkeypatch.setattr(connlimit.settings, "conn_limit", 2)
    monkeypatch.setattr(connlimit.settings, "conn_limit_ip_concurrency", 4)
    monkeypatch.setattr(connlimit, "online_users", fake_online_users)
    monkeypatch.setattr(connlimit, "online_ips", fake_online_ips)
    monkeypatch.setattr(connlimit.hysteria, "online_counts", empty_hy2_counts)
    connlimit._prev_had_excess = False

    assert await connlimit.enforce_conn_limit_once() == 0
    assert 1 < peak <= 4


@pytest.mark.parametrize("data", [b'{"user_1_sub_1": 2, "u2": 1}', b'["user_1_sub_1"]'])
async def test_hy2_online_counts_shape(monkeypatch, data):
    from app import hysteria

    monkeypatch.setattr(hysteria.settings, "hy2_enabled", True)
    monkeypatch.setattr(hysteria, "_request", lambda *a, **k: data)
    counts = await hysteria.online_counts()
    assert counts.get("user_1_sub_1", 0) >= 1
