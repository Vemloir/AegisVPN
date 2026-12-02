"""Local-only test of a prepared shared XHTTP listener, using synthetic route RPCs."""

import copy
import json
import os
import socket
import subprocess
import time
import uuid
from pathlib import Path

import pytest
from deploy.vps.live_cascade import (
    DENY,
    XrayLiveAPI,
    add_live,
    plan_shared_listener,
    promote_entry_default_deny,
    remove_live,
)

STOCKHOLM = "cascade-6-exit-0"
NEW_YORK = "cascade-7-exit-0"
OLD_ENTRY = "vless-in-notes"
SHARED_ENTRY = "vless-in-notes-shared"
SITE = "notes.test.invalid"
STOCKHOLM_USER = "user_1_sub_1"
NEW_YORK_USER = "route_7_user_1_sub_1"


def _message_field(number, value):
    """Short length-delimited protobuf fields used by the local TestRoute RPC."""
    assert 0 < number < 16 and len(value) < 128
    return bytes([number * 8 + 2, len(value)]) + value


def _pick_route(channel, inbound, email):
    context = _message_field(1, inbound.encode()) + _message_field(9, email.encode())
    request = _message_field(1, context) + _message_field(2, b"outbound")
    rpc = channel.unary_unary("/xray.app.router.command.RoutingService/TestRoute")
    answer = rpc(request, timeout=2)
    assert len(answer) >= 2 and answer[0] == 12 * 8 + 2 and answer[1] == len(answer) - 2
    return answer[2:].decode()


