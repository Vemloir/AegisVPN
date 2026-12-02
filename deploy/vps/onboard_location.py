"""Guarded onboarding of a prepared VPS: hidden -> exact pull ACK -> owner Preview.

Run as ``python -m deploy.vps.onboard_location``. There is no public activation
operation here. Only a Git revision supplies the new node's runtime files.
"""

from __future__ import annotations

import argparse
import io
import json
import re
import shlex
import shutil
import socket
import subprocess
import sys
import tarfile
import tempfile
import time
from ipaddress import IPv4Address
from pathlib import Path
from urllib.parse import urlsplit

from cryptography import x509
from cryptography.hazmat.primitives import hashes

from . import add_server
from . import onboard_location_site as site
from .control_plane import render_node_control_env, validate_promotion
from .update import _fetch_promotion_state, promote_pull

HERE = Path(__file__).resolve().parent
CONTROL_DB = "/root/aegis/deploy/vps/data/bot/aegis.db"
CA_ON_CONTROL = "/root/aegis/deploy/vps/data/control/server/client-ca.crt"


class OnboardingError(RuntimeError):
    pass


def dns_name(value: str) -> str:
    value = value.lower()
    if (
        not 1 <= len(value) <= 253
        or "." not in value
        or not all(re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label) for label in value.split("."))
        or not value.rsplit(".", 1)[1][0].isalpha()
    ):
        raise argparse.ArgumentTypeError("expected a DNS hostname without a path or port")
    return value


def endpoint_host(value: str) -> str:
    try:
        return str(IPv4Address(value))
    except ValueError:
        return dns_name(value)


def fingerprint(value: str) -> str:
    if not re.fullmatch(r"SHA256:[A-Za-z0-9+/]{43}", value):
        raise argparse.ArgumentTypeError("expected the verified OpenSSH SHA256 fingerprint")
    return value


def destination(value: str) -> str:
    host, sep, port = value.rpartition(":")
    if not sep or not port.isascii() or not port.isdecimal() or len(port) > 5 or not 1 <= int(port) <= 65535:
        raise argparse.ArgumentTypeError("expected a DNS name or IPv4 with a TCP port")
    return f"{endpoint_host(host)}:{int(port)}"


