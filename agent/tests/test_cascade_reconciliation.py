import copy
import re

import pytest

from app.cascade import ENTRY_DENY_TAG, CascadeConfigError, apply_cascade_routes, direct_entry_inbounds, entry_inbounds
from app.control_models import DesiredCascadeRoute


def route(route_id: int = 4, inbound_tags: list[str] | None = None) -> DesiredCascadeRoute:
    return DesiredCascadeRoute(
        kind="cascade_route",
        route_id=route_id,
        revision=2,
        config_digest="a" * 64,
        label="Russia → Germany | Frankfurt",
        inbound_tags=inbound_tags or ["vless-in"],
        exits=[
            {
                "position": 0,
                "host": "198.51.100.11",
                "port": 443,
                "uuid": "10000000-0000-0000-0000-000000000001",
                "public_key": "pk-one",
                "short_id": "sid-one",
                "server_name": "www.cloudflare.com",
                "xhttp_path": "/cascade-a",
            },
            {
                "position": 1,
                "host": "198.51.100.12",
                "port": 443,
                "uuid": "10000000-0000-0000-0000-000000000002",
                "public_key": "pk-two",
                "short_id": "sid-two",
                "server_name": "www.microsoft.com",
                "xhttp_path": "/cascade-b",
            },
        ],
        health_policy={"strategy": "leastPing", "probe_interval": "10s"},
    )


def base_config() -> dict:
    return {
        "outbounds": [
            {"tag": "direct", "protocol": "freedom"},
            {"tag": "block", "protocol": "blackhole"},
        ],
        "routing": {
            "rules": [
                {"type": "field", "inboundTag": ["api"], "outboundTag": "api"},
                {"type": "field", "network": "tcp,udp", "outboundTag": "direct"},
            ]
        },
    }


def test_entry_builds_reality_xhttp_balancer_without_direct_fallback():
    config = base_config()
    assert apply_cascade_routes(config, [route()]) is True

    managed = [outbound for outbound in config["outbounds"] if outbound["tag"].startswith("cascade-")]
    assert len(managed) == 2
    assert all(outbound["protocol"] == "vless" for outbound in managed)
    assert all(outbound["streamSettings"]["network"] == "xhttp" for outbound in managed)
    assert all(outbound["streamSettings"]["security"] == "reality" for outbound in managed)
    cascade_rule = next(rule for rule in config["routing"]["rules"] if "balancerTag" in rule)
    assert cascade_rule["inboundTag"] == ["vless-in"]
    assert "outboundTag" not in cascade_rule
    assert config["routing"]["balancers"][0]["fallbackTag"] == "block"
    assert config["routing"]["balancers"][0]["selector"] == [
        "cascade-4-exit-0",
        "cascade-4-exit-1",
    ]
    assert config["observatory"]["subjectSelector"] == [
        "cascade-4-exit-0",
        "cascade-4-exit-1",
    ]


def test_revocation_removes_managed_routes_and_never_leaves_direct_route_for_entry():
    config = base_config()
    apply_cascade_routes(config, [route()])
    assert apply_cascade_routes(config, []) is True
    assert not any(outbound["tag"].startswith("cascade-") for outbound in config["outbounds"])
    assert not any("balancerTag" in rule for rule in config["routing"]["rules"])
    assert "observatory" not in config


def test_dedicated_entry_preserves_two_internal_listeners_and_keeps_deny_after_revocation():
    config = base_config()
    config["inbounds"] = [
        {
            "tag": tag, "listen": "127.0.0.1", "port": port, "protocol": "vless",
            "streamSettings": {"security": "reality", "network": "xhttp",
                               "realitySettings": {"serverNames": [tag+".example.com"]},
                               "sockopt": {"acceptProxyProtocol": True}},
        }
        for tag, port in (("entry-de", 14443), ("entry-us", 14444))
    ]
    tags = ("entry-de", "entry-us")
    private = {"type": "field", "ip": ["geoip:private"], "outboundTag": "block"}
    deny = {"type": "field", "inboundTag": list(tags), "outboundTag": "block", "ruleTag": ENTRY_DENY_TAG}
    config["routing"]["rules"][1:1] = [private, deny]
    assert entry_inbounds(config, tags) == config["inbounds"]
    raw = [route(4, [tags[0]]), route(5, [tags[1]])]
    with pytest.raises(CascadeConfigError, match="one exit"):
        apply_cascade_routes(config, raw)
    routes = [r.model_copy(update={"exits": r.exits[:1]}) for r in raw]
    assert apply_cascade_routes(config, routes)
    updated_rules = config["routing"]["rules"]
    assert updated_rules[1] == private and updated_rules[4] == deny
    assert [(rule["inboundTag"][0], rule["outboundTag"]) for rule in updated_rules[2:4]] == [
        ("entry-de", "cascade-4-exit-0"), ("entry-us", "cascade-5-exit-0"),
    ]
    assert "observatory" not in config and "balancers" not in config["routing"]
    assert apply_cascade_routes(config, routes) is False
    assert apply_cascade_routes(config, [])
    assert config["routing"]["rules"][2] == deny
    config["inbounds"][1]["listen"] = "0.0.0.0"
    with pytest.raises(CascadeConfigError, match="loopback"):
        entry_inbounds(config, tags)


