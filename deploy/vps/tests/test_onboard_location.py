from contextlib import nullcontext
from pathlib import Path

import pytest
from deploy.vps import onboard_location as onboard

BASE = [
    "--main-host",
    "203.0.113.7",
    "--new-host",
    "203.0.113.8",
    "--main-key-file",
    "/keys/control",
    "--new-key-file",
    "/keys/node",
    "--new-host-fingerprint",
    "SHA256:" + "a" * 43,
    "--name",
    "Japan | Tokyo",
    "--country-code",
    "JP",
    "--host",
    "203.0.113.8",
    "--sni",
    "jp.notes.example.com",
    "--cover",
    "127.0.0.1:18443",
    "--control-url",
    "https://control.example.com",
    "--control-ca-dir",
    "/ca",
]


def args(*more):
    return onboard.parse_args([*BASE, *more])


def node(mode="observe", *, managed=True):
    return {
        "managed": managed,
        "identity": "stable",
        "addresses": ["203.0.113.8"],
        "bound_443": managed,
        "os": "ubuntu",
        "suite": "noble",
        "api": ["127.0.0.1:8444"] if mode == "pull" else ["0.0.0.0:8444"],
        "config": {
            "bind": "127.0.0.1" if mode == "pull" else "0.0.0.0",
            "mode": "apply" if mode == "pull" else "observe",
            "host": "203.0.113.8",
            "network": "xhttp",
            "port": 443,
            "security": "reality",
            "dest": "127.0.0.1:18443",
            "sni": ["jp.notes.example.com"],
            "private_files": True,
            "live_xhttp": True,
            "ca": "trusted",
        },
    }


def row(mode="observe", *, hidden=True):
    return {
        "id": 41,
        "name": "Japan | Tokyo",
        "country_code": "JP",
        "is_active": True,
        "hidden_from_subscription": hidden,
        "preview_only": False,
        "access_mode": "restricted",
        "node_role": "both",
        "subscription_group": "safe",
        "control_mode": mode,
        "host": "203.0.113.8",
        "agent_url": "http://203.0.113.8:8444",
        "port": 443,
        "tcp_port": None,
        "identity": "stable",
    }


@pytest.mark.parametrize(
    "extra",
    [
        ["--cover", "127.0.0.1:18443\nEOF"],
        ["--control-url", "https://example.com:8443"],
        ["--sni", "example.com/path"],
        ["--owner-subscription-id", "7"],
        ["--agent-ref", "--help"],
        ["--name", "test\nnew"],
    ],
)
def test_invalid_flags_fail_before_deployment(extra):
    with pytest.raises(SystemExit):
        args(*extra)


def test_bootstrap_uses_only_hidden_restricted_xhttp_without_legacy_services():
    cmd = onboard.bootstrap_cmd(args(), Path("/tmp/build/add_server.py"))
    for flag in ("--fresh-only", "--hidden-from-subscription", "--no-warp", "--no-mtproxy"):
        assert flag in cmd
    assert cmd[cmd.index("--access-mode") + 1] == "restricted"
    assert cmd[cmd.index("--xhttp-port") + 1] == "443"
    assert cmd[cmd.index("--tcp-port") + 1] == "0"


@pytest.mark.parametrize("status, rows", [(node(), []), (node(managed=False), [row()])])
def test_fresh_guard_stops_on_partial_node_or_existing_registry(status, rows):
    with pytest.raises(onboard.OnboardingError, match="do not|never rerun"):
        onboard.verify_fresh(status, rows)


def test_resume_refuses_public_nodes_wrong_identity_and_public_agent():
    a = args("--resume-server-id", "41")
    with pytest.raises(onboard.OnboardingError, match="public"):
        onboard.verify_registration(a, row(hidden=False), node(), 41, "trusted")
    with pytest.raises(onboard.OnboardingError, match="identity"):
        onboard.verify_registration(a, row(), {**node(), "identity": "different"}, 41, "trusted")
    with pytest.raises(onboard.OnboardingError, match="loopback"):
        onboard.verify_registration(a, row("pull"), {**node("pull"), "api": ["*:8444"]}, 41, "trusted")


def test_disk_xhttp_and_healthy_pull_do_not_excuse_stale_live_tcp():
    status = node("pull")
    status["config"]["live_xhttp"] = False
    with pytest.raises(onboard.OnboardingError, match="live Xray listener"):
        onboard.verify_registration(args(), row("pull"), status, 41, "trusted")