def test_same_site_separates_accounts_with_additive_live_staging(tmp_path):
    if not (executable := os.getenv("AEGIS_TEST_XRAY")):
        pytest.skip("set AEGIS_TEST_XRAY to a local Xray binary")
    grpc = pytest.importorskip("grpc")
    binary = str(Path(executable).resolve(strict=True))
    keygen = subprocess.run([binary, "x25519"], capture_output=True, text=True, check=True, timeout=5).stdout
    keys = dict(line.split(": ", 1) for line in keygen.splitlines() if ": " in line)
    public = keys.get("Password") or keys.get("PublicKey") or keys["Password (PublicKey)"]
    short_id = "0123456789abcdef"
    with socket.socket() as a, socket.socket() as b, socket.socket() as c, socket.socket() as d:
        for port in (a, b, c, d):
            port.bind(("127.0.0.1", 0))
        api_port, old_port, new_port, canary_port = (port.getsockname()[1] for port in (a, b, c, d))
    ordinary = {"id": str(uuid.uuid4()), "email": STOCKHOLM_USER}
    alias = {"id": str(uuid.uuid4()), "email": NEW_YORK_USER}
    original = {
        "tag": OLD_ENTRY,
        "listen": "127.0.0.1",
        "port": old_port,
        "protocol": "vless",
        "settings": {"clients": [ordinary], "decryption": "none"},
        "streamSettings": {
            "network": "xhttp",
            "security": "reality",
            "realitySettings": {
                "dest": "127.0.0.1:18443",
                "serverNames": [SITE],
                "privateKey": keys["PrivateKey"],
                "shortIds": [short_id],
            },
            "xhttpSettings": {"path": "/test", "mode": "auto"},
            "sockopt": {"acceptProxyProtocol": True},
        },
    }
    shared = copy.deepcopy(original)
    shared.update(tag=SHARED_ENTRY, port=new_port)
    shared["settings"]["clients"].append(alias)
    assert shared["streamSettings"] == original["streamSettings"]

    def exit_handler(tag, sni):
        return {
            "tag": tag,
            "protocol": "vless",
            "settings": {
                "vnext": [{"address": sni, "port": 443, "users": [{"id": str(uuid.uuid4()), "encryption": "none"}]}]
            },
            "streamSettings": {
                "network": "xhttp",
                "security": "reality",
                "realitySettings": {
                    "serverName": sni,
                    "publicKey": public,
                    "shortId": short_id,
                    "fingerprint": "chrome",
                },
                "xhttpSettings": {"path": "/test", "mode": "packet-up"},
            },
        }

    def field(inbound, out, **more):
        return {"type": "field", "inboundTag": [inbound], "outboundTag": out, **more}

    deny = field(OLD_ENTRY, "block", ruleTag=DENY)
    existing_rules = [field("api", "api"), field(OLD_ENTRY, STOCKHOLM), deny]
    principal = r"user_[1-9][0-9]*_sub_[1-9][0-9]*(_dev_[1-9][0-9]*)?"
    shared_rules = [
        field(SHARED_ENTRY, STOCKHOLM, user=[rf"regexp:^{principal}$"]),
        field(SHARED_ENTRY, NEW_YORK, user=[rf"regexp:^route_7_{principal}$"]),
    ]
    ny_exit = exit_handler(NEW_YORK, "us." + SITE)
    blackhole, direct = {"protocol": "blackhole", "tag": "block"}, {"protocol": "freedom", "tag": "direct"}
    marker = socket.socket()
    marker.bind(("127.0.0.1", 0))
    marker.listen()
    marker.settimeout(1)
    base = {
        "log": {"loglevel": "error"},
        "api": {"tag": "api", "services": ["HandlerService", "RoutingService"]},
        "inbounds": [
            original,
            {
                "listen": "127.0.0.1",
                "port": api_port,
                "protocol": "dokodemo-door",
                "tag": "api",
                "settings": {"address": "127.0.0.1"},
            },
            {
                "listen": "127.0.0.1",
                "port": canary_port,
                "protocol": "dokodemo-door",
                "tag": "canary",
                "settings": {"address": "127.0.0.1", "port": marker.getsockname()[1], "network": "tcp"},
            },
        ],
        "outbounds": [direct, blackhole, exit_handler(STOCKHOLM, "se.test.invalid")],
        "routing": {"rules": existing_rules},
    }
    candidate = {
        **base,
        "inbounds": [*base["inbounds"], shared],
        "outbounds": [blackhole, direct, base["outbounds"][-1], ny_exit],
        "routing": {"rules": [*existing_rules[:-1], *shared_rules, {**deny, "inboundTag": [OLD_ENTRY, SHARED_ENTRY]}]},
    }
    base_file, new_file = tmp_path / "original.json", tmp_path / "shared.json"
    for path, config in ((base_file, base), (new_file, candidate)):
        path.write_text(json.dumps(config))
        subprocess.run([binary, "run", "-test", "-config", str(path)], capture_output=True, check=True, timeout=5)
    with (
        (tmp_path / "xray.log").open("w") as log,
        subprocess.Popen(
            [binary, "run", "-config", str(base_file)],
            stdout=log,
            stderr=log,
        ) as daemon,
        grpc.insecure_channel(f"127.0.0.1:{api_port}") as channel,
        marker,
    ):
        try:
            deadline = time.monotonic() + 5
            while True:
                try:
                    with socket.create_connection(("127.0.0.1", api_port), timeout=0.3):
                        break
                except OSError:
                    assert daemon.poll() is None and time.monotonic() < deadline
                    time.sleep(0.1)
            api = XrayLiveAPI((binary,), api_port)
            before = (daemon.pid, api.rules(), api.tags("inbounds"), api.tags("outbounds"))
            assert _pick_route(channel, OLD_ENTRY, STOCKHOLM_USER) == STOCKHOLM
            with socket.create_connection(("127.0.0.1", canary_port), timeout=1) as sock:
                sock.sendall(b"a")
                got, _ = marker.accept()
                with got:
                    assert got.recv(1) == b"a"
            guarded = promote_entry_default_deny(api, base)
            with socket.create_connection(("127.0.0.1", canary_port), timeout=1) as sock:
                sock.sendall(b"b")
                with pytest.raises(TimeoutError):
                    marker.accept()
            plan = plan_shared_listener(guarded, candidate, original=OLD_ENTRY, prepared=SHARED_ENTRY)
            add_live(api, plan)
            assert daemon.poll() is None and daemon.pid == before[0]
            assert api.rules()[: len(before[1])] == before[1]
            with socket.create_connection(("127.0.0.1", new_port), timeout=1):
                pass
            assert json.loads(api.call("inboundusercount", f"-tag={OLD_ENTRY}")).get("count") == 1
            assert json.loads(api.call("inboundusercount", f"-tag={SHARED_ENTRY}")).get("count") == 2
            # Unlike `adi`, `adu` reports success with zero additions when the
            # config arg is omitted. Never mistake the CLI exit code for ACK.
            extras = [{"id": str(uuid.uuid4()), "email": f"route_7_user_2_sub_2_dev_{i}"} for i in (1, 2)]
            reply = api.call("adu", "stdin:", config={"inbounds": [{
                "tag": SHARED_ENTRY, "port": new_port, "protocol": "vless",
                "settings": {"decryption": "none", "clients": extras},
            }]})
            assert "Added 2 user(s) in total." in reply
            users = json.loads(api.call("inbounduser", f"-tag={SHARED_ENTRY}"))["users"]
            actual = {r["email"]: r["account"]["id"] for r in users}
            assert all(actual.get(r["email"]) == r["id"] for r in extras)
            api.call("rmu", f"-tag={SHARED_ENTRY}", *(r["email"] for r in extras))
            assert json.loads(api.call("inboundusercount", f"-tag={SHARED_ENTRY}")).get("count") == 2
            assert _pick_route(channel, OLD_ENTRY, STOCKHOLM_USER) == STOCKHOLM
            assert _pick_route(channel, SHARED_ENTRY, STOCKHOLM_USER) == STOCKHOLM
            assert _pick_route(channel, SHARED_ENTRY, NEW_YORK_USER) == NEW_YORK
            assert _pick_route(channel, SHARED_ENTRY, "unknown") == "block"
            # With the NY selector withdrawn, its identity must not match the
            # Stockholm selector. No connection to any VPN or exit is made.
            api.call("rmrules", plan.route_rule_tag)
            assert _pick_route(channel, SHARED_ENTRY, NEW_YORK_USER) == "block"
            assert _pick_route(channel, SHARED_ENTRY, STOCKHOLM_USER) == STOCKHOLM
            remove_live(api, plan)
            assert (daemon.pid, api.rules(), api.tags("inbounds"), api.tags("outbounds")) == before
            assert daemon.poll() is None
        finally:
            daemon.terminate()
            try:
                daemon.wait(timeout=3)
            except subprocess.TimeoutExpired:
                daemon.kill()