def positive(value: str) -> int:
    if not value.isascii() or not value.isdecimal() or len(value) > 18 or int(value) < 1:
        raise argparse.ArgumentTypeError("expected a positive integer")
    return int(value)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--main-host", required=True, type=IPv4Address)
    p.add_argument("--new-host", required=True, type=IPv4Address)
    p.add_argument("--main-key-file", required=True, type=Path)
    p.add_argument("--new-key-file", required=True, type=Path)
    p.add_argument("--main-host-fingerprint", type=fingerprint)
    p.add_argument("--new-host-fingerprint", required=True, type=fingerprint)
    p.add_argument("--known-hosts", type=Path, default=Path("~/.ssh/known_hosts"))
    p.add_argument("--name", required=True, help="Display name, for example Japan | Tokyo")
    p.add_argument("--country-code", required=True)
    p.add_argument("--host", required=True, type=endpoint_host, help="Published client hostname or IPv4")
    p.add_argument("--sni", type=dns_name)
    p.add_argument("--cover", type=destination, help="REALITY HTTPS target, such as 127.0.0.1:18443")
    p.add_argument(
        "--auto-site", action="store_true", help="Create DNS if needed and install a local HTTPS site with ACME"
    )
    p.add_argument(
        "--cloudflare-env", type=Path, help="Private Cloudflare env file (default for --auto-site: project .env)"
    )
    p.add_argument("--dns-timeout", type=positive, default=180, help="Seconds to wait for public DNS propagation")
    p.add_argument("--cover-path", default="/", help="Nonempty HTTPS page used for the native check")
    p.add_argument("--control-url", action="append", required=True)
    p.add_argument("--control-ca-dir", type=Path, required=True)
    p.add_argument("--agent-ref", default="HEAD", help="Git revision for agent files and node-only Compose")
    p.add_argument("--apply", action="store_true", help="Apply changes; otherwise do a read-only preflight")
    p.add_argument("--resume-server-id", type=positive, help="Continue an already registered restricted node")
    p.add_argument(
        "--owner-preview", action="store_true", help="After exact ACK, add only to the owner's normal subscription"
    )
    p.add_argument(
        "--owner-subscription-id", type=positive, help="Required if the owner has multiple active subscriptions"
    )
    p.add_argument("--repair-empty-listener", action="store_true", help="Hot-repair only a registered, empty, hidden observe exit after exact identity checks")
    p.add_argument("--ack-timeout", type=positive, default=140)
    args = p.parse_args(argv)
    if args.main_host == args.new_host:
        p.error("new VPS must not be the control host")
    args.name = args.name.strip()
    if not args.name or len(args.name) > 100 or not args.name.isprintable() or add_server.split_flag(args.name)[0]:
        p.error("name must contain 1–100 printable characters without a leading flag")
    args.country_code = args.country_code.upper()
    if not re.fullmatch(r"[A-Z]{2}", args.country_code):
        p.error("country code must have two ASCII letters")
    if not re.fullmatch(r"/[A-Za-z0-9_./~-]{0,250}", args.cover_path) or args.cover_path.startswith("//"):
        p.error("cover path must be a simple absolute path on the site")
    if args.auto_site:
        try:
            host = dns_name(args.host)
        except argparse.ArgumentTypeError as exc:
            p.error(f"--auto-site requires a hostname: {exc}")
        if args.sni not in (None, host) or args.cover not in (None, "127.0.0.1:18443") or args.cover_path != "/":
            p.error("--auto-site uses its own hostname, local port 18443 and cover path /")
        args.sni, args.cover = host, "127.0.0.1:18443"
    elif not args.sni or not args.cover or args.cloudflare_env:
        p.error("use --auto-site or provide both --sni and --cover; --cloudflare-env is only for --auto-site")
    if args.owner_subscription_id and not args.owner_preview:
        p.error("--owner-subscription-id requires --owner-preview")
    if args.agent_ref.startswith("-"):
        p.error("invalid Git revision")
    for url in args.control_url:
        if not url.isascii() or any(c.isspace() for c in url) or not urlsplit(url).hostname:
            p.error("invalid control URL")
    try:
        render_node_control_env(control_urls=args.control_url, mode="observe")
    except ValueError as exc:
        p.error(str(exc))
    return args


