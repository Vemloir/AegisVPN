from datetime import UTC, datetime, timedelta
from ipaddress import IPv6Address
from urllib.parse import urlsplit, urlunsplit

from src.core.config import settings
from src.models import Server, Subscription
from src.services import SubscriptionService
from src.services.subscription_service import _RU_CN_DIRECT_DOMAINS

# A raw VLESS link as the agent returns it from /sub/<uuid> (the agent template
# uses XHTTP). The bot's normalize_vless_uri rewrites it onto the bot's
# authoritative host/port + reality keypair.
_AGENT_RAW = (
    "vless://0146ca3d-e9b9-459a-8e54-b611dc601bec@agent-host:443?type=xhttp"
    "&security=reality&encryption=none&sni=gateway.icloud.com&fp=firefox"
    "&pbk=AGENTPBK&sid=AGENTSID&path=%2Fgr-xh&mode=auto#Testland"
)


def _hy2_node_server() -> Server:
    return Server(
        id=1,
        name="Testland",
        flag="\U0001f1ec\U0001f1f7",
        host="203.0.113.10",
        port=443,
        public_key="GRPBK",
        short_id="GRSID",
        tcp_port=2053,
    )


def _xhttp_only_server() -> Server:
    return Server(
        id=2,
        name="Finland",
        flag="\U0001f1eb\U0001f1ee",
        host="203.0.113.20",
        port=443,
        public_key="FIPBK",
        short_id="FISID",
    )


def _sub(**kwargs) -> Subscription:
    return Subscription(**kwargs)


def test_format_server_label_keeps_city():
    # Locations render as "Country | City": flag + the full stored name.
    s = Server(
        id=8, name="Germany | Frankfurt", flag="\U0001f1e9\U0001f1ea", host="h", port=443, public_key="p", short_id="s"
    )
    assert SubscriptionService.server_display_name(s) == "Germany | Frankfurt"
    assert SubscriptionService.format_server_label(s) == "\U0001f1e9\U0001f1ea Germany | Frankfurt"
    # A name without a city is unchanged.
    assert (
        SubscriptionService.server_display_name(
            Server(id=9, name="Germany", flag="x", host="h", port=443, public_key="p", short_id="s")
        )
        == "Germany"
    )


def test_duplicate_suffix_keys_on_full_name():
    from collections import Counter

    # Only an identical FULL name collides; distinct cities do not.
    de_fra1 = Server(
        id=8, name="Germany | Frankfurt", flag="\U0001f1e9\U0001f1ea", host="h1", port=443, public_key="p", short_id="s"
    )
    de_fra2 = Server(
        id=20,
        name="Germany | Frankfurt",
        flag="\U0001f1e9\U0001f1ea",
        host="h2",
        port=443,
        public_key="p",
        short_id="s",
    )
    de_muc = Server(
        id=21, name="Germany | Munich", flag="\U0001f1e9\U0001f1ea", host="h3", port=443, public_key="p", short_id="s"
    )
    counts = Counter(SubscriptionService.server_display_name(x).casefold() for x in (de_fra1, de_fra2, de_muc))
    dup = {n for n, c in counts.items() if c > 1}
    # Identical full names -> both get the №id.
    assert SubscriptionService.format_server_label(de_fra1, dup) == "\U0001f1e9\U0001f1ea Germany | Frankfurt №8"
    assert SubscriptionService.format_server_label(de_fra2, dup) == "\U0001f1e9\U0001f1ea Germany | Frankfurt №20"
    # A distinct city -> no suffix.
    assert SubscriptionService.format_server_label(de_muc, dup) == "\U0001f1e9\U0001f1ea Germany | Munich"


def test_lifetime_means_no_expiry():
    sub = _sub(plan_days=SubscriptionService.LIFETIME_PLAN_DAYS, expires_at=None)
    assert SubscriptionService.is_lifetime_subscription(sub)
    assert not sub.is_expired(datetime(9999, 12, 31))


def test_revoked_lifetime_plan_with_a_date_is_not_lifetime():
    # Revoking moves the expiry to the revoke time; plan_days stays 0.
    revoked_at = datetime(2026, 10, 1)
    sub = _sub(plan_days=SubscriptionService.LIFETIME_PLAN_DAYS, expires_at=revoked_at)
    assert not SubscriptionService.is_lifetime_subscription(sub)
    assert sub.is_expired(datetime(2026, 10, 2))


