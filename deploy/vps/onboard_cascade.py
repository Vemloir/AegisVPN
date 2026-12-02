"""One operator command: purchased VPS -> fixed-exit owner Preview. Never promotes publicly.

Run with python -m deploy.vps.onboard_cascade --help. See docs/fixed-exit-paths.md.
"""

import argparse
import contextlib
import hashlib
import json
import re
import select
import socket
import shlex
import subprocess
import tempfile
import time
from pathlib import Path
from . import fixed_exit_paths as paths
from . import onboard_location as onboard
from .cascade_preview.access import KeyNotEnrolled, pin_and_enroll

HERE = Path(__file__).resolve().parent
WORK = HERE / "cascade_preview"
DB = "/root/aegis/deploy/vps/data/bot/aegis.db"
WRAP = """import sys,traceback
try:
 assert __debug__
 exec(compile(sys.stdin.buffer.read(),'<cascade-worker>','exec'),{'__name__':'__main__'})
except Exception as e:
 x=traceback.extract_tb(e.__traceback__)[-1];print(f'{type(e).__name__} at {x.name}:{x.lineno}',file=sys.stderr);sys.exit(1)
"""
REGISTRY = """import sqlite3,json,sys
c=sqlite3.connect('file:'+sys.argv[1]+'?mode=ro',uri=True);x=c.execute('select id, host,agent_url from servers where host=? or agent_url=?',(sys.argv[2],'http://'+sys.argv[3]+':8444')).fetchall();assert len(x)<=1
if x:assert x[0][1:]==(sys.argv[2],'http://'+sys.argv[3]+':8444')
e,=c.execute('select id from servers where host=? and node_role=? and preview_only and is_active and access_mode=?',(sys.argv[4],'entry','restricted')).fetchone()
r=c.execute('select r.id from cascade_routes r join cascade_route_exits x on x.route_id=r.id where r.entry_server_id=? and x.exit_server_id=? and json_extract(r.transport_policy,?) is not null',(e,x[0][0] if x else -1,'$.fixed_exit_paths_v1')).fetchall();assert len(r)<=1
print(json.dumps([e,x[0][0] if x else None,r[0][0] if r else c.execute('select coalesce(max(id),0)+1 from cascade_routes').fetchone()[0]]))"""


