"""Optional, node-local ISP test for exactly one authenticated subscription."""

import copy
import ipaddress
import json
import re
from pathlib import Path
from urllib.parse import unquote, urlsplit

PROFILE = Path("/data/node-control/personal-ai.json")
TAG = "personal-ai-isp"
# Match product hosts, not shared identity/social networks wholesale.
# Gemini is intentionally excluded so each node's Gemini policy (WARP/DNS/Decodo) stays in charge.
DOMAINS = (
    "domain:chatgpt.com",
    "domain:oaistatic.com",
    "domain:oaiusercontent.com",
    "full:auth.openai.com",
    "full:auth0.openai.com",
    "full:api.openai.com",
    "domain:claude.ai",
    "full:claude.com",
    "domain:anthropic.com",
    "domain:grok.com",
    "full:grok.x.ai",
    "full:api.x.ai",
    "domain:meta.ai",
    "geosite:microsoft",
    "domain:stripe.com",
    "domain:stripe.network",
    "domain:stripecdn.com",
)


def validate(profile: dict) -> dict:
    def valid_host(host):
        try:
            return ipaddress.ip_address(host).is_global and not ipaddress.ip_address(host).is_multicast
        except ValueError:
            return bool(
                re.fullmatch(r"(?=.{3,253}$)(?:[a-zA-Z0-9-]+\.)+[a-zA-Z][a-zA-Z0-9-]*", host)
            ) and not host.lower().endswith((".localhost", ".local", ".internal", ".home.arpa", ".test", ".invalid"))

    try:
        user, subscription, port = (profile[k] for k in ("user_id", "subscription_id", "port"))
        if any(type(n) is not int or n < 1 for n in (user, subscription, port)) or port > 65535:
            raise ValueError
        address, username, password = (profile[k] for k in ("address", "username", "password"))
        if not isinstance(address, str) or not valid_host(address):
            raise ValueError
        if not all(
            isinstance(s, str) and 0 < len(s.encode()) <= 255 and not any(ord(c) < 32 or ord(c) == 127 for c in s)
            for s in (username, password)
        ):
            raise ValueError
        dialer_proxy = profile.get("dialer_proxy")
        if dialer_proxy is not None and (
            not isinstance(dialer_proxy, str)
            or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}", dialer_proxy)
        ):
            raise ValueError
    except (KeyError, TypeError, ValueError):
        raise ValueError("Invalid node-local personal AI profile") from None
    validated = {
        "user_id": user,
        "subscription_id": subscription,
        "address": address,
        "port": port,
        "username": username,
        "password": password,
    }
    if dialer_proxy is not None:
        validated["dialer_proxy"] = dialer_proxy
    return validated


def from_url(url: str, user: int, subscription: int) -> dict:
    try:
        u = urlsplit(url.strip())
        if (
            u.scheme not in {"socks5", "socks5h"}
            or u.path not in ("", "/")
            or u.query
            or u.fragment
            or u.username is None
            or u.password is None
        ):
            raise ValueError
        return validate(
            {
                "user_id": user,
                "subscription_id": subscription,
                "address": u.hostname,
                "port": u.port,
                "username": unquote(u.username, errors="strict"),
                "password": unquote(u.password, errors="strict"),
            }
        )
    except (TypeError, ValueError):
        raise ValueError("Expected a valid SOCKS5 proxy URL") from None


def load_profile() -> dict | None:
    try:
        return validate(json.loads(PROFILE.read_text()))
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        raise ValueError("Cannot read node-local personal AI profile") from None


def _insertion_index(rules: list[dict]) -> int:
    """Insert after management/private-network guards, ahead of Gemini and cascade rules."""
    guard_end = 0
    for i, r in enumerate(rules):
        inbound_tags = r.get("inboundTag") or []
        ips = r.get("ip") or []
        domains = r.get("domain") or []
        if (
            inbound_tags == ["api"]
            or inbound_tags == ["reality-split"]
            or "geoip:private" in ips
            or "geosite:private" in domains
            or "full:lb.aegisvpn.org" in domains
            or r.get("ruleTag") == "conn-limit"
        ):
            guard_end = i + 1
    if guard_end == 0 or not any(
        "geoip:private" in (r.get("ip") or []) or "geosite:private" in (r.get("domain") or [])
        for r in rules[:guard_end]
    ):
        raise ValueError("Expected private-network guards before personal AI rules")
    gemini_index = next((i for i, r in enumerate(rules) if "domain:gemini.google.com" in (r.get("domain") or [])), None)
    if gemini_index is not None and gemini_index < guard_end:
        raise ValueError("Expected Gemini rules after private-network guards")
    cascade_index = next(
        (
            i
            for i, r in enumerate(rules)
            if str(r.get("outboundTag", "")).startswith("cascade-")
            or str(r.get("balancerTag", "")).startswith("cascade-")
            or r.get("ruleTag") == "cascade-entry-default-deny"
        ),
        None,
    )
    if cascade_index is not None and cascade_index < guard_end:
        raise ValueError("Expected cascade rules after private-network guards")
    return guard_end


