"""Local-only handoff test for the single public TLS listener."""

import http.client
import os
import signal
import socket
import ssl
import subprocess
import threading
import time
from contextlib import ExitStack
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

SITE = "notes.test.invalid"


def _backend(cert, key, response, stack):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *_):
            pass

        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Length", str(len(response)))
            self.end_headers()
            self.wfile.write(response)

    server = stack.enter_context(ThreadingHTTPServer(("127.0.0.1", 0), Handler))
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(cert, key)
    server.socket = context.wrap_socket(server.socket, server_side=True)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    stack.callback(server.shutdown)
    return server.server_port


def _start_proxy(binary, directory, name, frontend, backend, stack, previous=None, *, master=False):
    control = directory / f"{name}.sock"
    config = directory / f"{name}.cfg"
    config.write_text(f"""
global
    stats socket {control} mode 600 level admin expose-fd listeners

defaults
    mode tcp
    timeout connect 2s
    timeout client 20s
    timeout server 20s

frontend notes
    bind 127.0.0.1:{frontend}
    tcp-request inspect-delay 2s
    tcp-request content accept if {{ req_ssl_hello_type 1 }}
    use_backend selected if {{ req_ssl_sni -i {SITE} }}

backend selected
    server origin 127.0.0.1:{backend}
""")
    subprocess.run([binary, "-c", "-f", str(config)], capture_output=True, timeout=5, check=True)
    args = [binary, *(["-W"] if master else []), "-db", "-f", str(config)]
    if previous:
        old, old_socket = previous
        if old_socket is not None:
            args.extend(("-x", str(old_socket)))
        args.extend(("-sf", str(old.pid)))
    log = stack.enter_context((directory / f"{name}.log").open("w"))
    proc = subprocess.Popen(args, stdout=log, stderr=log)

    def cleanup():
        proc.terminate()
        try:
            proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=2)

    stack.callback(cleanup)
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        if control.exists() and proc.poll() is None:
            return proc, control
        assert proc.poll() is None, "HAProxy exited during test handoff"
        time.sleep(0.05)
    pytest.fail("HAProxy reload did not become ready")


def _tls_connection(port, context):
    conn = http.client.HTTPSConnection(SITE, port, context=context, timeout=2)
    conn._create_connection = lambda _addr, timeout, _source=None: socket.create_connection(
        ("127.0.0.1", port), timeout
    )
    return conn


def _get(conn):
    conn.request("GET", "/")
    response = conn.getresponse()
    assert response.status == 200
    return response.read()


def _connect_matching(port, context, expected):
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        conn = _tls_connection(port, context)
        try:
            if _get(conn) == expected:
                return conn
        except (OSError, http.client.HTTPException):
            pass
        conn.close()
        time.sleep(0.05)
    pytest.fail("new TLS connections did not arrive at the active HAProxy backend")


@pytest.mark.parametrize(("first_reload_has_socket", "master_reload"), [(False, False), (True, False), (False, True)])
def test_tls_frontend_handoff_and_rollback_keep_existing_connections(tmp_path, first_reload_has_socket, master_reload):
    if not (executable := os.getenv("AEGIS_TEST_HAPROXY")):
        pytest.skip("set AEGIS_TEST_HAPROXY to a local HAProxy binary")
    binary = str(Path(executable).resolve(strict=True))
    cert, key = tmp_path / "cert.pem", tmp_path / "key.pem"
    subprocess.run(
        [
            "openssl",
            "req",
            "-x509",
            "-newkey",
            "rsa:2048",
            "-nodes",
            "-days",
            "1",
            "-subj",
            f"/CN={SITE}",
            "-addext",
            f"subjectAltName=DNS:{SITE}",
            "-keyout",
            str(key),
            "-out",
            str(cert),
        ],
        capture_output=True,
        timeout=10,
        check=True,
    )
    context = ssl.create_default_context(cafile=str(cert))
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        front_port = s.getsockname()[1]
    with ExitStack() as stack:
        before_origin = _backend(cert, key, b"original listener", stack)
        after_origin = _backend(cert, key, b"prepared listener", stack)
        old = _start_proxy(binary, tmp_path, "old", front_port, before_origin, stack)
        original = _connect_matching(front_port, context, b"original listener")
        stack.callback(original.close)
        original_socket = original.sock
        previous = old if first_reload_has_socket else (old[0], None)
        new = _start_proxy(
            binary, tmp_path, "new", front_port, after_origin, stack, previous=previous, master=master_reload
        )
        fresh = _connect_matching(front_port, context, b"prepared listener")
        stack.callback(fresh.close)
        new_socket = fresh.sock
        assert _get(original) == b"original listener" and original.sock is original_socket
        assert old[0].poll() is None
        if master_reload:
            config = tmp_path / "new.cfg"
            content = config.read_text()
            target = f"server origin 127.0.0.1:{after_origin}"
            assert content.count(target) == 1
            config.write_text(content.replace(target, f"server origin 127.0.0.1:{before_origin}"))
            new[0].send_signal(signal.SIGUSR2)
        else:
            _start_proxy(binary, tmp_path, "rollback", front_port, before_origin, stack, previous=new)
        restored = _connect_matching(front_port, context, b"original listener")
        stack.callback(restored.close)
        assert _get(original) == b"original listener" and original.sock is original_socket
        assert _get(fresh) == b"prepared listener" and fresh.sock is new_socket
        assert new[0].poll() is None
