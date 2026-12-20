# =========================================
# WINTEK SOLUTIONS
# EC200U-CN IPv6 TCP RELAY CONTROL SERVER  (main.py)
# =========================================
#
# Any text received over TCP is treated as a command for the
# relay on GPIO2:
#   ON  / 1 / OPEN    -> relay ON
#   OFF / 0 / CLOSE   -> relay OFF
#   STATUS / ?        -> report state, no change
#   TOGGLE            -> flip the relay (ignored if it switched < 1 s ago)
#   anything else     -> "ERROR: UNKNOWN COMMAND", relay not touched
# Every command gets a one-line reply: "RELAY:ON" or "RELAY:OFF".
# A client can send several commands (one per line) on one connection.
# Prefer ON/OFF over TOGGLE: sending ON twice is harmless, TOGGLE twice
# switches the relay back.
#
# Reliability:
#   - Relay state is saved to flash on every change and restored at
#     boot, so it comes back the same after a power cut or restart.
#   - Watchdog (WDT) resets the module if the main loop hangs.
#   - The module restarts itself if IPv6 does not come up, or the
#     server keeps failing.
#   - Press Ctrl+C during the 5 s boot delay (or any time) to stop
#     the server and get the REPL; the watchdog is stopped too.

import usocket
import dataCall
import utime
import uos
import gc
from machine import Pin, WDT
from misc import Power

# ---------------- settings ----------------
PORT = 5000
RECV_SIZE = 128

BOOT_DELAY_S = 5            # time to press Ctrl+C before the server starts
WDT_PERIOD_S = 60           # watchdog resets the module if not fed this long
ACCEPT_TIMEOUT_S = 10       # accept() wakes this often to feed the watchdog
CLIENT_TIMEOUT_S = 10       # drop a client that goes quiet this long
NETWORK_POLL_S = 2          # how often to check for the data call
NETWORK_RESTART_S = 300     # restart module if no IPv6 for this long
RETRY_DELAY_S = 5           # pause before rebinding after a server error
MAX_SERVER_ERRORS = 10      # restart module after this many errors in a row

STATE_FILE = "/usr/relay_state.txt"
STATE_TMP = "/usr/relay_state.tmp"

RELAY_ON = 1                # set to 0 if the relay module is active-low
LED_ON = 1                  # set to 0 if the LED is wired active-low

ON_WORDS = (b"ON", b"1", b"OPEN", b"RELAY_ON")
OFF_WORDS = (b"OFF", b"0", b"CLOSE", b"RELAY_OFF")
STATUS_WORDS = (b"STATUS", b"?", b"GET_STATUS")
TOGGLE_WORDS = (b"TOGGLE",)

TOGGLE_GUARD_MS = 1000      # ignore a TOGGLE this soon after any switch
LINE_WAIT_MS = 500          # wait this long for the rest of a line
MAX_LINE = 64               # longer text without a line ending is junk

wdt = None
last_switch_ms = None       # ticks_ms() of the last real relay change


# ---------------- helpers ----------------

def safe_call(fn):
    try:
        return fn()
    except Exception as e:
        print("Diagnostic error:", e)
        return None


def feed():
    if wdt is not None:
        try:
            wdt.feed()
        except Exception as e:
            print("WDT feed failed:", e)


def sleep_fed(seconds):
    # Sleep while keeping the watchdog fed
    for _ in range(int(seconds)):
        feed()
        utime.sleep(1)
    feed()


def restart(reason):
    print("RESTARTING MODULE:", reason)
    utime.sleep(1)
    Power.powerRestart()


# ---------------- saved relay state ----------------

def read_state_file(path):
    try:
        with open(path, "r") as f:
            text = f.read().strip()
        if text == "1":
            return True
        if text == "0":
            return False
    except Exception:
        pass
    return None


def load_state():
    # Main file first; the temp file covers a power cut mid-save
    for path in (STATE_FILE, STATE_TMP):
        state = read_state_file(path)
        if state is not None:
            return state
    return False            # nothing saved yet: start OFF


def save_state(on):
    # Write to a temp file, then swap it in, so a power cut while
    # saving never leaves a broken file.
    try:
        with open(STATE_TMP, "w") as f:
            f.write("1" if on else "0")
        try:
            uos.remove(STATE_FILE)
        except Exception:
            pass
        uos.rename(STATE_TMP, STATE_FILE)
    except Exception as e:
        print("STATE SAVE FAILED:", e)


