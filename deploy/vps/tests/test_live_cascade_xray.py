"""Optional local integration test: AEGIS_TEST_XRAY=/path/to/xray pytest ..."""

import copy
import json
import os
import socket
import subprocess
import time
import uuid
from pathlib import Path

import pytest
from deploy.vps.live_cascade import DENY, XrayLiveAPI, add_live, plan_live_addition, remove_live


def test_hot_add_and_rollback_with_real_xray(tmp_path):
    if not (executable := os.getenv("AEGIS_TEST_XRAY")):
        pytest.skip("set AEGIS_TEST_XRAY to an Xray binary with the routing and handler API")
    binary = str(Path(executable).resolve(strict=True))
    keys = subprocess.run([binary, "x25519"], capture_output=True, text=True, check=True, timeout=5).stdout
    pairs = dict(line.split(": ", 1) for line in keys.splitlines() if ": " in line)
    private = pairs["PrivateKey"]
    public = pairs.get("Password") or pairs.get("PublicKey") or pairs["Password (PublicKey)"]
    with socket.socket() as a, socket.socket() as b:
        for sock in (a, b):
            sock.bind(("127.0.0.1", 0))
        api_port, inbound_port = (sock.getsockname()[1] for sock in (a, b))
    tag, out, sni = "vless-in-ny-test", "cascade-99-exit-0", "test.invalid"
    old = {
        "log": {"loglevel": "error"},
        "api": {"tag": "api", "services": ["HandlerService", "RoutingService"]},
        "inbounds": [
            {
                "listen": "127.0.0.1",
                "port": api_port,
                "protocol": "dokodemo-door",
                "tag": "api",
                "settings": {"address": "127.0.0.1"},
            }
        ],
        "outbounds": [{"protocol": "freedom", "tag": "direct"}, {"protocol": "blackhole", "tag": "block"}],
        "routing": {
            "rules": [
                {"type": "field", "inboundTag": ["api"], "outboundTag": "api"},
                {"type": "field", "ruleTag": DENY, "inboundTag": ["reserved"], "outboundTag": "block"},
                {"type": "field", "port": "25", "outboundTag": "block"},
            ]
        },
    }
    new = copy.deepcopy(old)
    rules = new["routing"]["rules"]
    rules[1]["inboundTag"].append(tag)
    rules.insert(1, {"type": "field", "inboundTag": [tag], "outboundTag": out})
    short_id = "0123456789abcdef"
    new["inbounds"].insert(
        0,
        {
            "listen": "127.0.0.1",
            "port": inbound_port,
            "protocol": "vless",
            "tag": tag,
            "settings": {"clients": [{"id": str(uuid.uuid4()), "email": "synthetic-test"}], "decryption": "none"},
            "streamSettings": {
                "network": "xhttp",
                "security": "reality",
                "xhttpSettings": {"path": "/test", "mode": "auto"},
                "realitySettings": {
                    "dest": "127.0.0.1:18443",
                    "serverNames": [sni],
                    "privateKey": private,
                    "shortIds": [short_id],
                },
                "sockopt": {"acceptProxyProtocol": True},
            },
        },
    )
    new["outbounds"].append(
        {
            "tag": out,
            "protocol": "vless",
            "settings": {
                "vnext": [
                    {"address": "127.0.0.1", "port": 443, "users": [{"id": str(uuid.uuid4()), "encryption": "none"}]}
                ]
            },
            "streamSettings": {
                "network": "xhttp",
                "security": "reality",
                "xhttpSettings": {"path": "/test", "mode": "packet-up"},
                "realitySettings": {
                    "serverName": sni,
                    "publicKey": public,
                    "shortId": short_id,
                    "fingerprint": "chrome",
                },
            },
        }
    )
    config, candidate = tmp_path / "old.json", tmp_path / "candidate.json"
    config.write_text(json.dumps(old))
    candidate.write_text(json.dumps(new))
    check = subprocess.run([binary, "run", "-test", "-config", str(candidate)], capture_output=True, timeout=5)
    assert check.returncode == 0, check.stdout.decode(errors="replace")
    plan = plan_live_addition(old, new, tag)
    with (
        (tmp_path / "xray.log").open("w") as log,
        subprocess.Popen(
            [binary, "run", "-config", str(config)],
            stdout=log,
            stderr=log,
        ) as daemon,
    ):
        try:
            deadline = time.monotonic() + 5
            while True:
                try:
                    with socket.create_connection(("127.0.0.1", api_port), timeout=0.3):
                        break
                except OSError:
                    assert daemon.poll() is None and time.monotonic() < deadline, "isolated Xray failed to start"
                    time.sleep(0.1)
            api = XrayLiveAPI((binary,), api_port)
            guard = {
                "type": "field",
                "source": ["127.0.0.2"],
                "inboundTag": ["reserved"],
                "outboundTag": "block",
                "ruleTag": "conn-limit",
            }
            api.call("adrules", config={"routing": {"rules": [guard, *old["routing"]["rules"]]}})
            baseline = (daemon.pid, api.rules(), api.tags("inbounds"), api.tags("outbounds"))
            add_live(api, plan)
            assert (
                daemon.poll() is None and daemon.pid == baseline[0] and api.rules()[: len(baseline[1])] == baseline[1]
            )
            with socket.create_connection(("127.0.0.1", inbound_port), timeout=1):
                pass
            count = json.loads(api.call("inboundusercount", f"-tag={tag}"))
            assert 1 in count.values()
            remove_live(api, plan)
            assert (daemon.pid, api.rules(), api.tags("inbounds"), api.tags("outbounds")) == baseline
            assert daemon.poll() is None
            with socket.socket() as sock:
                assert sock.connect_ex(("127.0.0.1", inbound_port)) != 0
        finally:
            daemon.terminate()
            try:
                daemon.wait(timeout=3)
            except subprocess.TimeoutExpired:
                daemon.kill()
