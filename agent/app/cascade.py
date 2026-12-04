from __future__ import annotations

import re
from collections import defaultdict

from .control_models import DesiredCascadeRoute
from .xray_config import copy_routing_config

_TAG_PREFIX = "cascade-"
ENTRY_DENY_TAG = "cascade-entry-default-deny"
CLIENT_EMAIL = r"user_[1-9][0-9]*_sub_[1-9][0-9]*(_dev_[1-9][0-9]*)?"
ALIAS_EMAIL = re.compile(rf"route_([1-9][0-9]*)_({CLIENT_EMAIL})")
SERVICE_EMAIL = re.compile(r"cascade_route_[1-9][0-9]*_entry_[1-9][0-9]*")


def alias_principal(email: str) -> str:
    alias = ALIAS_EMAIL.fullmatch(email)
    return alias[2] if alias else email


def alias_route_id(email: str) -> int | None:
    alias = ALIAS_EMAIL.fullmatch(email)
    return int(alias[1]) if alias else None


def is_service_email(email: str) -> bool:
    return bool(SERVICE_EMAIL.fullmatch(email))


class CascadeConfigError(ValueError):
    pass


def direct_entry_inbounds(config: dict) -> list[dict]:
    """One native public XHTTP listener: no trusted PROXY header is necessary."""
    candidates = [i for i in config.get("inbounds", []) if i.get("protocol") == "vless"]
    if len(candidates) != 1:
        raise CascadeConfigError("a direct cascade entry needs exactly one VLESS inbound")
    inbound = candidates[0]
    stream = inbound.get("streamSettings", {})
    if (
        inbound.get("tag") != "vless-in" or inbound.get("port") != 443
        or inbound.get("listen") in {"127.0.0.1", "::1"}
        or stream.get("network") != "xhttp" or stream.get("security") != "reality"
        or stream.get("sockopt", {}).get("acceptProxyProtocol")
    ):
        raise CascadeConfigError("invalid native XHTTP/443 for direct cascade entry")
    if not _has_blackhole(config) or _entry_deny_index(config.get("routing", {}).get("rules", []), {"vless-in"}) is None:
        raise CascadeConfigError("direct cascade entry is missing the fail-closed rule")
    return candidates


def entry_inbounds(
    config: dict, tags: list[str] | tuple[str, ...], shared: dict[str, str] | None = None,
) -> list[dict]:
    """Preserve, rather than regenerate, the configured listeners on boot."""
    if not tags or not all(isinstance(tag, str) and tag for tag in tags) or len(set(tags)) != len(tags):
        raise CascadeConfigError("invalid cascade entry tags")
    candidates = [i for i in config.get("inbounds", []) if i.get("protocol") == "vless"]
    if sorted(i.get("tag", "") for i in candidates) != sorted(tags):
        raise CascadeConfigError("unexpected VLESS inbound on cascade entry")
    pairs = shared or {}
    if pairs and not _has_default_deny(config):
        raise CascadeConfigError("shared entry requires a blackhole default outbound")
    if (set(pairs) & set(pairs.values()) or len(set(pairs.values())) != len(pairs)
            or (set(pairs) | set(pairs.values())) - set(tags)):
        raise CascadeConfigError("invalid shared entry listener pair")
    ports = set()
    names = defaultdict(set)
    by_tag = {i["tag"]: i for i in candidates}
    for inbound in candidates:
        stream = inbound.get("streamSettings", {})
        reality = stream.get("realitySettings", {})
        server_names = reality.get("serverNames", [])
        port = inbound.get("port")
        if (
            inbound.get("listen") not in {"127.0.0.1", "::1"}
            or type(port) is not int or not 1024 <= port <= 65535 or port in ports
            or stream.get("network") != "xhttp" or stream.get("security") != "reality"
            or stream.get("sockopt", {}).get("acceptProxyProtocol") is not True
            or not isinstance(server_names, list) or len(server_names) != 1 or not isinstance(server_names[0], str)
            or not server_names[0]
        ):
            raise CascadeConfigError("invalid loopback XHTTP listener for cascade entry")
        ports.add(port)
        names[server_names[0].lower()].add(inbound["tag"])
    allowed_pairs = {frozenset((old, new)) for old, new in pairs.items()}
    if any(len(group) != 1 and frozenset(group) not in allowed_pairs for group in names.values()):
        raise CascadeConfigError("ambiguous cascade SNI")
    for old, new in pairs.items():
        if by_tag[old]["streamSettings"] != by_tag[new]["streamSettings"]:
            raise CascadeConfigError("a prepared listener must keep the original XHTTP and TLS identity")
    if not _has_blackhole(config) or _entry_deny_index(config.get("routing", {}).get("rules", []), set(tags)) is None:
        raise CascadeConfigError("cascade entry is missing the fail-closed rule")
    return candidates


