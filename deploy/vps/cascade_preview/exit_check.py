import json, sys, subprocess
from pathlib import Path

host = sys.argv[1]
entry = int(sys.argv[2])
rid = int(sys.argv[3])
cfg = json.loads(Path("/root/aegis/deploy/vps/data/vpn/xray-config.json").read_bytes())
(inb,) = [i for i in cfg["inbounds"] if i.get("protocol") == "vless"]
tag = inb["tag"]
assert (tag, inb["port"]) == ("vless-in", 443)


def api(verb, *args):
    return json.loads(
        subprocess.check_output(
            [
                "docker",
                "exec",
                "aegis-xray",
                "xray",
                "api",
                verb,
                "--server=127.0.0.1:10085",
                *args,
            ]
        )
    )


(h,) = [i for i in api("lsi")["inbounds"] if i["tag"] == tag]
recv = h["receiverSettings"]
st = recv["streamSettings"]
assert str(recv["portList"]) == "443" and st["protocolName"] == "splithttp"
(x,) = [
    v["settings"] for v in st["transportSettings"] if v["protocolName"] == "splithttp"
]
assert (x.get("path") or "/", x.get("mode") or "auto") == ("/", "auto") and st[
    "securitySettings"
][0]["serverNames"] == [host]
users = {
    x["email"]: x["account"]["id"]
    for x in api("inbounduser", "-tag=" + tag).get("users", [])
}
assert users == {u["email"]: u["id"] for u in inb["settings"]["clients"]}
assert set(users) == ({f"cascade_route_{rid}_entry_{entry}"} if rid else set())
print(
    "Fixed exit: verified running XHTTP/REALITY and exact authorized-user set; count:",
    len(users),
)
