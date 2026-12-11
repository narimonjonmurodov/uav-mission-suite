"""Run a blocking function in a background thread and get the result on the GUI thread."""
import threading

from PyQt5.QtCore import QObject, pyqtSignal


class Task(QObject):
    finished = pyqtSignal(object, object)  # result, error (Exception or None)

    _alive = set()  # keep Python references until finished

    def __init__(self, fn, *args, **kwargs):
        super().__init__()
        self._fn, self._args, self._kwargs = fn, args, kwargs

    def start(self):
        Task._alive.add(self)
        threading.Thread(target=self._run, daemon=True).start()
        return self

    def _run(self):
        try:
            result, error = self._fn(*self._args, **self._kwargs), None
        except Exception as e:  # noqa: BLE001
            result, error = None, e
        try:
            self.finished.emit(result, error)
        except RuntimeError:
            pass
        finally:
            Task._alive.discard(self)


def run_task(fn, on_done, *args, **kwargs):
    t = Task(fn, *args, **kwargs)
    t.finished.connect(on_done)
    return t.start()