def _has_default_deny(config: dict) -> bool:
    outbounds = config.get("outbounds") or []
    return bool(outbounds and outbounds[0].get("tag") == "block" and outbounds[0].get("protocol") == "blackhole")


def _has_blackhole(config: dict) -> bool:
    return any(o.get("tag") == "block" and o.get("protocol") == "blackhole" for o in config.get("outbounds", []))


def _entry_deny_index(rules: list[dict], scope: set[str]) -> int | None:
    matches = [(i, rule) for i, rule in enumerate(rules) if rule.get("ruleTag") == ENTRY_DENY_TAG]
    if not matches:
        return None
    if len(matches) != 1:
        raise CascadeConfigError("duplicate cascade entry deny rule")
    index, rule = matches[0]
    if (
        rule.get("type") != "field" or rule.get("outboundTag") != "block"
        or not isinstance(rule.get("inboundTag"), list) or not scope.issubset(rule["inboundTag"])
        or set(rule) != {"type", "outboundTag", "inboundTag", "ruleTag"}
    ):
        raise CascadeConfigError("invalid cascade entry deny scope")
    return index


def _outbound(route: DesiredCascadeRoute, index: int) -> dict:
    exit_node = route.exits[index]
    tag = f"{_TAG_PREFIX}{route.route_id}-exit-{exit_node.position}"
    return {
        "tag": tag,
        "protocol": "vless",
        "settings": {
            "vnext": [
                {
                    "address": exit_node.host,
                    "port": exit_node.port,
                    "users": [
                        {
                            "id": exit_node.uuid,
                            "encryption": "none",
                        }
                    ],
                }
            ]
        },
        "streamSettings": {
            "network": "xhttp",
            "security": "reality",
            "realitySettings": {
                "publicKey": exit_node.public_key,
                "shortId": exit_node.short_id,
                "serverName": exit_node.server_name,
                "fingerprint": "chrome",
                "show": False,
            },
            "xhttpSettings": {
                "path": exit_node.xhttp_path or "/",
                "mode": "packet-up",
                "xmux": {
                    "maxConcurrency": "16-32",
                    "maxConnections": 0,
                    "cMaxReuseTimes": 0,
                    "hMaxRequestTimes": "500-1000",
                    "hMaxReusableSecs": "1800-3600",
                    "hKeepAlivePeriod": 30,
                },
            },
        },
    }


def _strip_managed(config: dict) -> None:
    routing = config.get("routing") or {}
    had_managed = any(
        str(outbound.get("tag", "")).startswith(_TAG_PREFIX) for outbound in config.get("outbounds", [])
    ) or any(str(balancer.get("tag", "")).startswith(_TAG_PREFIX) for balancer in routing.get("balancers", []))
    if "outbounds" in config:
        config["outbounds"] = [
            outbound for outbound in config["outbounds"] if not str(outbound.get("tag", "")).startswith(_TAG_PREFIX)
        ]
    if "routing" in config:
        routing["rules"] = [
            rule for rule in routing.get("rules", [])
            if not any(str(rule.get(key, "")).startswith(_TAG_PREFIX) for key in ("balancerTag", "outboundTag"))
        ]
        balancers = [
            balancer
            for balancer in routing.get("balancers", [])
            if not str(balancer.get("tag", "")).startswith(_TAG_PREFIX)
        ]
        if balancers:
            routing["balancers"] = balancers
        else:
            routing.pop("balancers", None)
    if had_managed:
        config.pop("observatory", None)


