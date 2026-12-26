# netmon

Home internet monitor for a Cisco Meraki MX. Logs outages, packet loss, latency, bandwidth use, and real speed tests to SQLite, and sends push (and email) alerts through [ntfy](https://ntfy.sh).

Runs on **macOS** (launchd) or **Raspberry Pi / Linux** (systemd). Python 3.8+ standard library only.

## What it collects

| Data | Source | Default interval |
|---|---|---|
| Up/down state | local ping to 1.1.1.1, 8.8.8.8, 9.9.9.9 | 10 s |
| WAN loss, latency, jitter | Meraki API (backfills 30 days on first run) | 10 min |
| Bandwidth used | Meraki API | 10 min |
| Uplink status, public IP changes | Meraki API | 10 min |
| Download/upload speed | `networkQuality` (macOS) or `speedtest-cli` (Linux) | 60 min |

Outages are classified as **WAN** (router reachable, internet not) or **LAN** (router unreachable).

## Alerts

- "Internet is back" with the outage duration, queued during the outage and sent on recovery
- Public IP changes (often an ISP line reset)
- Slow speed tests, if you set your plan's speeds
- A daily report

Push alerts go to an ntfy topic. To also get recovery alerts and the daily report by email, you need a free ntfy.sh account: verify your email under Account, create an access token, and set `ntfy_token` and `email`. ntfy.sh doesn't send email for anonymous users, and free accounts get 5 emails a day.

## Install

1. Create a Meraki API key (Dashboard > My profile > API access). Read-only access is enough.
2. `cp netmon.example.ini netmon.ini` and set `serial` to your MX serial, plus `ntfy_url` and optionally `email`. Use a long random ntfy topic: anyone who knows it can read and send your alerts.
3. Install. The script detects the OS:
   - macOS: `./install.sh`
   - Raspberry Pi / Linux: `sudo ./install.sh`
4. Run `netmon test-alert` to confirm notifications arrive.

The installer asks for the API key and stores it outside the repo (`~/.meraki_key` on macOS, `/etc/netmon/env` on Linux).

## Dashboard

On Linux the installer also starts `netmon-web`, a read-only page at `http://<pi-address>:8080/` with uptime, latency, packet loss, speed tests, daily data use, outages and events for 24 hours to 90 days. It needs no internet access, so it still works during an outage. It has no login, so it's visible to anyone on your LAN. On macOS, run `netmon serve` to start it by hand.

### HTTPS

**With a domain on Cloudflare (recommended, no warnings on any device):** add an A record such as `netmon.example.com` pointing to the Pi's LAN address (DNS only, grey cloud), create an API token with Zone > DNS > Edit for that zone, then run `sudo ./setup-letsencrypt.sh netmon.example.com < token-file`. It installs certbot, waits until the domain is live in public DNS, gets a Let's Encrypt certificate by DNS validation (nothing is exposed to the internet), and moves the dashboard to `https://netmon.example.com` with ports 80 and 8080 redirecting there. certbot renews it automatically.

**Without a domain:** `sudo ./make-cert.sh <pi-address> [more addresses or names]` creates a private certificate authority for your home network and an HTTPS certificate for the dashboard, then switches the dashboard to HTTPS on the same port. The CA's name constraints only allow the /24 networks and names you pass, so it can't be used to impersonate other sites. Install the CA once on each device from `https://<pi-address>:8080/ca.crt`:

- macOS: open the file, add it to the System keychain, then set "When using this certificate" to Always Trust.
- iPhone/iPad: open the link in Safari, install the profile in Settings, then turn on full trust under Settings > General > About > Certificate Trust Settings.
- Android: Settings > Security > Encryption & credentials > Install a certificate > CA certificate.

Re-run the script to renew the certificate (it lasts 825 days, the most Apple devices accept).

Data older than `retention_days` (default 90) is deleted once a day. Use `netmon import other.db` to merge Meraki history from another netmon database, for example when moving from a Mac to a Pi.

## Usage

```
netmon report [--days N] [--sync]     outages, uptime, latency, data used, speeds
netmon export outages > outages.csv   CSV export: outages, speedtests, loss_latency, usage, events
netmon test-alert                     send a test notification
netmon serve [--port N]               start the dashboard by hand
netmon import other.db                merge loss/latency and usage history from another netmon database
```

Logs: `tail -f ~/Library/Logs/netmon.log` (macOS) or `journalctl -u netmon -f` (Linux).
