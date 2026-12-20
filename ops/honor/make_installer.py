"""Bundle the reviewed PowerShell commands for one interactive UAC launch."""
import argparse
import hashlib
from ipaddress import IPv4Address, IPv4Network
from pathlib import Path

parser = argparse.ArgumentParser()
parser.add_argument("binary_dir", type=Path)
parser.add_argument("honor", type=IPv4Address)
parser.add_argument("client", type=IPv4Address)
args = parser.parse_args()
network = IPv4Network("100.64.0.0/10")
if args.honor == args.client or not all(a in network for a in (args.honor, args.client)):
    parser.error("two different Tailscale addresses required")
digest = hashlib.sha256((args.binary_dir / "HonorProcurement.exe").read_bytes()).hexdigest()
lines = Path(__file__).with_name("install.ps1").read_text().splitlines()
body = "; ".join(s.strip() for s in lines if s.strip() and not s.startswith(("#", "param(")))
body = body.replace("{; ", "{ ").replace("; } catch", " } catch")
body = f"$HonorIP='{args.honor}'; $ClientIP='{args.client}'; $Digest='{digest}'; " + body
if len(body) > 7800 or any(c in body for c in '"%\r\n'):
    raise ValueError("unsafe command line")
batch = [
    "@echo off",
    "setlocal DisableDelayedExpansion",
    'set "HONOR_HOME=%~dp0"',
    'cd /d "%SystemRoot%\\System32"',
    '"%SystemRoot%\\System32\\WindowsPowerShell\\v1.0\\powershell.exe" -NoLogo -NoProfile -NonInteractive -Command "' + body + '"',
    "pause",
]
(args.binary_dir / "PROXY-INSTALL.cmd").write_bytes(("\r\n".join(batch)+"\r\n").encode("ascii"))