def apply_cascade_routes(
    config: dict,
    routes: list[DesiredCascadeRoute],
    *, shared: dict[str, str] | None = None,
) -> bool:
    """Apply the exact cascade state.

    A dedicated entry selects exactly one exit per inbound, with no synthetic
    traffic. Legacy entries can still use a fail-closed multi-exit balancer.
    """
    candidate = copy_routing_config(config)
    _strip_managed(candidate)
    if not routes:
        if candidate == config:
            return False
        config.clear()
        config.update(candidate)
        return True

    if not _has_blackhole(candidate):
        raise CascadeConfigError("cascade route requires a blackhole fallback")
    routing = candidate.setdefault("routing", {})
    rules = routing.get("rules", [])
    pairs = shared or {}
    prepared = set(pairs.values())
    scope = {tag for route in routes for tag in route.inbound_tags} | prepared | set(pairs)
    deny_index = _entry_deny_index(rules, scope)
    if pairs and (deny_index is None or not _has_default_deny(candidate)):
        raise CascadeConfigError("shared entries need both the explicit and default deny guards")
    claimed_inbounds: set[str] = set()
    claimed_routes: set[int] = set()
    all_subjects: list[str] = []
    managed_rules: list[dict] = []
    managed_balancers: list[dict] = []
    for route in sorted(routes, key=lambda item: item.route_id):
        overlap = claimed_inbounds.intersection(route.inbound_tags)
        # Prepared listeners route by authenticated route-specific email.
        # Every other listener still has exactly one fixed exit.
        if route.route_id in claimed_routes:
            raise CascadeConfigError("duplicate cascade route ID")
        claimed_routes.add(route.route_id)
        if overlap and (len(route.inbound_tags) != 1 or not overlap.issubset(prepared)):
            raise CascadeConfigError(f"cascade inbound is claimed by multiple routes: {sorted(overlap)}")
        claimed_inbounds.update(route.inbound_tags)
        strategy = str(route.health_policy.get("strategy") or "leastPing")
        if strategy != "leastPing":
            raise CascadeConfigError(f"unsupported cascade health strategy: {strategy}")
        if any(not exit_node.xhttp_path.startswith("/") for exit_node in route.exits):
            raise CascadeConfigError("cascade XHTTP path must start with '/'")
        outbounds = [_outbound(route, index) for index in range(len(route.exits))]
        tags = [outbound["tag"] for outbound in outbounds]
        candidate.setdefault("outbounds", []).extend(outbounds)
        if deny_index is not None:
            if len(tags) != 1:
                raise CascadeConfigError("a dedicated entry route must select one exit")
            for inlet in route.inbound_tags:
                if len(route.inbound_tags) != 1 and (inlet in prepared or inlet in pairs):
                    raise CascadeConfigError("shared cascade routes need a dedicated inbound tag")
            rule = {"type": "field", "inboundTag": list(route.inbound_tags), "outboundTag": tags[0]}
            if prepared.intersection(route.inbound_tags):
                rule["user"] = [rf"regexp:^route_{route.route_id}_{CLIENT_EMAIL}$"]
            managed_rules.append(rule)
            for inlet in route.inbound_tags:
                if inlet in pairs:
                    managed_rules.append({**rule, "inboundTag": [pairs[inlet]], "user": [rf"regexp:^{CLIENT_EMAIL}$"]})
            continue
        all_subjects.extend(tags)
        balancer_tag = f"{_TAG_PREFIX}{route.route_id}-balancer"
        managed_balancers.append(
            {
                "tag": balancer_tag,
                "selector": tags,
                "strategy": {"type": strategy},
                # Without this tag, Xray's dispatcher can pick its default
                # outbound when the balancer has no healthy outbound.
                "fallbackTag": "block",
            }
        )
        managed_rules.append(
            {
                "type": "field",
                "inboundTag": list(route.inbound_tags),
                "balancerTag": balancer_tag,
            }
        )

    # Dedicated entries keep private/auth policy ahead of this marker and
    # deny traffic when a route was not applied or has been withdrawn.
    index = deny_index or 0
    routing["rules"] = rules[:index] + managed_rules + rules[index:]
    if managed_balancers:
        routing["balancers"] = managed_balancers
        candidate["observatory"] = {
            "subjectSelector": all_subjects,
            "probeUrl": str(routes[0].health_policy.get("probe_url") or "https://www.gstatic.com/generate_204"),
            "probeInterval": str(routes[0].health_policy.get("probe_interval") or "10s"),
            "enableConcurrency": True,
        }
    if candidate == config:
        return False
    config.clear()
    config.update(candidate)
    return True
