"""Create an isolated HTTPS origin and, optionally, a new DNS-only A record."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
import stat
import subprocess
import tempfile
import time
from dataclasses import dataclass, field
from ipaddress import IPv4Address
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

from . import add_server

HERE = Path(__file__).resolve().parent
PAGES = ("index.html", "https.html", "sha256.html", "journal.html", "style.css")
PUBLIC_PATHS = ("/", "/https.html", "/sha256.html", "/journal.html")


class SiteOnboardingError(RuntimeError):
    pass


@dataclass(frozen=True)
class Cloudflare:
    zone_id: str
    zone_name: str
    token: str = field(repr=False)

    def request(self, method: str, *, query: dict | None = None, payload: dict | None = None) -> dict:
        url = f"https://api.cloudflare.com/client/v4/zones/{self.zone_id}/dns_records"
        if query:
            url += "?" + urlencode(query)
        response = read_json(
            Request(
                url,
                method=method,
                data=json.dumps(payload).encode() if payload else None,
                headers={
                    "Authorization": f"Bearer {self.token}",
                    "Accept": "application/json",
                    "Content-Type": "application/json",
                },
            ),
            stage="Cloudflare API",
        )
        if response.get("success") is not True:
            raise SiteOnboardingError("Cloudflare rejected the DNS request; response details omitted")
        return response

    def records(self, name: str) -> list[dict]:
        response = self.request("GET", query={"name": name, "per_page": 100})
        rows = response.get("result")
        if not isinstance(rows, list) or (response.get("result_info") or {}).get("total_pages", 1) > 1:
            raise SiteOnboardingError("Cloudflare exact-name lookup returned an ambiguous result")
        if any(not isinstance(row, dict) or row.get("name") != name for row in rows):
            raise SiteOnboardingError("Cloudflare returned records for an unexpected name")
        return rows


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *_args, **_kwargs):
        return None


def read_json(request: Request, *, stage: str) -> dict:
    # Don't forward a bearer token to another origin or an ambient proxy.
    opener = build_opener(ProxyHandler({}), NoRedirect())
    try:
        with opener.open(request, timeout=7) as response:
            payload = response.read(128 * 1024 + 1)
        if len(payload) > 128 * 1024:
            raise SiteOnboardingError(f"{stage} returned an oversized response")
        parsed = json.loads(payload)
    except HTTPError as exc:
        raise SiteOnboardingError(f"{stage} failed (HTTP {exc.code}); details omitted") from None
    except (URLError, TimeoutError, OSError, ValueError):
        raise SiteOnboardingError(f"{stage} failed; details omitted") from None
    if not isinstance(parsed, dict):
        raise SiteOnboardingError(f"{stage} returned an invalid response")
    return parsed


def load_cloudflare(path: Path) -> Cloudflare:
    path = path.expanduser()
    resolved = path.resolve()
    if resolved.is_relative_to(add_server.ROOT):
        relative = resolved.relative_to(add_server.ROOT)
        ignored = subprocess.run(
            ["git", "check-ignore", "-q", "--", str(relative)],
            cwd=add_server.ROOT,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        if ignored.returncode:
            raise SiteOnboardingError("a credentials file inside the project must be ignored and untracked by Git")
    settings = {"CLOUDFLARE_ZONE_ID", "CLOUDFLARE_ZONE_NAME", "CLOUDFLARE_API_TOKEN"}
    values: dict[str, str] = {}
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, encoding="utf-8") as handle:
            info = os.fstat(handle.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o600:
                raise SiteOnboardingError(
                    "Cloudflare credentials must be an operator-owned regular file with mode 0600"
                )
            data = handle.read(32 * 1024 + 1)
    except (OSError, UnicodeError):
        raise SiteOnboardingError("could not read the protected Cloudflare credentials file") from None
    if len(data) > 32 * 1024:
        raise SiteOnboardingError("Cloudflare credentials file is too large")
    for line in data.splitlines():
        key, sep, value = line.partition("=")
        key = key.strip()
        if not sep or key not in settings:
            continue
        if key in values:
            raise SiteOnboardingError(f"duplicate {key} in Cloudflare credentials file")
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        values[key] = value
    if settings != values.keys():
        raise SiteOnboardingError(
            "Cloudflare credentials require CLOUDFLARE_API_TOKEN, CLOUDFLARE_ZONE_ID and CLOUDFLARE_ZONE_NAME"
        )
    id_, name, token = (values[k] for k in ("CLOUDFLARE_ZONE_ID", "CLOUDFLARE_ZONE_NAME", "CLOUDFLARE_API_TOKEN"))
    if not re.fullmatch(r"[a-fA-F0-9]{32}", id_) or not re.fullmatch(r"[A-Za-z0-9_-]{16,256}", token):
        raise SiteOnboardingError("invalid Cloudflare zone ID or token format")
    if (
        not re.fullmatch(r"[a-z0-9.-]{3,253}", name)
        or "." not in name
        or ".." in name
        or name.startswith(".")
        or name.endswith(".")
    ):
        raise SiteOnboardingError("invalid Cloudflare zone name")
    return Cloudflare(id_, name, token)


def check_zone(client: Cloudflare, name: str) -> None:
    if not name.endswith("." + client.zone_name):
        raise SiteOnboardingError("only a new subdomain of the configured zone is supported; never the zone apex")


def classify_records(rows: list[dict], ip: str) -> str:
    addresses = [r for r in rows if r.get("type") in {"A", "AAAA", "CNAME", "HTTPS", "SVCB", "NS"}]
    if not addresses:
        return "create"
    if (
        len(addresses) == 1
        and addresses[0].get("type") == "A"
        and addresses[0].get("content") == ip
        and addresses[0].get("proxied") is False
    ):
        return "keep"
    raise SiteOnboardingError("conflicting DNS records present; no DNS record was overwritten")


def public_ips(name: str) -> list[set[str]]:
    answer = []
    for server in ("https://dns.google/resolve", "https://cloudflare-dns.com/dns-query"):
        addresses: set[str] = set()
        for type_ in ("A", "AAAA"):
            q = read_json(
                Request(
                    f"{server}?{urlencode({'name': name, 'type': type_})}", headers={"Accept": "application/dns-json"}
                ),
                stage="public DNS",
            )
            if q.get("Status") not in {0, 3}:
                raise SiteOnboardingError("public DNS did not return a usable answer")
            for row in q.get("Answer", []):
                if row.get("type") == 5:
                    raise SiteOnboardingError("public DNS has a CNAME; use a new DNS-only A record instead")
                if row.get("type") in {1, 28}:
                    addresses.add(row["data"])
        answer.append(addresses)
    return answer


def plan_dns(name: str, ip: str, client: Cloudflare | None) -> str:
    if client:
        check_zone(client, name)
        action = classify_records(client.records(name), ip)
    else:
        action = "keep"
    results = public_ips(name)
    if not results:
        raise SiteOnboardingError("public DNS checks returned no result")
    if any(addresses - {ip} for addresses in results):
        raise SiteOnboardingError("public DNS points elsewhere; no DNS record was overwritten")
    if not client and any(addresses != {ip} for addresses in results):
        raise SiteOnboardingError("publish the DNS-only A record first or supply a private Cloudflare credentials file")
    # Avoid shadowing a wildcard or dual DNS deployment with an exact record.
    if action == "create" and any(results):
        raise SiteOnboardingError(
            "public DNS already answers but the zone has no matching exact record; refusing to shadow it"
        )
    return action


def ensure_dns(name: str, ip: str, client: Cloudflare | None, *, timeout: int) -> None:
    action = plan_dns(name, ip, client)
    if action == "create":
        if client is None:
            raise SiteOnboardingError("Cloudflare credentials required to create DNS")
        # Recheck the exact records immediately before POST; no PUT/PATCH or
        # delete is supported, including for a differently pointed old record.
        if classify_records(client.records(name), ip) == "create":
            client.request("POST", payload={"type": "A", "name": name, "content": ip, "proxied": False, "ttl": 300})
    if client and classify_records(client.records(name), ip) != "keep":
        raise SiteOnboardingError("DNS did not persist the exact unproxied IPv4")
    wait_exact_public_dns(name, ip, timeout=timeout)


def wait_exact_public_dns(name: str, ip: str, *, timeout: int) -> None:
    """Read-only propagation gate, including negative DNS caches on resume."""
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        results = public_ips(name)
        if results and all(addresses == {ip} for addresses in results):
            return
        if any(addresses - {ip} for addresses in results):
            raise SiteOnboardingError("public DNS changed to a conflicting address; no records were deleted")
        time.sleep(4)
    raise SiteOnboardingError("DNS did not propagate yet; rerun after DNS is visible (no record will be replaced)")


def site_instance(port: int) -> str:
    if not 18443 <= port <= 18499:
        raise SiteOnboardingError("website origin port must be between 18443 and 18499")
    return "aegis-location-site" if port == 18443 else f"aegis-location-site-{port}"


def render_site_bundle(path: Path, name: str, ip: str, *, port: int = 18443, language: str = "en") -> None:
    instance = site_instance(port)
    if language not in {"en", "ru"}:
        raise SiteOnboardingError("unsupported website language")
    if (
        len(name) > 253
        or "." not in name
        or not all(re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label) for label in name.split("."))
    ):
        raise SiteOnboardingError("invalid website hostname")
    try:
        ip = str(IPv4Address(ip))
    except ValueError:
        raise SiteOnboardingError("invalid website IPv4") from None
    template_root = HERE / "location_site"
    articles = template_root / "ru" if language == "ru" else template_root
    for filename in PAGES:
        root = template_root if filename.endswith(".css") else articles
        (path / filename).write_bytes((root / filename).read_bytes())
    sitemap = "\n".join(f"  <url><loc>https://{name}{page}</loc></url>" for page in PUBLIC_PATHS)
    (path / "sitemap.xml").write_text(
        '<?xml version="1.0" encoding="UTF-8"?>\n<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
        f"{sitemap}\n</urlset>\n",
    )
    (path / "robots.txt").write_text(f"User-agent: *\nAllow: /\nSitemap: https://{name}/sitemap.xml\n")
    (path / "Caddyfile").write_text(
        (template_root / "Caddyfile.in")
        .read_text()
        .replace("@HOST@", name)
        .replace("@IP@", ip)
        .replace("@PORT@", str(port))
        .replace("@INSTANCE@", instance)
    )
    (path / "identity").write_text(f"{name}\n{ip}\n")
    (path / "manifest.sha256").write_text(
        "".join(f"{hashlib.sha256(p.read_bytes()).hexdigest()}  {p.name}\n" for p in sorted(path.iterdir()))
    )


def install_site(client, name: str, ip: str, *, port: int = 18443, language: str = "en") -> None:
    code, out, _ = add_server.exec_command(
        client,
        "umask 077; install -d -m 700 /root/aegis/backups; mktemp -d /root/aegis/backups/location-site-XXXXXXXX",
        timeout=15,
    )
    receipt = out.strip()
    if code or not re.fullmatch(r"/root/aegis/backups/location-site-[A-Za-z0-9]{8}", receipt):
        raise SiteOnboardingError("could not create a protected remote site staging directory")
    with tempfile.TemporaryDirectory(prefix="aegis-location-site-") as tmp:
        path = Path(tmp)
        render_site_bundle(path, name, ip, port=port, language=language)
        for source in sorted(path.iterdir()):
            add_server.upload_file(client, source, f"{receipt}/{source.name}")
        add_server.upload_file(client, HERE / "onboard_location_site.sh", f"{receipt}/install.sh")
    cmd = shlex.join(
        [
            "systemd-run",
            "--quiet",
            "--wait",
            "--pipe",
            "--collect",
            f"--unit=aegis-{Path(receipt).name}",
            "/bin/bash",
            f"{receipt}/install.sh",
            receipt,
            name,
            ip,
            str(port),
        ]
    )
    code, _, _ = add_server.exec_command(client, cmd, timeout=850)
    if code:
        raise SiteOnboardingError(f"automatic site setup failed; see the protected staging logs on the VPS: {receipt}")
