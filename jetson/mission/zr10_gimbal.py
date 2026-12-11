#!/usr/bin/env python3
"""
ZR10 gimbal: go to a yaw / pitch angle (SIYI SDK command 0x0E, manual v1.7 section 3.5).

  python3 zr10_gimbal.py --pitch=-20 --yaw=30
  python3 zr10_gimbal.py --pitch=25  --yaw=0

Both are in degrees. Allowed for ZR10:  yaw -135..135,  pitch -90..25 (25 = up, -90 = straight down).
Exit code 0 = camera acknowledged the command, 1 = no answer (so a service can see the failure).
"""
import argparse, socket, struct, sys, time

IP, PORT = "192.168.144.25", 37260
WAIT_SECONDS = 60          # after a reboot the camera needs time to start: keep retrying this long


def crc16(data):           # CRC16, poly 0x1021, init 0 (same as the manual's C code)
    crc = 0
    for b in data:
        crc ^= b << 8
        for _ in range(8):
            crc = ((crc << 1) ^ 0x1021) & 0xFFFF if crc & 0x8000 else (crc << 1) & 0xFFFF
    return crc


def build(yaw, pitch, byte_order):
    data = struct.pack(byte_order + "hh", round(yaw * 10), round(pitch * 10))   # int16, 0.1 degree units
    # 55 66 | CTRL 01 | data_len | SEQ 0 | CMD 0x0E | data | CRC16  (header fields low byte first)
    pkt = b"\x55\x66\x01" + struct.pack("<HH", len(data), 0) + b"\x0e" + data
    return pkt + struct.pack("<H", crc16(pkt))


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--yaw", type=float, required=True)
    p.add_argument("--pitch", type=float, required=True)
    p.add_argument("--be", action="store_true", help="only if the gimbal goes to a wrong angle (see notes)")
    a = p.parse_args()

    yaw = max(-135.0, min(135.0, a.yaw))
    pitch = max(-90.0, min(25.0, a.pitch))
    if (yaw, pitch) != (a.yaw, a.pitch):
        print(f"Limited to the ZR10 range: yaw {yaw}, pitch {pitch}")

    packet = build(yaw, pitch, ">" if a.be else "<")
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.settimeout(1.0)
    end = time.time() + WAIT_SECONDS
    while time.time() < end:
        try:
            sock.sendto(packet, (IP, PORT))
            raw, _ = sock.recvfrom(2048)
            if raw[:2] == b"\x55\x66" and raw[7] == 0x0E and crc16(raw[:-2]) == struct.unpack("<H", raw[-2:])[0]:
                print(f"OK: gimbal command sent (yaw {yaw}, pitch {pitch})")
                return 0
        except (socket.timeout, OSError):      # camera not up yet, or network not ready
            time.sleep(1.0)
    print("FAILED: no answer from the camera at", IP)
    return 1


if __name__ == "__main__":
    sys.exit(main())
