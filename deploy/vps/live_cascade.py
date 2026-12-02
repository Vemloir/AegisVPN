"""Conservative planner for adding one fixed cascade through the live Xray API.

It never replaces the live router: the entry may already have transient
source-IP rules that are not present in the persistent JSON. Callers must
keep the new public frontend pointed at its ordinary site until verification.
"""

from __future__ import annotations

import json
import re
import subprocess
from collections import Counter
from copy import deepcopy
from dataclasses import dataclass, field
from uuid import UUID

DENY = "cascade-entry-default-deny"


def _rule_summary(rules: list[dict]) -> list[tuple[str, str]]:
    return [(rule.get("ruleTag", ""), rule.get("outboundTag", "")) for rule in rules]


class HotAddError(ValueError):
    pass


@dataclass(frozen=True)
class LiveAddition:
    inbound: dict = field(repr=False)
    outbound: dict = field(repr=False)
    rules: tuple[dict, ...] = field(repr=False)
    previous_rules: tuple[tuple[str, str], ...]
    previous_inbounds: tuple[str, ...]
    previous_outbounds: tuple[str, ...]

    @property
    def route_rule_tag(self) -> str:
        return self.rules[0]["ruleTag"]

    @property
    def deny_rule_tag(self) -> str:
        return self.rules[-1]["ruleTag"]

    @property
    def rule_tags(self) -> tuple[str, ...]:
        return tuple(rule["ruleTag"] for rule in self.rules)


def _entries(config: dict, key: str, tag: str) -> list[dict]:
    return [row for row in config.get(key, []) if row.get("tag") == tag]


def _one(rows: list, message: str):
    if len(rows) != 1:
        raise HotAddError(message)
    return rows[0]