NODE_PROBE = r"""
import hashlib, json, pathlib, subprocess
base = pathlib.Path('/root/aegis/deploy/vps')
agent = base / 'data/vpn/agent.env'
vpn = base / 'vpn.env'
xray = base / 'data/vpn/xray-config.json'
ctrl = base / 'data/control/node'
ca = ctrl / 'ca.crt'
cert = ctrl / 'client.crt'
key = ctrl / 'client.key'
token = ctrl / 'token'

def env(path):
    return dict(line.split('=',1) for line in path.read_text().splitlines() if '=' in line and not line.startswith('#'))

managed = any(p.exists() or p.is_symlink() for p in (agent, vpn, xray, ctrl, base/'docker-compose.yml'))
identity = None
if all(p.is_file() for p in (agent, vpn, xray, ca, cert, key, token)):
    a = env(agent)
    fingerprints = hashlib.sha256(subprocess.check_output(['openssl','x509','-in',str(cert),'-outform','DER'])).hexdigest()
    identity = hashlib.sha256(json.dumps([a['PUBLIC_KEY'], a['SHORT_ID'],
        hashlib.sha256(a['AGENT_TOKEN'].encode()).hexdigest(), hashlib.sha256(token.read_text().strip().encode()).hexdigest(),
        fingerprints],separators=(',',':')).encode()).hexdigest()
    cfg=json.loads(xray.read_text())
    inbounds=[i for i in cfg.get('inbounds',[]) if i.get('protocol')=='vless']
    stream=inbounds[0].get('streamSettings',{}) if len(inbounds)==1 else {}
    reality=stream.get('realitySettings',{})
    v=env(vpn)
    # A disk config, control ACK and successful cover GET can all coexist
    # with a stale TCP listener. lsi reads the actual running Xray handler.
    receipt=subprocess.run(['docker','exec','aegis-xray','xray','api','lsi','--server=127.0.0.1:10085'],
        capture_output=True,timeout=8)
    live_xhttp=False
    if receipt.returncode==0 and len(inbounds)==1:
        live=[i for i in json.loads(receipt.stdout).get('inbounds',[]) if i.get('tag')==inbounds[0].get('tag')]
        recv=live[0].get('receiverSettings',{}) if len(live)==1 else {}
        ls=recv.get('streamSettings',{}); xs=[t.get('settings',{}) for t in ls.get('transportSettings',[])
            if t.get('protocolName')=='splithttp']; rs=ls.get('securitySettings',[]); expected=stream.get('xhttpSettings',{})
        live_xhttp=(str(recv.get('portList'))=='443' and ls.get('protocolName')=='splithttp' and len(xs)==1
            and (xs[0].get('path') or '/')==(expected.get('path') or '/')
            and (xs[0].get('mode') or 'auto')==(expected.get('mode') or 'auto') and len(rs)==1
            and rs[0].get('serverNames')==reality.get('serverNames') and 'privateKey' in rs[0])
    data={'live_xhttp':live_xhttp,'bind':v.get('AGENT_BIND_HOST'),'mode':v.get('CONTROL_MODE'),'host':v.get('HOST_IP'),
        'network':stream.get('network'),'port':inbounds[0].get('port') if len(inbounds)==1 else None,
        'security':stream.get('security'),'sni':reality.get('serverNames'),
        'dest':reality.get('target',reality.get('dest')),
        'ca':hashlib.sha256(subprocess.check_output(['openssl','x509','-in',str(ca),'-outform','DER'])).hexdigest(),
        'private_files': all((p.stat().st_mode & 0o077)==0 for p in (key,token))}
else:
    data=None
rows=subprocess.check_output(['ss','-H','-lnt','sport = :443'],text=True).strip()
api=sorted(s.split()[3] for s in subprocess.check_output(['ss','-H','-lnt','sport = :8444'],text=True).splitlines())
ident=subprocess.check_output(['ip','-j','-4','address','show'],text=True)
assigned=sorted({a['local'] for d in json.loads(ident) for a in d.get('addr_info',[]) if a.get('scope')=='global'})
os_release=env(pathlib.Path('/etc/os-release'))
print(json.dumps({'managed':managed,'identity':identity,'config':data,'bound_443':bool(rows),'addresses':assigned,'api':api,
    'os':os_release.get('ID','').strip('"'),'suite':os_release.get('UBUNTU_CODENAME',os_release.get('VERSION_CODENAME','')).strip('"')}))
"""

CONTROL_LOOKUP = r"""
import hashlib,json,sqlite3,sys
c=sqlite3.connect('file:'+sys.argv[1]+'?mode=ro',uri=True,timeout=8)
c.row_factory=sqlite3.Row
host,url=sys.argv[2:4]
rows=[]
for r in c.execute('SELECT id,name,host,port,tcp_port,agent_url,country_code,is_active,hidden_from_subscription,preview_only,'
                   'access_mode,control_mode,node_role,subscription_group,public_key,short_id,agent_token,control_token_hash,'
                   'control_cert_fingerprint FROM servers WHERE host=? COLLATE NOCASE OR agent_url=? COLLATE NOCASE',(host,url)):
    fields=dict(r)
    fields['identity']=hashlib.sha256(json.dumps([fields.pop('public_key'),fields.pop('short_id'),
        hashlib.sha256(fields.pop('agent_token').encode()).hexdigest(),fields.pop('control_token_hash'),
        fields.pop('control_cert_fingerprint')],separators=(',',':')).encode()).hexdigest()
    rows.append(fields)
print(json.dumps(rows))
"""


def remote_python(client, command: list[str], source: str, *, stage: str, timeout: int = 40):
    """Run a bounded helper over SSH stdin. Never emit its stderr on failure."""
    stdin, stdout, stderr = client.exec_command(shlex.join(command), timeout=timeout)
    stdin.write(source)
    stdin.flush()
    stdin.channel.shutdown_write()
    raw = stdout.read(65_537)
    stderr.read(65_537)
    code = stdout.channel.recv_exit_status()
    if code or len(raw) > 65_536:
        raise OnboardingError(f"{stage} failed; remote detail omitted")
    try:
        return json.loads(raw)
    except ValueError:
        raise OnboardingError(f"{stage} returned an invalid receipt") from None


