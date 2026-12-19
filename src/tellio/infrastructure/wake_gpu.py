"""Wake the GPU PC with Wake-on-LAN and wait until it answers SSH.

  python src/wake_gpu.py            # wake it (if needed) and wait, up to 5 minutes
  python src/wake_gpu.py --no-wait  # only send the wake signal

The magic packet is a UDP broadcast on the home network: 6 x FF, then the PC's MAC 16 times.
Only a machine on the same network can send it (the NAS), not one over Tailscale.
"""
import argparse
import socket
import subprocess
import sys
import time

from tellio.core.config import load_config


def ssh_ok(host):
    return subprocess.run(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=5", host, "true"],
                          capture_output=True).returncode == 0


def magic_packet(mac):
    raw = bytes.fromhex(mac.replace(":", "").replace("-", ""))
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        for addr in ("255.255.255.255", "192.168.31.255"):  # all networks, and the home network itself
            s.sendto(b"\xff" * 6 + raw * 16, (addr, 9))


def main():
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--no-wait", action="store_true", help="only send the wake signal")
    p.add_argument("--timeout", type=int, default=300, help="seconds to wait for SSH")
    args = p.parse_args()
    cfg = load_config("gpu.json")
    if ssh_ok(cfg["ssh"]):
        print("GPU PC is already on")
        return
    magic_packet(cfg["mac"])
    print(f"wake signal sent to {cfg['mac']}")
    if args.no_wait:
        return
    start = time.time()
    while time.time() - start < args.timeout:
        time.sleep(10)
        if ssh_ok(cfg["ssh"]):
            print(f"GPU PC is up after {time.time() - start:.0f} s")
            return
    sys.exit(f"GPU PC did not answer SSH within {args.timeout} s: check its BIOS wake setting, or press the power button")


if __name__ == "__main__":
    main()