def patch_flow(monkeypatch, *, registered, host="203.0.113.8"):
    events = []
    mode = {"value": "observe"}
    exists = {"value": registered}
    monkeypatch.setattr(onboard.add_server, "connect", lambda *_a, **_k: nullcontext(object()))
    monkeypatch.setattr(onboard, "resolve_revision", lambda _a: "a" * 40)
    monkeypatch.setattr(onboard, "ca_fingerprint", lambda *_a: "trusted")
    monkeypatch.setattr(
        onboard, "lookup", lambda *_a: [{**row(mode["value"]), "host": host}] if exists["value"] else []
    )

    def status(*_):
        current = node(mode["value"], managed=exists["value"])
        current["config"]["host"] = host
        return current

    monkeypatch.setattr(onboard, "node_status", status)
    monkeypatch.setattr(onboard, "wait_loopback_agent", lambda *_a: status())
    monkeypatch.setattr(onboard, "probe", lambda *_a, **kw: events.append(kw["stage"]) or 2048)

    def fresh(_a, rev):
        assert rev == "a" * 40
        events.append("bootstrap")
        exists["value"] = True

    def pull(*_a, **kw):
        assert kw["server_id"] == 41
        events.append("pull")
        mode["value"] = "pull"

    monkeypatch.setattr(onboard, "bootstrap", fresh)
    monkeypatch.setattr(onboard, "promote_pull", pull)
    monkeypatch.setattr(onboard, "wait_exact", lambda *_a: events.append("ack") or 8)
    monkeypatch.setattr(
        onboard, "preview_helper", lambda *_a: events.append(_a[-1]) or {"status": "owner-preview", "node_id": 41}
    )
    return events


def test_default_is_read_only_even_when_preview_is_requested(monkeypatch):
    events = patch_flow(monkeypatch, registered=False)
    onboard.onboard(args("--owner-preview"))
    assert events == ["cover preflight"]


def test_fresh_flow_orders_verification_before_preview(monkeypatch):
    events = patch_flow(monkeypatch, registered=False)
    onboard.onboard(args("--apply", "--owner-preview"))
    assert events == [
        "cover preflight",
        "bootstrap",
        "pull",
        "ack",
        "public XHTTP/443 cover",
        "enroll",
        "ack",
        "publish",
    ]


def test_resume_never_calls_bootstrap_and_stays_hidden_without_preview(monkeypatch):
    events = patch_flow(monkeypatch, registered=True)
    onboard.onboard(args("--apply", "--resume-server-id", "41"))
    assert events == ["cover preflight", "pull", "ack", "public XHTTP/443 cover"]


@pytest.mark.parametrize("apply", [False, True])
def test_auto_site_bridges_dns_and_web_setup_to_guarded_preview(monkeypatch, apply):
    hostname = "jp.notes.example.com"
    events = patch_flow(monkeypatch, registered=False, host=hostname)
    monkeypatch.setattr(onboard.site, "load_cloudflare", lambda _path: object())
    monkeypatch.setattr(onboard.site, "plan_dns", lambda *_: events.append("dns plan") or "create")
    monkeypatch.setattr(onboard.site, "ensure_dns", lambda *_, **_k: events.append("dns"))
    monkeypatch.setattr(onboard.site, "install_site", lambda *_: events.append("origin"))
    monkeypatch.setattr(onboard, "verify_http_redirect", lambda *_: events.append("redirect"))
    a = args(
        "--auto-site",
        "--cloudflare-env",
        "/dummy/protected.env",
        "--host",
        hostname,
        "--owner-preview",
        *(["--apply"] if apply else []),
    )
    onboard.onboard(a)
    if not apply:
        assert events == ["dns plan"]
    else:
        assert events[:7] == ["dns plan", "dns", "origin", "cover preflight", "bootstrap", "pull", "ack"]
        assert events[-3:] == ["enroll", "ack", "publish"]
        assert "redirect" in events and events.count("public website") == 6


def test_loopback_readiness_waits_for_socket_and_health(monkeypatch):
    ready = node("pull")
    observations = iter([{**ready, "api": []}, ready, ready])
    health_codes = iter([22, 0])
    slept = []
    monkeypatch.setattr(onboard, "node_status", lambda *_a: next(observations))
    monkeypatch.setattr(onboard.add_server, "exec_command", lambda *_a, **_kw: (next(health_codes), "", ""))
    monkeypatch.setattr(onboard.time, "sleep", slept.append)
    assert onboard.wait_loopback_agent(object(), 15) == ready
    assert slept == [2, 2]


def test_no_ack_stops_before_granting_access(monkeypatch):
    events = patch_flow(monkeypatch, registered=True)

    def stale(*_args):
        raise onboard.OnboardingError("ACK missing")

    monkeypatch.setattr(onboard, "wait_exact", stale)
    with pytest.raises(onboard.OnboardingError, match="ACK missing"):
        onboard.onboard(args("--apply", "--resume-server-id", "41", "--owner-preview"))
    assert events == ["cover preflight", "pull"]
