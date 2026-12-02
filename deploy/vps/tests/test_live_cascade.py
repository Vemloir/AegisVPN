from collections import Counter
from copy import deepcopy

import pytest
from deploy.vps.live_cascade import DENY, HotAddError, add_live, plan_live_addition, plan_shared_listener, remove_live

TAG = "vless-in-ny"
OUT = "cascade-7-exit-0"


def configs():
    old = {
        "inbounds": [{"tag": "vless-in", "port": 14443}],
        "outbounds": [{"tag": "direct", "protocol": "freedom"}, {"tag": "block", "protocol": "blackhole"}],
        "routing": {
            "rules": [
                {"type": "field", "inboundTag": ["vless-in"], "outboundTag": "cascade-3-exit-0"},
                {"type": "field", "inboundTag": ["vless-in"], "outboundTag": "block", "ruleTag": DENY},
                {"type": "field", "protocol": ["bittorrent"], "outboundTag": "block"},
            ]
        },
    }
    new = deepcopy(old)
    new["inbounds"].append(
        {
            "tag": TAG,
            "listen": "127.0.0.1",
            "port": 14447,
            "protocol": "vless",
            "streamSettings": {"network": "xhttp", "security": "reality", "sockopt": {"acceptProxyProtocol": True}},
        }
    )
    new["outbounds"].append(
        {
            "tag": OUT,
            "protocol": "vless",
            "settings": {"vnext": [{"address": "example.com", "port": 443}]},
            "streamSettings": {"network": "xhttp", "security": "reality"},
        }
    )
    new["routing"]["rules"][1]["inboundTag"].append(TAG)
    new["routing"]["rules"].insert(1, {"type": "field", "inboundTag": [TAG], "outboundTag": OUT})
    return old, new


def test_live_addition_is_only_for_new_tag_and_keeps_boot_guard():
    old, new = configs()
    before, after = deepcopy(old), deepcopy(new)
    plan = plan_live_addition(old, new, TAG)
    assert [r["outboundTag"] for r in plan.rules] == [OUT, "block"]
    assert all(r["inboundTag"] == [TAG] for r in plan.rules)
    assert len({r["ruleTag"] for r in plan.rules}) == 2
    assert (old, new) == (before, after)


@pytest.mark.parametrize("change", ["no_guard", "changed_existing", "nonlocal", "default", "load_balance"])
def test_rejects_non_additive_or_unsafe_configuration(change):
    old, new = configs()
    if change == "no_guard":
        new["routing"]["rules"][2]["inboundTag"].remove(TAG)
    elif change == "changed_existing":
        new["inbounds"][0]["port"] += 1
    elif change == "nonlocal":
        new["inbounds"][-1]["listen"] = "0.0.0.0"
    elif change == "default":
        new["outbounds"].insert(0, new["outbounds"].pop())
    else:
        new["routing"]["balancers"] = [{"tag": "pick"}]
    with pytest.raises(HotAddError):
        plan_live_addition(old, new, TAG)


def test_rejects_rule_that_would_intercept_appended_route():
    old, new = configs()
    for conf in (old, new):
        conf["routing"]["rules"].append({"type": "field", "network": "tcp,udp", "outboundTag": "direct"})
    with pytest.raises(HotAddError, match="intercept"):
        plan_live_addition(old, new, TAG)


def shared_configs():
    old, new = configs()
    orig, shadow = "vless-in-notes", "vless-in-notes-shared"
    base = {"id": "10000000-0000-4000-8000-000000000001", "email": "user_1_sub_1"}
    alias = {"id": "20000000-0000-4000-8000-000000000002", "email": "route_7_user_1_sub_1"}
    shared = new["inbounds"][-1]
    shared.update(tag=shadow, settings={"clients": [base, alias]})
    shared["streamSettings"]["realitySettings"] = {"serverNames": ["notes.example.test"]}
    original = deepcopy(shared)
    original.update(tag=orig, port=14446, settings={"clients": [base]})
    old["inbounds"] = [original]
    new["inbounds"][0] = deepcopy(original)
    old["outbounds"].reverse()
    new["outbounds"][:2] = deepcopy(old["outbounds"])
    new["outbounds"][-1]["settings"]["vnext"][0]["address"] = "us.notes.example.test"
    new["outbounds"][-1]["streamSettings"]["realitySettings"] = {"serverName": "us.notes.example.test"}
    identity = r"user_[1-9][0-9]*_sub_[1-9][0-9]*(_dev_[1-9][0-9]*)?"
    for config in (old, new):
        rules = config["routing"]["rules"]
        rules[0]["inboundTag"] = [orig]
        next(r for r in rules if r.get("ruleTag") == DENY)["inboundTag"] = [orig] if config is old else [orig, shadow]
    new["routing"]["rules"][1:2] = [
        {"type": "field", "inboundTag": [shadow], "outboundTag": "cascade-3-exit-0", "user": [rf"regexp:^{identity}$"]},
        {"type": "field", "inboundTag": [shadow], "outboundTag": OUT, "user": [rf"regexp:^route_7_{identity}$"]},
    ]
    return old, new, orig, shadow


