#!/usr/bin/env python3
"""
MNM MAVLink serial splitter  (same idea, same ports as before)

    Flight controller  <-- SERIAL_PORT @ BAUD_RATE -->  mav_splitter
                                                        |-> UDP 127.0.0.1:14550  (esc_forwarder.py)
                                                        |-> UDP 127.0.0.1:14551  (run.py)

  * Bytes from the FC are copied UNCHANGED to every UDP output.
  * Bytes sent back by any output (commands) are written to the FC.
  * Each output has its own socket, so replies go back to the right script.

What it tells you in the log  (sudo journalctl -u <service> -f):
  [OK]     serial port opened, FC found (system id, vehicle, firmware, mode, armed)
  [ERROR]  serial port missing / no permission / busy  -> with the likely fix
  [WARN]   no bytes from the FC (power / wiring / TX-RX swapped)
  [WARN]   bytes arrive but they are not MAVLink        (wrong baud / SERIALx_PROTOCOL)
  [WARN]   heartbeat lost / back                       (FC reboot, cable)
  [WARN]   an output script is not running             (nobody listening on 14550 / 14551)
  [FC]     STATUSTEXT messages from ArduPilot          (PreArm errors, GPS messages...)
  [STATUS] one line every STATUS_INTERVAL_S seconds with everything at a glance
The splitter only READS the MAVLink stream to produce these messages; it never changes it.
"""
import errno
import select
import socket
import sys
import time

import serial

try:
    sys.stdout.reconfigure(line_buffering=True)
    sys.stderr.reconfigure(line_buffering=True)
except AttributeError:
    pass

try:  # MAVLink 2 parser (also understands MAVLink 1). Used only for diagnostics.
    from pymavlink.dialects.v20 import ardupilotmega as mavlink
    from pymavlink import mavutil
except ImportError:
    mavlink = None
    mavutil = None

# ==============================================================================
# CONFIGURATION  (edit here, then: sudo systemctl restart <splitter service>)
# ==============================================================================
SERIAL_PORT = '/dev/ttyTHS1'
BAUD_RATE = 115200
UDP_TARGETS = [
    # (ip,         port,  name shown in the log)
    ('127.0.0.1', 14550, 'esc_forwarder'),
    ('127.0.0.1', 14551, 'run.py'),
]

FC_SILENCE_WARN_S = 3.0      # no bytes at all from the FC for this long -> warning
HEARTBEAT_LOST_S = 3.0       # no FC heartbeat for this long -> warning (FC sends 1 per second)
NOT_MAVLINK_WARN_S = 5.0     # bytes arrive but no valid MAVLink for this long -> wrong baud/protocol
STATUS_INTERVAL_S = 10.0     # summary line every N seconds
SERIAL_RETRY_S = 2.0         # wait between attempts to (re)open the serial port
BUFFER_SIZE = 4096

GPS_FIX_NAMES = {0: "NO_GPS", 1: "NO_FIX", 2: "2D_LOCK", 3: "3D_LOCK", 4: "DGPS",
                 5: "RTK_FLOAT", 6: "RTK_FIXED", 7: "STATIC", 8: "PPP"}


def log(level, msg):
    print(f"[{level}] {msg}", flush=True)


