import json, os, re, subprocess, sys, tempfile, time, uuid
from pathlib import Path

os.umask(0o077)
w = Path(sys.argv[1])
phase = sys.argv[2]
d = Path("/root/aegis/deploy/vps")
cfg = d / "data/vpn/xray-config.json"
env = d / "vpn.env"
tag = "vless-in-notes-shared"
orig = "vless-in-notes"
rid = int(sys.argv[3])
assert 1 <= rid <= 999
prefix = f"route_{rid}_"


def run(*a, input=None, timeout=20):
    p = subprocess.run(a, input=input, cwd=d, capture_output=True, timeout=timeout)
    if p.returncode:
        raise RuntimeError(f"{a[0]} {a[1]} failed ({p.returncode})")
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
        "--server=127.0.0.1:10085",
        *args,
        input=(json.dumps(body).encode() if body else b""),
    )


def live(t):
    users = json.loads(api("inbounduser", "-tag=" + t)).get("users", [])
    return {u["email"]: u["account"]["id"] for u in users}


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


def atomic(p, body):
    mode = (p.stat().st_mode & 0o777) if p.exists() else 0o600
    fd, tmp = tempfile.mkstemp(dir=p.parent, prefix=".uspub-")
    try:
        with os.fdopen(fd, "wb") as f:
            os.fchmod(f.fileno(), mode)
            f.write(body)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, p)
        fd = os.open(p.parent, os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    finally:
        Path(tmp).unlink(missing_ok=True)


def mark(n):
    atomic(w / n, b"ok\n")


def stopped():
    return (
        run("docker", "inspect", "-f", "{{.State.Running}}", "aegis-vpn").strip()
        == b"false"
    )


def down():
    if not stopped():
        run("docker", "compose", "stop", "agent", timeout=40)
    assert stopped()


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
        timeout=55,
    )
    end = time.monotonic() + 80
    while time.monotonic() < end:
        if (
            subprocess.run(
                [
                    "curl",
                    "-fsS",
                    "-m",
                    "3",
                    "-o",
                    "/dev/null",
                    "http://127.0.0.1:8444/health",
                ],
                capture_output=True,
                timeout=5,
            ).returncode
            == 0
        ):
            return
        time.sleep(1)
    raise RuntimeError("agent not ready")


def projection(clients):
    return {c["email"]: c["id"] for c in clients}


def effective(value):
    b = uuid.UUID(value).bytes
    return b[:6] + b[8:]


if phase == "pause":
    assert not (w / "paused").exists()
    before = cfg.read_bytes()
    c = json.loads(before)
    assert c["outbounds"][0]["tag"] == "block"
    assert len([i for i in c["inbounds"] if i["tag"] == tag]) == 1
    r = c["routing"]["rules"]
    assert any(
        q.get("outboundTag") == f"cascade-{rid}-exit-0"
        and q.get("inboundTag") == [tag]
        and q.get("user")
        for q in r
    )
    for i in c["inbounds"]:
        if i.get("protocol") == "vless":
            assert live(i["tag"]) == projection(i["settings"]["clients"])
    run("systemctl", "is-active", "--quiet", "aegis-notes-shared-edge.service")
    run("curl", "-fsS", "-m", "3", "-o", "/dev/null", "http://127.0.0.1:8444/health")
    assert run("docker", "inspect", "-f", "{{.Image}}", "aegis-vpn") == run(
        "docker", "image", "inspect", "-f", "{{.Id}}", "vps-agent"
    )
    atomic(w / "before.json", before)
    atomic(w / "before.env", env.read_bytes())
    atomic(w / "ids", ids())
    mark("paused")
    down()
    assert cfg.read_bytes() == before
    print(
        "Paused only the entry control agent. Existing routing, Xray and frontends unchanged."
    )
