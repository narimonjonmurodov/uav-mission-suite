"""
MNM Avionics: Zero-Loss Event-Driven Dual-ESC MAVLink TUNNEL -> UDP JSON Forwarder
- Forwards EVERY valid ESC packet immediately upon arrival (no 10 Hz decimation)
- Uses 1 MB OS socket buffer + monotonic sequence IDs ('seq') for loss detection
- Emits 1 Hz keepalive heartbeat when ESCs are offline so GCS link status stays accurate
"""

import os
import sys
import time
import json
import socket
import struct
import argparse
from pymavlink import mavutil

os.environ.setdefault("MAVLINK20", "1")

SERIAL_PORT = "udpin:127.0.0.1:14550"
BAUD_RATE = 115200
UDP_TARGET = ("192.168.144.20", 5056)
HEARTBEAT_S = 1.0
ESC_TIMEOUT_S = 1.5
TUNNEL_MAGIC = 0x4857
PAYLOAD_FMT = "<BIHHHBBBBBBH"
PAYLOAD_LEN = struct.calcsize(PAYLOAD_FMT)  # 19 bytes


class EscChannelState:
    def __init__(self, esc_num: int):
        self.esc_num = esc_num
        self.connected = False
        self.last_rx = 0.0
        self.frames_ok = 0
        self.serial_hex = "00000000"
        self.voltage = 0.0
        self.current = 0.0
        self.rpm = 0
        self.temp = 0
        self.status = 0
        self.thr_in = 0
        self.thr_out = 0
        self.motor_on = 0
        self.rsv = 0
        self.crc16 = 0
        self.total_mah = 0.0

    def update_from_tunnel(self, now: float, fields: tuple):
        _, ser, v10, a10, rpm, temp, status, thr_in, thr_out, motor_on, rsv, crc16 = fields
        amp = a10 / 10.0

        if self.connected and self.last_rx > 0.0:
            dt = now - self.last_rx
            if 0.0 < dt <= ESC_TIMEOUT_S:
                self.total_mah += amp * (dt / 3600.0) * 1000.0

        self.connected = True
        self.last_rx = now
        self.frames_ok += 1
        self.serial_hex = f"{ser:08X}"
        self.voltage = round(v10 / 10.0, 1)
        self.current = round(amp, 1)
        self.rpm = int(rpm)
        self.temp = int(temp)
        self.status = int(status)
        self.thr_in = int(thr_in)
        self.thr_out = int(thr_out)
        self.motor_on = int(motor_on)
        self.rsv = int(rsv)
        self.crc16 = int(crc16)

    def check_timeout(self, now: float):
        if self.connected and (now - self.last_rx) > ESC_TIMEOUT_S:
            self.connected = False
            self.voltage = 0.0
            self.current = 0.0
            self.rpm = 0
            self.thr_in = 0
            self.thr_out = 0
            self.motor_on = 0

    def to_dict(self) -> dict:
        return {
            "connected": self.connected,
            "serial": self.serial_hex,
            "rpm": self.rpm,
            "voltage": self.voltage,
            "current": self.current,
            "temp": self.temp,
            "total_mah": round(self.total_mah, 1),
            "status": self.status,
            "thr_in": self.thr_in,
            "thr_out": self.thr_out,
            "motor_on": self.motor_on,
            "rsv": self.rsv,
            "crc16": self.crc16,
            "frames_ok": self.frames_ok,
        }


def connect_mavlink(port: str, baud: int):
    while True:
        try:
            return mavutil.mavlink_connection(port, baud=baud, source_system=254, dialect="common")
        except Exception as exc:
            print(f"[WARN] Serial open failed ({port}): {exc} — retrying in 1s", file=sys.stderr)
            time.sleep(1.0)


def main():
    parser = argparse.ArgumentParser(description="Zero-Loss Event-Driven ESC Forwarder")
    parser.add_argument("--port", default=SERIAL_PORT)
    parser.add_argument("--baud", type=int, default=BAUD_RATE)
    parser.add_argument("--debug", action="store_true")
    args = parser.parse_args()

    udp_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    udp_sock.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 1024 * 1024)

    mav = connect_mavlink(args.port, args.baud)
    escs = [EscChannelState(1), EscChannelState(2)]
    seq = 0
    last_tx = 0.0
    last_dbg = 0.0
    bad_packets = 0

    def emit_udp(trigger_esc: int, now_mono: float):
        nonlocal seq, last_tx
        seq += 1
        last_tx = now_mono
        payload = {
            "seq": seq,
            "timestamp": time.time(),
            "trigger_esc": trigger_esc,
            "active_escs": sum(1 for e in escs if e.connected),
            "esc1": escs[0].to_dict(),
            "esc2": escs[1].to_dict(),
        }
        encoded = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        
        try:
            udp_sock.sendto(encoded, UDP_TARGET)
        except OSError:
            pass

    if args.debug:
        print(f"[INFO] Event-driven zero-loss mode on {args.port} @ {args.baud} bps -> UDP 5056")

    while True:
        # Drain every queued packet immediately without sleeping between packets
        while True:
            try:
                msg = mav.recv_match(type=["TUNNEL", "BAD_DATA"], blocking=False)
            except Exception as exc:
                if args.debug:
                    print(f"[WARN] Serial read error: {exc} — reconnecting...", file=sys.stderr)
                try:
                    mav.close()
                except Exception:
                    pass
                time.sleep(0.5)
                mav = connect_mavlink(args.port, args.baud)
                break

            if msg is None:
                break

            now = time.monotonic()
            mtype = msg.get_type()
            if mtype == "BAD_DATA":
                bad_packets += 1
            elif mtype == "TUNNEL" and msg.payload_type == TUNNEL_MAGIC and msg.payload_length == PAYLOAD_LEN:
                fields = struct.unpack(PAYLOAD_FMT, bytes(msg.payload[:PAYLOAD_LEN]))
                esc_id = fields[0]
                if esc_id in (0, 1):
                    escs[esc_id].update_from_tunnel(now, fields)
                    escs[1 - esc_id].check_timeout(now)
                    # Transmit immediately on every valid ESC frame (0 ms hold delay)
                    emit_udp(esc_id + 1, now)

        now = time.monotonic()
        for esc in escs:
            esc.check_timeout(now)

        # 1 Hz keepalive when idle/offline so GCS detects link health
        if (now - last_tx) >= HEARTBEAT_S:
            emit_udp(0, now)

        if args.debug and (now - last_dbg) >= 1.0:
            last_dbg = now
            e1, e2 = escs[0], escs[1]
            s1 = (f"ESC1[{e1.serial_hex}] M:{e1.motor_on} {e1.voltage:.1f}V {e1.current:.1f}A "
                  f"{e1.rpm}RPM {e1.temp}C T:{e1.thr_in}/{e1.thr_out}% S:{e1.status:02X} (OK:{e1.frames_ok})") if e1.connected else "ESC1:OFFLINE"
            s2 = (f"ESC2[{e2.serial_hex}] M:{e2.motor_on} {e2.voltage:.1f}V {e2.current:.1f}A "
                  f"{e2.rpm}RPM {e2.temp}C T:{e2.thr_in}/{e2.thr_out}% S:{e2.status:02X} (OK:{e2.frames_ok})") if e2.connected else "ESC2:OFFLINE"
            print(f"{s1}  |  {s2}  |  UDP_SEQ:{seq}  MAV_BAD:{bad_packets}")

        time.sleep(0.001)


if __name__ == "__main__":
    main()
