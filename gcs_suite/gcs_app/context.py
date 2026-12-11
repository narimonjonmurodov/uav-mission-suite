"""Shared application state passed to every page."""
from PyQt5.QtCore import QObject, pyqtSignal

from .config import Config, data_dir
from .receiver import DatalinkReceiver
from .map_client import StreetMapManager


class AppContext(QObject):
    jetson_changed = pyqtSignal()          # login saved / cleared
    services_changed = pyqtSignal()        # service list edited
    camera_changed = pyqtSignal()          # camera IP edited
    images_dir_changed = pyqtSignal()      # Jetson images folder saved (Connection page)
    status = pyqtSignal(str, str, str)     # key, state(ok/warn/error/idle/busy), text
    navigate = pyqtSignal(int)             # ask the main window to open a page

    def __init__(self):
        super().__init__()
        self.config = Config()
        self.receiver = DatalinkReceiver(data_dir())
        self.streetmap = StreetMapManager()   # offline map (own process, started when the map is opened)

    def set_status(self, key, state, text):
        self.status.emit(key, state, text)
