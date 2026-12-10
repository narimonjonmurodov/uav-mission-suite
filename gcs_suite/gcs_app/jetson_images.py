"""
Jetson images folder (the queue air_transmitter.py sends from): check, count, clear.

Everything runs over ONE short SSH command per button press - nothing is polled, so the
datalink is not loaded. Only these file names are ever counted or deleted:

    N.jpg, N.txt                       (captures written by run.py, N = number)
    .N.txt.tmp, .N.tmp.jpg             (run.py temporary files, only if older than 60 s)

Any other file or folder inside the images folder is never touched.
"""
import json
import posixpath

from . import ssh

# Runs on the Jetson with its own python3 (run.py already needs python3 there).
_REMOTE = r'''
import json, os, re, sys, time
d, mode = sys.argv[1], sys.argv[2]
r = {"path": d, "exists": os.path.isdir(d)}
if not r["exists"]:
    r["is_file"] = os.path.exists(d)
    print(json.dumps(r)); sys.exit(0)
r["writable"] = os.access(d, os.W_OK | os.X_OK)
cap = re.compile(r"^(\d+)\.(jpg|txt)$")
tmp = re.compile(r"^\.(\d+)\.(txt\.tmp|tmp\.jpg)$")
jpg, txt, tmps, size, other = set(), set(), [], 0, 0
names = os.listdir(d)
for n in names:
    f = os.path.join(d, n)
    if os.path.islink(f) or not os.path.isfile(f):
        other += 1; continue
    m = cap.match(n)
    if m:
        (jpg if m.group(2) == "jpg" else txt).add(m.group(1)); size += os.path.getsize(f)
    elif tmp.match(n):
        tmps.append(n)
    else:
        other += 1
r.update(pairs=len(jpg & txt), orphan_jpg=len(jpg - txt), orphan_txt=len(txt - jpg),
         tmp=len(tmps), bytes=size, other=other)
if mode == "clear":
    deleted = failed = kept_tmp = 0
    now = time.time()
    for n in names:
        f = os.path.join(d, n)
        if os.path.islink(f) or not os.path.isfile(f):
            continue
        if tmp.match(n):
            try:
                if now - os.path.getmtime(f) < 60:   # run.py may be writing it right now
                    kept_tmp += 1; continue
            except OSError:
                continue
        elif not cap.match(n):
            continue
        try:
            os.remove(f); deleted += 1
        except FileNotFoundError:
            pass
        except OSError:
            failed += 1
    r.update(deleted=deleted, failed=failed, kept_tmp=kept_tmp)
print(json.dumps(r))
'''


class FolderError(Exception):
    """Message that can be shown to the operator as it is."""


def validate_path(path):
    path = (path or "").strip()
    if not path:
        raise FolderError("The Jetson images folder is not set. Enter it on the Connection page.")
    if "\n" in path or "\r" in path or "\x00" in path:
        raise FolderError("The folder path contains invalid characters.")
    if not path.startswith("/"):
        raise FolderError("Enter the full path, starting with / (example: /home/jetson/Desktop/mission/images).")
    norm = posixpath.normpath(path)
    if norm.count("/") < 2:
        raise FolderError(f"'{norm}' is too high up in the file system - enter the images folder itself.")
    return norm


def _call(profile, path, mode):
    if not profile:
        raise FolderError("No Jetson login saved. Save it on the Connection page first.")
    path = validate_path(path)
    client = ssh.connect(profile)
    try:
        code, out, err = ssh.run(client, f"python3 -c {ssh.q(_REMOTE)} {ssh.q(path)} {mode}", timeout=20)
    finally:
        client.close()
    line = out.strip().splitlines()[-1] if out.strip() else ""
    try:
        res = json.loads(line)
    except ValueError:
        detail = (err.strip().splitlines() or ["no answer"])[-1]
        raise FolderError(f"The Jetson could not read the folder ({detail}).")
    if not res.get("exists"):
        what = "is a file, not a folder" if res.get("is_file") else "does not exist"
        raise FolderError(f"'{path}' {what} on the Jetson. Check the path on the Connection page.")
    return res


def inspect(profile, path):
    """-> dict(pairs, orphan_jpg, orphan_txt, tmp, bytes, other, writable)."""
    return _call(profile, path, "count")


def clear(profile, path):
    """Delete the captures (see module doc). -> dict with counts before + deleted/failed/kept_tmp."""
    return _call(profile, path, "clear")


def human_size(n):
    n = float(n or 0)
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024


def describe(res):
    """Short text like '37 pairs waiting (12.4 MB) · 1 image without .txt'."""
    p = res.get("pairs", 0)
    parts = [f"{p} pair{'s' if p != 1 else ''} waiting ({human_size(res.get('bytes', 0))})"]
    if res.get("orphan_jpg"):
        parts.append(f"{res['orphan_jpg']} image(s) without .txt")
    if res.get("orphan_txt"):
        parts.append(f"{res['orphan_txt']} .txt without image")
    return "  ·  ".join(parts)
