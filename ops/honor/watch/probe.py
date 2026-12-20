"""One fixed Docker operation. The notifier runs separately without Docker access."""
import ipaddress
import os
from pathlib import Path
import subprocess
import tempfile

SAMPLE = Path("/run/honor-watch.result")


def probe(address: str) -> str:
    try:
        if ipaddress.IPv4Address(address) not in ipaddress.ip_network("100.64.0.0/10"):
            return "local"
        result = subprocess.run(
            ["/usr/bin/docker", "exec", "belzakupki-honor-net", "tailscale",
             "--socket=/tmp/ts.sock", "ping", "--tsmp", "--until-direct=false",
             "--c=1", "--timeout=6s", address],
            stdin=subprocess.DEVNULL, capture_output=True, timeout=9, check=False,
        )
    except (ValueError, OSError, subprocess.TimeoutExpired):
        return "local"
    if result.returncode == 0 and result.stdout.startswith(b"pong from "):
        return "up"
    data = (result.stdout + result.stderr).lower()
    if b"timeout" in data or b"timed out" in data or b"no reply" in data or b"offline" in data:
        return "unreachable"
    return "local"


if __name__ == "__main__":
    sample = probe(os.environ.get("HONOR_IP", ""))
    # Use the host's root-owned /run, never a path controlled by the notifier.
    with tempfile.NamedTemporaryFile(dir=SAMPLE.parent, delete=False) as f:
        f.write(sample.encode("ascii"))
        os.fchmod(f.fileno(), 0o644)
    os.replace(f.name, SAMPLE)
