"""
Persistent settings (plain JSON, as requested - option C).

    Linux   : ~/.config/MNM-GCS-Suite/config.json   (file mode 600: only your user can read it)
    Windows : %APPDATA%\\MNM-GCS-Suite\\config.json

Survives closing/reopening the app. Only the "Clear" / "Remove" buttons delete data.
"""
import copy
import json
import os
import sys
import threading
from datetime import datetime

APP_DIR_NAME = "MNM-GCS-Suite"

DEFAULTS = {
    "version": 1,
    "jetson": None,  # {"name","host","port","username","password","verified_at"}
    "camera_ip": "192.168.144.25",
    "services": [],  # ["uav-vision.service", ...]
    # images_dir = the ONE "Jetson images folder" setting (edited on the Connection page,
    # used by Pre-flight and by Check / Clear on the Detections page).
    "preflight": {"vision_service": "", "images_dir": ""},
    "ui": {"last_page": 0},
}


def config_dir():
    if sys.platform.startswith("win"):
        base = os.environ.get("APPDATA") or os.path.expanduser("~")
    else:
        base = os.environ.get("XDG_CONFIG_HOME") or os.path.join(os.path.expanduser("~"), ".config")
    return os.path.join(base, APP_DIR_NAME)


def data_dir():
    """Where received detections are stored."""
    return os.path.join(os.path.expanduser("~"), "Documents", "Unified-GCS-Data")


class Config:
    def __init__(self, path=None):
        self.path = path or os.path.join(config_dir(), "config.json")
        self._lock = threading.RLock()
        self._data = copy.deepcopy(DEFAULTS)
        self.load_error = None
        self._load()

    # ---------- file io ----------
    def _load(self):
        if not os.path.exists(self.path):
            return
        try:
            with open(self.path, "r", encoding="utf-8") as f:
                loaded = json.load(f)
            for k, v in DEFAULTS.items():
                if k in loaded:
                    if isinstance(v, dict) and isinstance(loaded[k], dict):
                        merged = copy.deepcopy(v)
                        merged.update(loaded[k])
                        self._data[k] = merged
                    else:
                        self._data[k] = loaded[k]
        except Exception as e:  # corrupt file: keep a backup, start clean
            self.load_error = f"Settings file was unreadable ({e}); a backup was kept."
            try:
                os.replace(self.path, self.path + ".broken")
            except OSError:
                pass

    def save(self):
        with self._lock:
            os.makedirs(os.path.dirname(self.path), exist_ok=True)
            tmp = self.path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(self._data, f, indent=2)
            if os.name == "posix":
                os.chmod(tmp, 0o600)
            os.replace(tmp, self.path)

    # ---------- jetson login ----------
    def jetson(self):
        with self._lock:
            return copy.deepcopy(self._data["jetson"])

    def set_jetson(self, profile):
        with self._lock:
            p = dict(profile)
            p["verified_at"] = datetime.now().strftime("%Y-%m-%d %H:%M")
            self._data["jetson"] = p
            self.save()

    def clear_jetson(self):
        with self._lock:
            self._data["jetson"] = None
            self.save()

    # ---------- camera ----------
    def camera_ip(self):
        with self._lock:
            return self._data.get("camera_ip") or DEFAULTS["camera_ip"]

    def set_camera_ip(self, ip):
        with self._lock:
            self._data["camera_ip"] = ip
            self.save()

    # ---------- services ----------
    def services(self):
        with self._lock:
            return list(self._data["services"])

    def add_service(self, name):
        with self._lock:
            if name not in self._data["services"]:
                self._data["services"].append(name)
                self.save()
                return True
            return False

    def remove_service(self, name):
        with self._lock:
            if name in self._data["services"]:
                self._data["services"].remove(name)
                if self._data["preflight"].get("vision_service") == name:
                    self._data["preflight"]["vision_service"] = ""
                self.save()

    def clear_services(self):
        with self._lock:
            self._data["services"] = []
            self._data["preflight"]["vision_service"] = ""
            self.save()

    # ---------- jetson images folder (one shared setting) ----------
    def images_dir(self):
        with self._lock:
            return (self._data["preflight"].get("images_dir") or "").strip()

    def set_images_dir(self, path):
        with self._lock:
            self._data["preflight"]["images_dir"] = (path or "").strip()
            self.save()

    # ---------- generic ----------
    def get(self, section, key, default=None):
        with self._lock:
            return self._data.get(section, {}).get(key, default)

    def set(self, section, key, value):
        with self._lock:
            self._data.setdefault(section, {})[key] = value
            self.save()
