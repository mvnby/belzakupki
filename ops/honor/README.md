# Private procurement proxy

The worker can route Goszakupki and IceTrade independently. Both settings default
to empty. The deployment uses the existing Docker network and a dedicated
userspace Tailscale node. There are no published Docker ports, host networking,
TUN devices or host route changes.

    belzakupki-worker-1 or belzakupki-api-1 → honor-proxy:3128 → tailscaled on loopback
        → Windows service on the HONOR Tailscale IPv4:3128 → procurement site

The relay checks each client against a single Docker DNS address on every
connection. Only the worker gets both destinations. The API must start
with an exact CONNECT to goszakupki.by:443. The Windows
service accepts only the configured BY node and checks the requested CONNECT
authority. Only goszakupki.by and icetrade.by on port 443 are accepted. It
rejects non-public IPv4 answers and dials the checked numeric address. TLS stays
between the HTTP client and the website. CONNECT does not inspect the encrypted
Host header or SNI. Only the worker and API should use this relay. HTTPX
revalidates each origin on redirects. A different host, including a subdomain,
fails closed. There is no automatic switch to direct access after a refusal.

## Build from this directory

Use the Go version from go.mod. Run the tests and cross-build on a trusted host.
Only the relay binary, Dockerfile, .dockerignore and compose.yaml are required on BY.

```sh
go test -race ./...
GOOS=windows GOARCH=amd64 CGO_ENABLED=0 go build -trimpath -o HonorProcurement.exe .
GOOS=linux GOARCH=amd64 CGO_ENABLED=0 go build -trimpath -o relay .
```

## BY

Place the deployment files in a private directory separate from the application
release tree. Supply HONOR_IP and BY_IP in its mode-0600 .env file. During first
enrollment BY_IP is only needed when starting the relay. The application network
belzakupki_default must exist. Run the interactive login privately. Treat the
Docker state volume and login URL as secrets.

```sh
docker compose up -d tailnet
docker exec belzakupki-honor-net tailscale --socket=/tmp/ts.sock up \
  --hostname=belzakupki-by --accept-routes=false --accept-dns=false --ssh=false --shields-up
docker exec belzakupki-honor-net tailscale --socket=/tmp/ts.sock ip -4
```

Set BY_IP to the reported address before building either side. Restrict
tailnet grants to the intended path. Keep node approvals and key expiry
under review. The proxy uses a separate Windows
firewall rule and source validation even when tailnet policy permits more.

```sh
docker compose up -d --no-deps --build relay
docker compose ps
```

Recreate the relay whenever replacing the tailnet container so it shares the
current network namespace. The relay uses Docker DNS for belzakupki-worker-1
and belzakupki-api-1. Check both names after any project rename or change in replica count.

## HONOR

Run the following on the build host with the two addresses exported.

```sh
python3 make_installer.py . "$HONOR_IP" "$BY_IP"
```

Transfer HonorProcurement.exe and PROXY-INSTALL.cmd together over a trusted
channel. Verify their hashes against the build host before running the installer
as administrator. The installer checks the binary digest, creates the
HonorProcurement service under LocalService, configures a Tailscale dependency
and recovery, and restricts the firewall rule to the two node addresses.
Existing installations are never overwritten. On a partial install inspect the
service, Program Files directory and firewall rule before retrying. The service
allows at most eight active tunnels, each limited to ten minutes. It records
availability and host names in the Windows Application log. Docker rotates
its own logs. The service manager attempts three restarts after failures.

## Enable and verify

Set GOSZAKUPKI_PROXY or ICETRADE_PROXY to http://honor-proxy:3128 in the
application environment only after checking that source. Follow the main
deployment guide for the reviewed release. Deploy the relay first. Both
worker and API receive the Goszakupki route. The API uses it for exact
procedure details and uncached original downloads, including verified GIAS
references. It never receives the IceTrade route. API and worker share
source cooldowns. No change to the Windows installation is required.

Check the worker's source status and Redis cooldown before a live test. Allow
only the normal unfiltered search to claim a recovery probe. Never delete the
pause or lease. A positive check requires a valid TLS chain and a non-empty
parsed result with external IDs. A TCP connection or status 200 alone does
not establish this. A CONNECT to example.invalid:443 from the worker must
return 403. The API must also get 403 for icetrade.by:443. Other containers
must fail before forwarding. Check the Windows
listener and the confirmed BY address while testing.

## Rollback

Clear the affected variable in the application's environment and deploy the
reviewed release again. Verify readiness and source health. Only then stop
the dedicated relay with `docker compose stop relay tailnet` in the proxy
directory. Preserve the state volume. To suspend the service on Windows, use
`Stop-Service HonorProcurement`, `Set-Service HonorProcurement -StartupType Disabled`
and `Disable-NetFirewallRule -Name HonorProcurement` from an elevated shell.
These commands do not change RDP or SSH.

## Optional battery warning on Windows

HonorBattery is independent of the proxy, Docker, the worker and any signed-in
desktop. The service reads GetSystemPowerStatus every 30 seconds. On battery
at or below 20% it sends one Russian Telegram warning about the planned 15%
hibernation. Windows power policy controls hibernation separately. Check it
before installation. Unknown samples and AC power never trigger a warning.
The local sent marker survives restarts. Two consecutive AC samples, or one
AC sample above 20%, rearm the alert. Network failures back off to two minutes
and honor Telegram retry_after. A lost acknowledgement can cause a duplicate.
Complete network loss through hibernation can prevent delivery.

Build from ops/honor with the same Go version as the proxy.

```sh
go test -race ./...
GOOS=windows GOARCH=amd64 go vet ./...
GOOS=windows GOARCH=amd64 CGO_ENABLED=0 go build -trimpath -o HonorBattery.exe ./battery
```

Transfer just the executable over a trusted channel and compare its SHA-256.
Running with `--check` only reads battery data. For setup, run the executable
without arguments as administrator in a Windows console. Enter the dedicated
alert bot token at the hidden prompt. Confirm the bot name and send the
displayed pairing code to its private chat, then press Enter. The installer
checks one pending batch without advancing the Telegram offset. With another
polling consumer, type ID instead and use a known private chat ID. With a
webhook, the installer skips polling automatically. It never changes webhook
settings. There is no polling after installation.

LocalService runs with the HonorBattery service SID. Machine DPAPI plus a
protected directory ACL restricts access to the bot settings. No inbound port
is needed. The service sends one installation test with the actual charge.
Check for READY, the message in the intended chat, the automatic startup
setting and the Application log source HonorBattery. No token, message content
or chat ID belongs in the logs. The test is not repeated on Windows restart.
After an incomplete setup inspect the service and its files before retrying.

To suspend alerts as administrator, stop HonorBattery and disable its startup.
To remove it or rotate credentials, stop and delete that service with sc.exe,
then remove only its installation directory under Program Files and the
HonorBattery Application event source. Reinstall with the new token if needed.
Leave HonorProcurement and other DevBot integrations unchanged.

## Availability alerts from BY

The [independent systemd monitor](watch/README.md) checks the HONOR Tailscale
peer every 30 seconds from BY. It can report outages while the laptop is off.
