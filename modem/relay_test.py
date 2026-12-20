#!/usr/bin/env python3
# =========================================
# WINTEK SOLUTIONS
# Relay ON/OFF test for relay_server.py (EC200U, GPIO2)
# =========================================
#
# Connects to the device over TCP, switches the relay ON and OFF,
# and checks every reply ("RELAY:ON" / "RELAY:OFF").
# At the end the relay is put back in the state it started in.
#
# Usage:
#   python3 relay_test.py                      # 3 cycles, 2 s apart
#   python3 relay_test.py --cycles 10 --delay 1
#   python3 relay_test.py --host 2401:4900:9864:A48F::2 --port 5000
#
# Needs IPv6 to reach the device. If this PC has none, run it on the VM:
#   scp relay_test.py vultr-vm:/root/ && ssh vultr-vm python3 /root/relay_test.py

import argparse
import socket
import sys
import time

DEFAULT_HOST = "2401:4900:9864:A48F::2"
DEFAULT_PORT = 5000
TIMEOUT_S = 15  # same as the web app


def send_command(host, port, command):
    """Send one command on a new connection; return (reply, seconds)."""
    start = time.time()
    with socket.create_connection((host, port), timeout=TIMEOUT_S) as sock:
        sock.settimeout(TIMEOUT_S)
        sock.sendall(command.encode() + b"\n")
        data = b""
        while b"\n" not in data:
            chunk = sock.recv(256)
            if not chunk:
                break
            data += chunk
    return data.decode(errors="replace").strip(), time.time() - start


def check(host, port, command, expected):
    """Send a command, print the result, return True if the reply matches."""
    try:
        reply, secs = send_command(host, port, command)
    except (OSError, socket.timeout) as e:
        print("  %-6s -> ERROR: %s" % (command, e))
        return False
    ok = reply == expected
    print("  %-6s -> %-10s %5.2fs  %s" % (command, reply, secs, "OK" if ok else "FAIL (expected %s)" % expected))
    return ok


def main():
    p = argparse.ArgumentParser(description="Relay ON/OFF test")
    p.add_argument("--host", default=DEFAULT_HOST)
    p.add_argument("--port", type=int, default=DEFAULT_PORT)
    p.add_argument("--cycles", type=int, default=3, help="ON/OFF cycles (default 3)")
    p.add_argument("--delay", type=float, default=2.0, help="seconds between commands (default 2)")
    args = p.parse_args()

    print("Device: [%s]:%d" % (args.host, args.port))

    # Remember the starting state so we can restore it
    try:
        start_reply, secs = send_command(args.host, args.port, "STATUS")
    except (OSError, socket.timeout) as e:
        print("Cannot reach device: %s" % e)
        return 2
    print("Start state: %s (%.2fs)" % (start_reply, secs))
    if start_reply not in ("RELAY:ON", "RELAY:OFF"):
        print("Unexpected reply, stopping.")
        return 2

    passed = failed = 0
    for i in range(1, args.cycles + 1):
        print("Cycle %d/%d" % (i, args.cycles))
        for command, expected in (("ON", "RELAY:ON"), ("STATUS", "RELAY:ON"),
                                  ("OFF", "RELAY:OFF"), ("STATUS", "RELAY:OFF")):
            if check(args.host, args.port, command, expected):
                passed += 1
            else:
                failed += 1
            if command in ("ON", "OFF"):
                time.sleep(args.delay)

    # Restore the starting state
    restore = "ON" if start_reply == "RELAY:ON" else "OFF"
    print("Restoring start state:")
    check(args.host, args.port, restore, start_reply)

    print("Result: %d passed, %d failed" % (passed, failed))
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