# ---------------- GPIO ----------------

relay_state = load_state()

try:
    # Start the pin straight at the saved level (no OFF->ON blip)
    relay = Pin(Pin.GPIO2, Pin.OUT, Pin.PULL_DISABLE,
                RELAY_ON if relay_state else 1 - RELAY_ON)
except Exception as e:
    relay = None
    print("GPIO2 relay init failed:", e)

try:
    conn_led = Pin(Pin.GPIO8, Pin.OUT, Pin.PULL_DISABLE, 1 - LED_ON)
except Exception as e:
    conn_led = None
    print("GPIO8 LED init failed:", e)


def set_conn_led(on):
    if conn_led is None:
        return
    try:
        conn_led.write(LED_ON if on else 1 - LED_ON)
    except Exception as e:
        print("GPIO8 LED write failed:", e)


def set_relay(on):
    global relay_state, last_switch_ms

    if relay is None:
        raise Exception("Relay GPIO not available")

    relay.write(RELAY_ON if on else 1 - RELAY_ON)

    if on != relay_state:       # only log/save when it really changes
        print("RELAY", "ON" if on else "OFF")
        relay_state = on
        last_switch_ms = utime.ticks_ms()
        save_state(on)
    else:
        print("RELAY already", "ON" if on else "OFF")


def state_text():
    return b"RELAY:ON\n" if relay_state else b"RELAY:OFF\n"


def run_command(cmd):
    # cmd: stripped, upper-cased bytes. Returns the reply bytes.
    if cmd in ON_WORDS:
        set_relay(True)
    elif cmd in OFF_WORDS:
        set_relay(False)
    elif cmd in STATUS_WORDS:
        pass
    elif cmd in TOGGLE_WORDS:
        if (last_switch_ms is not None and
                utime.ticks_diff(utime.ticks_ms(), last_switch_ms) < TOGGLE_GUARD_MS):
            print("TOGGLE ignored (switched < %d ms ago)" % TOGGLE_GUARD_MS)
        else:
            set_relay(not relay_state)
    else:
        print("UNKNOWN COMMAND, relay not changed")
        return b"ERROR: UNKNOWN COMMAND\n"

    return state_text()


# ---------------- network ----------------

def send_all(sock, payload):
    total = 0
    while total < len(payload):
        n = sock.send(payload[total:])
        if n is None or n <= 0:
            raise Exception("Socket send failed")
        total += n
    return total


def get_ipv6():
    # Returns the active IPv6 address, or None if the data call is down
    info = safe_call(lambda: dataCall.getInfo(1, 1))

    if isinstance(info, tuple) and len(info) >= 3:
        ip = info[2]
        if ip[0] == 1 and ip[2]:
            return ip[2]

    return None


def wait_for_ipv6():
    started = utime.ticks_ms()

    while True:
        feed()
        ipv6 = get_ipv6()
        if ipv6:
            return ipv6

        waited = utime.ticks_diff(utime.ticks_ms(), started) // 1000
        if waited >= NETWORK_RESTART_S:
            restart("no IPv6 for %d s" % waited)

        print("Waiting for IPv6 PDP...", waited, "s")
        sleep_fed(NETWORK_POLL_S)


def recv_some(client):
    # Returns data, b"" if the client closed, or None on timeout.
    try:
        data = client.recv(RECV_SIZE)
    except OSError as e:
        code = e.args[0] if e.args else None
        # QuecPython raises ENOTCONN (107) / ECONNRESET (104) instead
        # of returning b"" when the client has already closed.
        if code in (104, 107):
            return b""
        if code in (11, 110, 116) or "timed out" in str(e):
            return None
        raise
    return data.replace(b"\r", b"\n") if data else b""


def process_line(client, line):
    cmd = line.strip().upper()
    if not cmd:
        return

    print("COMMAND:", cmd)

    try:
        reply = run_command(cmd)
    except Exception as e:
        print("RELAY ERROR:", e)
        reply = b"ERROR: RELAY FAILED\n"

    try:
        send_all(client, reply)
        print("REPLY:", reply.strip())
    except Exception as e:
        print("REPLY NOT SENT (client gone):", e)


