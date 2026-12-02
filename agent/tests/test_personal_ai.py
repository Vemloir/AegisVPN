import copy
import os
import re
import signal
import subprocess
import time
from pathlib import Path

import pytest

from app import gemini_admin_proxy, gemini_policy, personal_ai


@pytest.fixture
def baseline():
    return {
        "inbounds": [
            {"tag": "client-xhttp", "protocol": "vless"},
            {"tag": "client-cdn", "protocol": "vless"},
            {"tag": "api", "protocol": "dokodemo-door"},
        ],
        "outbounds": [{"tag": "direct", "protocol": "freedom"}, {"tag": "block", "protocol": "blackhole"}],
        "routing": {
            "rules": [
                {"type": "field", "inboundTag": ["api"], "outboundTag": "api"},
                {"type": "field", "ip": ["geoip:private"], "outboundTag": "block"},
            ]
        },
    }


def test_only_the_pinned_subscription_and_ai_hosts(baseline, monkeypatch):
    dns = {"mode": "dns", "resolver": "https://dns.example.com/dns-query"}
    gemini_policy.apply_policy(baseline, dns)
    monkeypatch.setattr(
        gemini_admin_proxy,
        "credentials",
        lambda: {"host": "dc.decodo.com", "port": 10001, "username": "test", "password": "test"},
    )
    gemini_admin_proxy.apply(baseline, ["user_12_sub_36"])
    config = copy.deepcopy(baseline)
    p = personal_ai.from_url("socks5://test:encoded%40pass@1.1.1.1:10001", 12, 36)
    assert personal_ai.apply(config, p)
    assert not personal_ai.apply(config, p)
    rules = config["routing"]["rules"]
    udp, tcp = [r for r in rules if r.get("ruleTag") == personal_ai.TAG]
    assert rules[:2] == baseline["routing"]["rules"][:2]
    assert [r for r in rules if r.get("ruleTag") != personal_ai.TAG] == baseline["routing"]["rules"]
    assert rules.index(tcp) < next(i for i, r in enumerate(rules) if r.get("ruleTag") == gemini_admin_proxy.TAG)
    assert udp["network"] == "udp" and udp["outboundTag"] == "block" and tcp["network"] == "tcp"
    assert udp["port"] == tcp["port"] == "443"
    assert tcp["inboundTag"] == ["client-cdn", "client-xhttp"]
    rx = re.compile(tcp["user"][0].removeprefix("regexp:"))
    assert all(
        rx.fullmatch(s)
        for s in (
            "user_12_sub_36",
            "user_12_sub_36_dev_10",
            "user_12_sub_36_dev_43_cdn",
            "route_8_user_12_sub_36",
            "route_10_user_12_sub_36_dev_10",
        )
    )
    assert not any(
        rx.search(s)
        for s in (
            "user_12_sub_367",
            "user_121_sub_36",
            "user_12_sub_35_dev_10",
            "user_12_sub_36_other",
            "user_45_sub_36",
            "route_0_user_12_sub_36",
            "cascade_route_10_entry_35",
        )
    )
    assert {
        "domain:chatgpt.com",
        "domain:claude.ai",
        "domain:anthropic.com",
        "domain:grok.com",
        "domain:meta.ai",
        "geosite:microsoft",
        "domain:stripe.com",
        "domain:stripe.network",
        "domain:stripecdn.com",
    } <= set(tcp["domain"])
    assert not any("gemini" in d or "aistudio" in d or "generativelanguage" in d for d in tcp["domain"])
    assert not {"domain:google.com", "domain:x.com", "domain:facebook.com"} & set(tcp["domain"])
    out = config["outbounds"][-1]
    assert out["protocol"] == "socks"
    assert out["settings"]["servers"][0]["users"][0]["pass"] == "encoded@pass"
    gemini_policy.apply_policy(config, dns)
    gemini_admin_proxy.apply(config, ["user_12_sub_36"])
    rules = config["routing"]["rules"]
    assert rules.index(tcp) < next(i for i, r in enumerate(rules) if r.get("ruleTag") == gemini_admin_proxy.TAG)
    assert personal_ai.apply(config, None) and config == baseline


def test_catalog_update_only_changes_owned_domains(baseline):
    gemini_policy.apply_policy(baseline, {"mode": "dns", "resolver": "https://dns.example.com/dns-query"})
    p = personal_ai.from_url("socks5://test:pass@1.1.1.1:10001", 12, 36)
    personal_ai.apply(baseline, p)
    # Gemini reapplication can move its named outbound after the ISP outbound.
    baseline["outbounds"].append(baseline["outbounds"].pop(-2))
    prior = copy.deepcopy(baseline)
    for r in prior["routing"]["rules"]:
        if r.get("ruleTag") == personal_ai.TAG:
            r["domain"] = ["full:console.anthropic.com", "full:api.anthropic.com"]
    assert personal_ai.apply(prior, p)
    assert prior == baseline


@pytest.mark.parametrize(
    "raw",
    ["http://t:p@1.1.1.1:443", "socks5://t:p@127.0.0.1:443", "socks5://t:p@1.1.1.1:443/q", "socks5://t:%0A@8.8.8.8:53"],
)
def test_rejects_bad_secrets(raw):
    with pytest.raises(ValueError, match="valid SOCKS5"):
        personal_ai.from_url(raw, 12, 36)