def lookup(client, args: argparse.Namespace) -> list[dict]:
    return remote_python(
        client,
        ["python3", "-", CONTROL_DB, args.host, f"http://{args.new_host}:8444"],
        CONTROL_LOOKUP,
        stage="registry lookup",
    )


def node_status(client) -> dict:
    return remote_python(client, ["python3", "-"], NODE_PROBE, stage="node inventory")


def ca_fingerprint(client, args: argparse.Namespace) -> str:
    cert = args.control_ca_dir.expanduser() / "client-ca.crt"
    key = args.control_ca_dir.expanduser() / "client-ca.key"
    if not cert.is_file() or not key.is_file() or key.stat().st_mode & 0o077:
        raise OnboardingError("existing control CA and a private CA key are required; a new CA will not be generated")
    local = x509.load_pem_x509_certificate(cert.read_bytes()).fingerprint(hashes.SHA256()).hex()
    cmd = "openssl x509 -in " + shlex.quote(CA_ON_CONTROL) + " -noout -fingerprint -sha256"
    code, out, _ = add_server.exec_command(client, cmd, timeout=12)
    remote = out.strip().partition("=")[2].replace(":", "").lower()
    if code or remote != local:
        raise OnboardingError("operator CA does not match the control server CA")
    return local


def verify_registration(args, row: dict, status: dict, expected_id: int, ca: str, *, require_live=True) -> None:
    if (
        row["id"] != expected_id
        or row["host"].lower() != args.host
        or row["agent_url"] != f"http://{args.new_host}:8444"
    ):
        raise OnboardingError("registry ID, published host and VPS address do not match")
    if (
        row["name"] != args.name
        or row["country_code"] != args.country_code
        or not row["is_active"]
        or row["access_mode"] != "restricted"
        or row["node_role"] not in {"both", "exit"}
        or row["subscription_group"] != "safe"
        or row["control_mode"] not in {"observe", "pull"}
        or row["port"] != 443
        or row["tcp_port"] not in (0, None)
        or (not row["hidden_from_subscription"] and (not row["preview_only"] or not args.owner_preview))
    ):
        raise OnboardingError("refusing to adopt an existing public, disabled or incompatible location")
    if not status["identity"] or row["identity"] != status["identity"]:
        raise OnboardingError("registered Reality/control identity does not match this VPS")
    cfg = status["config"]
    if (
        not cfg
        or not cfg["private_files"]
        or cfg["ca"] != ca
        or (cfg["host"], cfg["port"], cfg["network"], cfg["security"], cfg["sni"], cfg["dest"])
        != (args.host, 443, "xhttp", "reality", [args.sni], args.cover)
    ):
        raise OnboardingError("node transport, cover or credential layout does not match the rollout")
    if require_live and not cfg.get("live_xhttp"):
        raise OnboardingError("live Xray listener is not the configured XHTTP/REALITY on 443; do not publish")
    if row["control_mode"] == "pull" and (
        (cfg["bind"], cfg["mode"]) != ("127.0.0.1", "apply") or status["api"] != ["127.0.0.1:8444"]
    ):
        raise OnboardingError("pull node does not have the expected loopback-only agent listener")


def verify_or_repair(node, args, row, state, expected_id, ca):
    eligible = (args.apply and getattr(args, 'repair_empty_listener', False) and row['control_mode'] == 'observe'
                and row['hidden_from_subscription'] and not row['preview_only'] and args.auto_site
                and not (state.get('config') or {}).get('live_xhttp'))
    if eligible:
        verify_registration(args, row, state, expected_id, ca, require_live=False)
        script = (HERE / 'cascade_preview' / 'repair_empty.py').read_text()
        stdin, stdout, stderr = node.exec_command(shlex.join(['python3','-',args.sni,str(args.new_host)]), timeout=90)
        stdin.write(script); stdin.flush(); stdin.channel.shutdown_write()
        stdout.read(32768); stderr.read(32768)
        if stdout.channel.recv_exit_status():
            raise OnboardingError('empty listener repair guard failed; inspect receipts, do not reinitialize')
        state = node_status(node)
    verify_registration(args, row, state, expected_id, ca)