def test_expiry_after_keeps_lifetime_and_grants_it_for_the_lifetime_plan():
    now = datetime(2026, 10, 13)
    assert SubscriptionService.expiry_after(None, now, 30) is None
    assert SubscriptionService.expiry_after(now, now, SubscriptionService.LIFETIME_PLAN_DAYS) is None
    assert SubscriptionService.expiry_after(now + timedelta(days=5), now, 30) == now + timedelta(days=35)
    assert SubscriptionService.expiry_after(now - timedelta(days=5), now, 30) == now + timedelta(days=30)


def test_regular_subscription_is_not_lifetime():
    expires = datetime.now(UTC).replace(tzinfo=None) + timedelta(days=30)
    sub = _sub(plan_days=30, expires_at=expires)
    assert not SubscriptionService.is_lifetime_subscription(sub)


def test_none_is_not_lifetime():
    assert not SubscriptionService.is_lifetime_subscription(None)


def test_generate_sub_token_value_is_unique():
    seen: set[str] = set()
    for _ in range(200):
        token = SubscriptionService.generate_sub_token_value(seen)
        assert token and token not in seen
        seen.add(token)


def test_build_subscription_url_contains_token():
    url = SubscriptionService.build_subscription_url("tok123")
    assert url.startswith("http")
    assert "/sub/tok123" in url


def test_happ_android_build_number_is_not_os_version():
    # Happ appends its own build number after the OS name; it must not be read as
    # an Android version (regression: "Android 17800541067281831514").
    ua = "Happ/2.9.1/Android/17800541067281831514"
    assert SubscriptionService._detect_platform(ua) == "Android"
    assert SubscriptionService.make_device_display_name(ua) == "Android · Happ"


def test_standard_android_version_is_parsed():
    ua = "Mozilla/5.0 (Linux; Android 14; SM-S928B) AppleWebKit/537.36"
    assert SubscriptionService._detect_platform(ua) == "Android 14"


def test_happ_windows_has_no_bogus_version():
    assert SubscriptionService._detect_platform("Happ/2.9.1/Windows/2604241012503") == "Windows"


def test_ios_version_parsed_but_build_rejected():
    assert SubscriptionService._detect_platform("Happ/2.9.1/iPhone/99887766554433") == "iPhone"
    ua = "Mozilla/5.0 (iPhone; CPU iPhone OS 17_4 like Mac OS X)"
    assert SubscriptionService._detect_platform(ua) == "iPhone · iOS 17"


def test_extract_build_from_happ_ua():
    assert SubscriptionService.extract_build("Happ/2.9.1/Android/17800541067281831514") == "17800541067281831514"
    assert SubscriptionService.extract_build("Happ/2.9.1/Windows/2604241012503") == "2604241012503"


def test_extract_build_none_when_absent():
    assert SubscriptionService.extract_build("Mozilla/5.0 (iPhone; CPU iPhone OS 17_4 like Mac OS X)") is None
    assert SubscriptionService.extract_build("v2rayNG/1.8.5") is None


