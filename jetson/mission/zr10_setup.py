#!/usr/bin/env python3
"""
Configure the SIYI ZR10 for long-range human detection (Jetson + DeepStream).
Run it BEFORE deepstream-app, every time the camera is powered on.

  python3 zr10_setup.py --range 100          # zoom chosen from distance
  python3 zr10_setup.py --zoom 4             # or choose the zoom yourself
  python3 zr10_setup.py --range 150 --fx 960 --fy 540   # focus on a pixel
  python3 zr10_setup.py --focus-far 1.0      # nudge manual focus toward far (seconds)
"""
import argparse, socket, struct, time

IP, PORT = "192.168.144.25", 37260
REC, MAIN = 0, 1
H265 = 2
PERSON_PX = 110      # wanted person height in the 1920x1080 image
ZOOM_PER_METRE = PERSON_PX * (2 * 0.5948 / 1920) / 1.7   # from 61.5 deg HFOV at 1x, 1.7 m person


def crc16(data):
    crc = 0
    for b in data:
        crc ^= b << 8
        for _ in range(8):
            crc = ((crc << 1) ^ 0x1021) & 0xFFFF if crc & 0x8000 else (crc << 1) & 0xFFFF
    return crc


class Cam:
    def __init__(self, ip=IP, port=PORT):
        self.addr, self.seq = (ip, port), 0
        self.s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.s.settimeout(1.0)

    def send(self, cmd, data=b""):
        pkt = b"\x55\x66\x01" + struct.pack("<HH", len(data), self.seq) + bytes([cmd]) + data
        pkt += struct.pack("<H", crc16(pkt))
        self.seq = (self.seq + 1) & 0xFFFF
        self.s.sendto(pkt, self.addr)
        end = time.time() + 1.0
        while time.time() < end:
            try:
                raw, _ = self.s.recvfrom(2048)
            except socket.timeout:
                break
            if len(raw) >= 10 and raw[:2] == b"\x55\x66" and raw[7] == cmd \
                    and crc16(raw[:-2]) == struct.unpack("<H", raw[-2:])[0]:
                return raw[8:-2]
        raise SystemExit(f"No answer to command 0x{cmd:02x}. Check the cable and camera power.")

    def codec(self, stream):
        _, enc, w, h, kbps, fps = struct.unpack("<BBHHHB", self.send(0x20, bytes([stream]))[:9])
        return f"{'H264' if enc == 1 else 'H265'} {w}x{h} {kbps} kbps {fps} fps"

    def set_codec(self, stream, w, h, kbps):
        return self.send(0x21, struct.pack("<BBHHHB", stream, H265, w, h, kbps, 0))[1] == 1

    def zoom(self, x):
        x = max(1.0, min(10.0, x))                  # 10x = last optical step; above is digital
        whole, tenth = divmod(round(x * 10), 10)
        self.send(0x0F, bytes([whole, tenth]))
        return x

    def zoom_now(self):
        d = self.send(0x18)
        return d[0] + d[1] / 10

    def autofocus(self, x=None, y=None):
        data = bytes([1]) if x is None else struct.pack("<BHH", 1, x, y)
        return self.send(0x04, data)[0] == 1

    def manual_focus(self, direction, seconds):     # 1 = far, -1 = near
        self.send(0x06, struct.pack("<b", direction))
        time.sleep(seconds)
        self.send(0x06, struct.pack("<b", 0))


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--range", type=float, help="target distance in metres (sets zoom)")
    p.add_argument("--zoom", type=float, help="zoom 1-10 (overrides --range)")
    p.add_argument("--bitrate", type=int, default=15000, help="main stream kbps")
    p.add_argument("--fx", type=int); p.add_argument("--fy", type=int)
    p.add_argument("--focus-far", type=float, metavar="SEC")
    a = p.parse_args()
    cam = Cam()

    if a.focus_far:
        cam.manual_focus(1, a.focus_far); print("focus nudged far"); return

    zoom = a.zoom or (a.range * ZOOM_PER_METRE if a.range else 4.0)
    if zoom > 10:
        print(f"WARNING: {zoom:.1f}x needed, but only 10x is optical. Using 10x (people will be smaller).")

    print("main  :", "OK" if cam.set_codec(MAIN, 1920, 1080, a.bitrate) else "REJECTED")
    print("record:", "OK" if cam.set_codec(REC, 2560, 1440, 15000) else "REJECTED")
    zoom = cam.zoom(zoom)
    time.sleep(2.0)                                 # let the lens finish moving
    print("focus :", "OK" if cam.autofocus(a.fx, a.fy) else "FAILED")
    time.sleep(1.0)

    print("\nNow in camera:")
    print("  main  ", cam.codec(MAIN))
    print("  record", cam.codec(REC))
    print(f"  zoom   {cam.zoom_now():.1f}x (asked {zoom:.1f}x)")


if __name__ == "__main__":
    main()