def test_cascade_entry_with_dialer_proxy_and_exit_without_gemini_rule():
    entry_config = {
        "inbounds": [
            {"tag": "vless-in-notes", "protocol": "vless", "sniffing": {"enabled": True, "destOverride": ["http", "tls"]}},
            {
                "tag": "vless-in-notes-shared",
                "protocol": "vless",
                "sniffing": {"enabled": True, "destOverride": ["http", "tls"]},
            },
            {"tag": "reality-split", "protocol": "dokodemo-door", "sniffing": {"enabled": True, "destOverride": ["tls"], "routeOnly": True}},
            {"tag": "api", "protocol": "dokodemo-door"},
        ],
        "outbounds": [
            {"tag": "block", "protocol": "blackhole"},
            {"tag": "direct", "protocol": "freedom"},
            {"tag": "cascade-10-exit-0", "protocol": "vless"},
        ],
        "routing": {
            "rules": [
                {"type": "field", "inboundTag": ["api"], "outboundTag": "api"},
                {"type": "field", "ip": ["geoip:private"], "outboundTag": "block"},
                {"type": "field", "domain": ["geosite:private"], "outboundTag": "block"},
                {"type": "field", "domain": ["full:lb.aegisvpn.org"], "port": "80", "outboundTag": "lb-probe"},
                {"type": "field", "inboundTag": ["vless-in-notes"], "outboundTag": "cascade-10-exit-0"},
                {
                    "type": "field",
                    "inboundTag": ["vless-in-notes", "vless-in-notes-shared"],
                    "outboundTag": "block",
                    "ruleTag": "cascade-entry-default-deny",
                },
            ]
        },
    }
    profile = {
        **personal_ai.from_url("socks5://test:pass@1.1.1.1:10001", 1, 38),
        "dialer_proxy": "cascade-10-exit-0",
    }
    assert personal_ai.apply(entry_config, profile)
    assert not personal_ai.apply(entry_config, profile)
    rules = entry_config["routing"]["rules"]
    udp, tcp = [r for r in rules if r.get("ruleTag") == personal_ai.TAG]
    assert rules.index(udp) == 4
    assert rules.index(tcp) == 5
    assert rules.index(tcp) < next(i for i, r in enumerate(rules) if r.get("outboundTag") == "cascade-10-exit-0")
    out = next(o for o in entry_config["outbounds"] if o.get("tag") == personal_ai.TAG)
    assert out["streamSettings"] == {"sockopt": {"dialerProxy": "cascade-10-exit-0"}}
    assert entry_config["outbounds"][0]["tag"] == "block"
    assert entry_config["outbounds"].index(out) < next(
        i for i, o in enumerate(entry_config["outbounds"]) if o.get("tag") == "cascade-10-exit-0"
    )
    assert entry_config["inbounds"][0]["sniffing"]["destOverride"] == ["http", "tls", "quic"]
    assert entry_config["inbounds"][1]["sniffing"]["destOverride"] == ["http", "tls", "quic"]
    assert entry_config["inbounds"][2]["sniffing"]["destOverride"] == ["tls"]

    from app import cascade
    from app.control_models import DesiredCascadeExit, DesiredCascadeRoute

    route = DesiredCascadeRoute(
        kind="cascade_route",
        route_id=10,
        revision=1,
        config_digest="a" * 64,
        label="Germany",
        inbound_tags=["vless-in-notes"],
        exits=[
            DesiredCascadeExit(
                position=0,
                host="203.0.113.10",
                port=443,
                uuid="10000000-0000-4000-8000-000000000010",
                public_key="pk",
                short_id="sid",
                server_name="de.example.test",
                xhttp_path="/",
            )
        ],
    )
    cascade.apply_cascade_routes(entry_config, [route])
    # Once cascade routes are applied, reapplying either overlay must be a no-op.
    assert not personal_ai.apply(entry_config, profile)
    assert not cascade.apply_cascade_routes(entry_config, [route])

    with pytest.raises(ValueError, match="Unknown dialer_proxy"):
        personal_ai.apply(copy.deepcopy(entry_config), {**profile, "dialer_proxy": "missing-exit"})


def test_xray_only_reloads_child_without_exiting_namespace(tmp_path):
    cfg = tmp_path / "config.json"
    cfg.write_text("{}")
    script = tmp_path / "xray"
    marker = tmp_path / "pids"
    script.write_text('#!/bin/sh\necho "$$" >> "$PID_OUTPUT"\nexec sleep 90\n')
    script.chmod(0o755)
    env = {
        **os.environ,
        "XRAY_RUN_MODE": "xray-only",
        "XRAY_CONFIG_PATH": str(cfg),
        "PATH": str(tmp_path) + ":" + os.environ["PATH"],
        "PID_OUTPUT": str(marker),
    }
    process = subprocess.Popen(
        ["bash", str(Path(__file__).resolve().parents[1] / "entrypoint.sh")],
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )

    def pids(n):
        for _ in range(80):
            lines = marker.read_text().splitlines() if marker.exists() else []
            if len(lines) >= n:
                return [int(p) for p in lines]
            assert process.poll() is None
            time.sleep(0.025)
        raise AssertionError("child start not observed")

    try:
        first = pids(1)[0]
        os.kill(first, signal.SIGHUP)
        assert pids(2)[-1] != first and process.poll() is None
        process.terminate()
        assert process.wait(timeout=3) == 0
    finally:
        if process.poll() is None:
            os.killpg(process.pid, signal.SIGKILL)
            process.wait(timeout=3)
