#!/usr/bin/env python3
"""
MNM AirUnit -> GCS verified image + GPS transmitter.

Protocol (UNCHANGED, the GCS depends on it):
    [4-byte big-endian header length][header JSON][JPG bytes][TXT bytes]
    header = {id, jpg_name, jpg_size, jpg_sha256, txt_name, txt_size, txt_sha256}
    GCS answers "ACK:<id>:OK\n" -> local N.jpg + N.txt are deleted.
    Anything else -> files are kept and sent again after reconnect.

Bug fixes in this version (behaviour/idea unchanged):
  * print() output is line-buffered, so `journalctl -u <service> -f` shows every
    message immediately (before, systemd buffered stdout and errors were invisible).
  * WATCH_DIR is resolved next to this script, not relative to the current
    working directory.
  * While idle, the socket is checked so a GCS that closed/restarted is noticed
    immediately instead of only after the next image fails.
  * TCP keepalive + TCP_NODELAY so a dead datalink is detected by the kernel.
  * Orphan N.jpg files without N.txt (e.g. power loss while writing) are reported
    once in the log instead of silently waiting forever.
"""
import os
import sys
import time
import json
import select
import socket
import struct
import hashlib

# Line-buffered output so systemd/journald receives every line at once.
try:
    sys.stdout.reconfigure(line_buffering=True)
    sys.stderr.reconfigure(line_buffering=True)
except AttributeError:
    pass

# ================= CONFIGURATION =================
SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
WATCH_DIR = os.path.join(SCRIPT_DIR, "images")
GCS_IP = "192.168.144.20"   # Ground Control Station IP on the SIYI subnet
GCS_PORT = 5055             # TCP port for reliable image + GPS transfer
POLL_INTERVAL = 0.5         # Check folder every 0.5 seconds
SOCKET_TIMEOUT = 10.0       # Seconds to wait for GCS ACK
RETRY_DELAY = 2.0           # Seconds between reconnect attempts
# =================================================

os.makedirs(WATCH_DIR, exist_ok=True)


def log(msg):
    print(f"[Transmitter] {msg}", flush=True)


def enable_keepalive(sock):
    """Let the kernel detect a silently dead datalink (no FIN/RST)."""
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
    for opt, val in (("TCP_KEEPIDLE", 5), ("TCP_KEEPINTVL", 2), ("TCP_KEEPCNT", 3)):
        if hasattr(socket, opt):
            try:
                sock.setsockopt(socket.IPPROTO_TCP, getattr(socket, opt), val)
            except OSError:
                pass
    sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)


def sha256_file(filepath):
    """Computes SHA-256 checksum to guarantee zero corruption over datalink."""
    h = hashlib.sha256()
    with open(filepath, "rb") as f:
        while chunk := f.read(65536):
            h.update(chunk)
    return h.hexdigest()


def recv_line(sock):
    """Reads a newline-terminated ACK string from the GCS socket."""
    data = bytearray()
    while True:
        chunk = sock.recv(1)
        if not chunk:
            raise ConnectionError("Socket closed by GCS while awaiting ACK.")
        if chunk == b"\n":
            return data.decode("utf-8", errors="replace").strip()
        data.extend(chunk)
        if len(data) > 256:
            raise ConnectionError("Malformed ACK from GCS (no newline).")


def peer_closed(sock):
    """True if the GCS closed the connection while we were idle."""
    try:
        readable, _, _ = select.select([sock], [], [], 0)
        if not readable:
            return False
        sock.setblocking(False)
        try:
            data = sock.recv(1, socket.MSG_PEEK)
        finally:
            sock.setblocking(True)
            sock.settimeout(SOCKET_TIMEOUT)
        return data == b""
    except (BlockingIOError, InterruptedError):
        return False
    except OSError:
        return True


_reported_orphans = set()