def plan_live_addition(before: dict, candidate: dict, inbound_tag: str) -> LiveAddition:
    if not re.fullmatch(r"vless-in-[a-z0-9-]{1,40}", inbound_tag):
        raise HotAddError("invalid dedicated inbound tag")
    old_router = before.get("routing", {})
    new_router = candidate.get("routing", {})
    if any(
        r.get("balancers") or "observatory" in conf or "burstObservatory" in conf
        for r, conf in ((old_router, before), (new_router, candidate))
    ):
        raise HotAddError("only fixed, non-balancing cascade entries support additive live changes")
    if _entries(before, "inbounds", inbound_tag):
        raise HotAddError("an existing inbound cannot be modified live by this planner")
    inbound = _one(_entries(candidate, "inbounds", inbound_tag), "exactly one new inbound is required")
    stream = inbound.get("streamSettings", {})
    port = inbound.get("port")
    if (
        inbound.get("listen") != "127.0.0.1"
        or type(port) is not int
        or not 1024 <= port <= 65535
        or any(row.get("port") == port for row in before.get("inbounds", []))
        or inbound.get("protocol") != "vless"
        or stream.get("network") != "xhttp"
        or stream.get("security") != "reality"
        or stream.get("sockopt", {}).get("acceptProxyProtocol") is not True
    ):
        raise HotAddError("new listener must be a separate loopback XHTTP/REALITY listener with PROXY protocol")
    old_rules = old_router.get("rules", [])
    new_rules = new_router.get("rules", [])
    idx = _one(
        [i for i, rule in enumerate(old_rules) if rule.get("ruleTag") == DENY], "missing unique entry deny guard"
    )
    deny = old_rules[idx]
    if (
        set(deny) != {"type", "inboundTag", "outboundTag", "ruleTag"}
        or deny["type"] != "field"
        or deny["outboundTag"] != "block"
        or not isinstance(deny["inboundTag"], list)
        or not any(o.get("protocol") == "blackhole" for o in _entries(before, "outbounds", "block"))
    ):
        raise HotAddError("invalid fail-closed entry guard")
    if len(new_rules) != len(old_rules) + 1:
        raise HotAddError("candidate must add one fixed route")
    added_rule = new_rules[idx]
    new_tag = added_rule.get("outboundTag", "")
    if added_rule != {"type": "field", "inboundTag": [inbound_tag], "outboundTag": new_tag}:
        raise HotAddError("new fixed route is not in its canonical position before the deny guard")
    if not re.fullmatch(r"cascade-[0-9]+-exit-0", new_tag) or _entries(before, "outbounds", new_tag):
        raise HotAddError("a unique fixed cascade exit is required")
    outbound = _one(_entries(candidate, "outbounds", new_tag), "exactly one new outbound is required")
    target_stream = outbound.get("streamSettings", {})
    peers = outbound.get("settings", {}).get("vnext", [])
    if (
        outbound.get("protocol") != "vless"
        or target_stream.get("network") != "xhttp"
        or target_stream.get("security") != "reality"
        or len(peers) != 1
        or peers[0].get("port") != 443
    ):
        raise HotAddError("new outbound must be one fixed XHTTP/REALITY peer on 443")
    for intervening in old_rules[idx:]:
        scoped = isinstance(intervening.get("inboundTag"), list) and inbound_tag not in intervening["inboundTag"]
        if intervening.get("balancerTag") or (intervening.get("outboundTag") != "block" and not scoped):
            raise HotAddError("an earlier live rule could intercept the new inbound; cannot append safely")
    comparable = deepcopy(candidate)
    comparable["inbounds"] = [row for row in candidate["inbounds"] if row.get("tag") != inbound_tag]
    comparable["outbounds"] = [row for row in candidate["outbounds"] if row.get("tag") != new_tag]
    if not candidate["outbounds"] or candidate["outbounds"][0] != before["outbounds"][0]:
        raise HotAddError("default outbound would change")
    restored_rules = comparable["routing"]["rules"]
    if restored_rules[idx + 1] != {**deny, "inboundTag": [*deny["inboundTag"], inbound_tag]}:
        raise HotAddError("the original deny guard must also cover the new inbound on boot")
    restored_rules.pop(idx)
    restored_rules[idx] = deny
    if comparable != before:
        raise HotAddError("existing Xray configuration changed")
    suffix = new_tag.removesuffix("-exit-0")
    return LiveAddition(
        deepcopy(inbound),
        deepcopy(outbound),
        (
            {**deepcopy(added_rule), "ruleTag": f"live-{suffix}-route"},
            {"type": "field", "inboundTag": [inbound_tag], "outboundTag": "block", "ruleTag": f"live-{suffix}-deny"},
        ),
        tuple(_rule_summary(old_rules)),
        tuple(row["tag"] for row in before["inbounds"]),
        tuple(row["tag"] for row in before["outbounds"]),
    )


_PRINCIPAL = r"user_[1-9][0-9]*_sub_[1-9][0-9]*(_dev_[1-9][0-9]*)?"


def _vless_key(record: dict) -> bytes:
    # Xray's VLESS validator treats bytes 6 and 7 as a route selector, not
    # credential bits. Compare the effective keys, not their full UUID string.
    try:
        value = UUID(record["id"]).bytes
    except (ValueError, TypeError, KeyError):
        raise HotAddError("invalid VLESS credential in the prepared listener") from None
    return value[:6] + value[8:]


