# =========================================
# WINTEK SOLUTIONS
# EC200U on-device relay ON/OFF test (QuecPython)
# =========================================
#
# Runs ON the EC200U. Drives the relay on GPIO2 directly
# (no network), reads the pin back after each switch, and
# leaves the relay OFF at the end.
#
# Copy to /usr/ and run from the REPL:
#   >>> import example
#   >>> example.exec('/usr/relay_test_device.py')
#
# For testing over the network from a PC or the VM, use relay_test.py.

import utime
from machine import Pin

CYCLES = 3              # number of ON/OFF cycles
DELAY_S = 2             # seconds to hold each state
RELAY_ON = 1            # same as relay_server.py; 0 if the relay module is active-low


def set_relay(relay, on):
    relay.write(RELAY_ON if on else 1 - RELAY_ON)
    utime.sleep_ms(50)
    return relay.read() == (RELAY_ON if on else 1 - RELAY_ON)


def main():
    print("=" * 40)
    print(" RELAY ON/OFF TEST (GPIO2)")
    print(" cycles: %d, delay: %d s" % (CYCLES, DELAY_S))
    print("=" * 40)

    try:
        relay = Pin(Pin.GPIO2, Pin.OUT, Pin.PULL_DISABLE, 1 - RELAY_ON)
    except Exception as e:
        print("GPIO2 init failed:", e)
        return

    passed = 0
    failed = 0
    for i in range(1, CYCLES + 1):
        for on in (True, False):
            ok = set_relay(relay, on)
            print("Cycle %d/%d  %-3s  pin=%d  %s" % (
                i, CYCLES, "ON" if on else "OFF", relay.read(), "OK" if ok else "FAIL"))
            if ok:
                passed += 1
            else:
                failed += 1
            utime.sleep(DELAY_S)

    set_relay(relay, False)
    print("Relay left OFF")
    print("Result: %d passed, %d failed" % (passed, failed))


main()
