import asyncio
import hashlib
import json
import ssl
import subprocess
from contextlib import AsyncExitStack
from dataclasses import replace

import pytest

from deploy.vps.fixed_exit_paths import (
    FAIL_THRESHOLD,
    MAX_AGE,
    Config,
    PathSpec,
    Selector,
    State,
    measure,
    parse,
    ranked,
    transit_config,
)


def manifest():
    return dict(
        route_id=10,
        hostname="de.notes.example.org",
        exit_ipv4="8.8.8.8",
        body_sha256="a" * 64,
        transits=[dict(name="one", ipv4="1.1.1.1", port=24444)],
    )


def test_manifest_and_acl():
    cfg = parse(json.dumps(manifest()))
    assert cfg.port == 38010
    hap = transit_config(cfg, "one", "9.9.9.9")
    assert "src 9.9.9.9" in hap and "req.ssl_sni -i de.notes.example.org" in hap
    assert (
        "reject if WAIT_END" in hap
        and "server exit 8.8.8.8:443" in hap
        and "send-proxy" not in hap
    )
    for patch in (
        {"route_id": True},
        {"exit_ipv4": "127.0.0.1"},
        {"hostname": "hi\nthere"},
        {"transits": []},
        {"transits": [dict(name="direct", ipv4="1.1.1.1", port=24444)]},
    ):
        with pytest.raises(ValueError):
            parse(json.dumps({**manifest(), **patch}))


def test_rank_loss_recovery_and_expiry():
    paths = [PathSpec(n, "", 0) for n in ("direct", "slow", "fast")]
    states = {p: State() for p in paths}
    for p, samples in zip(paths, [(50, 51), (65, 55), (27, 120, 29)]):
        for x in samples:
            states[p].ok(x, 10)
    assert ranked(paths, states, 11) == paths[:1] + paths[:0:-1]
    states[paths[0]].failed()
    assert ranked(paths, states, 12) == paths[:0:-1]
    states[paths[0]].ok(50, 13)
    assert ranked(paths, states, 13)[0] == paths[2]
    states[paths[0]].ok(50, 14)
    assert ranked(paths, states, 14)[0] == paths[0]
    # Transient probe failures do not immediately drop a healthy path until FAIL_THRESHOLD.
    for _ in range(FAIL_THRESHOLD - 1):
        states[paths[0]].probe_failed()
        assert ranked(paths, states, 14)[0] == paths[0]
    states[paths[0]].probe_failed()
    assert ranked(paths, states, 14)[0] == paths[2]
    expired = 14 + MAX_AGE + 1
    assert ranked(paths, states, expired) == []
    states[paths[2]].ok(1, expired + 1)
    assert ranked(paths, states, expired + 1) == []


def test_loopback_tls_direct_failure_best_transit_recovery_and_blackhole(tmp_path):
    # No live VPN tunnel. Real async TCP relays and a private TLS HTTP server
    # on loopback, no dependency on public DNS, ICMP, traffic or external CAs.
    key, cert = tmp_path / "key.pem", tmp_path / "cert.pem"
    host = "exit.test"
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
            f"/CN={host}",
            "-addext",
            f"subjectAltName=DNS:{host}",
            "-keyout",
            str(key),
            "-out",
            str(cert),
        ],
        check=True,
        capture_output=True,
    )

    async def scenario():
        tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        tls.load_cert_chain(cert, key)
        client = ssl.create_default_context(cafile=str(cert))
        body = b"fixed exit marker"

        async def reply(r, w):
            try:
                await r.readuntil(b"\r\n\r\n")
                w.write(b"HTTP/1.1 200 OK\r\nContent-Length: 17\r\n\r\n" + body)
                await w.drain()
            finally:
                w.close()

        async with AsyncExitStack() as stack:

            async def serve(fn, port=0, **kw):
                return await stack.enter_async_context(
                    await asyncio.start_server(fn, "127.0.0.1", port, **kw)
                )

            def port(s):
                return s.sockets[0].getsockname()[1]

            fixed = port(await serve(reply, ssl=tls))
            hits = {}

            def via(name, lag=0):
                async def handler(r, w):
                    hits[name] = hits.get(name, 0) + 1
                    rr, ww = await asyncio.open_connection("127.0.0.1", fixed)

                    async def copy(a, b, lag):
                        while x := await a.read(16384):
                            if lag:
                                await asyncio.sleep(lag)
                            b.write(x)
                            await b.drain()
                        b.write_eof()

                    try:
                        await asyncio.gather(copy(r, ww, 0), copy(rr, w, lag))
                    finally:
                        ww.close()
                        w.close()

                return handler

            direct = await serve(via("direct"))
            dp = port(direct)
            direct.close()
            await direct.wait_closed()
            paths = tuple(
                PathSpec(n, "127.0.0.1", p)
                for n, p in [
                    ("direct", dp),
                    ("slow", port(await serve(via("slow", 0.04)))),
                    ("fast", port(await serve(via("fast")))),
                ]
            )
            cfg = Config(10, host, hashlib.sha256(body).hexdigest(), paths)
            sel = Selector(cfg)
            sel.tls = client
            front = PathSpec("front", "127.0.0.1", port(await serve(sel.forward)))

            async def sample():
                await asyncio.gather(*(sel.sample(p) for p in paths))

            async def used(name):
                old = hits.copy()
                await measure(cfg, front, client)
                assert hits == {**old, name: old.get(name, 0) + 1}

            await sample()
            await sample()
            await used("fast")
            with pytest.raises(ValueError):
                await measure(replace(cfg, body_sha256="0" * 64), front, client)
            with pytest.raises(ssl.SSLCertVerificationError):
                await measure(replace(cfg, hostname="wrong.test"), front, client)
            direct = await serve(via("direct"), dp)
            await sample()
            await sample()
            await used("direct")
            old_r, old_w = await asyncio.open_connection(
                front.ip, front.port, ssl=client, server_hostname=host
            )
            # Cached "healthy" direct socket just died; same *new* connection
            # retries the fastest valid transit before any bytes are forwarded.
            direct.close()  # stop accepts; wait_closed also waits for the existing stream
            await used("fast")
            for state in sel.states.values():
                state.failed()
            before = hits.copy()
            r, w = await asyncio.open_connection(front.ip, front.port)
            assert await asyncio.wait_for(r.read(1), 1) == b""
            w.close()
            assert hits == before
            # A connection established before the path switch survives even
            # when every path is disqualified for new connections.
            old_w.write(b"GET /robots.txt HTTP/1.1\r\nHost: exit.test\r\n\r\n")
            await old_w.drain()
            async with asyncio.timeout(2):
                await old_r.readuntil(b"\r\n\r\n")
                assert await old_r.readexactly(len(body)) == body
            old_w.close()
            async with asyncio.timeout(3):
                await direct.wait_closed()
            assert hits == before

    asyncio.run(scenario())