def plan_shared_listener(before: dict, candidate: dict, *, original: str, prepared: str) -> LiveAddition:
    """Stage one alternate local listener with exactly the same public identity.

    The old listener stays intact (including credentials and its route) until
    existing frontend connections drain. The new one accepts scoped NY aliases
    and the unchanged Stockholm credentials, never using the default outbound.
    """
    if (
        not all(re.fullmatch(r"vless-in-[a-z0-9-]{1,40}", tag) for tag in (original, prepared))
        or original == prepared
        or _entries(before, "inbounds", prepared)
    ):
        raise HotAddError("invalid new shared listener tag")
    old_inlet = _one(_entries(before, "inbounds", original), "original shared source listener missing")
    new_inlet = _one(_entries(candidate, "inbounds", prepared), "new shared listener missing")
    port = new_inlet.get("port")
    s = old_inlet.get("streamSettings", {})
    if (
        old_inlet.get("protocol") != "vless"
        or old_inlet.get("listen") != "127.0.0.1"
        or type(port) is not int
        or not 1024 <= port <= 65535
        or any(i.get("port") == port for i in before["inbounds"])
        or s.get("security") != "reality"
        or s.get("network") != "xhttp"
        or s.get("sockopt", {}).get("acceptProxyProtocol") is not True
    ):
        raise HotAddError("prepared source must be a distinct loopback XHTTP/REALITY PROXY listener")
    base_clients = old_inlet["settings"]["clients"]
    new_clients = new_inlet["settings"]["clients"]
    equivalent_inlet = deepcopy(new_inlet)
    equivalent_inlet.update(tag=original, port=old_inlet["port"])
    equivalent_inlet["settings"]["clients"] = base_clients
    if old_inlet != equivalent_inlet:
        raise HotAddError("prepared listener changed the original TLS/XHTTP identity")
    base_emails = {r["email"] for r in base_clients}
    aliases = [r for r in new_clients if r.get("email") not in base_emails]
    if not aliases or base_clients != [r for r in new_clients if r.get("email") in base_emails]:
        raise HotAddError("prepared listener must preserve every ordinary credential and add only aliases")
    if len({_vless_key(r) for r in new_clients}) != len(new_clients):
        raise HotAddError("shared listener has colliding VLESS credentials")

    comparable = deepcopy(candidate)
    comparable["inbounds"] = [i for i in candidate["inbounds"] if i.get("tag") != prepared]
    old_rules = before["routing"]["rules"]
    new_rules = comparable["routing"]["rules"]
    deny = _one([r for r in old_rules if r.get("ruleTag") == DENY], "missing default deny guard")
    new_deny = _one([r for r in new_rules if r.get("ruleTag") == DENY], "missing prepared deny guard")
    stock = _one(
        [
            r
            for r in old_rules
            if r.get("inboundTag") == [original] and re.fullmatch(r"cascade-[0-9]+-exit-0", r.get("outboundTag", ""))
        ],
        "missing original fixed exit",
    )
    tag = stock["outboundTag"]
    if (
        stock != {"type": "field", "inboundTag": [original], "outboundTag": tag}
        or set(deny) != {"type", "inboundTag", "outboundTag", "ruleTag"}
        or deny["outboundTag"] != "block"
        or deny["type"] != "field"
        or original not in deny["inboundTag"]
        or new_deny != {**deny, "inboundTag": [*deny["inboundTag"], prepared]}
        or not any(o.get("protocol") == "blackhole" for o in _entries(before, "outbounds", "block"))
    ):
        raise HotAddError("shared listener is missing a strict deny guard or source route")
    added = [r for r in new_rules if r.get("inboundTag") == [prepared]]
    stock_rule = {**stock, "inboundTag": [prepared], "user": [rf"regexp:^{_PRINCIPAL}$"]}
    if (
        len(added) != 2
        or stock_rule not in added
        or any(new_rules.index(r) >= new_rules.index(new_deny) for r in added)
    ):
        raise HotAddError("missing disjoint user routes before the persistent deny guard")
    ny_rule = _one([r for r in added if r != stock_rule], "missing alias exit rule")
    target = ny_rule.get("outboundTag", "")
    match = re.fullmatch(r"cascade-([1-9][0-9]*)-exit-0", target)
    if not match or _entries(before, "outbounds", target):
        raise HotAddError("shared alias must select one new fixed exit")
    route_id = match[1]
    if ny_rule != {
        "type": "field",
        "inboundTag": [prepared],
        "outboundTag": target,
        "user": [rf"regexp:^route_{route_id}_{_PRINCIPAL}$"],
    }:
        raise HotAddError("shared alias selector does not match its fixed exit")
    prefix = f"route_{route_id}_"
    principal_names = {a["email"].removeprefix(prefix) for a in aliases}
    if (
        not all(re.fullmatch(rf"{prefix}{_PRINCIPAL}", a["email"]) for a in aliases)
        or not principal_names.issubset(base_emails)
        or len(principal_names) != len(aliases)
    ):
        raise HotAddError("shared alias is not bound to exactly one ordinary credential")
    outbound = _one(_entries(candidate, "outbounds", target), "missing new fixed VLESS handler")
    peers = outbound.get("settings", {}).get("vnext", [])
    exit_stream = outbound.get("streamSettings", {})
    names = s.get("realitySettings", {}).get("serverNames", [])
    sni = exit_stream.get("realitySettings", {}).get("serverName", "")
    if (
        outbound.get("protocol") != "vless"
        or exit_stream.get("security") != "reality"
        or exit_stream.get("network") != "xhttp"
        or len(peers) != 1
        or peers[0].get("port") != 443
        or len(names) != 1
        or not sni.endswith("." + names[0])
        or peers[0].get("address") != sni
    ):
        raise HotAddError("shared alias exit must dial its own XHTTP/REALITY hostname on port 443")
    comparable["outbounds"] = [o for o in candidate["outbounds"] if o.get("tag") != target]
    default = before["outbounds"][0]
    if (
        candidate["outbounds"][0] != default
        or default.get("tag") != "block"
        or default.get("protocol") != "blackhole"
        or before["routing"].get("balancers")
        or "observatory" in before
    ):
        raise HotAddError("shared handoff requires a blackhole default and a fixed router")
    first_added = min(new_rules.index(r) for r in added)
    for rule in new_rules[first_added:]:
        if rule in added or rule == new_deny:
            continue
        if rule.get("outboundTag") != "block" and not isinstance(rule.get("inboundTag"), list):
            raise HotAddError("an older unscoped route could intercept the shared listener")
    comparable["routing"]["rules"] = [deny if r == new_deny else r for r in new_rules if r not in added]
    if comparable != before:
        raise HotAddError("existing Xray paths would change during the shared handoff")
    return LiveAddition(
        deepcopy(new_inlet),
        deepcopy(outbound),
        (
            {**ny_rule, "ruleTag": f"live-shared-{route_id}-alias"},
            {**stock_rule, "ruleTag": f"live-shared-{route_id}-original"},
            {
                "type": "field",
                "inboundTag": [prepared],
                "outboundTag": "block",
                "ruleTag": f"live-shared-{route_id}-deny",
            },
        ),
        tuple(_rule_summary(old_rules)),
        tuple(row["tag"] for row in before["inbounds"]),
        tuple(row["tag"] for row in before["outbounds"]),
    )