# ==============================================================================
# Passive MAVLink monitor (diagnostics only)
# ==============================================================================
class FcMonitor:
    def __init__(self):
        self.parser = None
        if mavlink is not None:
            self.parser = mavlink.MAVLink(None)
            self.parser.robust_parsing = True
        self.reset()

    def reset(self):
        self.last_byte = None          # monotonic time of last byte from FC
        self.last_valid_msg = None     # last valid MAVLink message (any)
        self.first_byte_no_valid = None
        self.last_hb = None            # last FC heartbeat
        self.hb_lost = False
        self.not_mavlink_warned = False
        self.silent_warned = False
        self.fc_desc = None            # "sys 1, ArduPlane, FIXED_WING"
        self.mode = "?"
        self.armed = None
        self.gps = None                # (fix_name, sats, hdop)
        self.gps_time = None
        self.bytes_rx = 0
        self.msgs_rx = 0
        self.bad_rx = 0

    # ------------------------------------------------------------------ input
    def feed(self, data, now):
        self.last_byte = now
        self.bytes_rx += len(data)
        if self.silent_warned:
            self.silent_warned = False
            log("OK", "Bytes from the flight controller are arriving again.")
        if self.parser is None:
            return
        try:
            msgs = self.parser.parse_buffer(data) or []
        except Exception:  # noqa: BLE001 - never let diagnostics break forwarding
            self.bad_rx += 1
            return
        for m in msgs:
            if m.get_type() == 'BAD_DATA':
                self.bad_rx += 1
                continue
            self.msgs_rx += 1
            self.last_valid_msg = now
            self.first_byte_no_valid = None
            if self.not_mavlink_warned:
                self.not_mavlink_warned = False
                log("OK", "Valid MAVLink is arriving now.")
            self._handle(m, now)

    def _handle(self, m, now):
        t = m.get_type()
        comp = m.get_srcComponent()
        if t == 'HEARTBEAT' and comp == mavlink.MAV_COMP_ID_AUTOPILOT1 \
                and m.autopilot != mavlink.MAV_AUTOPILOT_INVALID:
            self.last_hb = now
            self.armed = bool(m.base_mode & mavlink.MAV_MODE_FLAG_SAFETY_ARMED)
            try:
                self.mode = mavutil.mode_string_v10(m)
            except Exception:  # noqa: BLE001
                self.mode = str(m.custom_mode)
            desc = (f"sys {m.get_srcSystem()}, {_enum('MAV_AUTOPILOT', m.autopilot)}, "
                    f"{_enum('MAV_TYPE', m.type)}")
            if self.fc_desc is None:
                log("OK", f"Flight controller FOUND: {desc}, mode {self.mode}, "
                          f"{'ARMED' if self.armed else 'disarmed'}")
            elif self.hb_lost:
                log("OK", f"Flight controller heartbeat is BACK ({desc}).")
            self.fc_desc = desc
            self.hb_lost = False
        elif t == 'GPS_RAW_INT' and comp == mavlink.MAV_COMP_ID_AUTOPILOT1:
            fix = GPS_FIX_NAMES.get(m.fix_type, f"FIX_{m.fix_type}")
            sats = m.satellites_visible if m.satellites_visible != 255 else -1
            hdop = m.eph / 100.0 if m.eph != 65535 else -1.0
            if self.gps is None or self.gps[0] != fix:
                log("FC", f"GPS fix: {fix} ({sats} satellites, HDOP {hdop:.2f})")
            self.gps = (fix, sats, hdop)
            self.gps_time = now
        elif t == 'STATUSTEXT':
            text = m.text if isinstance(m.text, str) else m.text.decode(errors='replace')
            log("FC", f"{_enum('MAV_SEVERITY', m.severity)}: {text.strip()}")

    # ------------------------------------------------------------------ checks
    def check(self, now, port_open_time):
        start = port_open_time
        # 1. nothing at all from the FC
        ref = self.last_byte or start
        if now - ref > FC_SILENCE_WARN_S and not self.silent_warned:
            self.silent_warned = True
            log("WARN", f"NO bytes from the flight controller for {FC_SILENCE_WARN_S:.0f}s on {SERIAL_PORT}. "
                        f"Check: FC powered, cable, TX->RX / RX->TX crossed, GND connected, "
                        f"SERIALx_PROTOCOL=2 (MAVLink2) on that FC port.")
        if self.parser is None:
            return
        # 2. bytes, but not MAVLink
        if self.last_byte and (self.last_valid_msg is None or self.last_byte - self.last_valid_msg > 1.0):
            if self.first_byte_no_valid is None:
                self.first_byte_no_valid = now
            elif now - self.first_byte_no_valid > NOT_MAVLINK_WARN_S and not self.not_mavlink_warned:
                self.not_mavlink_warned = True
                log("WARN", f"Bytes arrive from the FC but they are NOT valid MAVLink. Most likely the "
                            f"baud rate does not match (here {BAUD_RATE}; FC parameter SERIALx_BAUD) "
                            f"or SERIALx_PROTOCOL is not MAVLink (1 or 2).")
        # 3. heartbeat lost
        if self.last_hb and now - self.last_hb > HEARTBEAT_LOST_S and not self.hb_lost:
            self.hb_lost = True
            log("WARN", f"Flight controller heartbeat LOST ({now - self.last_hb:.0f}s). "
                        f"FC rebooting, cable loose, or FC stopped sending on this port.")

    def status_text(self, now, interval):
        if self.last_hb is None:
            fc = "NOT FOUND (no heartbeat yet)"
        elif self.hb_lost:
            fc = f"LOST (last heartbeat {now - self.last_hb:.0f}s ago)"
        else:
            fc = (f"OK ({self.fc_desc}, mode {self.mode}, {'ARMED' if self.armed else 'disarmed'}, "
                  f"HB {now - self.last_hb:.1f}s ago)")
        if self.gps is None:
            gps = "no GPS_RAW_INT yet (run.py requests it)"
        else:
            age = now - self.gps_time
            gps = f"{self.gps[0]}, {self.gps[1]} sats, HDOP {self.gps[2]:.2f}" + (
                f" (old: {age:.0f}s)" if age > 5 else "")
        rate = self.bytes_rx / interval
        text = (f"FC: {fc} | GPS: {gps} | rx {rate / 1024:.1f} KB/s, "
                f"{self.msgs_rx / interval:.0f} msg/s, bad {self.bad_rx}")
        self.bytes_rx = self.msgs_rx = self.bad_rx = 0
        return text


