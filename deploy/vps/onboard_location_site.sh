#!/bin/bash
# Installs an isolated, local ACME website origin for the REALITY listener.
# Invoked on the new VPS from a protected staging directory.
set -euo pipefail
umask 077
stage=$1; host=$2; ip=$3; port=${4:-18443}
[[ "$port" =~ ^[0-9]{5}$ ]] && ((port >= 18443 && port <= 18499))
instance=aegis-location-site
if [[ "$port" != 18443 ]]; then instance+="-$port"; fi
[[ "$stage" =~ ^/root/aegis/backups/location-site-[A-Za-z0-9]{8}$ && ! -L "$stage" ]]
[[ "$host" =~ ^[a-z0-9][a-z0-9.-]+\.[a-z0-9]+$ && "$ip" =~ ^[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+$ ]]
cd "$stage"
sha256sum --check --status manifest.sha256
cmp -s identity <(printf '%s\n%s\n' "$host" "$ip")
python3 - "$ip" <<'PY'
import json,subprocess,sys
ip=sys.argv[1]
asn=json.loads(subprocess.check_output(['ip','-j','-4','addr','show']))
assert any(a.get('local')==ip for i in asn for a in i.get('addr_info',[]))
PY
exec 9>/run/lock/aegis-location-site.lock
flock -n 9
base=/etc/$instance
opt=/opt/$instance
svc=$instance.service
unit=/etc/systemd/system/$svc
site_files=(index.html style.css https.html sha256.html journal.html robots.txt sitemap.xml)
origin() {
    local url="https://$host/"
    curl -4 --noproxy '*' --tlsv1.3 --http2 --connect-timeout 2 --max-time 4 --max-filesize 65536 -fsS \
        --connect-to "$host:443:127.0.0.1:$port" "$url" > "$stage/origin.html" 2> "$stage/latest-curl.log" \
        && cmp -s "$stage/origin.html" "$stage/index.html"
}

if [[ -e "$base" || -L "$base" || -e "$opt" || -L "$opt" || -e "$unit" || -L "$unit" ]]; then
    [[ -d "$base" && ! -L "$base" && -d "$base/site" && ! -L "$base/site" && -d "$opt" && ! -L "$opt" && ! -L "$unit" ]]
    [[ -f "$base/identity" && ! -L "$base/identity" ]]
    cmp -s "$base/identity" identity; cmp -s "$base/Caddyfile" Caddyfile
    for n in "${site_files[@]}"; do [[ ! -L "$base/site/$n" ]] && cmp -s "$base/site/$n" "$n"; done
    systemctl is-active --quiet "$svc"; systemctl is-enabled --quiet "$svc"
    origin
    echo 'Previously installed matching website and certificate reused.'
    exit 0
fi

python3 - "$ip" "$port" <<'PY'
import subprocess,sys
ip, port=sys.argv[1:]
for line in subprocess.check_output(['ss','-H','-lnt'],text=True).splitlines():
    host, _, local_port=line.split()[3].rpartition(':')
    if local_port==port or (local_port in {'80','443'} and host.strip('[]') in {ip,'*','0.0.0.0','::'}):
        raise SystemExit('requested site address or origin port is already occupied')
PY
mkdir package
cd package
apt=(apt-get -o Acquire::Retries=2 -o Acquire::http::Timeout=15 -o Acquire::https::Timeout=15)
if ! command -v curl >/dev/null || [[ ! -s /etc/ssl/certs/ca-certificates.crt ]]; then
    timeout 180 "${apt[@]}" update > "$stage/apt.log" 2>&1
    DEBIAN_FRONTEND=noninteractive timeout 100 "${apt[@]}" install -y --no-install-recommends curl ca-certificates >> "$stage/apt.log" 2>&1
fi
if ! timeout 65 "${apt[@]}" download caddy >> "$stage/apt.log" 2>&1; then
    timeout 160 "${apt[@]}" update >> "$stage/apt.log" 2>&1
    timeout 65 "${apt[@]}" download caddy >> "$stage/apt.log" 2>&1
fi
pkgs=(caddy_*.deb)
[[ ${#pkgs[@]} -eq 1 ]]
dpkg-deb -x "${pkgs[0]}" unpack
test -x unpack/usr/bin/caddy
undo() {
    rc=$?;trap - EXIT
    if [[ "$rc" != 0 ]]; then
        journalctl -u "$svc" -n 85 --no-pager -o cat > "$stage/service.log" 2>&1 || true
        systemctl disable --now "$svc" >/dev/null 2>&1 || true
        rm -f "$unit";rm -rf "$base" "$opt"
        systemctl daemon-reload
    fi
    exit "$rc"
}
trap undo EXIT
install -d -m 755 "$base" "$base/site" "$opt" "$opt/bin"
install -m 755 unpack/usr/bin/caddy "$opt/bin/caddy"
install -m 644 "$stage/Caddyfile" "$base/Caddyfile"
install -m 600 "$stage/identity" "$base/identity"
for n in "${site_files[@]}"; do install -m 644 "$stage/$n" "$base/site/$n"; done
runuser -u nobody -- test -r "$base/Caddyfile"
runuser -u nobody -- "$opt/bin/caddy" version > "$stage/caddy.version"
XDG_DATA_HOME="$stage" XDG_CONFIG_HOME="$stage" "$opt/bin/caddy" adapt --config "$base/Caddyfile" --adapter caddyfile --validate > "$stage/caddy.validate" 2>&1
install -m 644 /dev/stdin "$unit" <<UNIT
[Unit]
Description=Location HTTPS website origin
Wants=network-online.target
After=network-online.target

[Service]
Type=simple
DynamicUser=yes
StateDirectory=$instance
Environment=HOME=/var/lib/$instance
Environment=XDG_DATA_HOME=/var/lib/$instance
Environment=XDG_CONFIG_HOME=/var/lib/$instance
AmbientCapabilities=CAP_NET_BIND_SERVICE
CapabilityBoundingSet=CAP_NET_BIND_SERVICE
PrivateTmp=yes
ProtectSystem=strict
ProtectHome=yes
NoNewPrivileges=yes
ExecStart=$opt/bin/caddy run --config $base/Caddyfile --adapter caddyfile
Restart=on-failure
RestartSec=3

[Install]
WantedBy=multi-user.target
UNIT
systemctl daemon-reload
systemctl enable --now "$svc" > "$stage/systemd.log" 2>&1
end=$((SECONDS+175))
while ((SECONDS<end));do
    if origin; then
        trap - EXIT
        echo 'Trusted local HTTPS origin is ready for Xray.'
        exit 0
    fi
    if [[ $(systemctl show "$svc" -p NRestarts --value) -ge 3 ]] && ! systemctl is-active --quiet "$svc"; then break; fi
    sleep 2
done
exit 1