def get_ready_pairs():
    """Finds completed (N.jpg, N.txt) pairs sorted numerically (1, 2, 3...)."""
    files = set(os.listdir(WATCH_DIR))
    ready_ids = []
    for fname in files:
        if fname.endswith(".txt") and not fname.startswith("."):
            stem = fname[:-4]
            if stem.isdigit() and f"{stem}.jpg" in files:
                ready_ids.append(int(stem))
    # Report orphan images (jpg without txt) once, they can never be sent as a pair.
    for fname in files:
        if fname.endswith(".jpg") and fname[:-4].isdigit():
            stem = fname[:-4]
            if f"{stem}.txt" not in files and f".{stem}.txt.tmp" not in files:
                if stem not in _reported_orphans:
                    _reported_orphans.add(stem)
                    log(f"WARNING: {fname} has no {stem}.txt (interrupted write?) - it will not be sent.")
    ready_ids.sort()
    return ready_ids


def send_pair_and_delete(sock, seq_id):
    """Sends N.jpg + N.txt, waits for verified GCS ACK, then deletes forever."""
    jpg_name = f"{seq_id}.jpg"
    txt_name = f"{seq_id}.txt"
    jpg_path = os.path.join(WATCH_DIR, jpg_name)
    txt_path = os.path.join(WATCH_DIR, txt_name)

    try:
        with open(jpg_path, "rb") as f:
            jpg_bytes = f.read()
        with open(txt_path, "rb") as f:
            txt_bytes = f.read()
    except FileNotFoundError:
        return  # removed meanwhile

    header_dict = {
        "id": seq_id,
        "jpg_name": jpg_name,
        "jpg_size": len(jpg_bytes),
        "jpg_sha256": hashlib.sha256(jpg_bytes).hexdigest(),
        "txt_name": txt_name,
        "txt_size": len(txt_bytes),
        "txt_sha256": hashlib.sha256(txt_bytes).hexdigest()
    }
    header_json = json.dumps(header_dict).encode("utf-8")

    # Frame format: [4-byte big-endian header length] + [header JSON] + [JPG bytes] + [TXT bytes]
    sock.sendall(struct.pack("!I", len(header_json)) + header_json + jpg_bytes + txt_bytes)

    # Wait for strict verification from GCS before deleting
    ack = recv_line(sock)
    expected_ack = f"ACK:{seq_id}:OK"

    if ack == expected_ack:
        # Permanent OS-level inode unlink (bypasses Trash completely)
        for p in (jpg_path, txt_path):
            try:
                os.remove(p)
            except FileNotFoundError:
                pass
        log(f"VERIFIED & DELETED #{seq_id} ({jpg_name} + {txt_name}) confirmed on GCS.")
    else:
        raise RuntimeError(f"Invalid ACK for #{seq_id}: got '{ack}', keeping local files safe.")


def main():
    log(f"Watching '{WATCH_DIR}' -> Targeting GCS {GCS_IP}:{GCS_PORT}")
    last_error = None
    while True:
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
                sock.settimeout(SOCKET_TIMEOUT)
                enable_keepalive(sock)
                sock.connect((GCS_IP, GCS_PORT))
                log(f"Connected to GCS at {GCS_IP}:{GCS_PORT}")
                last_error = None

                while True:
                    ready_ids = get_ready_pairs()
                    if not ready_ids:
                        if peer_closed(sock):
                            raise ConnectionError("GCS closed the connection")
                        time.sleep(POLL_INTERVAL)
                        continue

                    log(f"{len(ready_ids)} pair(s) waiting to be sent")
                    for seq_id in ready_ids:
                        send_pair_and_delete(sock, seq_id)

        except Exception as e:
            msg = f"{type(e).__name__}: {e}"
            # Avoid flooding the journal with the identical message every 2 s.
            if msg != last_error:
                log(f"Link interrupted ({msg}). Retrying every {RETRY_DELAY:.0f} s...")
                last_error = msg
            time.sleep(RETRY_DELAY)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        log("Stopped.")