def test_vless_link_to_xray_config_xhttp_has_recovery_knobs_and_clean_routing():
    link = (
        "vless://0146ca3d-e9b9-459a-8e54-b611dc601bec@203.0.113.20:443?type=xhttp"
        "&security=reality&encryption=none&sni=gateway.icloud.com&fp=firefox"
        "&pbk=PUBKEY&sid=SID&path=%2Ffi-xh&mode=auto#%F0%9F%87%AB%F0%9F%87%AE Finland"
    )
    cfg = SubscriptionService._vless_link_to_xray_config(link, Server(name="Finland | Helsinki"))
    assert cfg is not None
    # proxy first => unmatched traffic falls through to the tunnel (default-proxy)
    assert [o["tag"] for o in cfg["outbounds"]] == ["proxy", "direct", "block"]
    ss = cfg["outbounds"][0]["streamSettings"]
    assert ss["network"] == "xhttp"
    assert ss["xhttpSettings"]["path"] == "/fi-xh"
    # roaming-recovery knobs are present
    assert ss["xhttpSettings"]["xmux"]["hKeepAlivePeriod"] == 15
    assert ss["sockopt"]["tcpKeepAliveIdle"] == 10
    assert ss["realitySettings"]["publicKey"] == "PUBKEY"
    assert cfg["outbounds"][0]["settings"]["vnext"][0]["users"][0]["id"] == "0146ca3d-e9b9-459a-8e54-b611dc601bec"
    # clean iOS-safe routing: ru/cn direct via a static suffix list, AsIs so the
    # geo .dat files are never loaded (they blow the iOS ~50 MB tunnel cap).
    assert cfg["routing"]["domainStrategy"] == "AsIs"
    ru_cn = {d for r in cfg["routing"]["rules"] for d in r.get("domain", [])}
    assert {"domain:ru", "domain:cn"} <= ru_cn
    assert not any(
        "geosite" in v or "geoip" in v for r in cfg["routing"]["rules"] for v in (r.get("domain", []) + r.get("ip", []))
    )
    # DNS must not leak. The system resolver may serve ONLY the domains whose
    # traffic bypasses the tunnel anyway (RU/CN); everything else must resolve
    # through the tunnel, or the user's ISP sees every name they visit from their
    # real IP — which is exactly what a dnsleak test catches.
    servers = cfg["dns"]["servers"]
    local = [s for s in servers if isinstance(s, dict) and s["address"] == "localhost"]
    assert len(local) == 1, "the system resolver must be scoped, never a catch-all"
    assert local[0]["domains"] == _RU_CN_DIRECT_DOMAINS
    assert local[0].get("skipFallback") is True, "a miss must not fall back to the ISP"

    # The catch-all resolver rides the tunnel: plain https://, never https+local://
    # (the +local suffix is what sends a query out the direct outbound).
    catch_all = [s for s in servers if isinstance(s, str)]
    assert catch_all, "there must be a resolver for everything that is not RU/CN"
    assert all(s.startswith("https://") for s in catch_all)
    assert not any("+local" in s for s in catch_all)

    # Sniffing + AsIs keep the hostname on the wire to the exit node, so the node
    # resolves what it connects to.
    assert all(i["sniffing"]["enabled"] for i in cfg["inbounds"])
    assert all("tls" in i["sniffing"]["destOverride"] for i in cfg["inbounds"])
    assert cfg["routing"]["domainStrategy"] == "AsIs"
    assert cfg["remarks"] == "🇫🇮 Finland"


# --- per-location transport selection ---------------------------------------


def test_tcp_capable_server_defaults_to_xhttp_without_disabling_vision():
    """Refreshing a subscription moves it to XHTTP, not the node's TCP port."""
    server = _hy2_node_server()
    with_none = SubscriptionService.normalize_vless_uri(_AGENT_RAW, server, transport=None)
    with_xhttp = SubscriptionService.normalize_vless_uri(_AGENT_RAW, server, transport="xhttp")
    assert with_none == with_xhttp
    assert "type=xhttp" in with_none
    assert "@203.0.113.10:443" in with_none
    assert "path=%2Fgr-xh" in with_none
    assert "flow=" not in with_none
    assert "headerType=" not in with_none
    assert "pbk=GRPBK" in with_none and "sid=GRSID" in with_none
    assert SubscriptionService.DEFAULT_TRANSPORT == "xhttp"
    assert server.tcp_port == 2053


def test_xhttp_only_server_keeps_xhttp_default():
    link = SubscriptionService.normalize_vless_uri(_AGENT_RAW, _xhttp_only_server(), transport=None)
    assert "type=xhttp" in link
    assert "flow=" not in link


def test_xhttp_ipv4_pool_changes_only_the_xhttp_address(monkeypatch):
    server = _hy2_node_server()
    baseline = urlsplit(SubscriptionService.normalize_vless_uri(_AGENT_RAW, server))
    tcp = SubscriptionService.normalize_vless_uri(_AGENT_RAW, server, transport="tcp")
    server.xhttp_ipv4_pool = ["45.8.146.199", "195.133.11.5"]
    actual = urlsplit(SubscriptionService.normalize_vless_uri(_AGENT_RAW, server))
    assert actual == baseline._replace(netloc=f"{baseline.username}@45.8.146.199:{baseline.port}")
    assert SubscriptionService.normalize_vless_uri(_AGENT_RAW, server, transport="tcp") == tcp
    assert server.host == "203.0.113.10"
    monkeypatch.setattr(settings, "xhttp_subscription_ipv6", {server.id: IPv6Address("2001:db8::10")})
    assert urlsplit(SubscriptionService.normalize_vless_uri(_AGENT_RAW, server)).hostname == "2001:db8::10"
    monkeypatch.setattr(settings, "xhttp_subscription_ipv6", {})
    server.xhttp_ipv4_pool = None
    assert SubscriptionService.normalize_vless_uri(_AGENT_RAW, server) == urlunsplit(baseline)


