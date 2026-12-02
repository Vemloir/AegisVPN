import json
import sqlite3
import subprocess
import sys

import pytest

from deploy.vps import onboard_cascade as cli


def test_plan_no_network(monkeypatch, capsys):
    monkeypatch.setattr(
        cli, "Remote", lambda *a: pytest.fail("plan must not touch SSH")
    )
    cli.main(
        [
            "--inventory",
            str(cli.WORK / "inventory.notes.json"),
            "--new-host",
            "8.8.8.8",
            "--host",
            "at.notes.vemloir.dev",
            "--name",
            "Austria | Vienna",
            "--country-code",
            "AT",
            "--trust-first-use",
        ]
    )
    assert "owner Preview only" in capsys.readouterr().out


def test_discover_fresh_and_resume_by_exact_host_and_agent_identity(tmp_path):
    db = tmp_path / "registry"
    conn = sqlite3.connect(db)
    conn.executescript(
        """create table servers(id integer,host text,agent_url text,node_role text,preview_only integer,is_active integer,access_mode text);create table cascade_routes(id integer,entry_server_id integer,transport_policy text);create table cascade_route_exits(route_id integer,exit_server_id integer);insert into servers values(2,'1.1.1.1','','entry',1,1,'restricted');insert into cascade_routes values(5,2,'{}');"""
    )
    conn.commit()

    def probe(ok=True):
        r = subprocess.run(
            [
                sys.executable,
                "-c",
                cli.REGISTRY,
                str(db),
                "exit.example.org",
                "8.8.8.8",
                "1.1.1.1",
            ],
            capture_output=True,
        )
        assert (r.returncode == 0) == ok
        if ok:
            return json.loads(r.stdout)

    assert probe() == [2, None, 6]
    conn.execute(
        "insert into servers values(3,'exit.example.org','http://8.8.8.8:8444','exit',0,1,'restricted')"
    )
    conn.commit()
    assert probe() == [2, 3, 6]
    conn.execute(
        "insert into cascade_routes values(6,2,?)",
        (json.dumps({"fixed_exit_paths_v1": {"exit_id": 3}}),),
    )
    conn.execute("insert into cascade_route_exits values(6,3)")
    conn.commit()
    assert probe() == [2, 3, 6]
    conn.execute("update servers set agent_url='http://8.8.4.4:8444' where id=3")
    conn.commit()
    probe(False)


@pytest.mark.parametrize("existing", [None, 41])
def test_purchased_vps_or_resume_reaches_only_the_cascade_publisher(
    monkeypatch, existing
):
    from contextlib import nullcontext
    from hashlib import sha256

    steps = []
    lookups = iter([[35, existing, 12], [35, 41, 12]])

    class Remote:
        def __init__(self, *args):
            pass

        def lock(self, _host):
            return nullcontext()

        def close(self):
            pass

        def __call__(self, _host, cmd):
            if cmd[0] == "docker":
                return (
                    sha256(
                        (
                            cli.HERE.parents[1] / "bot/src/services/cascade_service.py"
                        ).read_bytes()
                    )
                    .hexdigest()
                    .encode()
                )
            if cmd[0] == "python3":
                return json.dumps(next(lookups)).encode()
            assert (
                cmd[0] == "curl"
                and cmd[-1] == "https://at.notes.vemloir.dev/robots.txt"
            )
            return b"fixture"

    def first(*_):
        steps.append("pin")
        return "SHA256:" + "A" * 43

    def hidden(opts):
        assert (
            opts.apply
            and opts.auto_site
            and opts.repair_empty_listener
            and not opts.owner_preview
        )
        assert opts.resume_server_id == existing and opts.host == "at.notes.vemloir.dev"
        steps.append("hidden")

    def paths(_, inventory, params, manifest):
        assert (
            params["exit_id"] == 41
            and params["route_id"] == 12
            and json.loads(manifest)["exit_ipv4"] == "8.8.8.8"
        )
        assert sha256(manifest).hexdigest() == params["digest"]
        steps.append("paths")
        return lambda: steps.append("https")

    def enroll(_ssh, _inventory, _params, check):
        check()
        steps.append("owner preview")

    monkeypatch.setattr(cli, "Remote", Remote)
    monkeypatch.setattr(cli, "pin_and_enroll", first)
    monkeypatch.setattr(cli.onboard, "onboard", hidden)
    monkeypatch.setattr(cli, "configure_paths", paths)
    monkeypatch.setattr(cli, "enroll", enroll)
    cli.main(
        [
            "--new-host",
            "8.8.8.8",
            "--name",
            "Austria | Vienna",
            "--country-code",
            "at",
            "--trust-first-use",
            "--apply",
        ]
    )
    assert steps == ["pin", "hidden", "paths", "https", "owner preview"]


def test_held_route_without_matching_receipt_cannot_publish(monkeypatch):
    seen = []

    def worker(_ssh, _host, _src, args, **kw):
        seen.append(args[0])
        return b"held" if args[0] == "status" else b""

    monkeypatch.setattr(cli, "worker", worker)
    with pytest.raises(RuntimeError, match="without matching"):
        cli.enroll(
            lambda *a: b"",
            dict(control="c", entry="e"),
            dict(exit_ip="x", route_id=7, entry_id=1),
            lambda: None,
        )
    assert seen == ["status", "guard"]