def apply(config: dict, profile: dict | None) -> bool:
    if (
        profile is None
        and not any(o.get("tag") == TAG for o in config.get("outbounds", []))
        and not any(r.get("ruleTag") == TAG for r in config.get("routing", {}).get("rules", []))
    ):
        return False
    candidate = copy.deepcopy(config)
    outbounds = candidate["outbounds"]
    rules = candidate["routing"]["rules"]
    position = next((i for i, o in enumerate(outbounds) if o.get("tag") == TAG), None)
    outbounds[:] = [o for o in outbounds if o.get("tag") != TAG]
    rules[:] = [r for r in rules if r.get("ruleTag") != TAG]
    if profile is not None:
        p = validate(profile)
        index = _insertion_index(rules)
        inbounds = sorted(
            i["tag"] for i in candidate.get("inbounds", []) if i.get("protocol") == "vless" and i.get("tag")
        )
        if not inbounds:
            raise ValueError("No authenticated VLESS inbounds")
        identity = (
            rf"regexp:^(?:route_[1-9][0-9]*_)?user_{p['user_id']}_sub_{p['subscription_id']}"
            r"(?:_dev_[1-9][0-9]*)?(?:_cdn)?$"
        )
        match = {
            "type": "field",
            "ruleTag": TAG,
            "inboundTag": inbounds,
            "user": [identity],
            "domain": list(DOMAINS),
            "port": "443",
        }
        rules[index:index] = [
            {**match, "network": "udp", "outboundTag": "block"},
            {**match, "network": "tcp", "outboundTag": TAG},
        ]
        # A reapply must not reorder existing outbounds. In particular, this
        # opt-in proxy must never become Xray's default (first outbound).
        if not outbounds:
            raise ValueError("Expected an existing default outbound")
        outbound: dict = {
            "tag": TAG,
            "protocol": "socks",
            "settings": {
                "servers": [
                    {
                        "address": p["address"],
                        "port": p["port"],
                        "users": [{"user": p["username"], "pass": p["password"]}],
                    },
                ]
            },
        }
        if p.get("dialer_proxy"):
            if not any(o.get("tag") == p["dialer_proxy"] for o in outbounds):
                raise ValueError(f"Unknown dialer_proxy outbound: {p['dialer_proxy']}")
            outbound["streamSettings"] = {"sockopt": {"dialerProxy": p["dialer_proxy"]}}
        first_cascade_out = next(
            (i for i, o in enumerate(outbounds) if str(o.get("tag", "")).startswith("cascade-")),
            None,
        )
        if position is not None and position > 0 and (first_cascade_out is None or position <= first_cascade_out):
            insert_at = position
        elif first_cascade_out is not None and first_cascade_out > 0:
            insert_at = first_cascade_out
        else:
            insert_at = len(outbounds)
        outbounds.insert(insert_at, outbound)
        # QUIC sniffing is required so our UDP/443 block rule matches HTTP/3
        # connections (e.g. Cloudflare/Claude) sent by IP and forces fallback to
        # TCP/443 through the ISP proxy instead of bypassing it over QUIC.
        inbounds_cfg = candidate.get("inbounds", [])
        for inbound in inbounds_cfg:
            if inbound.get("protocol") != "vless":
                continue
            sniffing = inbound.get("sniffing") or {}
            overrides = sniffing.get("destOverride", [])
            if "tls" in overrides and not sniffing.get("routeOnly"):
                normalized = list(dict.fromkeys([*overrides, "quic"]))
                if normalized != overrides:
                    inbound["sniffing"] = {**sniffing, "destOverride": normalized}
    if candidate == config:
        return False
    config.clear()
    config.update(candidate)
    return True
