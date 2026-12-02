"""Pinned first contact. No password in argv, env, files or receipts."""

import base64, fcntl, getpass, hashlib, os, subprocess
from pathlib import Path


class KeyNotEnrolled(RuntimeError):
    pass


def pin_and_enroll(remote, control, ip, expected, allow_tofu, key, password_fd):
    scan = ["ssh-keyscan", "-T", "8", "-t", "ed25519", ip]

    def parse(data):
        keys = {
            tuple(z.split()[1:])
            for z in data.splitlines()
            if len(z.split()) == 3 and z.split()[0] == ip.encode()
        }
        if len(keys) != 1:
            raise RuntimeError("no unique ED25519 host key")
        alg, b64 = keys.pop()
        assert alg == b"ssh-ed25519"
        return alg, b64

    left = parse(
        subprocess.run(scan, capture_output=True, timeout=12, check=True).stdout
    )
    right = parse(remote(control, scan))
    assert left == right, "host keys disagree between networks"
    fp = "SHA256:" + base64.b64encode(
        hashlib.sha256(base64.b64decode(left[1], validate=True)).digest()
    ).decode().rstrip("=")
    if expected and fp != expected or not expected and not allow_tofu:
        raise RuntimeError("host fingerprint not authorized")
    known = Path.home() / ".ssh/known_hosts"
    line = b" ".join([ip.encode(), *left]) + b"\n"
    with known.open("ab") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        res = subprocess.run(
            ["ssh-keygen", "-F", ip, "-f", str(known)], capture_output=True
        )
        assert res.returncode in (0, 1)
        rows = {
            tuple(z.split()[1:3])
            for z in res.stdout.splitlines()
            if not z.startswith(b"#")
            and len(z.split()) >= 3
            and z.split()[1] == left[0]
        }
        assert not rows - {left}, "refusing changed existing host key"
        if left not in rows:
            f.write(b"\n" + line)
            f.flush()
            os.fsync(f.fileno())
    try:
        registered = remote(ip, ["id", "-u"]).strip() == b"0"
    except KeyNotEnrolled:
        registered = False
    if not registered:
        if password_fd is None and not os.isatty(0):
            raise RuntimeError(
                "key not enrolled; supply root password via inherited --password-fd"
            )
        password = (
            os.read(password_fd, 2048).rstrip(b"\r\n")
            if password_fd is not None
            else getpass.getpass("Initial root password: ").encode()
        )
        assert password and b"\n" not in password and len(password) < 2048
        pub = Path(str(key) + ".pub").read_bytes().strip()
        assert pub.startswith(b"ssh-ed25519 ") and b"\n" not in pub
        r, w = os.pipe()
        os.write(w, password + b"\n")
        os.close(w)
        try:
            cmd = [
                "sshpass",
                "-d",
                str(r),
                "ssh",
                "-i",
                str(key),
                "-o",
                "HostKeyAlgorithms=ssh-ed25519",
                "-o",
                "StrictHostKeyChecking=yes",
                "-o",
                "UpdateHostKeys=no",
                "-o",
                "ConnectTimeout=10",
                "-o",
                "PreferredAuthentications=password",
                "-o",
                "PubkeyAuthentication=no",
                "-o",
                "NumberOfPasswordPrompts=1",
                "root@" + ip,
                '''set -eu;test "$(id -u)" = 0;umask 077;d=/root/.ssh;test ! -L "$d";install -d -m700 "$d";f=$d/authorized_keys;test ! -L "$f";touch "$f";chmod 600 "$f";IFS= read -r k;grep -Fqx -- "$k" "$f" || printf '\\n%s\\n' "$k" >> "$f"''',
            ]
            subprocess.run(
                cmd,
                input=pub + b"\n",
                pass_fds=(r,),
                capture_output=True,
                timeout=25,
                check=True,
            )
        finally:
            os.close(r)
        assert remote(ip, ["id", "-u"]).strip() == b"0"
    return fp
