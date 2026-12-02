import base64, copy, json, os, sys, subprocess, tempfile
from pathlib import Path

os.umask(0o077)
d = Path("/root/aegis/deploy/vps/data/vpn")
path = d / "xray-config.json"
api_addr = "--server=127.0.0.1:10085"
tag = "vless-in"
host, ip = sys.argv[1:3]


def run(*cmd, body=None, limit=12):
    p = subprocess.run(cmd, input=body, capture_output=True, timeout=limit)
    if p.returncode:
        raise RuntimeError(f"{cmd[0]} {cmd[1]}: exit {p.returncode}")
    return p.stdout


def api(verb, *args, body=None):
    return run(
        "docker",
        "exec",
        "-i",
        "aegis-xray",
        "xray",
        "api",
        verb,
        api_addr,
        *args,
        body=json.dumps(body).encode() if body else b"",
    )


def inlets():
    return {x["tag"]: x for x in json.loads(api("lsi"))["inbounds"]}


def ids():
    return run(
        "docker",
        "inspect",
        "-f",
        "{{.Id}} {{.State.StartedAt}}",
        "aegis-xray",
        "aegis-vpn",
    ) + run("docker", "exec", "aegis-xray", "pgrep", "-P", "1", "-x", "xray")


def users():
    return {
        q["email"]: q["account"]["id"]
        for q in json.loads(api("inbounduser", "-tag=" + tag)).get("users", [])
    }


def web():
    return run(
        "curl",
        "-4",
        "--noproxy",
        "*",
        "--connect-timeout",
        "3",
        "--max-time",
        "6",
        "--tlsv1.3",
        "--http2",
        "--resolve",
        f"{host}:443:{ip}",
        "-fsS",
        "https://" + host + "/",
        limit=8,
    )


def layer(obj):
    return obj["receiverSettings"]["streamSettings"]


def verify(live, i):
    st = layer(live[tag])
    q = i["streamSettings"]["xhttpSettings"]
    transports = st.get("transportSettings", [])
    (sp,) = [r["settings"] for r in transports if r["protocolName"] == "splithttp"]
    assert (
        str(live[tag]["receiverSettings"].get("portList")) == "443"
        and st["protocolName"] == "splithttp"
        and st["securitySettings"][0]["serverNames"] == [host]
    )
    assert (sp.get("path", "/") or "/") == q["path"] and (
        sp.get("mode", "auto") or "auto"
    ) == q["mode"]
    assert users() == {v["email"]: v["id"] for v in i["settings"]["clients"]}


def install(i):
    api("adi", "stdin:", body={"inbounds": [i]})


def main():
    cfg_bytes = path.read_bytes()
    cfg = json.loads(cfg_bytes)
    (i,) = [i for i in cfg["inbounds"] if i.get("protocol") == "vless"]
    st = i["streamSettings"]
    r = st["realitySettings"]
    assert (
        i["tag"] == tag
        and i["port"] == 443
        and st["network"] == "xhttp"
        and st["security"] == "reality"
        and r["serverNames"] == [host]
        and r["dest"] == "127.0.0.1:18443"
        and not i.get("listen")
    )
    assert i["settings"]["clients"] == []
    old = inlets()
    assert set(old) == {"api", tag}
    expected = {v["email"]: v["id"] for v in i["settings"]["clients"]}
    assert users() == expected
    if layer(old[tag]).get("protocolName") == "splithttp":
        verify(old, i)
        print("Already serving XHTTP.")
        return
    current = layer(old[tag])
    assert (
        current.get("protocolName") == "tcp"
        and not current.get("transportSettings")
        and not current.get("socketSettings")
    )
    (real,) = current["securitySettings"]
    assert (
        real["serverNames"] == [host]
        and bytes(real["privateKey"])
        == base64.urlsafe_b64decode(r["privateKey"] + "===")
        and [bytes(v) for v in real["shortIds"]]
        == [bytes.fromhex(v).ljust(8, b"\0") for v in r["shortIds"]]
    )
    baseline = web()
    assert len(baseline) > 800
    before_id = ids()
    before_rules = json.loads(api("lsrules"))
    before_outs = {v["tag"] for v in json.loads(api("lso"))["outbounds"]}
    w = Path(
        tempfile.mkdtemp(prefix="empty-exit-live-xhttp-", dir="/root/aegis/backups")
    )
    (w / "before-live.json").write_text(json.dumps(old[tag]))
    (w / "authorized-config.json").write_bytes(cfg_bytes)
    prev = copy.deepcopy(i)
    prev["streamSettings"]["network"] = "tcp"
    prev["streamSettings"].pop("xhttpSettings", None)
    prev["streamSettings"].pop("sockopt", None)
    (w / "rollback-listener.json").write_text(json.dumps(prev))
    run(
        "docker",
        "exec",
        "aegis-xray",
        "xray",
        "run",
        "-test",
        "-config",
        "/data/xray-config.json",
    )
    print("Verified disk XHTTP vs live TCP; receipt:", w, flush=True)
    assert cfg_bytes == path.read_bytes() and users() == expected and before_id == ids()

    def remove():
        api("rmi", tag)
        assert tag not in inlets()

    try:
        remove()
        install(i)
        new = inlets()
        verify(new, i)
        assert (
            new["api"] == old["api"]
            and before_id == ids()
            and path.read_bytes() == cfg_bytes
            and json.loads(api("lsrules")) == before_rules
            and {v["tag"] for v in json.loads(api("lso"))["outbounds"]} == before_outs
        )
        assert web() == baseline
    except BaseException:
        if tag in inlets():
            remove()
        install(prev)
        assert (
            layer(inlets()[tag])["protocolName"] == "tcp"
            and users() == expected
            and before_id == ids()
        )
        print("Previous runtime listener restored.", flush=True)
        raise
    print(
        "Live empty exit port 443 verified: XHTTP (splithttp)/REALITY, expected path/mode, empty hidden listener. Native HTTPS unchanged; same Xray and agent PIDs."
    )


main()
