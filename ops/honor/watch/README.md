# HONOR reachability from BY

Every 30 seconds a short root probe runs one TSMP ping via the existing
`belzakupki-honor-net` container. It checks the peer through Tailscale without
sending requests to procurement sites. A successful ping does not guarantee
proxy, worker or site health. No desktop session or Mac is needed.

After three unsuccessful checks the private chat gets one alert. A local
probe error in that streak produces an "unknown" warning instead of claiming
the peer is down. Two consecutive replies close the incident and report the
approximate interval between the first missed reply and first success.
Healthy startup is silent. The notifier runs as a dynamic user. State and up
to 32 queued events survive reboots under /var/lib/honor-watch. Failed sends
retry with backoff and respect Telegram retry_after. An ambiguous timeout can
lead to a duplicate. BY cannot report its own outage.

## Install on the systemd host

Use Python 3.12 and systemd with LoadCredential. Confirm Docker, the container,
and the bot's HTTPS connectivity. /opt/honor-egress/.env must be root-controlled
and contain only HONOR_IP and BY_IP. Run as root on BY.

```sh
install -d -m 0700 /etc/honor-watch
```

For initial setup use the trusted root SSH alias mvn-api-by on the Mac.
The alert bot must have no webhook or competing polling process. From this
directory run the following command and follow the two dialogs.

```sh
ulimit -c 0
python3 -E -s -B pair_mac.py
```

The helper verifies @mvnby_dev_bot, reads one batch of pending updates without
advancing the offset and matches a random code sent in a private chat. It
streams the token and destination over SSH to a new root-only file on BY.
Never print this file or put the token into the repository or command line.
For rotation stop the timer and service, secure the old credential separately
and repeat provisioning with a new token. Coordinate with other alert senders.

From a trusted copy of this directory on BY, as root, install only the monitor.
No application deployment or network changes are needed.

```sh
set -eu
test "$(stat -c '%u:%g:%a' /etc/honor-watch/devbot.json)" = 0:0:600
install -d -m 0755 /opt/honor-watch
install -m 0644 probe.py devbot.py watch.py /opt/honor-watch/
install -m 0644 honor-watch.service honor-watch.timer /etc/systemd/system/
systemd-analyze verify /etc/systemd/system/honor-watch.service /etc/systemd/system/honor-watch.timer
systemctl daemon-reload
systemctl start honor-watch.service
journalctl -u honor-watch.service -n 8 --no-pager
```

Confirm sample=up before enabling unattended checks.

```sh
systemctl enable --now honor-watch.timer
systemctl list-timers honor-watch.timer --all
journalctl -u honor-watch.service --since '5 min ago'
```

The service exits after each check. Watch the timer and inspect the journal
for sample, incident and pending counts. Only with recipient approval, run
this once to send two clearly marked simulated transitions using isolated
state. Check the journal before any retry if interrupted.

```sh
systemd-run --unit=honor-watch-test --wait --collect -p Type=oneshot \
  -p DynamicUser=yes -p PrivateTmp=yes -p ProtectSystem=strict -p LimitCORE=0 \
  -p LoadCredential=devbot.json:/etc/honor-watch/devbot.json \
  /usr/bin/python3 -E -s -B /opt/honor-watch/watch.py --test-pair
journalctl -u honor-watch-test.service -n 10 --no-pager
```

To suspend monitoring, run `systemctl disable --now honor-watch.timer` and
`systemctl stop honor-watch.service`. This preserves credentials, incident
state and the existing Docker and Windows services.
