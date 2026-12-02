import copy, json, os, re, subprocess, sys, tempfile, time, uuid
from pathlib import Path

os.umask(0o077)
w = Path(sys.argv[1])
phase = sys.argv[2]
d = Path("/root/aegis/deploy/vps")
env = d / "vpn.env"
cfg = d / "data/vpn/xray-config.json"
params = json.loads(sys.argv[3])
tag = params["tag"]
old_deny = (w / "old-deny").read_text() if (w / "old-deny").is_file() else None


def run(*args, body=None, limit=22):
    p = subprocess.run(args, cwd=d, input=body, capture_output=True, timeout=limit)
    assert p.returncode == 0, f"{args[0]} {args[1]} failed: {p.returncode}"
    return p.stdout


def api(v, *args, body=None):
    return run(
        "docker",
        "exec",
        "-i",
        "aegis-xray",
        "xray",
        "api",
        v,
        "--server=127.0.0.1:10085",
        *args,
        body=json.dumps(body).encode() if body else b"",
    )


def live_users():
    return {
        i["email"]: i["account"]["id"]
        for i in json.loads(api("inbounduser", "-tag=" + tag))["users"]
    }


def rules():
    return [
        (r.get("ruleTag", ""), r["tag"]) for r in json.loads(api("lsrules"))["rules"]
    ]


def outs():
    return sorted(r["tag"] for r in json.loads(api("lso"))["outbounds"])


def project(rows):
    return {i["email"]: i["id"] for i in rows}


def ids():
    return (
        run("docker", "inspect", "-f", "{{.Id}} {{.State.StartedAt}}", "aegis-xray")
        + run("docker", "exec", "aegis-xray", "pgrep", "-P", "1", "-x", "xray")
        + run(
            "systemctl",
            "show",
            "-p",
            "MainPID",
            "--value",
            "aegis-notes-shared-edge.service",
            "aegis-cascade-entry.service",
            "aegis-ny-entry-edge.service",
        )
    )


