"""Opt-in entry-local path selector for ONE fixed XHTTP/REALITY exit.

Probes are ordinary HTTPS requests to an operator-owned static file. The TCP
forwarder never terminates subscriber TLS or sends a PROXY header. No traffic
logging. See docs/fixed-exit-paths.md for enrollment and rollback.
"""

import argparse
import asyncio
import hashlib
import ipaddress
import json
import logging
import re
import ssl
import statistics
import time
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path

INTERVAL, DEADLINE, MAX_AGE, FAIL_THRESHOLD = 15, 6, 90, 3
LOG = logging.getLogger("fixed_exit_paths")


@dataclass(frozen=True)
class PathSpec:
    name: str
    ip: str
    port: int


@dataclass(frozen=True)
class Config:
    route_id: int
    hostname: str
    body_sha256: str
    paths: tuple[PathSpec, ...]

    @property
    def port(self):
        return 38000 + self.route_id


def ipv4(value):
    addr = ipaddress.IPv4Address(value)
    if not isinstance(value, str) or not addr.is_global or addr.is_multicast:
        raise ValueError("expected pinned global unicast IPv4")
    return str(addr)


def parse(raw):
    d = json.loads(raw)
    if set(d) != {"route_id", "hostname", "body_sha256", "exit_ipv4", "transits"}:
        raise ValueError("unknown or missing config field")
    rid, name, digest = d["route_id"], d["hostname"], d["body_sha256"]
    if type(rid) is not int or not 1 <= rid <= 999:
        raise ValueError("expected route_id 1..999")
    if (
        not re.fullmatch(
            r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}", name
        )
        or len(name) > 253
    ):
        raise ValueError("invalid exit hostname")
    if not re.fullmatch("[0-9a-f]{64}", digest):
        raise ValueError("invalid static body digest")
    paths = [PathSpec("direct", ipv4(d["exit_ipv4"]), 443)]
    if not isinstance(d["transits"], list) or not 1 <= len(d["transits"]) <= 8:
        raise ValueError("expected 1..8 explicitly enrolled transits")
    for row in d["transits"]:
        if set(row) != {"name", "ipv4", "port"} or not re.fullmatch(
            "[a-z][a-z0-9-]{0,31}", row["name"]
        ):
            raise ValueError("invalid transit")
        if type(row["port"]) is not int or not 1024 <= row["port"] <= 65535:
            raise ValueError("expected dedicated transit port")
        paths.append(PathSpec(row["name"], ipv4(row["ipv4"]), row["port"]))
    if len({p.ip for p in paths}) != len(paths) or len({p.name for p in paths}) != len(
        paths
    ):
        raise ValueError("duplicate path")
    return Config(rid, name, digest, tuple(paths))


@dataclass
class State:
    samples: deque = field(default_factory=lambda: deque(maxlen=5))
    last: float = float("-inf")
    epoch: int = 0
    failures: int = 0

    def failed(self):
        self.samples.clear()
        self.failures = 0
        self.epoch += 1

    def probe_failed(self):
        self.failures += 1
        if self.failures >= FAIL_THRESHOLD or len(self.samples) < 2:
            self.failed()

    def ok(self, rtt, now):
        if now - self.last > MAX_AGE:
            self.samples.clear()
        self.failures = 0
        self.samples.append(rtt)
        self.last = now


def ranked(paths, states, now):
    # Subtracting the same direct baseline from every score cannot change
    # their order; no invented direct RTT when the direct path is down.
    healthy = [
        p
        for p in paths
        if len(states[p].samples) >= 2 and now - states[p].last <= MAX_AGE
    ]
    return sorted(
        healthy,
        key=lambda p: (
            p.name != "direct",
            statistics.median(states[p].samples),
            p.name,
        ),
    )


async def measure(cfg, path, tls):
    w = None
    try:
        async with asyncio.timeout(DEADLINE):
            r, w = await asyncio.open_connection(
                path.ip, path.port, ssl=tls, server_hostname=cfg.hostname, limit=16384
            )
            # Measure request/response time AFTER TLS establishment so that
            # handshake CPU and the number of TCP/TLS round trips aren't RTT.
            start = time.monotonic()
            w.write(
                f"GET /robots.txt HTTP/1.1\r\nHost: {cfg.hostname}\r\nAccept-Encoding: identity\r\nConnection: close\r\n\r\n".encode()
            )
            await w.drain()
            lines = (await r.readuntil(b"\r\n\r\n")).split(b"\r\n")
            if lines[0].split()[1:2] != [b"200"]:
                raise ValueError("probe HTTP status")
            lengths = [
                v.split(b":", 1)[1].strip()
                for v in lines
                if v.lower().startswith(b"content-length:")
            ]
            if (
                len(lengths) != 1
                or not lengths[0].isdigit()
                or not 0 < int(lengths[0]) <= 8192
            ):
                raise ValueError("probe body length")
            body = await r.readexactly(int(lengths[0]))
            if hashlib.sha256(body).hexdigest() != cfg.body_sha256:
                raise ValueError("probe body mismatch")
            return time.monotonic() - start
    finally:
        if w is not None:
            w.close()


async def pump(reader, writer, idle):
    while data := await reader.read(65536):
        idle.reschedule(asyncio.get_running_loop().time() + 600)
        writer.write(data)
        await writer.drain()
    writer.write_eof()
    await writer.drain()