def handle_client(client):
    # Commands end with a newline. A command is only run once its whole
    # line has arrived, so a command split over two TCP packets
    # (e.g. "TOG" + "GLE\n") runs once, not twice. Text without a
    # newline is run after LINE_WAIT_MS of silence or when the client
    # closes, for simple clients that send no line ending.
    buf = b""

    while True:
        feed()
        data = recv_some(client)

        if data is None:
            print("CLIENT TIMEOUT")
            return

        closed = (data == b"")
        buf += data

        if not closed and b"\n" not in buf:
            if len(buf) > MAX_LINE:
                print("DROPPED junk without line ending")
                buf = b""
                continue

            # Give the rest of the line a moment to arrive
            client.settimeout(LINE_WAIT_MS / 1000)
            try:
                more = recv_some(client)
            finally:
                client.settimeout(CLIENT_TIMEOUT_S)

            if more:
                buf += more
                if b"\n" not in buf:
                    continue         # still mid-line; keep reading
            else:
                closed = (more == b"")
                buf += b"\n"         # silence or close: line is complete

        if closed and buf.strip() and not buf.endswith(b"\n"):
            buf += b"\n"             # run a last command sent without newline

        parts = buf.split(b"\n")
        buf = parts[-1]              # keep any unfinished line
        for line in parts[:-1]:
            process_line(client, line)

        if closed:
            return


def serve(ipv6):
    # Runs until the socket fails or the IPv6 address changes,
    # then raises so main() can rebind.
    server = usocket.socket(
        usocket.AF_INET6,
        usocket.SOCK_STREAM,
        usocket.IPPROTO_TCP_SER
    )

    try:
        server.bind((ipv6, PORT))
        server.listen(1)
        server.settimeout(ACCEPT_TIMEOUT_S)

        print("IPv6:", ipv6)
        print("Port:", PORT)
        print("RELAY SERVER READY")

        while True:
            feed()
            print("\nWaiting for client...")
            started = utime.ticks_ms()

            try:
                client, address, remote_port = server.accept()

            except Exception as e:
                feed()
                if get_ipv6() != ipv6:
                    raise Exception("IPv6 address changed or PDP lost")

                elapsed = utime.ticks_diff(utime.ticks_ms(), started)
                if elapsed < (ACCEPT_TIMEOUT_S - 1) * 1000:
                    raise e          # real error, not just the timeout

                continue

            set_conn_led(True)
            print("CONNECTED:", address, remote_port)

            try:
                client.settimeout(CLIENT_TIMEOUT_S)
                handle_client(client)

            except Exception as e:
                print("CLIENT ERROR:", e)

            finally:
                try:
                    client.close()
                except:
                    pass

                set_conn_led(False)
                print("CLIENT CLOSED")
                gc.collect()

    finally:
        set_conn_led(False)
        try:
            server.close()
        except:
            pass


# ---------------- main ----------------

def main():
    global wdt

    print("\n===================================")
    print(" WINTEK IPv6 RELAY CONTROL (GPIO2)")
    print("===================================")
    print("Power-on reason:", safe_call(Power.powerOnReason))
    print("Restored relay state:", "ON" if relay_state else "OFF")

    # Make sure the restored state is really on the pin
    safe_call(lambda: set_relay(relay_state))

    # Keep the data call coming back by itself after drops
    safe_call(lambda: dataCall.setAutoActivate(1, 1))
    safe_call(lambda: dataCall.setAutoConnect(1, 1))

    print("Starting in %d s (Ctrl+C to stop)..." % BOOT_DELAY_S)
    utime.sleep(BOOT_DELAY_S)

    try:
        wdt = WDT(WDT_PERIOD_S)
        print("Watchdog ON (%d s)" % WDT_PERIOD_S)
    except Exception as e:
        wdt = None
        print("Watchdog init failed:", e)

    errors = 0

    try:
        while True:
            started = utime.ticks_ms()
            try:
                serve(wait_for_ipv6())
                errors = 0

            except KeyboardInterrupt:
                raise

            except Exception as e:
                # Only count errors that come close together; a server
                # that ran fine for a while starts the count again.
                if utime.ticks_diff(utime.ticks_ms(), started) > 120000:
                    errors = 0
                errors += 1
                print("SERVER ERROR (%d/%d):" % (errors, MAX_SERVER_ERRORS), e)

                if errors >= MAX_SERVER_ERRORS:
                    restart("too many server errors")

            print("Restarting server in", RETRY_DELAY_S, "s")
            sleep_fed(RETRY_DELAY_S)

    except KeyboardInterrupt:
        if wdt is not None:
            safe_call(wdt.stop)
            print("Watchdog stopped")
        print("Stopped")


main()