elif phase == "install":
    assert (
        stopped()
        and (w / "ids").read_bytes() == ids()
        and cfg.read_bytes() == (w / "before.json").read_bytes()
    )
    s = json.loads((w / "snapshot.json").read_bytes())
    gen = s["generation"]
    items = s["items"]
    c = json.loads(cfg.read_bytes())
    new_count = 0
    for i in c["inbounds"]:
        if i.get("protocol") != "vless":
            continue
        t = i["tag"]
        desired = []
        for row in items:
            if row["kind"] not in ("client", "scoped_client", "cascade_service"):
                continue
            if (
                row.get("expire_ms") is not None
                and row["expire_ms"] <= time.time_ns() // 1000000
            ):
                continue
            scope = row.get("inbound_tags")
            if scope and not (t in scope or (t == tag and orig in scope)):
                continue
            desired.append({"id": row["uuid"], "email": row["email"]})
        prior = i["settings"]["clients"]
        if t != tag:
            assert prior == desired
            continue
        known = projection(prior)
        wanted = projection(desired)
        assert (
            len(wanted) == len(desired)
            and {k: v for k, v in wanted.items() if k in known} == known
        )
        assert len({effective(v) for v in wanted.values()}) == len(wanted)
        delta = [v for v in desired if v["email"] not in known]
        assert len(delta) > 0 and all(
            re.fullmatch(rf"route_{rid}_user_\d+_sub_\d+(_dev_\d+)?", v["email"])
            for v in delta
        )
        assert [r for r in desired if r["email"] in known] == prior
        i["settings"]["clients"] = desired
        new_count = len(delta)
        inlet = i
    assert new_count
    temp = cfg.parent / f".public-route-{rid}-candidate.json"
    assert not temp.exists()
    data = (json.dumps(c, indent=2) + "\n").encode()
    atomic(temp, data)
    try:
        run(
            "docker",
            "exec",
            "aegis-xray",
            "xray",
            "run",
            "-test",
            "-config",
            "/data/" + temp.name,
        )
    finally:
        temp.unlink(missing_ok=True)
    atomic(w / "delta.json", json.dumps(delta).encode())
    mark("started-adds")
    for idx in range(0, len(delta), 12):
        group = delta[idx : idx + 12]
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
        if re.findall(rb"(?m)^Added (\d+) user\(s\) in total\.$", reply) != [
            str(len(group)).encode()
        ]:
            raise RuntimeError("batch add did not confirm the exact credential count")
    assert live(tag) == projection(inlet["settings"]["clients"])
    assert (w / "ids").read_bytes() == ids()
    old = env.read_bytes()
    assert old == (w / "before.env").read_bytes() and re.findall(
        rb"(?m)^XRAY_PREAPPLIED_THROUGH_GENERATION=(\d+)$", old
    )
    atomic(cfg, data)
    atomic(
        env,
        re.sub(
            rb"(?m)^XRAY_PREAPPLIED_THROUGH_GENERATION=.*$",
            f"XRAY_PREAPPLIED_THROUGH_GENERATION={gen}".encode(),
            old,
            count=1,
        ),
    )
    up()
    assert (
        (w / "ids").read_bytes() == ids()
        and json.loads(cfg.read_bytes()) == c
        and live(tag) == projection(inlet["settings"]["clients"])
    )
    print(
        f"Added {new_count} location-scoped credentials on the shared listener only; PID and all pre-existing users unchanged."
    )
elif phase in ("stop", "undo"):
    if not (w / "paused").exists():
        sys.exit(0)
    assert ids() == (w / "ids").read_bytes()
    down()
    if phase == "stop":
        sys.exit(0)
    before = (w / "before.json").read_bytes()
    old = next(i for i in json.loads(before)["inbounds"] if i["tag"] == tag)
    known = projection(old["settings"]["clients"])
    if (w / "started-adds").exists():
        current = live(tag)
        delta = projection(json.loads((w / "delta.json").read_bytes()))
        assert (
            all(known.get(k, delta.get(k)) == v for k, v in current.items())
            and known.keys() <= current.keys()
        )
        remove = [k for k in delta if k in current]
        for i in range(0, len(remove), 12):
            api("rmu", f"-tag={tag}", *remove[i : i + 12])
    assert live(tag) == known
    atomic(cfg, before)
    atomic(env, (w / "before.env").read_bytes())
    up()
    assert ids() == (w / "ids").read_bytes()
    print(
        "Previous owner-only credential set restored; Xray and frontend identities unchanged."
    )
else:
    raise ValueError("unknown phase")