def arguments(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--inventory", type=Path, default=WORK / "inventory.notes.json")
    p.add_argument("--new-host", type=paths.ipv4, required=True)
    p.add_argument(
        "--host",
        type=onboard.dns_name,
        help="default: <country-code>.<shared entry hostname>",
    )
    p.add_argument("--name", required=True)
    p.add_argument("--country-code", required=True)
    g = p.add_mutually_exclusive_group(required=True)
    g.add_argument("--fingerprint", type=onboard.fingerprint)
    g.add_argument("--trust-first-use", action="store_true")
    p.add_argument("--password-fd", type=int)
    p.add_argument("--apply", action="store_true")
    return p.parse_args(argv)


def inventory(a):
    d = json.loads(a.inventory.read_text())
    assert set(d) == {
        "control",
        "entry",
        "entry_name",
        "key",
        "ca_dir",
        "control_url",
        "transits",
    }
    for k in ("control", "entry"):
        d[k] = paths.ipv4(d[k])
    d["entry_name"] = onboard.dns_name(d["entry_name"])
    a.country_code = a.country_code.upper()
    if not a.host:
        a.host = onboard.dns_name(f"{a.country_code.lower()}.{d['entry_name']}")
    assert a.host.endswith("." + d["entry_name"])
    assert (
        re.fullmatch("[A-Z]{2}", a.country_code)
        and a.name.strip() == a.name
        and a.name
        and len(a.name) <= 100
        and a.name.isprintable()
        and not onboard.add_server.split_flag(a.name)[0]
    )
    assert isinstance(d["transits"], dict) and 1 <= len(d["transits"]) <= 8
    for name, addr in d["transits"].items():
        assert (
            re.fullmatch("[a-z][a-z0-9-]{0,31}", name)
            and name != "direct"
            and paths.ipv4(addr) == addr
        )
    addresses = [d["control"], d["entry"], a.new_host, *d["transits"].values()]
    assert len(set(addresses)) == len(addresses)
    assert d["control_url"].startswith("https://")
    return d


class Remote:
    def __init__(self, key, tmp):
        self.opts = [
            "-i",
            str(key),
            "-o",
            "StrictHostKeyChecking=yes",
            "-o",
            "BatchMode=yes",
            "-o",
            "IdentitiesOnly=yes",
            "-o",
            "UpdateHostKeys=no",
            "-o",
            "ConnectTimeout=10",
            "-o",
            "ServerAliveInterval=10",
            "-o",
            "ServerAliveCountMax=3",
            "-o",
            "ControlMaster=auto",
            "-o",
            "ControlPersist=40",
            "-o",
            "ControlPath=" + tmp + "/%C",
        ]
        self.hosts = set()

    def command(self, h, cmd):
        self.hosts.add(h)
        return [
            "ssh",
            *self.opts,
            "root@" + h,
            cmd if isinstance(cmd, str) else shlex.join(map(str, cmd)),
        ]

    def __call__(self, h, cmd, body=None, timeout=155):
        r = subprocess.run(
            self.command(h, cmd),
            input=body or b"",
            capture_output=True,
            timeout=timeout,
        )
        if r.returncode:
            err = r.stderr.decode(errors="replace")
            if r.returncode == 255 and "Permission denied (" in err:
                raise KeyNotEnrolled(f"{h}: SSH key rejected")
            match = re.search(
                r"(AssertionError|RuntimeError|TypeError|KeyError|OperationalError|NameError) at [\w<>]+:\d+",
                err,
            )
            raise RuntimeError(
                f"{h}: remote exit {r.returncode}" + (" " + match[0] if match else "")
            )
        return r.stdout

    def close(self):
        for h in self.hosts:
            subprocess.run(
                ["ssh", *self.opts, "-O", "exit", "root@" + h],
                capture_output=True,
                timeout=8,
            )

    @contextlib.contextmanager
    def lock(self, h):
        cmd = [
            "flock",
            "-n",
            "/run/lock/aegis-fixed-previews.lock",
            "sh",
            "-c",
            "echo locked;read -r release",
        ]
        proc = subprocess.Popen(
            self.command(h, cmd),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )
        try:
            assert (
                select.select([proc.stdout], [], [], 15)[0]
                and proc.stdout.readline() == b"locked\n"
            ), "another deployment or control unavailable"
            yield
        finally:
            proc.stdin.close()
            proc.wait(timeout=12)


def worker(ssh, h, path, args, *, bot=False):
    cmd = (["docker", "exec", "-i", "aegis-bot", "python"] if bot else ["python3"]) + [
        "-c",
        WRAP,
        *args,
    ]
    return ssh(h, cmd, path.read_bytes())


def configure_paths(ssh, d, p, manifest):
    cfg = paths.parse(manifest)
    common = dict(
        rid=cfg.route_id,
        manifest=manifest.decode(),
        digest=p["digest"],
        entry_ip=d["entry"],
        exit_ip=p["exit_ip"],
    )
    for hop in cfg.paths[1:]:
        opts = dict(
            common,
            role="transit",
            port=hop.port,
            config=paths.transit_config(cfg, hop.name, d["entry"]),
        )
        print(
            worker(ssh, hop.ip, WORK / "services.py", [json.dumps(opts)])
            .decode()
            .strip(),
            flush=True,
        )
    opts = dict(
        common,
        role="selector",
        port=cfg.port,
        code=(HERE / "fixed_exit_paths.py").read_text(),
    )
    print(
        worker(ssh, d["entry"], WORK / "services.py", [json.dumps(opts)])
        .decode()
        .strip(),
        flush=True,
    )
    base = f"/usr/local/lib/aegis-fixed-selector-{cfg.route_id}"
    q = json.loads(
        ssh(
            d["entry"],
            [
                "python3",
                "-I",
                base + "/selector.py",
                base + "/manifest.json",
                "--sha256",
                p["digest"],
                "--probe-only",
            ],
        )
    )
    assert q["selected"] and set(q["rtt_ms"]) & set(d["transits"]), (
        "no verified alternate to fixed exit"
    )
    print("Full-path HTTPS scores (ms):", q["rtt_ms"], flush=True)

    def probe():
        until = time.monotonic() + 25
        while True:
            try:
                verify_https(ssh, d["entry"], cfg)
                return
            except RuntimeError:
                if time.monotonic() >= until:
                    raise
                time.sleep(1)

    return probe


def verify_https(ssh, entry, cfg):
    body = ssh(
        entry,
        [
            "curl",
            "-4",
            "--noproxy",
            "*",
            "--silent",
            "--fail",
            "--max-time",
            "7",
            "--max-filesize",
            "8192",
            "--connect-to",
            f"{cfg.hostname}:443:127.0.0.1:{cfg.port}",
            "https://" + cfg.hostname + "/robots.txt",
        ],
    )
    assert hashlib.sha256(body).hexdigest() == cfg.body_sha256


def verify_rpc(ssh, entry, p, probes):
    import grpc

    def field(n, text):
        value = text.encode() if isinstance(text, str) else text
        assert len(value) < 128
        return bytes([n * 8 + 2, len(value)]) + value

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    spec = f"127.0.0.1:{port}:127.0.0.1:10085"
    cmd = ["ssh", *ssh.opts, "-O"]
    target = "root@" + entry
    subprocess.run(
        [*cmd, "forward", "-L", spec, target],
        check=True,
        capture_output=True,
        timeout=8,
    )
    try:
        with grpc.insecure_channel(f"127.0.0.1:{port}") as channel:
            grpc.channel_ready_future(channel).result(timeout=6)
            pick = channel.unary_unary(
                "/xray.app.router.command.RoutingService/TestRoute"
            )
            for email, outbound in probes.items():
                result = pick(
                    field(1, field(1, p["tag"]) + field(9, email))
                    + field(2, "outbound"),
                    timeout=2,
                )
                assert result == field(12, outbound), "runtime selected wrong exit"
    finally:
        subprocess.run(
            [*cmd, "cancel", "-L", spec, target],
            check=True,
            capture_output=True,
            timeout=8,
        )


def receipt(ssh, host):
    path = (
        ssh(host, "umask 077;mktemp -d /root/aegis/backups/fixed-preview-XXXXXXXX")
        .decode()
        .strip()
    )
    assert re.fullmatch("/root/aegis/backups/fixed-preview-[A-Za-z0-9]{8}", path)
    return path


def enroll(ssh, d, p, check):
    c, e, x = d["control"], d["entry"], p["exit_ip"]
    rid = p["route_id"]
    meta = json.dumps(p)
    base = f"/root/aegis/backups/fixed-preview-route-{rid}"
    ctl = lambda phase: worker(ssh, c, WORK / "control.py", [phase, meta], bot=True)
    exitcheck = lambda n: worker(
        ssh, x, WORK / "exit_check.py", [p["hostname"], str(p["entry_id"]), str(n)]
    )
    identity = lambda: ssh(
        x,
        "docker inspect -f '{{.Id}} {{.State.StartedAt}}' aegis-xray && docker exec aegis-xray pgrep -P 1 -x xray",
    )
    state = ctl("status").strip()
    check()
    if state == b"published":
        exitcheck(rid)
        print("Existing exact owner Preview verified; no new identity or route.")
        return
    ctl("guard")
    saved = ssh(e, f"test ! -e {base}/current || cat {base}/current").decode().strip()

    def node(w, phase):
        return worker(ssh, e, WORK / "entry.py", [w, phase, meta])

    def rollback(w):
        ctl("guard")
        node(w, "stop")
        ctl("undo")
        node(w, "undo")
        ssh(e, f"rm -f {base}/current")
        print("Restored previous routing and writer; held route withdrawn.", flush=True)

    if saved:
        assert re.fullmatch("/root/aegis/backups/fixed-preview-[A-Za-z0-9]{8}", saved)
        rollback(saved)
    elif state == b"held":
        raise RuntimeError(
            "held route without matching entry receipt: stopped for inspection"
        )
    exitcheck(0)
    before = identity()
    w = receipt(ssh, e)
    dbdir = receipt(ssh, c)
    print("Protected receipts:", dbdir, w, flush=True)
    ssh(
        c,
        [
            "python3",
            "-c",
            "import os,sqlite3,sys;os.umask(0o077);s=sqlite3.connect('file:'+sys.argv[1]+'?mode=ro',uri=True);d=sqlite3.connect(sys.argv[2]);s.backup(d);assert d.execute('pragma integrity_check').fetchone()==('ok',);d.close()",
            DB,
            dbdir + "/before.sqlite3",
        ],
    )
    ssh(
        e,
        f'umask 077;mkdir -p {base};printf "%s\\n" {w} > {base}/current.tmp && mv {base}/current.tmp {base}/current',
    )
    try:
        print(node(w, "prepare").decode().strip(), flush=True)
        stage = ctl("stage")
        assert json.loads(stage)["rid"] == rid
        ssh(e, f"umask 077;dd of={w}/stage.json status=none", stage)
        print(node(w, "install").decode().strip(), flush=True)
        deadline = time.monotonic() + 140
        while True:
            if ctl("acks").strip() == b"ready":
                break
            if time.monotonic() > deadline:
                raise RuntimeError("timed out waiting for exact ACKs")
            time.sleep(2)
        exitcheck(rid)
        assert identity() == before
        check()
        verify_rpc(ssh, e, p, json.loads(node(w, "verify")))
        print(ctl("publish").decode().strip(), flush=True)
    except BaseException:
        # Cannot undo after an uncertain commit. guard refuses published routes.
        rollback(w)
        raise
    ssh(e, f"rm -f {base}/current")
    assert ctl("status").strip() == b"published"
    print(
        "Done. Refresh existing subscription; authenticated transfer is for the owner to test."
    )


def main(argv=None):
    if not __debug__:
        raise RuntimeError("Python assertions required; do not run with -O")
    a = arguments(argv)
    d = inventory(a)
    key = Path(d["key"]).expanduser()
    entry = d["entry"]
    exitip = a.new_host
    c = d["control"]
    if not a.apply:
        print(
            f"Plan only: {exitip} -> {a.host}; {d['entry_name']} -> direct or {', '.join(d['transits'])} -> same exit. Hidden then owner Preview only."
        )
        return
    with tempfile.TemporaryDirectory(prefix="aegis-cascade-") as tmp:
        ssh = Remote(key, tmp)
        try:
            with ssh.lock(c):
                for container in ("aegis-siteapi", "aegis-bot"):
                    actual = (
                        ssh(
                            c,
                            [
                                "docker",
                                "exec",
                                container,
                                "sha256sum",
                                "/app/src/services/cascade_service.py",
                            ],
                        )
                        .split()[0]
                        .decode()
                    )
                    assert (
                        actual
                        == hashlib.sha256(
                            (
                                HERE.parents[1] / "bot/src/services/cascade_service.py"
                            ).read_bytes()
                        ).hexdigest()
                    ), "synchronize both snapshot publishers before enrollment"
                fp = pin_and_enroll(
                    ssh, c, exitip, a.fingerprint, a.trust_first_use, key, a.password_fd
                )

                def lookup():
                    return json.loads(
                        ssh(c, ["python3", "-c", REGISTRY, DB, a.host, exitip, entry])
                    )

                entry_id, x, rid = lookup()
                assert type(rid) is int and 1 <= rid <= 999
                opts = [
                    "--main-host",
                    c,
                    "--new-host",
                    exitip,
                    "--main-key-file",
                    str(key),
                    "--new-key-file",
                    str(key),
                    "--new-host-fingerprint",
                    fp,
                    "--control-url",
                    d["control_url"],
                    "--control-ca-dir",
                    str(Path(d["ca_dir"]).expanduser()),
                    "--name",
                    a.name,
                    "--country-code",
                    a.country_code,
                    "--host",
                    a.host,
                    "--auto-site",
                    "--repair-empty-listener",
                    "--apply",
                ]
                opts += ["--resume-server-id", str(x)] if x else []
                onboard.onboard(onboard.parse_args(opts))
                entry_id, x, rid2 = lookup()
                assert x and rid == rid2
                body = ssh(
                    exitip,
                    [
                        "curl",
                        "-4",
                        "--noproxy",
                        "*",
                        "--tlsv1.3",
                        "--silent",
                        "--fail",
                        "--max-time",
                        "7",
                        "--max-filesize",
                        "8192",
                        "--resolve",
                        f"{a.host}:443:{exitip}",
                        "https://" + a.host + "/robots.txt",
                    ],
                )
                assert 0 < len(body) <= 8192
                manifest = json.dumps(
                    dict(
                        route_id=rid,
                        hostname=a.host,
                        body_sha256=hashlib.sha256(body).hexdigest(),
                        exit_ipv4=exitip,
                        transits=[
                            dict(name=k, ipv4=v, port=24440 + rid)
                            for k, v in sorted(d["transits"].items())
                        ],
                    ),
                    sort_keys=True,
                    separators=(",", ":"),
                ).encode()
                p = dict(
                    route_id=rid,
                    entry_id=entry_id,
                    exit_id=x,
                    entry_ip=entry,
                    exit_ip=exitip,
                    entry_name=d["entry_name"],
                    hostname=a.host,
                    country=a.country_code,
                    name=a.name,
                    digest=hashlib.sha256(manifest).hexdigest(),
                    tag="vless-in-notes-shared",
                    original_tag="vless-in-notes",
                )
                probe = configure_paths(ssh, d, p, manifest)
                enroll(ssh, d, p, probe)
        finally:
            ssh.close()


if __name__ == "__main__":
    main()