class XrayLiveAPI:
    def __init__(self, command: tuple[str, ...] = ("xray",), port: int = 10085):
        if not 1024 <= port <= 65535:
            raise HotAddError("invalid local API port")
        self.command = (*command, "api")
        self.server = f"--server=127.0.0.1:{port}"

    def call(self, verb: str, *args: str, config: dict | None = None) -> str:
        # Using stdin keeps credential-bearing fragments out of argv, files
        # and logs. Some commands print configuration in list responses.
        try:
            proc = subprocess.run(
                (*self.command, verb, self.server, *args),
                input=json.dumps(config) if config is not None else "",
                text=True,
                capture_output=True,
                timeout=9,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            raise HotAddError(f"local Xray API call {verb} was not confirmed") from None
        if proc.returncode:
            raise HotAddError(f"local Xray API call {verb} failed")
        return proc.stdout

    def listing(self, verb: str, key: str) -> list[dict]:
        data = self.call(verb)
        try:
            rows = json.loads(data)[key]
            if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
                raise TypeError
        except (ValueError, TypeError, KeyError):
            raise HotAddError(f"invalid local Xray API listing ({verb})") from None
        return rows

    def tags(self, kind: str) -> Counter:
        return Counter(row["tag"] for row in self.listing({"inbounds": "lsi", "outbounds": "lso"}[kind], kind))

    def rules(self) -> list[tuple[str, str]]:
        return [(row.get("ruleTag", ""), row.get("tag", "")) for row in self.listing("lsrules", "rules")]


def promote_entry_default_deny(api: XrayLiveAPI, before: dict) -> dict:
    """Prepare a fixed entry for shared routes without a direct fallback.

    The caller must pause the writer and validate the persisted starting state
    and running Xray version. Xray selects the first handler registered after
    removing its default. Never re-register `direct` before `block`; if an
    RPC fails, leave the entry closed and stop rather than retrying blindly.
    """
    block = _one(_entries(before, "outbounds", "block"), "missing unique blackhole outbound")
    direct = _one(_entries(before, "outbounds", "direct"), "missing unique original default outbound")
    router = before.get("routing", {})
    if (
        block.get("protocol") != "blackhole"
        or direct.get("protocol") != "freedom"
        or before["outbounds"][0] != direct
        or router.get("balancers")
        or "observatory" in before
        or any(rule.get("outboundTag") == "direct" for rule in router.get("rules", []))
        or not any(
            rule.get("ruleTag") == DENY and rule.get("outboundTag") == "block" for rule in router.get("rules", [])
        )
    ):
        raise HotAddError("default promotion is allowed only on a fixed, already guarded entry")
    tags = Counter(row["tag"] for row in before["outbounds"])
    if api.tags("outbounds") != tags:
        raise HotAddError("live outbounds do not match the known entry baseline")
    api.call("rmo", "direct")
    if "direct" in api.tags("outbounds"):
        raise HotAddError("could not confirm removal of the old default")
    api.call("rmo", "block")
    if "block" in api.tags("outbounds"):
        raise HotAddError("could not confirm removal of the old explicit block")
    api.call("ado", config={"outbounds": [block]})
    if "block" not in api.tags("outbounds"):
        raise HotAddError("new default blackhole was not confirmed; not adding direct")
    api.call("ado", config={"outbounds": [direct]})
    if api.tags("outbounds") != tags:
        raise HotAddError("live outbounds do not match after default promotion")
    candidate = deepcopy(before)
    candidate["outbounds"] = [deepcopy(block), *(o for o in candidate["outbounds"] if o["tag"] != "block")]
    return candidate


def add_live(api: XrayLiveAPI, plan: LiveAddition) -> None:
    """Requires a paused config writer and an unexposed loopback listener.

    Existing inbounds/clients/rules are not replaced. The caller owns the
    persistent config, guard on the public frontend and final publication.
    """
    inbound, outbound = plan.inbound["tag"], plan.outbound["tag"]
    in_before, out_before, rules_before = api.tags("inbounds"), api.tags("outbounds"), api.rules()
    steady_rules = rules_before[1:] if rules_before[:1] == [("conn-limit", "block")] else rules_before
    if (
        in_before != Counter(plan.previous_inbounds)
        or out_before != Counter(plan.previous_outbounds)
        or steady_rules != list(plan.previous_rules)
    ):
        raise HotAddError("live Xray does not match the known starting configuration")
    rules_after = [*rules_before, *_rule_summary(list(plan.rules))]
    try:
        api.call("ado", config={"outbounds": [plan.outbound]})
        if api.tags("outbounds") != out_before + Counter([outbound]):
            raise HotAddError("fixed outbound did not appear live")
        api.call("adrules", "-append", config={"routing": {"rules": list(plan.rules)}})
        if api.rules() != rules_after:
            raise HotAddError("route and deny guard did not appear in the expected order")
        api.call("adi", config={"inbounds": [plan.inbound]})
        if api.tags("inbounds") != in_before + Counter([inbound]) or api.rules() != rules_after:
            raise HotAddError("new listener or live route did not match")
    except HotAddError:
        remove_live(api, plan)
        raise


def remove_live(api: XrayLiveAPI, plan: LiveAddition) -> None:
    """Remove the staged inbound first; never remove its exit while it exists."""
    inbound, outbound = plan.inbound["tag"], plan.outbound["tag"]
    if inbound in api.tags("inbounds"):
        api.call("rmi", inbound)
    if inbound in api.tags("inbounds"):
        raise HotAddError("rollback could not confirm closure of staged listener; exit left intact")
    for tag in plan.rule_tags:
        if any(name == tag for name, _ in api.rules()):
            api.call("rmrules", tag)
    if outbound in api.tags("outbounds"):
        api.call("rmo", outbound)
    if outbound in api.tags("outbounds") or any(name in plan.rule_tags for name, _ in api.rules()):
        raise HotAddError("rollback could not verify new tags were removed")