def atomic(path, b):
    mode = (path.stat().st_mode & 0o777) if path.exists() else 0o600
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".cascade-route-")
    try:
        with os.fdopen(fd, "wb") as f:
            os.fchmod(f.fileno(), mode)
            f.write(b)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
        fd = os.open(path.parent, os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    finally:
        Path(tmp).unlink(missing_ok=True)


def enc(o):
    return (json.dumps(o, indent=2) + "\n").encode()


def mark(n):
    atomic(w / n, b"ok\n")


def down():
    if (
        run("docker", "inspect", "-f", "{{.State.Running}}", "aegis-vpn").strip()
        == b"true"
    ):
        run("docker", "compose", "stop", "agent", limit=40)
    assert (
        run("docker", "inspect", "-f", "{{.State.Running}}", "aegis-vpn").strip()
        == b"false"
    )


def up():
    run(
        "docker",
        "compose",
        "up",
        "-d",
        "--no-deps",
        "--no-build",
        "--pull",
        "never",
        "--force-recreate",
        "agent",
        limit=50,
    )
    end = time.monotonic() + 75
    while time.monotonic() < end:
        try:
            run(
                "curl",
                "-fsS",
                "--max-time",
                "3",
                "-o",
                "/dev/null",
                "http://127.0.0.1:8444/health",
                limit=5,
            )
            return
        except (AssertionError, subprocess.TimeoutExpired):
            time.sleep(0.6)
    raise RuntimeError("agent not ready")


def deny(t):
    return {"type": "field", "inboundTag": [tag], "outboundTag": "block", "ruleTag": t}


def add_rules(rs):
    api("adrules", "-append", "stdin:", body={"routing": {"rules": rs}})


if phase == "prepare":
    assert not (w / "paused").exists()
    data = cfg.read_bytes()
    c = json.loads(data)
    assert (
        c["outbounds"][0]["tag"] == "block"
        and c["outbounds"][0]["protocol"] == "blackhole"
    )
    assert env.read_text().count("XRAY_REQUIRE_LIVE_CASCADE_UPDATES=true") == 1
    current = rules()
    old_deny, out = current[-1]
    assert (
        re.fullmatch(r"live-shared-[1-9][0-9]*-deny", old_deny)
        and out == "block"
        and sum(k == old_deny for k, _ in current) == 1
    )
    assert any(re.fullmatch(r"live-shared-[1-9][0-9]*-original", k) for k, _ in current)
    atomic(w / "old-deny", old_deny.encode())
    assert not any(k == "conn-limit" for k, _ in current), (
        "active source rule: defer until a safe handoff"
    )
    assert sorted(i["tag"] for i in c["outbounds"]) == outs()
    (i,) = [i for i in c["inbounds"] if i["tag"] == tag]
    assert live_users() == project(i["settings"]["clients"])
    run("curl", "-fsS", "-m", "3", "-o", "/dev/null", "http://127.0.0.1:8444/health")
    assert run("docker", "inspect", "-f", "{{.Image}}", "aegis-vpn") == run(
        "docker", "image", "inspect", "-f", "{{.Id}}", "vps-agent"
    )
    for n, b in [
        ("before.json", data),
        ("before.env", env.read_bytes()),
        ("ids", ids()),
        ("rules", enc(current)),
    ]:
        atomic(w / n, b)
    mark("paused")
    down()
    assert (
        cfg.read_bytes() == data
        and ids() == (w / "ids").read_bytes()
        and rules() == current
    )
    print(
        "Only entry control agent paused. Existing Xray, all TLS listeners and public sites unchanged."
    )
elif phase == "install":
    assert (
        (w / "paused").exists()
        and ids() == (w / "ids").read_bytes()
        and cfg.read_bytes() == (w / "before.json").read_bytes()
    )
    s = json.loads((w / "stage.json").read_bytes())
    rid = s["rid"]
    assert type(rid) is int and rid == params["route_id"]
    before = json.loads(cfg.read_bytes())
    items = s["items"]
    ob = f"cascade-{rid}-exit-0"
    rt = f"live-shared-{rid}-alias"
    guard = f"live-shared-{rid}-deny"
    rows = s["users"]
    prior = [tuple(r) for r in json.loads((w / "rules").read_bytes())]
    assert rules() == prior and ob not in outs()
    render = """import json,sys;from app.control_models import DesiredCascadeRoute;from app.cascade import apply_cascade_routes;cfg,items=json.load(sys.stdin);assert apply_cascade_routes(cfg,[DesiredCascadeRoute.model_validate(i) for i in items if i['kind']=='cascade_route'],shared={'vless-in-notes':'vless-in-notes-shared'});print(json.dumps(cfg))"""
    candidate = json.loads(
        run(
            "docker",
            "run",
            "--rm",
            "--network",
            "none",
            "-i",
            "--entrypoint",
            "python",
            "vps-agent",
            "-c",
            render,
            body=enc([before, items]),
            limit=35,
        )
    )
    assert candidate["outbounds"][:-1] == before["outbounds"]
    added = candidate["outbounds"][-1]
    assert (
        added["tag"] == ob
        and added["protocol"] == "vless"
        and added["streamSettings"]["network"] == "xhttp"
        and added["streamSettings"]["security"] == "reality"
    )
    (peer,) = added["settings"]["vnext"]
    assert (
        peer["address"],
        peer["port"],
        added["streamSettings"]["realitySettings"]["serverName"],
    ) == ("127.0.0.1", 38000 + rid, params["hostname"])
    (rule,) = [z for z in candidate["routing"]["rules"] if z.get("outboundTag") == ob]
    assert rule == {
        "type": "field",
        "user": [
            rf"regexp:^route_{rid}_user_[1-9][0-9]*_sub_[1-9][0-9]*(_dev_[1-9][0-9]*)?$"
        ],
        "outboundTag": ob,
        "inboundTag": [tag],
    }
    comparable = copy.deepcopy(candidate)
    comparable["outbounds"].pop()
    comparable["routing"]["rules"].remove(rule)
    assert comparable == before
    (inlet,) = [i for i in candidate["inbounds"] if i["tag"] == tag]
    base = inlet["settings"]["clients"]
    assert (
        all(
            re.fullmatch(rf"route_{rid}_user_\d+_sub_\d+(_dev_\d+)?", z["email"])
            for z in rows
        )
        and rows
    )
    wanted = []
    for u in items:
        if u["kind"] not in ("client", "scoped_client", "cascade_service"):
            continue
        if (
            u.get("expire_ms") is not None
            and u["expire_ms"] <= time.time_ns() // 1000000
        ):
            continue
        if "inbound_tags" in u and not set(u["inbound_tags"]).intersection(
            (tag, "vless-in-notes")
        ):
            continue
        wanted.append({"email": u["email"], "id": u["uuid"]})
    assert (
        [u for u in wanted if u not in rows] == base
        and [u for u in wanted if u in rows] == rows
        and len(project(wanted)) == len(wanted)
    )
    eff = [uuid.UUID(z["id"]).bytes for z in wanted]
    assert len({v[:6] + v[8:] for v in eff}) == len(wanted)
    inlet["settings"]["clients"] = wanted
    tmp = cfg.parent / f".preview-route-{rid}.json"
    assert not tmp.exists()
    data = enc(candidate)
    atomic(tmp, data)
    try:
        run(
            "docker",
            "exec",
            "aegis-xray",
            "xray",
            "run",
            "-test",
            "-config",
            "/data/" + tmp.name,
        )
    finally:
        tmp.unlink(missing_ok=True)
    atomic(w / "candidate.json", data)
    mark("started")
    api("ado", "stdin:", body={"outbounds": [added]})
    assert sorted([*sorted(i["tag"] for i in before["outbounds"]), ob]) == outs()
    add_rules([{**rule, "ruleTag": rt}, deny(guard)])
    assert rules() == prior + [(rt, ob), (guard, "block")]
    api("rmrules", old_deny)
    assert rules() == prior[:-1] + [(rt, ob), (guard, "block")]
    for offset in range(0, len(rows), 12):
        group = rows[offset : offset + 12]
        reply = api(
            "adu",
            "stdin:",
            body={
                "inbounds": [
                    {
                        "tag": tag,
                        "port": inlet["port"],
                        "protocol": "vless",
                        "settings": {"decryption": "none", "clients": group},
                    }
                ]
            },
        )
        assert f"Added {len(group)} user(s) in total.".encode() in reply
    assert live_users() == project(wanted) and ids() == (w / "ids").read_bytes()
    oldenv = env.read_bytes()
    assert (
        oldenv == (w / "before.env").read_bytes()
        and len(re.findall(rb"(?m)^XRAY_PREAPPLIED_THROUGH_GENERATION=\d+$", oldenv))
        == 1
    )
    atomic(cfg, data)
    atomic(
        env,
        re.sub(
            rb"(?m)^XRAY_PREAPPLIED_THROUGH_GENERATION=\d+$",
            f"XRAY_PREAPPLIED_THROUGH_GENERATION={s['generation']}".encode(),
            oldenv,
        ),
    )
    up()
    assert (
        json.loads(cfg.read_bytes()) == candidate
        and ids() == (w / "ids").read_bytes()
        and live_users() == project(wanted)
    )
    print(
        f"Route {rid} staged on same Xray PID and shared listener; {len(rows)} owner credentials verified, no frontend changes."
    )
elif phase == "verify":
    s = json.loads((w / "stage.json").read_bytes())
    rid = s["rid"]
    assert rid == params["route_id"]
    candidate = json.loads((w / "candidate.json").read_bytes())
    assert (
        json.loads(cfg.read_bytes()) == candidate
        and ids() == (w / "ids").read_bytes()
        and rules()[-2:]
        == [
            (f"live-shared-{rid}-alias", f"cascade-{rid}-exit-0"),
            (f"live-shared-{rid}-deny", "block"),
        ]
    )
    assert live_users() == project(
        next(i for i in candidate["inbounds"] if i["tag"] == tag)["settings"]["clients"]
    )
    probes = {}
    for rt, ob in rules():
        m = re.fullmatch(r"live-shared-([0-9]+)-(original|alias)", rt)
        if m:
            probes[
                ("route_" + m[1] + "_" if m[2] == "alias" else "")
                + "user_1_sub_1_dev_1"
            ] = ob
    assert f"route_{rid}_user_1_sub_1_dev_1" in probes
    probes["route_unknown_test"] = "block"
    print(json.dumps(probes))
elif phase in ("stop", "undo"):
    if not (w / "paused").exists():
        sys.exit(0)
    assert ids() == (w / "ids").read_bytes()
    down()
    if phase == "stop":
        sys.exit(0)
    old = (w / "before.json").read_bytes()
    c = json.loads(old)
    prior = [tuple(r) for r in json.loads((w / "rules").read_bytes())]
    want = project(
        next(i for i in c["inbounds"] if i["tag"] == tag)["settings"]["clients"]
    )
    if (w / "started").exists():
        s = json.loads((w / "stage.json").read_bytes())
        rid = s["rid"]
        ob = f"cascade-{rid}-exit-0"
        rt = f"live-shared-{rid}-alias"
        guard = f"live-shared-{rid}-deny"
        current = live_users()
        extras = project(s["users"])
        assert current == {**want, **{k: v for k, v in extras.items() if k in current}}
        present = [k for k in extras if k in current]
        for i in range(0, len(present), 12):
            api("rmu", "-tag=" + tag, *present[i : i + 12])
        assert live_users() == want
        existing = rules()
        assert [z for z in existing if z[0] not in {rt, guard, old_deny}] == prior[
            :-1
        ], "live rules changed; retained exit and guard"
        if (old_deny, "block") not in existing:
            add_rules([deny(old_deny)])
        for name in (rt, guard):
            if any(k == name for k, _ in rules()):
                api("rmrules", name)
        assert rules() == prior
        if ob in outs():
            api("rmo", ob)
        assert outs() == sorted(z["tag"] for z in c["outbounds"])
    atomic(cfg, old)
    atomic(env, (w / "before.env").read_bytes())
    up()
    assert ids() == (w / "ids").read_bytes()
    print("Previous live routing and authorization restored; no Xray restart.")
else:
    raise ValueError("invalid phase")