def verify_fresh(status: dict, rows: list[dict]) -> None:
    if rows or status["managed"]:
        raise OnboardingError(
            "existing registry or VPS state detected; never rerun a fresh bootstrap (use an exact registered ID to resume)"
        )
    if status["bound_443"]:
        raise OnboardingError("TCP/443 is already occupied on the new VPS")
    if (status["os"], status["suite"]) not in {("ubuntu", "noble"), ("ubuntu", "resolute"), ("debian", "trixie")}:
        raise OnboardingError("unsupported OS for the pinned Docker packages")


def probe(client, *, sni: str, connect: str, path: str, stage: str, hsts: bool = False) -> int:
    """Verified, normal HTTPS GET, not an authenticated VPN probe."""
    cmd = shlex.join(
        [
            "curl",
            "-4",
            "--noproxy",
            "*",
            "--connect-timeout",
            "5",
            "--max-time",
            "15",
            "--max-filesize",
            "4194304",
            "--http2",
            "--tlsv1.3",
            *(["-D", "-"] if hsts else []),
            "-fsS",
            "-o",
            "/dev/null",
            "-w",
            "%{http_code} %{http_version} %{size_download}",
            "--connect-to",
            connect,
            f"https://{sni}{path}",
        ]
    )
    code, out, _ = add_server.exec_command(client, cmd, timeout=20)
    lines = out.strip().splitlines()
    match = re.fullmatch(r"200 2(?:\.0)? ([1-9][0-9]*)", lines[-1] if lines else "")
    if hsts and not any(line.lower() == "strict-transport-security: max-age=31536000" for line in lines):
        raise OnboardingError(f"{stage} failed: HSTS header was not observed")
    if code or not match:
        raise OnboardingError(
            f"{stage} failed: expected HTTP 200, h2, and a complete nonempty response over trusted TLS 1.3"
        )
    return int(match.group(1))


def bootstrap_cmd(args: argparse.Namespace, script: Path) -> list[str]:
    cmd = [
        sys.executable,
        "-u",
        str(script),
        "--main-host",
        str(args.main_host),
        "--new-host",
        str(args.new_host),
        "--new-key-file",
        str(args.new_key_file.expanduser()),
        "--main-key-file",
        str(args.main_key_file.expanduser()),
        "--known-hosts",
        str(args.known_hosts.expanduser()),
        "--new-host-fingerprint",
        args.new_host_fingerprint,
        "--server-name",
        ''.join(chr(0x1f1e6 + ord(c) - 65) for c in args.country_code) + ' ' + args.name,
        "--server-domain",
        args.host,
        "--country-code",
        args.country_code,
        "--fresh-only",
        "--access-mode",
        "restricted",
        "--hidden-from-subscription",
        "--subscription-group",
        "safe",
        "--xhttp-port",
        "443",
        "--xray-network",
        "xhttp",
        "--tcp-port",
        "0",
        "--no-warp",
        "--no-mtproxy",
        "--control-ca-dir",
        str(args.control_ca_dir.expanduser().resolve()),
        "--reality-dest",
        args.cover,
        "--reality-server-name",
        args.sni,
    ]
    if args.main_host_fingerprint:
        cmd.extend(["--main-host-fingerprint", args.main_host_fingerprint])
    for url in args.control_url:
        cmd.extend(["--control-url", url])
    return cmd


def resolve_revision(args) -> str:
    p = subprocess.run(
        ["git", "rev-parse", "--verify", f"{args.agent_ref}^{{commit}}"],
        cwd=add_server.ROOT,
        capture_output=True,
        text=True,
    )
    if p.returncode or not re.fullmatch(r"[0-9a-f]{40,64}", p.stdout.strip()):
        raise OnboardingError("agent ref is not a known commit")
    return p.stdout.strip()


def bootstrap(args, revision: str) -> None:
    with tempfile.TemporaryDirectory(prefix="aegis-onboard-") as tmp:
        path = Path(tmp)
        payload = subprocess.run(
            [
                "git",
                "archive",
                revision,
                "agent",
                "deploy/vps/docker-compose.node.yml",
            ],
            cwd=add_server.ROOT,
            capture_output=True,
            check=True,
        ).stdout
        with tarfile.open(fileobj=io.BytesIO(payload)) as tar:
            tar.extractall(path, filter="data")
        scripts = path / "deploy/vps"
        for name in ("add_server.py", "control_plane.py", "register_external_server.py", "resync_server_by_id.py"):
            shutil.copyfile(HERE / name, scripts / name)
        # Logs stay in this protected, disposable workspace. Registration and
        # boot stderr can include credentials; never print arbitrary child output.
        with (path / "bootstrap.log").open("wb") as out:
            p = subprocess.run(bootstrap_cmd(args, scripts / "add_server.py"), stdout=out, stderr=out, timeout=1500)
        if p.returncode:
            raise OnboardingError(
                "bootstrap did not finish; inspect VPS/registry state before resuming (do not reinitialize)"
            )