def _enum(name, value):
    try:
        return mavlink.enums[name][value].name.replace(name + "_", "")
    except Exception:  # noqa: BLE001
        return str(value)


# ==============================================================================
# Serial
# ==============================================================================
def open_serial():
    ser = serial.Serial(port=SERIAL_PORT, baudrate=BAUD_RATE, timeout=0, write_timeout=1.0)
    ser.reset_input_buffer()
    return ser


def explain_serial_error(e):
    no = getattr(e, 'errno', None)
    text = str(e)
    if no == errno.ENOENT or "No such file" in text:
        return f"{SERIAL_PORT} does not exist (wrong device name? UART enabled?)"
    if no == errno.EACCES or "Permission denied" in text:
        return (f"no permission for {SERIAL_PORT}: add the service user to the 'dialout' group "
                f"(sudo usermod -aG dialout <user>, then reboot) or run the service as root")
    if no == errno.EBUSY or "busy" in text.lower():
        return (f"{SERIAL_PORT} is busy: another program uses it (e.g. nvgetty serial console, "
                f"a second splitter, MAVProxy)")
    return text


def bound_udp_ports():
    """Set of local UDP ports that are open on this Linux machine (None if unknown)."""
    ports = set()
    try:
        for path in ('/proc/net/udp', '/proc/net/udp6'):
            try:
                with open(path) as f:
                    next(f)
                    for line in f:
                        ports.add(int(line.split()[1].rsplit(':', 1)[1], 16))
            except FileNotFoundError:
                continue
    except (OSError, ValueError, IndexError):
        return None
    return ports


# ==============================================================================
# Main loop
# ==============================================================================
class Output:
    def __init__(self, ip, port, name):
        self.addr = (ip, port)
        self.name = name
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.setblocking(False)
        self.listening = None      # None = unknown yet, True/False
        self.bytes_to_fc = 0
        self.last_from_script = None

    def label(self):
        return f"{self.name} ({self.addr[1]})"

    def mark(self, listening):
        if listening == self.listening:
            return
        if listening is False:
            log("WARN", f"Output {self.label()}: nobody is listening (script not running?). "
                        f"Data for it is dropped until it starts.")
        elif self.listening is False:
            log("OK", f"Output {self.label()}: script is listening again.")
        self.listening = listening

    def send(self, data):
        try:
            self.sock.sendto(data, self.addr)
        except OSError:
            pass   # script not running: datagram dropped

    def evaluate(self, bound_ports):
        """bound_ports: UDP ports that some program has opened (from /proc/net/udp), or None."""
        if bound_ports is None:
            return
        self.mark(self.addr[1] in bound_ports)

    def status(self):
        if self.listening is False:
            state = "NOT LISTENING"
        elif self.listening:
            state = "ok"
        else:
            state = "?"
        cmd = f", sent {self.bytes_to_fc} B to FC" if self.bytes_to_fc else ""
        self.bytes_to_fc = 0
        return f"{self.label()}: {state}{cmd}"


