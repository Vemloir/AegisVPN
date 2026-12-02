"""Explicit operator-only promotion: replace one existing location's XHTTP primary.

The Preview must already have been tested by the owner. Does not enroll machines,
remove the old exit, change protocols, or modify the user's subscription URL.
"""

import argparse
import hashlib
import json
import re
import tempfile
import time
from pathlib import Path
from . import fixed_exit_paths as paths
from .onboard_cascade import DB, HERE, WORK, Remote, verify_https, verify_rpc, worker

META = """import sqlite3,json,sys
c=sqlite3.connect('file:'+sys.argv[1]+'?mode=ro',uri=True);r,s=map(int,sys.argv[2:4]);row,=c.execute("select r.entry_server_id,e.host,x.exit_server_id,n.name,n.flag,n.host,n.agent_url,l.host,json_extract(r.transport_policy,'$.fixed_exit_paths_v1.manifest_sha256') from cascade_routes r join servers e on e.id=r.entry_server_id join cascade_route_exits x on x.route_id=r.id join servers n on n.id=x.exit_server_id join servers l on l.id=? where r.id=? and r.enabled and x.enabled and n.country_code=l.country_code and n.name=l.name and n.flag=l.flag",(s,r)).fetchall();print(json.dumps(row))"""


# An addition inherits exactly the same entitlement as the public anchor;
# the new exit remains hidden and receives no subscriber bindings.
ADD_META = """import sqlite3,json,sys
c=sqlite3.connect('file:'+sys.argv[1]+'?mode=ro',uri=True);dest,anchor=map(int,sys.argv[2:4]);assert dest!=anchor
row,=c.execute('select r.entry_server_id,e.host,x.exit_server_id,n.name,n.flag,n.host,n.agent_url,l.host,json_extract(r.transport_policy,?),l.id,prev.id from cascade_routes r join servers e on e.id=r.entry_server_id join cascade_route_exits x on x.route_id=r.id join servers n on n.id=x.exit_server_id join cascade_routes a on a.id=? and a.entry_server_id=e.id join cascade_route_exits ax on ax.route_id=a.id and ax.enabled join servers prev on prev.id=ax.exit_server_id join servers l on l.id=json_extract(a.transport_policy,?) where r.id=? and r.enabled and x.enabled and a.enabled and json_extract(a.transport_policy,?)=1 and json_extract(a.transport_policy,?)=1',('$.fixed_exit_paths_v1.manifest_sha256',anchor,'$.subscriber_source_server_id',dest,'$.additional_location','$.publish_to_location')).fetchall();print(json.dumps(row))"""


