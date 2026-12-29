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

## Procurement alerts on BY

Install this independent timer on the collector host with Docker and the
existing DevBot credential. No monitor requests reach procurement sites.
Once a minute a root probe executes one read-only Redis 7 script in
belzakupki-redis-1. It reads access flags, global search timestamps and the
depth of the Goszakupki and GIAS feeds. It never leases a probe or edits Redis.
Only the restricted systemd notifier sends messages. It keeps its own
incident state and delivery queue in /var/lib/source-watch.

- Goszakupki and IceTrade report an access restriction when probe-required
  exists, even on the first observation. The marker may carry a fixed
  diagnostic code for CAPTCHA, verification, HTTP 403 or 429, login,
  an unexpected redirect or an unrecognised listing. Older markers still
  trigger the generic alert. Each reason is reported once per open incident.
  An explicit CAPTCHA path, title or verification widget increments
  `captcha_detected`. The monitor never forwards a challenge URL or cookie.
  A later successful global search must be newer than
  the incident and any success seen while blocked, with both guard keys gone.
- All four sites report a stale global search after two hours. An empty
  successful search counts as fresh. Profile matches do not affect this test.
- A missing or unreadable source reports a monitoring problem after five
  minutes. Missing snapshots preserve active incidents. Restoring telemetry
  by itself does not prove that collection resumed.
- At page 30 of the 60-page limit, report possible delays once per feed
  for both Goszakupki and GIAS.
  If the 60-page cap is reached without finding the previous boundary,
  the committed feed timestamp last_gap triggers a separate warning once.
  A reset alone does not establish that the previous scan was complete.
- Pending notices retry in order, one per minute. Beyond 32 events a current
  summary replaces the backlog. A lost acknowledgement can cause duplicates.
  Both timers require BY to be running.

From the reviewed release directory on BY as root, install the files together.
The first run sends real alerts for existing issues to the paired chat.
There is no need to change the HONOR timer or restart the application.

```sh
set -eu
test "$(stat -c '%u:%g:%a' /etc/honor-watch/devbot.json)" = 0:0:600
install -d -m 0755 /opt/source-watch
install -m 0644 source_probe.py source_watch.py devbot.py watch.py /opt/source-watch/
install -m 0644 source-watch.service source-watch.timer /etc/systemd/system/
systemd-analyze verify /etc/systemd/system/source-watch.service /etc/systemd/system/source-watch.timer
systemctl daemon-reload
systemctl enable --now source-watch.timer
systemctl list-timers source-watch.timer --all
journalctl -u source-watch.service -n 16 --no-pager
```

Check for fresh successful checks and a draining pending count. A persistent
queue suggests Telegram delivery problems. To suspend this monitor only, use
`systemctl disable --now source-watch.timer` and `systemctl stop source-watch.service`.
Keep the shared credential in place. On rotation coordinate both timers.
