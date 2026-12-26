#!/bin/bash
# Trusted HTTPS for the netmon dashboard with a domain you own on Cloudflare (Linux/systemd only).
#
#   sudo ./setup-letsencrypt.sh netmon.example.com < cloudflare-token
#
# Point netmon.example.com at the Pi's LAN address (A record, DNS only / grey cloud) first. The token
# needs Zone > DNS > Edit for that one zone. Let's Encrypt validates by DNS (a temporary TXT record via
# the Cloudflare API), so nothing on your network has to be reachable from the internet.
#
# This installs certbot and its Cloudflare plugin, then a timer that waits until the domain is live in
# public DNS, gets the certificate, and switches the dashboard to https://netmon.example.com (port 443,
# with ports 80 and 8080 redirecting to it). certbot renews it automatically after that.
set -euo pipefail
[[ $EUID -eq 0 ]] || { echo "run with sudo"; exit 1; }
[[ $# -eq 1 && $1 == *.*.* ]] || { echo "usage: sudo $0 netmon.example.com < token"; exit 1; }
DOMAIN=$1
APEX=${DOMAIN#*.}
IFS= read -r TOKEN || true
[[ -n ${TOKEN:-} ]] || { echo "pass the Cloudflare API token on stdin"; exit 1; }

DEBIAN_FRONTEND=noninteractive apt-get install -y -qq certbot python3-certbot-dns-cloudflare bind9-dnsutils >/dev/null

install -d -m 700 /etc/letsencrypt
( umask 077; printf 'dns_cloudflare_api_token = %s\n' "$TOKEN" > /etc/letsencrypt/cloudflare.ini )
unset TOKEN

# Let the dashboard (running as the netmon user) listen on 443 and 80
install -d /etc/systemd/system/netmon-web.service.d
cat > /etc/systemd/system/netmon-web.service.d/low-ports.conf <<'EOF'
[Service]
AmbientCapabilities=CAP_NET_BIND_SERVICE
CapabilityBoundingSet=CAP_NET_BIND_SERVICE
EOF

# Runs after every issue/renewal: copy the cert where netmon can read it, switch [web] to HTTPS, restart
cat > /usr/local/sbin/netmon-cert-deploy <<EOF
#!/bin/bash
set -euo pipefail
INI=/etc/netmon/netmon.ini
D=/etc/netmon/tls
LIVE=\${RENEWED_LINEAGE:-/etc/letsencrypt/live/$DOMAIN}
install -d -m 750 -o root -g netmon "\$D"
install -m 644 -o root -g netmon "\$LIVE/fullchain.pem" "\$D/le-fullchain.pem"
install -m 640 -o root -g netmon "\$LIVE/privkey.pem" "\$D/le-privkey.pem"
set_web() {
  grep -q '^\[web\]' "\$INI" || printf '\n[web]\n' >> "\$INI"
  if sed -n '/^\[web\]/,/^\[/p' "\$INI" | grep -q "^\$1 *="; then
    sed -i "/^\[web\]/,/^\[/ s|^\$1 *=.*|\$1 = \$2|" "\$INI"
  else
    sed -i "/^\[web\]/a \$1 = \$2" "\$INI"
  fi
}
set_web tls_cert "\$D/le-fullchain.pem"
set_web tls_key "\$D/le-privkey.pem"
set_web tls_ca ""
set_web port 443
set_web public_url "https://$DOMAIN"
set_web redirect_ports "80 8080"
systemctl daemon-reload
systemctl restart netmon-web
logger -t netmon-cert "deployed certificate for $DOMAIN"
EOF
chmod 755 /usr/local/sbin/netmon-cert-deploy

# Retries until the domain is delegated, then issues once and turns itself off
cat > /usr/local/sbin/netmon-cert-wait <<EOF
#!/bin/bash
set -uo pipefail
if [[ -f /etc/letsencrypt/live/$DOMAIN/fullchain.pem ]]; then
  systemctl disable --now netmon-cert-wait.timer; exit 0
fi
# Only try once public DNS sees the zone; failed validations count against Let's Encrypt rate limits
for r in 1.1.1.1 8.8.8.8; do
  [[ -n \$(dig +short +time=5 NS $APEX @\$r) ]] || { echo "$APEX not delegated yet (asked \$r)"; exit 0; }
done
certbot certonly --non-interactive --agree-tos --register-unsafely-without-email \\
  --dns-cloudflare --dns-cloudflare-credentials /etc/letsencrypt/cloudflare.ini \\
  --dns-cloudflare-propagation-seconds 30 \\
  --deploy-hook /usr/local/sbin/netmon-cert-deploy -d $DOMAIN \\
  && systemctl disable --now netmon-cert-wait.timer
EOF
chmod 755 /usr/local/sbin/netmon-cert-wait

cat > /etc/systemd/system/netmon-cert-wait.service <<'EOF'
[Unit]
Description=Get the netmon dashboard certificate once the domain is live
After=network-online.target
Wants=network-online.target

[Service]
Type=oneshot
ExecStart=/usr/local/sbin/netmon-cert-wait
EOF
cat > /etc/systemd/system/netmon-cert-wait.timer <<'EOF'
[Unit]
Description=Retry getting the netmon dashboard certificate every 20 minutes

[Timer]
OnActiveSec=10s
OnUnitActiveSec=20min

[Install]
WantedBy=timers.target
EOF
systemctl daemon-reload
systemctl enable --now netmon-cert-wait.timer certbot.timer >/dev/null 2>&1
echo "Waiting for $APEX to go live; follow with: journalctl -t netmon-cert -u netmon-cert-wait -f"