def promote(ssh, inventory, rid, source, apply, *, after_route=None):
    c, e = inventory["control"], inventory["entry"]
    addition = {}
    if after_route is None:
        row = json.loads(ssh(c, ["python3", "-c", META, DB, str(rid), str(source)]))
    else:
        assert source is None and 0 < after_route < rid
        *row, source, anchor_exit = json.loads(
            ssh(c, ["python3", "-c", ADD_META, DB, str(rid), str(after_route)])
        )
        addition = {"after_route": after_route, "anchor_exit": anchor_exit}
    entry, entry_ip, ex, name, flag, hostname, agent_url, old_host, digest = row
    assert (
        e == entry_ip
        and re.fullmatch("[0-9a-f]{64}", digest)
        and len({source, entry, ex}) == 3
    )
    root = f"/usr/local/lib/aegis-fixed-selector-{rid}"
    raw = ssh(
        e,
        [
            "python3",
            "-c",
            "import pathlib,sys;sys.stdout.buffer.write(pathlib.Path(sys.argv[1]).read_bytes())",
            root + "/manifest.json",
        ],
    )
    assert hashlib.sha256(raw).hexdigest() == digest
    cfg = paths.parse(raw)
    x = cfg.paths[0].ip
    assert (
        cfg.route_id == rid
        and hostname == cfg.hostname
        and agent_url == f"http://{x}:8444"
    )
    allowed = hashlib.sha256(
        (HERE.parents[1] / "bot/src/services/cascade_service.py").read_bytes()
    ).hexdigest()
    for container in ("aegis-bot", "aegis-siteapi"):
        assert (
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
            .decode()
            .split()[0]
            == allowed
        )
    meta = json.dumps(
        dict(
            route=rid,
            source=source,
            entry=entry,
            exit=ex,
            name=name,
            flag=flag,
            hostname=hostname,
            entry_ip=e,
            entry_name=inventory["entry_name"],
            old_host=old_host,
            digest=digest,
            **addition,
        )
    )
    ctl = lambda phase: worker(
        ssh, c, WORK / "public_control.py", [phase, meta], bot=True
    )

    def runtime():
        worker(ssh, x, WORK / "exit_check.py", [hostname, str(entry), str(rid)])
        verify_https(ssh, e, cfg)
        verify_rpc(
            ssh,
            e,
            {"tag": "vless-in-notes-shared"},
            {
                f"route_{rid}_user_1_sub_1_dev_1": f"cascade-{rid}-exit-0",
                "route_unknown_user": "block",
            },
        )

    state = ctl("status").strip()
    runtime()
    print(
        f"{name}: logical #{source}, fixed exit #{ex}, route {rid}, state {state.decode()}",
        flush=True,
    )
    if state == b"public" or not apply:
        return
    base = f"/root/aegis/backups/public-replacement-route-{rid}"
    saved = ssh(e, f"test ! -e {base}/current || cat {base}/current").decode().strip()

    def node(w, phase):
        return worker(ssh, e, WORK / "public_entry.py", [w, phase, str(rid)])

    def undo(w):
        # If the publication commit is uncertain, guard MUST reject public policy.
        ctl("guard")
        node(w, "stop")
        ctl("undo")
        node(w, "undo")
        ssh(e, f"rm -f {base}/current")
        print("Private Preview restored; public replacement not committed.", flush=True)

    if saved:
        assert re.fullmatch(
            "/root/aegis/backups/public-replacement-[a-zA-Z0-9]{8}", saved
        )
        undo(saved)
    elif state != b"preview":
        raise RuntimeError("staged authorization without rollback receipt")
    ctl("guard")

    def receipt(h):
        path = (
            ssh(
                h, "umask 077;mktemp -d /root/aegis/backups/public-replacement-XXXXXXXX"
            )
            .decode()
            .strip()
        )
        assert re.fullmatch(
            "/root/aegis/backups/public-replacement-[a-zA-Z0-9]{8}", path
        )
        return path

    db, w = receipt(c), receipt(e)
    print("Protected receipts:", db, w, flush=True)
    ssh(
        c,
        [
            "python3",
            "-c",
            "import os,sqlite3,sys;os.umask(0o077);s=sqlite3.connect('file:'+sys.argv[1]+'?mode=ro',uri=True);d=sqlite3.connect(sys.argv[2]);s.backup(d);assert d.execute('pragma integrity_check').fetchone()==('ok',);d.close()",
            DB,
            db + "/before.sqlite3",
        ],
    )
    ids = lambda: ssh(
        x,
        "docker inspect -f '{{.Id}} {{.State.StartedAt}}' aegis-xray && docker exec aegis-xray pgrep -P 1 -x xray",
    )
    before = ids()
    ssh(
        e,
        f'umask 077;mkdir -p {base};printf "%s\\n" {w} >{base}/current.tmp && mv {base}/current.tmp {base}/current',
    )
    try:
        print(node(w, "pause").decode().strip(), flush=True)
        snapshot = ctl("stage")
        assert json.loads(snapshot)["items"]
        ssh(e, f"umask 077;dd of={w}/snapshot.json status=none", snapshot)
        print(node(w, "install").decode().strip(), flush=True)
        deadline = time.monotonic() + 140
        while ctl("acks").strip() != b"ready":
            if time.monotonic() >= deadline:
                raise RuntimeError("exact route ACK timed out")
            time.sleep(2)
        runtime()
        assert ids() == before
        print(ctl("publish").decode().strip(), flush=True)
    except BaseException:
        undo(w)
        raise
    assert ctl("status").strip() == b"public"
    ssh(e, f"rm -f {base}/current")


def main():
    assert __debug__
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--inventory", type=Path, default=WORK / "inventory.notes.json")
    p.add_argument("--route-id", type=int, required=True)
    mode = p.add_mutually_exclusive_group(required=True)
    mode.add_argument("--replace-location-id", type=int)
    mode.add_argument(
        "--add-after-route-id",
        type=int,
        help="add a separate location after a public additional route",
    )
    p.add_argument("--apply", action="store_true")
    a = p.parse_args()
    assert (
        1 <= a.route_id <= 999 and (a.replace_location_id or a.add_after_route_id) > 0
    )
    d = json.loads(a.inventory.read_text())
    assert paths.ipv4(d["control"]) and paths.ipv4(d["entry"])
    with tempfile.TemporaryDirectory(prefix="aegis-replacement-") as tmp:
        ssh = Remote(Path(d["key"]).expanduser(), tmp)
        try:
            with ssh.lock(d["control"]):
                promote(
                    ssh,
                    d,
                    a.route_id,
                    a.replace_location_id,
                    a.apply,
                    after_route=a.add_after_route_id,
                )
        finally:
            ssh.close()


if __name__ == "__main__":
    main()