def test_shared_listener_plan_is_additive_and_can_rollback_all_three_scoped_rules():
    old, new, orig, shadow = shared_configs()
    plan = plan_shared_listener(old, new, original=orig, prepared=shadow)
    assert [rule["outboundTag"] for rule in plan.rules] == [OUT, "cascade-3-exit-0", "block"]
    api = FakeXray(plan)
    baseline = (api.rules(), api.tags("inbounds"), api.tags("outbounds"))
    add_live(api, plan)
    remove_live(api, plan)
    assert (api.rules(), api.tags("inbounds"), api.tags("outbounds")) == baseline


@pytest.mark.parametrize(
    "change",
    ["no_guard", "catchall", "alias_collision", "other_user", "new_sni", "old_route", "direct_default", "wrong_exit"],
)
def test_shared_planner_rejects_unscoped_or_non_additive_handoff(change):
    old, new, orig, shadow = shared_configs()
    if change == "no_guard":
        new["routing"]["rules"][3]["inboundTag"] = [orig]
    elif change == "catchall":
        new["routing"]["rules"][1].pop("user")
    elif change == "alias_collision":
        new["inbounds"][-1]["settings"]["clients"][1]["id"] = "10000000-0000-4001-8000-000000000001"
    elif change == "other_user":
        new["inbounds"][-1]["settings"]["clients"][1]["email"] = "route_7_user_2_sub_2"
    elif change == "new_sni":
        new["inbounds"][-1]["streamSettings"]["realitySettings"]["serverNames"] = ["other.example.test"]
    elif change == "direct_default":
        old["outbounds"].reverse()
        new["outbounds"][:2] = deepcopy(old["outbounds"])
    elif change == "wrong_exit":
        new["outbounds"][-1]["settings"]["vnext"][0]["address"] = "other.example.test"
    else:
        new["routing"]["rules"][0]["outboundTag"] = "direct"
    with pytest.raises(HotAddError):
        plan_shared_listener(old, new, original=orig, prepared=shadow)


class FakeXray:
    def __init__(self, plan, fail=None):
        self._tags = {"inbounds": Counter(plan.previous_inbounds), "outbounds": Counter(plan.previous_outbounds)}
        self._rules = [("conn-limit", "block"), *plan.previous_rules]
        self.calls = []
        self.fail = fail

    def tags(self, kind):
        return self._tags[kind].copy()

    def rules(self):
        return self._rules.copy()

    def call(self, verb, *args, config=None):
        self.calls.append(verb)
        if verb in {"adi", "ado"}:
            kind = "inbounds" if verb == "adi" else "outbounds"
            self._tags[kind].update([config[kind][0]["tag"]])
        elif verb == "adrules":
            assert args == ("-append",)
            self._rules.extend((r["ruleTag"], r["outboundTag"]) for r in config["routing"]["rules"])
        elif verb == "rmrules":
            self._rules[:] = [r for r in self._rules if r[0] != args[0]]
        else:
            assert verb in {"rmi", "rmo"}
            del self._tags["inbounds" if verb == "rmi" else "outbounds"][args[0]]
        if verb == self.fail:
            # Lost RPC response can mean the operation already took effect.
            raise HotAddError("test unconfirmed RPC")


def test_api_mutation_order_and_rollback_preserve_transient_source_blocks():
    plan = plan_live_addition(*configs(), TAG)
    api = FakeXray(plan)
    before = api.rules()
    add_live(api, plan)
    assert api.rules() == [*before, (plan.route_rule_tag, OUT), (plan.deny_rule_tag, "block")]
    remove_live(api, plan)
    assert api.rules() == before
    assert api.calls == ["ado", "adrules", "adi", "rmi", "rmrules", "rmrules", "rmo"]


@pytest.mark.parametrize("verb", ["ado", "adrules", "adi"])
def test_failed_api_call_after_mutation_rolls_back_new_objects_only(verb):
    plan = plan_live_addition(*configs(), TAG)
    api = FakeXray(plan, fail=verb)
    old = (api.tags("inbounds"), api.tags("outbounds"), api.rules())
    with pytest.raises(HotAddError, match="unconfirmed"):
        add_live(api, plan)
    assert (api.tags("inbounds"), api.tags("outbounds"), api.rules()) == old


def test_rollback_leaves_outbound_intact_when_listener_removal_not_confirmed():
    plan = plan_live_addition(*configs(), TAG)
    api = FakeXray(plan)
    add_live(api, plan)
    api.fail = "rmi"
    with pytest.raises(HotAddError, match="unconfirmed"):
        remove_live(api, plan)
    assert OUT in api.tags("outbounds")
    assert (plan.route_rule_tag, OUT) in api.rules()
