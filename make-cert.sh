#!/bin/bash
# HTTPS for the netmon dashboard with a private CA for your home network.
#
#   sudo ./make-cert.sh 192.168.1.50 [192.168.1.51 netmon.local ...]
#
# Creates (once) a CA whose name constraints only allow the given hosts' /24 networks and names, so even
# if its key leaked it couldn't impersonate other sites on devices that trust it. Then issues a server
# certificate for the given IPs/names (825 days, the most Apple devices accept), points [web] in
# /etc/netmon/netmon.ini at it, and restarts netmon-web. Re-run to renew.
# Install the CA on each device from https://<address>:<port>/ca.crt.
set -euo pipefail
[[ $EUID -eq 0 ]] || { echo "run with sudo"; exit 1; }
[[ $# -ge 1 ]] || { echo "usage: sudo $0 IP-or-name [more ...]"; exit 1; }

D=/etc/netmon/tls
INI=/etc/netmon/netmon.ini
install -d -m 750 -o root -g netmon "$D"

sans=() permitted=()
for a in "$@"; do
  if [[ $a =~ ^([0-9]+\.[0-9]+\.[0-9]+)\.[0-9]+$ ]]; then
    sans+=("IP:$a"); permitted+=("permitted;IP:${BASH_REMATCH[1]}.0/255.255.255.0")
  else
    sans+=("DNS:$a"); permitted+=("permitted;DNS:$a")
  fi
done
join() { local IFS=,; echo "$*"; }
permitted_csv=$(join $(printf '%s\n' "${permitted[@]}" | sort -u))

if [[ ! -f $D/ca.key ]]; then
  echo "Creating CA (limited to: $permitted_csv)"
  ( umask 077; openssl ecparam -name prime256v1 -genkey -noout -out "$D/ca.key" )
  openssl req -x509 -new -key "$D/ca.key" -sha256 -days 3650 -subj "/CN=netmon home CA ($(hostname))" \
    -addext "basicConstraints=critical,CA:TRUE,pathlen:0" \
    -addext "keyUsage=critical,keyCertSign,cRLSign" \
    -addext "nameConstraints=critical,$permitted_csv" -out "$D/ca.crt"
fi

( umask 077; openssl ecparam -name prime256v1 -genkey -noout -out "$D/server.key" )
ext=$(mktemp)
cat > "$ext" <<EXT
basicConstraints=critical,CA:FALSE
keyUsage=critical,digitalSignature
extendedKeyUsage=serverAuth
subjectAltName=$(join "${sans[@]}")
EXT
openssl req -new -key "$D/server.key" -subj "/CN=$1" \
  | openssl x509 -req -CA "$D/ca.crt" -CAkey "$D/ca.key" -CAcreateserial -days 825 -sha256 \
      -extfile "$ext" -out "$D/server.crt" 2>/dev/null
rm -f "$ext"
openssl verify -CAfile "$D/ca.crt" "$D/server.crt" >/dev/null || {
  echo "The existing CA doesn't allow these names. Remove $D/ca.* to make a new CA (devices must re-trust it)."; exit 1; }

chown root:netmon "$D/server.key" "$D/server.crt" "$D/ca.crt"
chmod 640 "$D/server.key"; chmod 644 "$D/server.crt" "$D/ca.crt"

set_web() {  # set key=value in [web], adding the section or key if missing
  grep -q '^\[web\]' "$INI" || printf '\n[web]\n' >> "$INI"
  if sed -n '/^\[web\]/,/^\[/p' "$INI" | grep -q "^$1 *="; then
    sed -i "/^\[web\]/,/^\[/ s|^$1 *=.*|$1 = $2|" "$INI"
  else
    sed -i "/^\[web\]/a $1 = $2" "$INI"
  fi
}
set_web tls_cert "$D/server.crt"
set_web tls_key "$D/server.key"
set_web tls_ca "$D/ca.crt"
systemctl restart netmon-web

port=$(sed -n '/^\[web\]/,/^\[/ s/^port *= *\([0-9]*\).*/\1/p' "$INI"); port=${port:-8080}
echo "Certificate for: $(join "${sans[@]}") (expires $(openssl x509 -enddate -noout -in "$D/server.crt" | cut -d= -f2))"
echo "Dashboard: https://$1:$port/   CA for your devices: https://$1:$port/ca.crt"