def wait_exact(client, server_id: int, timeout: int) -> int:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        state = _fetch_promotion_state(client, server_id=server_id)
        try:
            validate_promotion(state, max_age_seconds=90)
        except ValueError:
            time.sleep(2)
        else:
            return state.applied_generation
    raise OnboardingError("no fresh exact generation/digest ACK; no publication attempted")


def wait_loopback_agent(client, timeout: int) -> dict:
    # Compose returning means the container was started, not that Uvicorn
    # has bound its socket or that the control loop has initialized.
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        status = node_status(client)
        cfg = status.get("config") or {}
        if (cfg.get("bind"), cfg.get("mode")) == ("127.0.0.1", "apply") and status.get("api") == ["127.0.0.1:8444"]:
            rc, _, _ = add_server.exec_command(
                client, "curl -fsS -m 3 -o /dev/null http://127.0.0.1:8444/health", timeout=5,
            )
            if rc == 0:
                return status
        time.sleep(2)
    raise OnboardingError("loopback-only Agent API did not become healthy; node remains unpublished")


def preview_helper(client, args, node_id: int, phase: str) -> dict:
    return remote_python(
        client,
        [
            "docker",
            "exec",
            "-i",
            "aegis-bot",
            "python",
            "-",
            phase,
            str(node_id),
            args.host,
            args.sni,
            str(args.owner_subscription_id or 0),
        ],
        (HERE / "onboard_location_preview.py").read_text(),
        stage=f"owner Preview {phase}",
        timeout=45,
    )


def verify_http_redirect(client, name: str, ip: str) -> None:
    cmd = shlex.join(
        [
            "curl",
            "-4",
            "--noproxy",
            "*",
            "--connect-timeout",
            "5",
            "--max-time",
            "12",
            "-sS",
            "-o",
            "/dev/null",
            "-w",
            "%{http_code} %{redirect_url}",
            "--connect-to",
            f"{name}:80:{ip}:80",
            f"http://{name}/",
        ]
    )
    code, out, _ = add_server.exec_command(client, cmd, timeout=17)
    if code or out != f"308 https://{name}/":
        raise OnboardingError("public HTTP/80 is unreachable or does not redirect to the HTTPS site")


