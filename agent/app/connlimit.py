"""Per-subscription simultaneous-connection limit.

Xray's StatsService reports each user's currently-online source IPs; we keep the
N most-recently-seen and block the overflow with a RoutingService source-IP
block rule, rebuilt every cycle so IPs that drop below the limit are released.
"""

import asyncio
import ipaddress
import json
import os
import tempfile

from . import hysteria
from .cascade import alias_principal
from .config import settings
from .xray import api_server, config_lock, get_xray_config, normalize_online_name, run_xray_api

# Whether any IPs were blocked in the previous cycle. Used to avoid
# calling sib (which reads stdin and spams errors) when there's nothing to do.
_prev_had_excess: bool = False
_entry_blocks_synced = False

# Per-user simultaneous-IP overrides, keyed by the bot's user id (the same id
# embedded in the Xray email `user_<id>_sub_...`). Value semantics: 0 = unlimited,
# >0 = that many IPs. A missing key falls back to the node default
# (`settings.conn_limit`). Persisted so it survives node/agent restarts.
_OVERRIDES_PATH = "/data/conn_limits.json"
_overrides: dict[int, int] = {}


class StatsQueryError(RuntimeError):
    """The local Xray API did not provide a complete authoritative sample."""


def _load_overrides() -> None:
    global _overrides
    try:
        with open(_OVERRIDES_PATH) as fh:
            raw = json.load(fh)
        _overrides = {int(k): int(v) for k, v in raw.items()}
    except (OSError, ValueError, TypeError):
        _overrides = {}