def main():
    outputs = [Output(ip, port, name) for ip, port, name in UDP_TARGETS]
    by_sock = {o.sock: o for o in outputs}
    mon = FcMonitor()

    log("INFO", f"MAV splitter starting: {SERIAL_PORT} @ {BAUD_RATE} -> "
                f"{', '.join(o.label() for o in outputs)}")
    if mon.parser is None:
        log("WARN", "pymavlink not installed: forwarding works, but FC/GPS diagnostics are disabled "
                    "(pip3 install pymavlink).")

    ser = None
    port_open_time = time.monotonic()
    last_status = time.monotonic()
    last_err = None
    last_port_check = 0.0

    while True:
        # 1. open / reopen the serial port
        if ser is None:
            try:
                ser = open_serial()
                port_open_time = time.monotonic()
                last_status = port_open_time
                mon.reset()
                last_err = None
                log("OK", f"Serial port {SERIAL_PORT} opened at {BAUD_RATE} baud. Waiting for FC data...")
            except (serial.SerialException, OSError) as e:
                msg = explain_serial_error(e)
                if msg != last_err:   # do not repeat the same error every 2 s
                    log("ERROR", f"Cannot open serial port: {msg}. Retrying every {SERIAL_RETRY_S:.0f}s...")
                    last_err = msg
                time.sleep(SERIAL_RETRY_S)
                continue

        try:
            readable, _, _ = select.select([ser.fileno()] + list(by_sock), [], [], 0.5)
            now = time.monotonic()

            # A. Flight controller -> every output (unchanged bytes)
            if ser.fileno() in readable:
                data = ser.read(max(1, min(ser.in_waiting, BUFFER_SIZE)))
                if not data:
                    # select() said readable but no data: device was unplugged
                    raise serial.SerialException("device reports readable but returns no data (unplugged?)")
                for o in outputs:
                    o.send(data)
                mon.feed(data, now)

            # B. Outputs -> flight controller (drain everything queued)
            for sock in [r for r in readable if r in by_sock]:
                o = by_sock[sock]
                while True:
                    try:
                        cmd, _ = sock.recvfrom(BUFFER_SIZE)
                    except (BlockingIOError, InterruptedError):
                        break
                    except OSError:
                        break
                    if not cmd:
                        break
                    o.last_from_script = now
                    ser.write(cmd)
                    o.bytes_to_fc += len(cmd)

            mon.check(now, port_open_time)
            if now - last_port_check >= 2.0:
                last_port_check = now
                ports = bound_udp_ports()
                for o in outputs:
                    o.evaluate(ports)
            if now - last_status >= STATUS_INTERVAL_S:
                interval = now - last_status
                last_status = now
                outs = " | ".join(o.status() for o in outputs)
                log("STATUS", f"{mon.status_text(now, interval)} | {outs}")

        except serial.SerialTimeoutException:
            log("WARN", "Write to the FC timed out (1 s). FC busy or flow control problem; command dropped.")
        except (serial.SerialException, OSError, ValueError) as e:
            log("ERROR", f"Serial link LOST ({e}). Reopening {SERIAL_PORT}...")
            try:
                ser.close()
            except Exception:  # noqa: BLE001
                pass
            ser = None
            time.sleep(1)


if __name__ == '__main__':
    try:
        main()
    except KeyboardInterrupt:
        log("INFO", "Splitter stopped.")
        sys.exit(0)