def test_xhttp_subscription_ipv6_only_changes_the_selected_address(monkeypatch):
    server = _hy2_node_server()
    other = _xhttp_only_server()
    baseline = SubscriptionService.normalize_vless_uri(_AGENT_RAW, server)
    other_baseline = SubscriptionService.normalize_vless_uri(_AGENT_RAW, other)
    tcp_baseline = SubscriptionService.normalize_vless_uri(_AGENT_RAW, server, transport="tcp")
    ipv6 = IPv6Address("2001:db8::10")
    monkeypatch.setattr(settings, "xhttp_subscription_ipv6", {server.id: ipv6})

    link = SubscriptionService.normalize_vless_uri(_AGENT_RAW, server)
    previous, current = urlsplit(baseline), urlsplit(link)
    assert link == baseline.replace("@203.0.113.10:", "@[2001:db8::10]:")
    assert current.hostname == str(ipv6) and current.port == previous.port == 443
    cfg = SubscriptionService._vless_link_to_xray_config(link, server)
    assert cfg["outbounds"][0]["settings"]["vnext"][0]["address"] == str(ipv6)
    assert SubscriptionService.normalize_vless_uri(_AGENT_RAW, other) == other_baseline
    assert SubscriptionService.normalize_vless_uri(_AGENT_RAW, server, transport="tcp") == tcp_baseline
    assert server.host == "203.0.113.10"


def test_tcp_transport_uses_tcp_port_and_vision_flow():
    server = _hy2_node_server()
    link = SubscriptionService.normalize_vless_uri(_AGENT_RAW, server, transport="tcp")
    assert "type=tcp" in link
    assert "@203.0.113.10:2053" in link  # server.tcp_port
    assert "headerType=none" in link
    # Testland tcp alt-transport runs TCP+REALITY with the vision flow (must match
    # the agent's vless-in-tcp inbound clients).
    assert "flow=xtls-rprx-vision" in link
    cfg = SubscriptionService._vless_link_to_xray_config(link, server)
    stream = cfg["outbounds"][0]["streamSettings"]
    assert stream["network"] == "tcp"
    assert cfg["outbounds"][0]["settings"]["vnext"][0]["users"][0]["flow"] == "xtls-rprx-vision"
    # No Mux/xudp anywhere — Mux breaks the vision flow.
    assert "mux" not in cfg["outbounds"][0]
    assert "xudp" not in cfg["outbounds"][0]["settings"]


def test_every_server_offers_the_settings_screen():
    # All locations now expose the per-location settings screen consistently
    # (so a new node like Germany isn't the odd one out). An xhttp-only node
    # still serves only the xhttp transport in that screen.
    server = _xhttp_only_server()
    assert server.has_alt_transports is True
    assert SubscriptionService.available_transports(server) == ["xhttp"]


def test_tcp_capable_node_offers_xhttp_then_tcp():
    server = _hy2_node_server()
    assert server.has_alt_transports is True
    assert SubscriptionService.available_transports(server) == ["xhttp", "tcp"]


def test_non_vless_and_stale_prefs_use_capability_aware_default():
    server = _hy2_node_server()
    assert SubscriptionService.resolve_transport(server, "hy2", "xhttp") == "xhttp"
    assert SubscriptionService.resolve_transport(server, "hy2", "tcp") == "xhttp"
    # A tcp pref on a server that lost the capability also falls back.
    assert SubscriptionService.resolve_transport(_xhttp_only_server(), "vless", "tcp") == "xhttp"
    # A valid tcp pref resolves to tcp.
    assert SubscriptionService.resolve_transport(server, "vless", "tcp") == "tcp"


def test_reported_device_model_names_the_device():
    # Happ/v2RayTun send the real model and OS in x-device-* headers.
    headers = {"x-device-model": "iPhone 14 Pro Max", "x-device-os": "iOS", "x-ver-os": "18.3"}
    ua = "Happ/2.9.1/iPhone/99887766554433"
    assert SubscriptionService.make_device_display_name(ua, headers) == "iPhone 14 Pro Max · Happ"
    assert SubscriptionService.device_os_label(ua, headers) == "iOS 18.3"


def test_missing_device_headers_fall_back_to_user_agent():
    ua = "Happ/2.9.1/Android/17800541067281831514"
    assert SubscriptionService.make_device_display_name(ua, {}) == "Android · Happ"
    assert SubscriptionService.device_os_label(ua, None) == "Android"


def test_reported_device_model_is_sanitized_and_capped():
    headers = {"x-device-model": "Pixel%208\n\x00" + "x" * 200}
    model, os_label = SubscriptionService.reported_device(headers)
    assert model.startswith("Pixel 8 ")
    assert "\n" not in model and "\x00" not in model
    assert len(model) <= 48
    assert os_label == ""