def _write_overrides(values: dict[int, int]) -> None:
    directory_path = os.path.dirname(_OVERRIDES_PATH) or "."
    os.makedirs(directory_path, mode=0o700, exist_ok=True)
    descriptor, tmp = tempfile.mkstemp(prefix=".conn-limits-", dir=directory_path)
    try:
        with os.fdopen(descriptor, "w") as fh:
            json.dump({str(k): v for k, v in values.items()}, fh)
            fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, _OVERRIDES_PATH)
        directory = os.open(directory_path, os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        try:
            os.remove(tmp)
        except FileNotFoundError:
            pass


def _save_overrides() -> None:
    try:
        _write_overrides(_overrides)
    except OSError as exc:
        print(f"conn-limit: failed to persist overrides: {exc}")


def set_override(user_id: int, limit: int | None) -> None:
    """Set (or, when limit is None, clear) a user's connection-limit override."""
    if limit is None:
        _overrides.pop(user_id, None)
    else:
        _overrides[user_id] = max(0, int(limit))
    _save_overrides()


def replace_overrides(overrides: dict[int, int]) -> None:
    """Atomically replace the complete desired override set.

    Unlike individual legacy pushes, a pull snapshot is authoritative: an
    override absent from it must be removed rather than retained indefinitely.
    Persist before swapping the in-memory map so a failed write cannot be
    acknowledged as applied.
    """
    normalized = {int(user_id): max(0, int(limit)) for user_id, limit in overrides.items()}
    _write_overrides(normalized)
    global _overrides
    _overrides = normalized


def _user_id_from_email(email: str) -> int | None:
    # Emails look like `user_<id>_sub_<sid>` (optionally `_dev_<did>`).
    parts = email.split("_")
    if len(parts) >= 2 and parts[0] == "user" and parts[1].isdigit():
        return int(parts[1])
    return None


def _limit_for(email: str) -> int:
    uid = _user_id_from_email(email)
    if uid is not None and uid in _overrides:
        return _overrides[uid]
    return settings.conn_limit


_load_overrides()


async def online_users() -> list[str]:
    """Emails of users with at least one live session right now."""
    rc, out = await run_xray_api(["statsgetallonlineusers", f"--server={api_server()}"])
    if rc != 0:
        raise StatsQueryError("online user query failed")
    try:
        payload = json.loads(out)
    except json.JSONDecodeError:
        raise StatsQueryError("online user query returned invalid JSON") from None
    if not isinstance(payload, dict) or (payload and "users" not in payload):
        raise StatsQueryError("online user query returned an invalid payload")
    names = payload.get("users", [])
    if not isinstance(names, (list, dict)):
        raise StatsQueryError("online user query returned an invalid users shape")
    emails: list[str] = []
    for name in names:
        if isinstance(name, dict):
            name = name.get("email") or name.get("user") or name.get("name")
        if not isinstance(name, str):
            raise StatsQueryError("online user query returned an invalid identity")
        email = normalize_online_name(name)
        if email:
            emails.append(email)
    return emails


async def online_ips(email: str) -> dict[str, int]:
    """{source_ip: last_seen_unix} for a user's live sessions."""
    rc, out = await run_xray_api(["statsonlineiplist", f"--server={api_server()}", "-email", email])
    if rc != 0:
        raise StatsQueryError("online IP query failed")
    try:
        payload = json.loads(out)
    except json.JSONDecodeError:
        raise StatsQueryError("online IP query returned invalid JSON") from None
    if not isinstance(payload, dict) or ("ips" not in payload and "name" not in payload):
        raise StatsQueryError("online IP query returned an invalid payload")
    ips = payload.get("ips", {})
    if not isinstance(ips, dict):
        raise StatsQueryError("online IP query returned an invalid ips shape")
    try:
        return {str(ip): int(last_seen) for ip, last_seen in ips.items()}
    except (TypeError, ValueError):
        raise StatsQueryError("online IP query returned invalid timestamps") from None


def _decode_proc_address(value: str) -> str | None:
    """Decode the hex `ADDR:PORT` address column of /proc/net/tcp{,6}."""
    address_hex = value.split(":", 1)[0]
    try:
        raw = bytes.fromhex(address_hex)
    except ValueError:
        return None
    # The kernel prints each 32-bit word in host (little-endian) byte order.
    words = b"".join(raw[i : i + 4][::-1] for i in range(0, len(raw), 4))
    try:
        address = ipaddress.ip_address(words)
    except ValueError:
        return None
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped is not None:
        address = address.ipv4_mapped
    return str(address)


def cdn_peer_ips(port: int | None = None, proc_root: str = "/proc/net") -> set[str]:
    """Source addresses of live connections to the CDN origin inbound.

    Everything that reaches that port is a CDN edge proxying many users at
    once. Xray reports the edge as the user's source IP, so left alone the
    limiter would count one edge against every user behind it and, worse, its
    source-IP block rule would cut the edge off for all of them. Reading the
    socket table keeps this a local, dependency-free fact.
    """
    port = settings.xray_cdn_port if port is None else port
    if not port:
        return set()
    peers: set[str] = set()
    for name in ("tcp", "tcp6"):
        try:
            with open(os.path.join(proc_root, name)) as fh:
                lines = fh.readlines()[1:]
        except OSError:
            continue
        for line in lines:
            fields = line.split()
            # sl local_address rem_address st ...; st 01 = ESTABLISHED
            if len(fields) < 4 or fields[3] != "01":
                continue
            try:
                local_port = int(fields[1].rsplit(":", 1)[1], 16)
            except (IndexError, ValueError):
                continue
            if local_port != port:
                continue
            peer = _decode_proc_address(fields[2])
            if peer:
                peers.add(peer)
    return peers


def _normalize_ip(value: str) -> str:
    try:
        address = ipaddress.ip_address(value)
    except ValueError:
        return value
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped is not None:
        address = address.ipv4_mapped
    return str(address)


def _is_shared_source(ip: str, edges: set[str]) -> bool:
    normalized = _normalize_ip(ip)
    if normalized in edges:
        return True
    try:
        return ipaddress.ip_address(normalized).is_loopback
    except ValueError:
        return False


async def _apply_entry_blocks(excess: list[str]) -> None:
    # `sib` appends a rule, unreachable behind the entry's catch-all routes.
    # Replace only the live router from the authoritative file, with the
    # transient block first and restricted to subscriber inbounds.
    async with config_lock:
        if not excess:
            # Startup and a cleared limit must not replace the whole router:
            # live-added routes may coexist with the persisted configuration.
            code, payload = await run_xray_api(["lsrules", f"--server={api_server()}"])
            try:
                rules = json.loads(payload)["rules"] if code == 0 else None
                if not isinstance(rules, list):
                    raise ValueError
                active = any(rule.get("ruleTag") == "conn-limit" for rule in rules)
            except (ValueError, KeyError, AttributeError, TypeError):
                raise StatsQueryError("could not enumerate live cascade limit rules") from None
            if active:
                code, _ = await run_xray_api(["rmrules", f"--server={api_server()}", "conn-limit"])
                if code != 0:
                    raise StatsQueryError("could not clear live cascade limit rule")
            return
        config = await get_xray_config()
        routing = config["routing"]
        rules = [rule for rule in routing["rules"] if rule.get("ruleTag") != "conn-limit"]
        source = sorted({str(ipaddress.ip_address(ip)) for ip in excess})
        rules.insert(0, {"type": "field", "ruleTag": "conn-limit", "outboundTag": "block",
                         "inboundTag": list(settings.cascade_limit_tags), "source": source})
        fd, path = tempfile.mkstemp(prefix=".entry-conn-limit-", suffix=".json")
        try:
            with os.fdopen(fd, "w") as f:
                json.dump({"routing": {**routing, "rules": rules}}, f)
            code, _ = await run_xray_api(["adrules", f"--server={api_server()}", path])
            if code != 0:
                raise StatsQueryError("cascade entry limit rule update failed")
        finally:
            os.unlink(path)


async def enforce_conn_limit_once() -> int:
    """Block source IPs that exceed the per-subscription limit, across BOTH
    xray (VLESS) and Hysteria2.

    The limit is enforced over the COMBINED simultaneous sessions of a user:
    xray contributes its distinct online source IPs, Hy2 contributes its live
    session COUNT (Hy2's trafficStats exposes a per-user count, not source IPs).
    For each user whose xray-IPs + Hy2-sessions exceed the limit we:

      * cap xray to ``max(0, limit - hy2_count)`` newest source IPs and block the
        overflow (the block list is rebuilt every cycle with ``sib -reset``, so
        an IP that stops being excess is auto-unblocked next cycle), and
      * kick the user's Hy2 sessions when Hy2 is contributing to the overage —
        Hy2's kick is all-or-nothing per user, so legitimate clients reconnect
        and re-auth, converging back under the limit (xray now leaves room).

    Returns the count of blocked xray IPs.
    """
    global _entry_blocks_synced, _prev_had_excess
    # Hy2 live-session counts for this cycle (empty when Hy2 is disabled, so on a
    # node without Hysteria2 this is byte-identical to the xray-only behavior).
    hy2_counts = await hysteria.online_counts()
    # Consider every user seen on either protocol (a Hy2-only user with no xray
    # session still counts toward — and can exceed — the limit).
    live_emails = set(await online_users()) | set(hy2_counts)
    emails = {alias_principal(email) for email in live_emails}
    limits = {email: _limit_for(email) for email in emails}
    limited_emails = [email for email in live_emails if limits[alias_principal(email)] > 0]
    semaphore = asyncio.Semaphore(max(1, settings.conn_limit_ip_concurrency))

    async def query_ips(email: str) -> tuple[str, dict[str, int]]:
        async with semaphore:
            return email, await online_ips(email)

    try:
        async with asyncio.timeout(max(1.0, settings.conn_limit_stats_timeout)):
            ip_results = await asyncio.gather(*(query_ips(email) for email in limited_emails))
    except TimeoutError:
        raise StatsQueryError("online IP queries exceeded the cycle deadline") from None
    # CDN edges are shared by everyone behind them: never count or block them.
    # Behind the REALITY SNI split every CDN user arrives from loopback, and a
    # block on loopback would cut the whole CDN path, so loopback never counts.
    edges = cdn_peer_ips()
    ips_by_email: dict[str, dict[str, int]] = {}
    for email, ips in ip_results:
        combined_ips = ips_by_email.setdefault(alias_principal(email), {})
        for ip, seen in ips.items():
            if not _is_shared_source(ip, edges):
                normalized = _normalize_ip(ip)
                combined_ips[normalized] = max(seen, combined_ips.get(normalized, 0))

    excess: list[str] = []
    hy2_kick: list[str] = []
    for email in emails:
        limit = limits[email]  # per-user override, else node default
        if limit <= 0:  # 0 = unlimited (default disabled or per-user "no limit")
            continue
        hy2_count = hy2_counts.get(email, 0)
        ips = ips_by_email[email]
        combined = len(ips) + hy2_count
        if combined <= limit:
            continue
        # Cap xray to whatever the limit leaves after Hy2's slots; block the rest.
        xray_keep = max(0, limit - hy2_count)
        if len(ips) > xray_keep:
            ordered = sorted(ips.items(), key=lambda kv: kv[1], reverse=True)
            excess.extend(ip for ip, _ in ordered[xray_keep:])
        # Hy2 is part of the overage and can't be trimmed per-IP: kick it so the
        # user falls back under the combined limit on reconnect.
        if hy2_count > 0:
            hy2_kick.append(email)

    # Drop the over-limit Hy2 sessions. refresh_from_config already keeps the
    # valid Hy2 user set in sync with the live xray clients, so a kicked user who
    # is still authorized may reconnect — but only up to the limit, since the
    # next cycle re-evaluates the combined count.
    if hy2_kick:
        await hysteria.kick(hy2_kick)

    if settings.cascade_limit_tags:
        if excess or _prev_had_excess or not _entry_blocks_synced:
            await _apply_entry_blocks(excess)
            _entry_blocks_synced = True
        _prev_had_excess = bool(excess)
        return len(excess)

    # Skip sib entirely when nothing was blocked and nothing needs clearing —
    # calling sib with no IPs causes xray to read from stdin and log errors.
    if not excess and not _prev_had_excess:
        return 0

    # rebuild the conn-limit block rule with the full current overflow set
    args = ["sib", f"--server={api_server()}", "-outbound=block", "-ruletag=conn-limit", "-reset", *excess]
    rc, out = await run_xray_api(args)
    if rc != 0:
        print(f"sib failed: {out.strip()}")
    elif excess:
        print(f"conn-limit: blocked {len(excess)} excess IP(s)")

    _prev_had_excess = bool(excess)
    return len(excess)


async def conn_limit_loop() -> None:
    interval = max(15, settings.conn_limit_interval)
    while True:
        try:
            await enforce_conn_limit_once()
        except Exception as exc:
            print(f"conn-limit loop error: {exc}")
        await asyncio.sleep(interval)