class Selector:
    def __init__(self, cfg):
        self.cfg = cfg
        self.states = {p: State() for p in cfg.paths}
        self.tls = ssl.create_default_context()
        self.active = 0

    async def sample(self, path):
        state = self.states[path]
        epoch = state.epoch
        try:
            rtt = await measure(self.cfg, path, self.tls)
        except (OSError, ValueError, EOFError, asyncio.LimitOverrunError):
            state.probe_failed()
        else:
            if state.epoch == epoch:
                state.ok(rtt, time.monotonic())

    async def probe_only(self):
        """Enrollment diagnostic; never opens a listener or reads production traffic."""
        for _ in range(3):
            await asyncio.gather(*(self.sample(p) for p in self.cfg.paths))
        choices = ranked(self.cfg.paths, self.states, time.monotonic())
        scores = {
            p.name: round(1000 * statistics.median(self.states[p].samples), 2)
            for p in choices
        }
        print(
            json.dumps(
                {
                    "route": self.cfg.route_id,
                    "selected": choices[0].name if choices else None,
                    "rtt_ms": scores,
                    "missing": [p.name for p in self.cfg.paths if p not in choices],
                    "delta_ms": {
                        k: round(ms - scores["direct"], 2) for k, ms in scores.items()
                    }
                    if "direct" in scores
                    else None,
                }
            )
        )
        return bool(choices)

    async def monitor(self):
        previous = None
        while True:
            await asyncio.gather(*(self.sample(p) for p in self.cfg.paths))
            choices = ranked(self.cfg.paths, self.states, time.monotonic())
            selected = choices[0].name if choices else "unavailable"
            if selected != previous:
                LOG.info("route=%d path=%s", self.cfg.route_id, selected)
                previous = selected
            await asyncio.sleep(INTERVAL)

    async def forward(self, client, downstream):
        if self.active >= 512:
            downstream.close()
            return
        self.active += 1
        upstream = None
        try:
            for path in ranked(self.cfg.paths, self.states, time.monotonic()):
                if path not in ranked(self.cfg.paths, self.states, time.monotonic()):
                    continue
                try:
                    async with asyncio.timeout(DEADLINE):
                        peer, upstream = await asyncio.open_connection(
                            path.ip, path.port
                        )
                except OSError:
                    self.states[path].failed()
                    continue
                # Retry only BEFORE forwarding any client bytes. Do not move
                # or replay a partly established XHTTP stream on another path.
                async with asyncio.timeout(600) as idle, asyncio.TaskGroup() as tg:
                    tg.create_task(pump(client, upstream, idle))
                    tg.create_task(pump(peer, downstream, idle))
                break
        except* OSError:
            pass
        finally:
            downstream.close()
            if upstream is not None:
                upstream.close()
            self.active -= 1

    async def run(self):
        # Cold start with no usable paths. Expired measurements never permit
        # traffic. A probe-loop programming error terminates the whole service.
        async with await asyncio.start_server(
            self.forward, "127.0.0.1", self.cfg.port
        ) as server:
            async with asyncio.TaskGroup() as tasks:
                tasks.create_task(self.monitor())
                tasks.create_task(server.serve_forever())


def transit_config(cfg, label, entry_ip):
    (path,) = [p for p in cfg.paths if p.name == label and p.name != "direct"]
    # Dedicated HAProxy instance; fixed destination, never route by user input.
    return f"""global
    maxconn 512
defaults
    mode tcp
    timeout connect 3s
    timeout client 10m
    timeout server 10m
frontend cascade_transit
    bind {path.ip}:{path.port}
    tcp-request connection reject unless {{ src {ipv4(entry_ip)} }}
    tcp-request inspect-delay 3s
    tcp-request content accept if {{ req.ssl_hello_type 1 }} {{ req.ssl_sni -i {cfg.hostname} }}
    tcp-request content reject if {{ req.ssl_hello_type 1 }}
    tcp-request content reject if WAIT_END
    default_backend fixed_exit
backend fixed_exit
    server exit {cfg.paths[0].ip}:443
"""


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("config", type=Path)
    ap.add_argument(
        "--sha256",
        required=True,
        help="operator-approved digest of the entire manifest",
    )
    mode = ap.add_mutually_exclusive_group()
    mode.add_argument("--transit-config", metavar="NAME")
    mode.add_argument(
        "--probe-only",
        action="store_true",
        help="report native HTTPS path scores; no listening port",
    )
    ap.add_argument("--entry-ip", help="required in transit-config mode")
    ap.add_argument(
        "--route-id", type=int, help="assert manifest belongs to this systemd instance"
    )
    args = ap.parse_args()
    raw = args.config.read_bytes()
    if hashlib.sha256(raw).hexdigest() != args.sha256:
        ap.error("manifest digest mismatch")
    cfg = parse(raw)
    if args.route_id is not None and args.route_id != cfg.route_id:
        ap.error("manifest belongs to another route")
    if args.transit_config:
        if not args.entry_ip:
            ap.error("--entry-ip is required to generate a transit configuration")
        print(transit_config(cfg, args.transit_config, args.entry_ip), end="")
    elif args.probe_only:
        raise SystemExit(0 if asyncio.run(Selector(cfg).probe_only()) else 1)
    else:
        logging.basicConfig(level=logging.INFO)
        asyncio.run(Selector(cfg).run())


if __name__ == "__main__":
    main()
