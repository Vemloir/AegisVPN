"""Remote worker; installs only isolated per-route units. Input has no secrets."""

import hashlib, json, os, shutil, subprocess, sys, tempfile
from pathlib import Path


def run(*args, timeout=90):
    p = subprocess.run(args, capture_output=True, timeout=timeout)
    if p.returncode:
        raise RuntimeError(f"{args[0]} failed ({p.returncode})")
    return p.stdout.decode().strip()


def immutable(path, data, mode=0o644):
    if isinstance(data, str):
        data = data.encode()
    if path.exists() or path.is_symlink():
        assert (
            not path.is_symlink()
            and path.is_file()
            and path.stat().st_uid == 0
            and not path.stat().st_mode & 0o022
            and path.read_bytes() == data
        ), "refuse to replace an existing nonmatching file"
        return
    fd, tmp = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fchmod(f.fileno(), mode)
            os.fsync(f.fileno())
        os.link(tmp, path)
    finally:
        Path(tmp).unlink()


def install(p):
    assert os.geteuid() == 0 and 1 <= p["rid"] <= 999
    role = p["role"]
    assert role in ("transit", "selector")
    unit = f"aegis-fixed-{role}-{p['rid']}"
    base = Path("/usr/local/lib") / unit
    base.mkdir(mode=0o755, exist_ok=True)
    assert (
        not base.is_symlink()
        and base.stat().st_uid == 0
        and not base.stat().st_mode & 0o022
    )
    immutable(base / "manifest.json", p["manifest"])
    assert hashlib.sha256(p["manifest"].encode()).hexdigest() == p["digest"]
    unit_path = Path("/etc/systemd/system") / (unit + ".service")
    exists = unit_path.is_file()
    port = p["port"]
    assert 1024 <= port <= 65535
    if not exists:
        assert not run("ss", "-H", "-lnt", "sport", "=", f":{port}"), (
            "assigned port is already in use"
        )
    env = ""
    acl = ""
    if role == "transit":
        immutable(base / "transit.cfg", p["config"])
        binary = shutil.which("haproxy")
        libs = base / "pkg/usr/lib/x86_64-linux-gnu"
        if not binary:
            assert (
                run("dpkg", "--print-architecture") == "amd64"
                and "VERSION_CODENAME=noble" in Path("/etc/os-release").read_text()
            ), "install a supported HAProxy package first"
            if not (base / "pkg").is_dir():
                with tempfile.TemporaryDirectory(dir=base) as tmp:
                    # Only unpack archive-authenticated distro packages; no postinst or modification of the system HAProxy.
                    cmd = [
                        "apt-get",
                        "-qq",
                        "-o",
                        "Acquire::Retries=1",
                        "download",
                        "haproxy",
                        "liblua5.4-0",
                    ]
                    rc = subprocess.run(cmd, cwd=tmp, capture_output=True, timeout=90)
                    assert rc.returncode == 0
                    dest = Path(tmp) / "pkg"
                    dest.mkdir(mode=0o755)
                    debs = list(Path(tmp).glob("*.deb"))
                    assert len(debs) == 2
                    for f in debs:
                        run("dpkg-deb", "-x", str(f), str(dest))
                    os.rename(dest, base / "pkg")
            binary = str(base / "pkg/usr/sbin/haproxy")
            env = f"Environment=LD_LIBRARY_PATH={libs}\n"
            os.environ["LD_LIBRARY_PATH"] = str(libs)
        run(binary, "-c", "-f", str(base / "transit.cfg"))
        start = f"{binary} -db -f {base}/transit.cfg"
        acl = f"IPAddressDeny=any\nIPAddressAllow={p['entry_ip']}/32\nIPAddressAllow={p['exit_ip']}/32\n"
    else:
        immutable(base / "selector.py", p["code"])
        start = f"/usr/bin/python3 -I {base}/selector.py {base}/manifest.json --sha256 {p['digest']} --route-id {p['rid']}"
    text = f"""[Unit]
Description=Fixed exit {role} for route {p["rid"]}
After=network-online.target
Wants=network-online.target
[Service]
DynamicUser=yes
NoNewPrivileges=yes
ProtectSystem=strict
ProtectHome=yes
PrivateTmp=yes
PrivateDevices=yes
RestrictAddressFamilies=AF_INET AF_UNIX
{acl}{env}ExecStart={start}
Restart=on-failure
RestartSec=3
LimitNOFILE=2048
[Install]
WantedBy=multi-user.target
"""
    immutable(unit_path, text)
    run("systemctl", "daemon-reload")
    run("systemctl", "enable", "--now", unit + ".service")
    assert run("systemctl", "is-active", unit + ".service") == "active"
    print(unit + ": enabled")


if __name__ == "__main__":
    install(json.loads(sys.argv[1]))