def onboard(args) -> None:
    revision = resolve_revision(args) if not args.resume_server_id else None
    main_ip, ip = str(args.main_host), str(args.new_host)
    if not args.auto_site and args.host != ip:
        addresses = socket.getaddrinfo(args.host, 443, socket.AF_UNSPEC, socket.SOCK_STREAM)
        if {a[4][0] for a in addresses} != {ip}:
            raise OnboardingError("published hostname must resolve only to this IPv4 during onboarding")
    with (
        add_server.connect(
            main_ip,
            None,
            key_file=args.main_key_file,
            known_hosts=args.known_hosts,
            expected_fingerprint=args.main_host_fingerprint,
        ) as control,
        add_server.connect(
            ip,
            None,
            key_file=args.new_key_file,
            known_hosts=args.known_hosts,
            expected_fingerprint=args.new_host_fingerprint,
        ) as node,
    ):
        ca = ca_fingerprint(control, args)
        rows = lookup(control, args)
        state = node_status(node)
        if ip not in state["addresses"]:
            raise OnboardingError("requested IPv4 is not assigned to the selected VPS")
        if args.resume_server_id:
            if len(rows) != 1:
                raise OnboardingError("resume requires exactly one matching registered location")
            verify_or_repair(node, args, rows[0], state, args.resume_server_id, ca)
        else:
            verify_fresh(state, rows)
        if args.auto_site and not args.resume_server_id:
            env = args.cloudflare_env or (add_server.ROOT / ".env")
            cf = site.load_cloudflare(env) if args.cloudflare_env or env.exists() else None
            action = site.plan_dns(args.host, ip, cf)
            print(f"DNS preflight: {action} the exact DNS-only A record; local HTTPS origin will be installed.")
            if not args.apply:
                print("Read-only check complete; pass --apply to continue.")
                return
            site.ensure_dns(args.host, ip, cf, timeout=args.dns_timeout)
            site.install_site(node, args.host, ip)
        elif args.auto_site:
            # Registered resume never changes DNS or replaces a website.
            if args.apply:
                site.wait_exact_public_dns(args.host, ip, timeout=args.dns_timeout)
            else:
                site.plan_dns(args.host, ip, None)
        cover_bytes = probe(
            node,
            sni=args.sni,
            connect=f"{args.sni}:443:{args.cover}",
            path=args.cover_path,
            stage="cover preflight",
            hsts=args.auto_site,
        )
        print(
            f"Preflight: trusted cover downloads {cover_bytes} bytes; {'resume' if args.resume_server_id else 'fresh VPS'}."
        )
        if not args.apply:
            print("Read-only check complete; pass --apply to continue.")
            return
        if not args.resume_server_id:
            # The guard precedes this call. No new credentials are issued for a
            # registered or partially configured host on the resume path.
            if revision is None:
                raise OnboardingError("missing pinned bootstrap revision")
            bootstrap(args, revision)
            rows = lookup(control, args)
            if len(rows) != 1:
                raise OnboardingError("bootstrap registry receipt is missing or ambiguous")
            state = node_status(node)
        (row,) = rows
        node_id = row["id"]
        verify_or_repair(node, args, row, state, args.resume_server_id or node_id, ca)
        print(f"Node {node_id}: restricted identity verified.")
        if row["control_mode"] == "observe":
            if not row["hidden_from_subscription"]:
                raise OnboardingError("observe node must remain hidden before pull promotion")
            promote_pull(control, node, server_id=node_id, control_server_ip=main_ip, timeout_seconds=args.ack_timeout)
        rows = lookup(control, args)
        (row,) = rows
        if row["control_mode"] != "pull":
            raise OnboardingError("pull mode was not recorded")
        ready = wait_loopback_agent(node, min(args.ack_timeout, 70))
        verify_registration(args, row, ready, node_id, ca)
        generation = wait_exact(control, node_id, args.ack_timeout)
        public_bytes = probe(
            control,
            sni=args.sni,
            connect=f"{args.sni}:443:{ip}:443",
            path=args.cover_path,
            stage="public XHTTP/443 cover",
            hsts=args.auto_site,
        )
        print(
            f"Node {node_id}: exact ACK {generation}/{generation}; native HTTPS through public 443: {public_bytes} bytes."
        )
        if args.auto_site:
            verify_http_redirect(control, args.host, ip)
            for path in (*site.PUBLIC_PATHS[1:], "/style.css", "/robots.txt", "/sitemap.xml"):
                probe(
                    control,
                    sni=args.host,
                    connect=f"{args.host}:443:{ip}:443",
                    path=path,
                    stage="public website",
                    hsts=True,
                )
            print("Site: trusted TLS 1.3/h2, HSTS, HTTP redirect, all pages and sitemap verified.")
        if args.owner_preview:
            preview_helper(control, args, node_id, "enroll")
            wait_exact(control, node_id, args.ack_timeout)
            receipt = preview_helper(control, args, node_id, "publish")
            if receipt.get("status") != "owner-preview" or receipt.get("node_id") != node_id:
                raise OnboardingError("owner Preview receipt did not match the selected node")
            print(f"Node {node_id}: published only in the owner's normal Preview. Client VPN test is still required.")
        else:
            print("Location remains hidden. Public activation is not supported by this command.")


def main() -> int:
    args = parse_args()
    try:
        onboard(args)
    except (
        OnboardingError,
        site.SiteOnboardingError,
        OSError,
        subprocess.SubprocessError,
        ValueError,
        KeyError,
        TypeError,
        SystemExit,
    ) as exc:
        print(
            f"Onboarding stopped: {exc if isinstance(exc, (OnboardingError, site.SiteOnboardingError)) else 'preflight or remote operation failed'}",
            file=sys.stderr,
        )
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