def test_native_entry_is_xhttp_443_without_accepting_claimed_source_addresses():
    config = base_config()
    config["routing"]["rules"].insert(1, {
        "type": "field", "inboundTag": ["vless-in"], "outboundTag": "block", "ruleTag": ENTRY_DENY_TAG,
    })
    inbound = {"tag": "vless-in", "protocol": "vless", "port": 443,
               "streamSettings": {"network": "xhttp", "security": "reality"}}
    config["inbounds"] = [inbound]
    assert direct_entry_inbounds(config) == [inbound]
    r = route()
    assert apply_cascade_routes(config, [r.model_copy(update={"exits": r.exits[:1]})])
    assert "observatory" not in config
    inbound["streamSettings"]["sockopt"] = {"acceptProxyProtocol": True}
    with pytest.raises(CascadeConfigError, match="native XHTTP/443"):
        direct_entry_inbounds(config)


def test_shared_prepared_inlet_has_two_disjoint_credentials_and_a_deny_guard():
    config = base_config()
    original, prepared = "vless-in-notes", "vless-in-notes-shared"
    pairs = {original: prepared}
    old = {
        "tag": original, "listen": "127.0.0.1", "port": 14446, "protocol": "vless",
        "streamSettings": {"security": "reality", "network": "xhttp",
                           "realitySettings": {"serverNames": ["notes.example.com"]},
                           "sockopt": {"acceptProxyProtocol": True}},
    }
    new = copy.deepcopy(old)
    new.update(tag=prepared, port=14448)
    config["inbounds"] = [old, new]
    config["routing"]["rules"].insert(1, {
        "type": "field", "ruleTag": ENTRY_DENY_TAG, "inboundTag": list((original, prepared)), "outboundTag": "block",
    })
    with pytest.raises(CascadeConfigError, match="ambiguous"):
        entry_inbounds(config, (original, prepared))
    with pytest.raises(CascadeConfigError, match="blackhole default"):
        entry_inbounds(config, (original, prepared), pairs)
    config["outbounds"].reverse()
    assert entry_inbounds(config, (original, prepared), pairs) == [old, new]
    raw = [route(6, [original]), route(8, [prepared])]
    active = [r.model_copy(update={"exits": r.exits[:1]}) for r in raw]
    assert apply_cascade_routes(config, active, shared=pairs)
    assert not apply_cascade_routes(config, active, shared=pairs)

    def select(email):
        for rule in config["routing"]["rules"]:
            if prepared not in rule.get("inboundTag", []):
                continue
            if "user" not in rule or re.fullmatch(rule["user"][0].removeprefix("regexp:"), email):
                return rule["outboundTag"]
        raise AssertionError("no terminal guard")

    assert select("user_1_sub_2_dev_3") == "cascade-6-exit-0"
    assert select("route_8_user_1_sub_2_dev_3") == "cascade-8-exit-0"
    assert select("route_9_user_1_sub_2_dev_3") == "block"
    madrid = active[-1].model_copy(update={"route_id": 9})
    assert apply_cascade_routes(config, [*active, madrid], shared=pairs)
    assert select("route_9_user_1_sub_2_dev_3") == "cascade-9-exit-0"
    assert select("route_8_user_1_sub_2_dev_3") == "cascade-8-exit-0"
    assert select("user_1_sub_2_dev_3") == "cascade-6-exit-0"
    with pytest.raises(CascadeConfigError, match="duplicate cascade route ID"):
        apply_cascade_routes(config, [*active, madrid, madrid], shared=pairs)
    assert apply_cascade_routes(config, active[:1], shared=pairs)
    assert select("route_8_user_1_sub_2_dev_3") == "block"
    assert select("user_1_sub_2_dev_3") == "cascade-6-exit-0"
    new["streamSettings"]["xhttpSettings"] = {"path": "/different"}
    with pytest.raises(CascadeConfigError, match="original XHTTP and TLS"):
        entry_inbounds(config, (original, prepared), pairs)


def test_two_routes_cannot_capture_the_same_client_inbound():
    with pytest.raises(CascadeConfigError, match="inbound"):
        apply_cascade_routes(base_config(), [route(4), route(5)])
