import base64
import hashlib
import json
from types import SimpleNamespace

import pytest
from deploy.vps import add_server


class _FakeKey:
    def __init__(self, raw: bytes):
        self._raw = raw

    def asbytes(self) -> bytes:
        return self._raw

    def get_name(self) -> str:
        return "ssh-ed25519"


def _fingerprint(raw: bytes) -> str:
    digest = base64.b64encode(hashlib.sha256(raw).digest()).decode().rstrip("=")
    return f"SHA256:{digest}"


def test_pinned_host_key_policy_accepts_only_expected_sha256():
    key = _FakeKey(b"real server host key")
    policy = add_server.PinnedHostKeyPolicy(_fingerprint(key.asbytes()))

    policy.missing_host_key(None, "203.0.113.10", key)

    with pytest.raises(Exception, match="host key fingerprint mismatch"):
        add_server.PinnedHostKeyPolicy(_fingerprint(b"attacker key")).missing_host_key(
            None,
            "203.0.113.10",
            key,
        )


def test_explicit_fingerprint_is_checked_even_when_paramiko_already_trusts_the_host(monkeypatch):
    closed = []
    fake = SimpleNamespace(
        load_system_host_keys=lambda: None,
        set_missing_host_key_policy=lambda _p: None,
        connect=lambda **_kw: None,
        close=lambda: closed.append(True),
        get_transport=lambda: SimpleNamespace(get_remote_server_key=lambda: _FakeKey(b"old known host")),
    )
    monkeypatch.setattr(add_server.paramiko, "SSHClient", lambda: fake)
    with pytest.raises(SystemExit, match="host key fingerprint mismatch"):
        add_server.connect("192.0.2.10", None, attempts=1, expected_fingerprint=_fingerprint(b"intended host"))
    assert closed == [True]


def test_provisioning_source_never_enables_root_or_accepts_password_argv():
    source = add_server.Path(add_server.__file__).read_text()

    assert "--main-password" not in source
    assert "--new-password" not in source
    assert "PermitRootLogin yes" not in source
    assert "PasswordAuthentication yes" not in source
    assert "AutoAddPolicy" not in source


def test_docker_bootstrap_uses_verified_pinned_apt_packages():
    script = add_server.DOCKER_BOOTSTRAP

    assert "get.docker.com" not in script
    assert "Signed-By: /etc/apt/keyrings/docker.asc" in script
    assert "9DC858229FC7DD38854AE2D88D81803C0EBFCD88" in script
    assert "docker-ce=5:29.7.1-1~" in script
    assert "docker-compose-plugin=5.3.1-1~" in script
    assert "apt-mark hold" in script


@pytest.mark.parametrize("exit_code", [0, 1])
def test_registration_protects_payload_and_cleans_up(monkeypatch, exit_code):
    events = []
    token = "sensitive-registration-value"

    class _File:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            pass

        def chmod(self, mode):
            events.append(("mode", mode))

        def write(self, data):
            assert events[-1] == ("mode", 0o600)
            assert json.loads(data)["AGENT_TOKEN"] == token
            events.append("write")

        def flush(self):
            events.append("flush")

    class _Sftp:
        def file(self, path, mode):
            assert path.startswith("/tmp/.aegis-register-") and mode == "wx"
            self.path = path
            return _File()

        def remove(self, path):
            assert path == self.path
            events.append("remove")

    sftp = _Sftp()
    monkeypatch.setattr(add_server, "get_sftp", lambda _client: sftp)

    def execute(_client, command, *, timeout):
        assert token not in command and sftp.path in command and timeout == 300
        assert events[-1] == "flush"
        return exit_code, "registered server_id=1", token

    monkeypatch.setattr(add_server, "exec_command", execute)
    if exit_code:
        with pytest.raises(SystemExit, match="sensitive subprocess output omitted") as exc:
            add_server.register_server(object(), {"AGENT_TOKEN": token})
        assert token not in str(exc.value)
    else:
        assert add_server.register_server(object(), {"AGENT_TOKEN": token}) == "registered server_id=1"
    assert events[-1] == "remove"


def test_non_root_commands_use_sudo_without_exposing_password_in_command():
    class _Channel:
        def shutdown_write(self):
            pass

        def recv_exit_status(self):
            return 0

    class _Stream:
        def __init__(self, payload=b""):
            self.payload = payload
            self.written = ""
            self.channel = _Channel()

        def write(self, value):
            self.written += value

        def flush(self):
            pass

        def read(self):
            return self.payload

    class _Client:
        _aegis_username = "ubuntu"
        _aegis_sudo_password = "sudo-secret"

        def exec_command(self, command, timeout):
            self.command = command
            self.stdin = _Stream()
            return self.stdin, _Stream(b"ok"), _Stream()

    client = _Client()
    code, out, err = add_server.exec_command(client, "id", timeout=10)

    assert (code, out, err) == (0, "ok", "")
    assert client.command == "sudo -S -p '' -- sh -c 'id'"
    assert "sudo-secret" not in client.command
    assert client.stdin.written == "sudo-secret\n"
