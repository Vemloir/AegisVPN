"""Measure an unchanged reconcile with synthetic credentials and no live I/O.

From the repo root:
    AGENT_TOKEN=benchmark SHORT_ID=benchmark PUBLIC_KEY=benchmark HOST_IP=127.0.0.1 \
        PYTHONPATH=agent agent/.venv/bin/python agent/benchmarks/reconcile_idle.py
"""

import argparse
import asyncio
import json
import statistics
import time
import tracemalloc
from unittest.mock import patch

from app import reconcile
from app.control_models import AppliedState, DesiredSnapshot
from app.xray import build_client_record


def make_case(count):
    policy = {"mode": "dns", "resolver": "https://resolver.example.com/dns-query"}
    clients = [
        {"kind": "client", "uuid": f"synthetic-{n}", "email": f"user_{n}_sub_{n}", "expire_ms": None}
        for n in range(1, count + 1)
    ]
    snapshot = DesiredSnapshot(
        generation=1,
        digest="a" * 64,
        items=[*clients, {"kind": "gemini_policy", "policy": policy}],
    )
    config = {
        "outbounds": [{"tag": "direct", "protocol": "freedom"}, {"tag": "block", "protocol": "blackhole"}],
        "routing": {"rules": [{"type": "field", "ip": ["geoip:private"], "outboundTag": "block"}]},
        "inbounds": [],
    }
    for tag, transport in (("vless-in", "xhttp"), ("vless-in-tcp", "tcp"), ("vless-in-cdn", "xhttp")):
        inbound = {
            "tag": tag,
            "protocol": "vless",
            "streamSettings": {"network": transport},
            "sniffing": {"enabled": True, "destOverride": ["tls", "http", "quic"]},
        }
        inbound["settings"] = {"clients": [build_client_record(x["uuid"], x["email"], inbound) for x in clients]}
        config["inbounds"].append(inbound)
    reconcile.gemini_policy.apply_policy(config, policy)
    return policy, snapshot, json.dumps(config), snapshot.model_dump_json()


async def benchmark(count, iterations):
    policy, snapshot, config_json, state_json = make_case(count)

    async def load_config():
        return json.loads(config_json)

    def load_state():
        return AppliedState.model_validate_json(state_json)

    async def run_once():
        result = await reconcile.reconcile_snapshot(snapshot, observe=True)
        assert result.success and not result.changed and not result.added and not result.removed

    with (
        patch.object(reconcile, "get_xray_config", load_config),
        patch.object(reconcile, "load_applied_state", load_state),
        patch.object(reconcile, "load_pending_revocations", set),
        patch.object(reconcile.gemini_policy, "load_policy", lambda: policy),
        patch.object(reconcile.gemini_admin_proxy, "load_selection", lambda: ([], None)),
        patch.object(reconcile.connlimit, "_overrides", {}),
    ):
        await run_once()
        rounds = []
        for _ in range(5):
            start = time.process_time_ns()
            for _ in range(iterations):
                await run_once()
            rounds.append((time.process_time_ns() - start) / iterations / 1_000_000)
        tracemalloc.start()
        try:
            await run_once()
            _, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
    print(f"{count:5d} identities, 3 inbounds: {statistics.median(rounds):.2f} ms CPU, {peak / 1024:.1f} KiB peak Python allocations")


async def main(args):
    for count in args.clients:
        await benchmark(count, args.iterations)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--clients", type=int, nargs="+", default=[300, 2000])
    parser.add_argument("--iterations", type=int, default=80)
    asyncio.run(main(parser.parse_args()))
