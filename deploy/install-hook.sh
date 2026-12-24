#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
app="$PWD"
owner=$(id -un)
[[ "$app" =~ ^/[a-zA-Z0-9_./-]+$ && "$owner" =~ ^[a-z_][a-z0-9_-]*$ ]]
host=checker-pc.kemper1t.ru
data=$(docker inspect amnezia-tproxy --format '{{range .Mounts}}{{if eq .Destination "/data"}}{{.Source}}{{end}}{{end}}')
[[ "$data" =~ ^/[a-zA-Z0-9_./-]+$ ]]
cert="$data/caddy/caddy/certificates/acme-v02.api.letsencrypt.org-directory/$host/$host"
sudo -n test -s "$cert.key"
sudo -n openssl x509 -in "$cert.crt" -noout -checkend 86400 -checkhost "$host"
tmp=$(mktemp -d)
trap 'rm -f "$tmp"/faceit-*; rmdir "$tmp"' EXIT
for unit in systemd/faceit-{hook.socket,hook@.service,wake.path,wake.service}; do
    sed -e "s|@CERT@|$cert|g" -e "s|@APP@|$app|g" -e "s|@USER@|$owner|g" "$unit" > "$tmp/${unit##*/}"
done
if ! id faceit-hook >/dev/null 2>&1; then
    sudo -n useradd --system --no-create-home --shell /usr/sbin/nologin faceit-hook
fi
sudo -n install -d -m 700 /etc/faceit-hook
sudo -n install -d -m 700 -o faceit-hook -g "$(id -gn faceit-hook)" /var/lib/faceit-hook
sudo -n install -D -m 644 deploy/faceit_hook.py /usr/local/lib/faceit-hook/faceit_hook.py
sudo -n sh -c 'umask 077; test -s /etc/faceit-hook/secret || openssl rand -hex 32 > /etc/faceit-hook/secret'
sudo -n systemd-analyze verify "$tmp"/faceit-*
sudo -n install -m 644 "$tmp"/faceit-* /etc/systemd/system/
sudo -n systemctl daemon-reload
sudo -n systemctl enable --now faceit-wake.path faceit-hook.socket
