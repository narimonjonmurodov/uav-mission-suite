"""
Services page: type your Jetson service names once, then watch any of them live.

Each watched service has its OWN thread and its OWN SSH connection running
    sudo journalctl -u <service> -f -n 100
so several services can be watched at the same time without blocking each other.
Read-only: nothing is started, stopped or changed on the Jetson.

While typing a new name, matching Jetson services are suggested (names that START with what
was typed). The list is read once over SSH when the page opens, or with Refresh.
"""
import re
import threading
import time
from html import escape

from PyQt5.QtCore import QObject, Qt, QTimer, pyqtSignal
from PyQt5.QtGui import QColor, QGuiApplication, QIcon, QPainter, QPixmap, QStandardItem, QStandardItemModel, QTextCursor
from PyQt5.QtWidgets import (
    QCheckBox, QCompleter, QFrame, QHBoxLayout, QLabel, QLineEdit, QListWidget, QListWidgetItem,
    QPlainTextEdit, QPushButton, QStackedWidget, QVBoxLayout, QWidget
)

from .. import ssh, theme
from ..widgets import Card, Dot, Pill, confirm, hint, page_header, section_label
from .base import Page

ERR_RE = re.compile(r"error|fatal|traceback|exception|failed|refused|lost|denied", re.I)
WARN_RE = re.compile(r"warn|retry|timeout|timed out|interrupted|no_heartbeat|stale", re.I)
OK_RE = re.compile(r"verified|connected|ready|found|online|started|saved|3D_LOCK", re.I)
# "2026-12-08T10:00:00+0300 hostname proc[123]: message" -> keep time + proc + message
JOURNAL_RE = re.compile(r"^(\d{4}-\d\d-\d\dT(\d\d:\d\d:\d\d))\S*\s+\S+\s+(.*)$")


def state_kind(active):
    return {"active": "ok", "activating": "info", "reloading": "info", "deactivating": "warn",
            "inactive": "idle", "failed": "error"}.get(active, "warn")


class ServiceWatcher(QObject):
    lines = pyqtSignal(list)          # list of str
    state = pyqtSignal(str, str)      # systemd active state, sub-state/detail
    phase = pyqtSignal(str, str)      # watcher phase: connecting/watching/error/stopped, text

    def __init__(self, profile, service):
        super().__init__()
        self.profile = profile
        self.service = service
        self._stop = threading.Event()
        self._client = None
        self.thread = None

    def start(self):
        self._stop.clear()
        self.thread = threading.Thread(target=self._run, name=f"Watch-{self.service}", daemon=True)
        self.thread.start()

    def stop(self):
        self._stop.set()
        c = self._client
        if c is not None:
            try:
                c.close()
            except Exception:
                pass

    def _emit(self, sig, *args):
        try:
            sig.emit(*args)
        except RuntimeError:
            pass

    def _query_state(self, client):
        code, out, _ = ssh.run(client, f"systemctl show -p ActiveState -p SubState -p LoadState "
                                       f"{ssh.q(self.service)}", timeout=6)
        vals = dict(line.split("=", 1) for line in out.splitlines() if "=" in line)
        if vals.get("LoadState") == "not-found":
            self._emit(self.state, "not-found", "unit does not exist on the Jetson")
        else:
            self._emit(self.state, vals.get("ActiveState", "unknown"), vals.get("SubState", ""))

    def _run(self):
        while not self._stop.is_set():
            self._emit(self.phase, "connecting", "Connecting…")
            try:
                client = ssh.connect(self.profile)
                self._client = client
                self._query_state(client)
                cmd = (f"sudo -S -p '' journalctl -u {ssh.q(self.service)} -f -n 100 "
                       f"--no-pager -o short-iso")
                chan = client.get_transport().open_session()
                chan.settimeout(0.3)
                chan.exec_command(cmd)
                chan.sendall((self.profile.get("password", "") + "\n").encode())
                chan.shutdown_write()  # EOF: a wrong password fails fast instead of waiting forever
                self._emit(self.phase, "watching", "Live")
                buf, err_buf = b"", b""
                last_state = time.monotonic()
                pending = []
                last_flush = time.monotonic()
                while not self._stop.is_set():
                    got = False
                    if chan.recv_ready():
                        buf += chan.recv(65536)
                        got = True
                    if chan.recv_stderr_ready():
                        err_buf += chan.recv_stderr(65536)
                        got = True
                    while b"\n" in buf:
                        line, buf = buf.split(b"\n", 1)
                        pending.append(line.decode("utf-8", errors="replace").rstrip("\r"))
                    while b"\n" in err_buf:
                        line, err_buf = err_buf.split(b"\n", 1)
                        text = line.decode("utf-8", errors="replace").strip()
                        if text:
                            if "incorrect password" in text or "Sorry, try again" in text:
                                text = "sudo refused the saved password (update it on the Connection page)"
                            pending.append(f"[stderr] {text}")
                    now = time.monotonic()
                    if pending and (now - last_flush > 0.15 or len(pending) > 200):
                        self._emit(self.lines, pending)
                        pending, last_flush = [], now
                    if chan.exit_status_ready() and not chan.recv_ready() and not chan.recv_stderr_ready():
                        if pending:
                            self._emit(self.lines, pending)
                            pending = []
                        raise ssh.SSHError(f"journalctl ended (exit code {chan.recv_exit_status()})")
                    if now - last_state > 5.0:
                        last_state = now
                        self._query_state(client)
                    if not got:
                        time.sleep(0.05)
                chan.close()
            except Exception as e:  # noqa: BLE001
                if self._stop.is_set():
                    break
                msg = str(e) if isinstance(e, ssh.SSHError) else f"{type(e).__name__}: {e}"
                self._emit(self.phase, "error", f"{msg} — retrying in 3 s")
                self._stop.wait(3.0)
            finally:
                if self._client is not None:
                    try:
                        self._client.close()
                    except Exception:
                        pass
                    self._client = None
        self._emit(self.phase, "stopped", "Stopped")


# ============================================================================ name suggestions
# Loaded units (with their state) + installed unit files (also the ones not loaded right now).
LIST_COMMAND = ("systemctl list-units --type=service --all --no-legend --plain --no-pager 2>/dev/null; "
                "echo @@FILES@@; "
                "systemctl list-unit-files --type=service --no-legend --no-pager 2>/dev/null")
STATE_COLOR = {"running": theme.OK, "failed": theme.ERR, "starting": theme.INFO, "stopping": theme.WARN,
               "stopped": theme.IDLE}


def _state_word(active, sub):
    if active == "active":
        return "running" if sub == "running" else f"active ({sub})"
    return {"inactive": "stopped", "activating": "starting", "deactivating": "stopping"}.get(active, active)


def parse_service_list(text):
    """Output of LIST_COMMAND -> {service name: state word}."""
    loaded, _, files = text.partition("@@FILES@@")
    found = {}
    for line in loaded.splitlines():
        p = line.split()
        if len(p) >= 4 and p[0].endswith(".service") and p[1] != "not-found":
            found[p[0]] = _state_word(p[2], p[3])
    default = "stopped" if found else ""          # no live states if systemd could not be asked
    for line in files.splitlines():
        p = line.split()
        if p and p[0].endswith(".service") and not p[0].endswith("@.service"):   # skip templates
            found.setdefault(p[0], "masked" if len(p) > 1 and p[1] == "masked" else default)
    return {n: st for n, st in found.items() if ssh.SERVICE_NAME_RE.match(n)}


class ServiceListLoader(QObject):
    """Reads the Jetson's service names once, in its own thread (never blocks the window)."""
    done = pyqtSignal(int, dict, str)     # request number, {name: state}, error text

    def __init__(self, profile, number):
        super().__init__()
        self.profile = profile
        self.number = number

    def start(self):
        threading.Thread(target=self._run, name="ServiceList", daemon=True).start()

    def _run(self):
        names, error, client = {}, "", None
        try:
            client = ssh.connect(self.profile)
            _, out, _ = ssh.run(client, LIST_COMMAND, timeout=15)
            names = parse_service_list(out)
            if not names:
                error = "the Jetson returned no services"
        except ssh.SSHError as e:
            error = str(e)
        except Exception as e:
            error = f"{type(e).__name__}: {e}"
        finally:
            if client is not None:
                try:
                    client.close()
                except Exception:
                    pass
        try:
            self.done.emit(self.number, names, error)
        except RuntimeError:
            pass


def _dot_icon(color):
    pm = QPixmap(10, 10)
    pm.fill(Qt.transparent)
    p = QPainter(pm)
    p.setRenderHint(QPainter.Antialiasing)
    p.setPen(Qt.NoPen)
    p.setBrush(QColor(color))
    p.drawEllipse(1, 1, 8, 8)
    p.end()
    return QIcon(pm)


class ServicePanel(QWidget):
    """Right-hand panel for one service: controls + live log."""

    def __init__(self, page, service):
        super().__init__()
        self.page = page
        self.service = service
        self.watcher = None
        self.active_state = "unknown"
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(10)

        head = QHBoxLayout()
        name = QLabel(service)
        name.setObjectName("PageTitle")
        name.setTextInteractionFlags(Qt.TextSelectableByMouse)
        head.addWidget(name)
        head.addSpacing(10)
        self.state_pill = Pill("NOT CHECKED", "idle")
        head.addWidget(self.state_pill)
        head.addStretch(1)
        self.btn_watch = QPushButton("▶  Start watching")
        self.btn_watch.setObjectName("Success")
        self.btn_watch.setCursor(Qt.PointingHandCursor)
        self.btn_watch.setMinimumWidth(170)
        self.btn_watch.clicked.connect(self.toggle)
        head.addWidget(self.btn_watch)
        lay.addLayout(head)

        sub = QHBoxLayout()
        self.phase_dot = Dot("idle", 9)
        self.phase_text = QLabel("Not watching")
        self.phase_text.setObjectName("Hint")
        sub.addWidget(self.phase_dot)
        sub.addWidget(self.phase_text)
        sub.addStretch(1)
        self.filter = QLineEdit()
        self.filter.setPlaceholderText("Highlight text…")
        self.filter.setFixedWidth(200)
        self.filter.setClearButtonEnabled(True)
        sub.addWidget(self.filter)
        self.follow = QCheckBox("Auto-scroll")
        self.follow.setChecked(True)
        sub.addWidget(self.follow)
        for text, fn in (("Copy log", self.copy_log), ("Clear view", self.clear_log)):
            b = QPushButton(text)
            b.setObjectName("Chip")
            b.clicked.connect(fn)
            sub.addWidget(b)
        lay.addLayout(sub)

        self.log = QPlainTextEdit()
        self.log.setObjectName("LogView")
        self.log.setReadOnly(True)
        self.log.setMaximumBlockCount(5000)
        self.log.setLineWrapMode(QPlainTextEdit.NoWrap)
        self.log.setPlaceholderText(
            f"Press “Start watching” to stream:\n  sudo journalctl -u {service} -f\n\n"
            "Several services can be watched at the same time.")
        lay.addWidget(self.log, 1)

    # ---------------------------------------------------------------- watching
    def is_watching(self):
        return self.watcher is not None

    def toggle(self):
        self.stop() if self.watcher else self.start()

    def start(self):
        profile = self.page.ctx.config.jetson()
        if not profile:
            self.phase_dot.set_state("error")
            self.phase_text.setText("No Jetson login saved — open the Connection page first.")
            return
        self.watcher = ServiceWatcher(profile, self.service)
        self.watcher.lines.connect(self._on_lines)
        self.watcher.state.connect(self._on_state)
        self.watcher.phase.connect(self._on_phase)
        self.watcher.start()
        self.btn_watch.setText("■  Stop watching")
        self.btn_watch.setObjectName("Stop")
        self.btn_watch.setStyle(self.btn_watch.style())
        self.page.watch_changed()

    def stop(self):
        if self.watcher is None:
            return
        w, self.watcher = self.watcher, None
        for sig in (w.lines, w.state, w.phase):
            try:
                sig.disconnect()
            except TypeError:
                pass
        w.stop()
        self.btn_watch.setText("▶  Start watching")
        self.btn_watch.setObjectName("Success")
        self.btn_watch.setStyle(self.btn_watch.style())
        self.phase_dot.set_state("idle")
        self.phase_text.setText("Stopped")
        self._append_html(f"<span style='color:{theme.MUTED}'>── stopped watching ──</span>")
        self.page.watch_changed()

    # ---------------------------------------------------------------- signals
    def _on_phase(self, phase, text):
        self.phase_dot.set_state({"connecting": "busy", "watching": "ok", "error": "error"}.get(phase, "idle"))
        self.phase_text.setText(text)
        if phase == "error":
            self._append_html(f"<span style='color:{theme.ERR}'>── {escape(text)} ──</span>")
        self.page.watch_changed()

    def _on_state(self, active, sub):
        self.active_state = active
        if active == "not-found":
            self.state_pill.set("NOT FOUND", "error")
        else:
            self.state_pill.set(f"{active.upper()}{(' · ' + sub) if sub else ''}", state_kind(active))
        self.page.state_changed(self.service, active)

    def _on_lines(self, lines):
        needle = self.filter.text().strip().lower()
        html = []
        for raw in lines:
            m = JOURNAL_RE.match(raw)
            if m:
                stamp, msg = m.group(2), m.group(3)
                line = (f"<span style='color:{theme.MUTED}'>{stamp}</span> ")
            else:
                stamp, msg, line = "", raw, ""
            if raw.startswith("[stderr]") or ERR_RE.search(msg):
                color = "#fca5a5"
            elif WARN_RE.search(msg):
                color = "#fcd34d"
            elif OK_RE.search(msg):
                color = "#86efac"
            else:
                color = theme.TEXT
            body = escape(msg)
            if needle and needle in msg.lower():
                body = f"<span style='background:#854d0e'>{body}</span>"
            html.append(f"{line}<span style='color:{color}'>{body}</span>")
        self._append_html("<br>".join(html))

    def _append_html(self, html):
        bar = self.log.verticalScrollBar()
        at_bottom = bar.value() >= bar.maximum() - 4
        cursor = QTextCursor(self.log.document())
        cursor.movePosition(QTextCursor.End)
        if not self.log.document().isEmpty():
            cursor.insertBlock()
        cursor.insertHtml(html)
        if self.follow.isChecked() and at_bottom or self.follow.isChecked() and bar.maximum() == 0:
            bar.setValue(bar.maximum())

    def copy_log(self):
        QGuiApplication.clipboard().setText(self.log.toPlainText())
        self.phase_text.setText("Log copied to clipboard")

    def clear_log(self):
        self.log.clear()


class ServicesPage(Page):
    def __init__(self, ctx):
        super().__init__(ctx)
        self.panels = {}
        self.root.addWidget(page_header(
            "Services",
            "Add the names of your Jetson services once (they are saved). Select one and press "
            "Start watching to see its live journal. Nothing is changed on the Jetson."))

        body = QHBoxLayout()
        body.setSpacing(16)

        left = Card()
        left.setFixedWidth(330)
        left.body.addWidget(section_label("Add a service"))
        add_row = QHBoxLayout()
        self.f_new = QLineEdit()
        self.f_new.setPlaceholderText("e.g. uav-vision.service")
        self.f_new.returnPressed.connect(self._add)
        btn_add = QPushButton("Add")
        btn_add.setObjectName("Primary")
        btn_add.clicked.connect(self._add)
        add_row.addWidget(self.f_new, 1)
        add_row.addWidget(btn_add)
        left.body.addLayout(add_row)
        suggest_row = QHBoxLayout()
        self.suggest_msg = hint("")
        self.btn_refresh = QPushButton("⟳ Refresh")
        self.btn_refresh.setObjectName("Chip")
        self.btn_refresh.setToolTip("Read the service names from the Jetson again")
        self.btn_refresh.clicked.connect(self._load_suggestions)
        suggest_row.addWidget(self.suggest_msg, 1)
        suggest_row.addWidget(self.btn_refresh, 0, Qt.AlignTop)
        left.body.addLayout(suggest_row)
        self._jetson_services = {}        # name -> state, from the Jetson
        self._loader = None
        self._load_number = 0
        self._icons = {}
        self._suggest_model = QStandardItemModel(self)
        self.completer = QCompleter(self._suggest_model, self)
        self.completer.setCompletionRole(Qt.UserRole)          # match on the name only
        self.completer.setCaseSensitivity(Qt.CaseInsensitive)
        self.completer.setFilterMode(Qt.MatchStartsWith)
        self.completer.setCompletionMode(QCompleter.PopupCompletion)
        self.completer.setMaxVisibleItems(12)
        self.completer.popup().setMinimumWidth(320)
        self.completer.popup().setStyleSheet(
            f"QListView {{ background: {theme.SURFACE_2}; color: {theme.TEXT}; border: 1px solid {theme.BORDER};"
            f" outline: none; }} QListView::item {{ padding: 5px 6px; }}"
            f" QListView::item:selected {{ background: {theme.ACCENT}; color: white; }}")
        self.completer.activated[str].connect(self._pick_suggestion)
        self.f_new.setCompleter(self.completer)
        self.add_msg = hint("")
        left.body.addWidget(self.add_msg)
        left.body.addWidget(section_label("Your services"))
        self.list = QListWidget()
        self.list.currentRowChanged.connect(self._select)
        left.body.addWidget(self.list, 1)
        row = QHBoxLayout()
        self.btn_remove = QPushButton("Remove selected")
        self.btn_remove.setObjectName("Danger")
        self.btn_remove.clicked.connect(self._remove)
        self.btn_clear = QPushButton("Clear all")
        self.btn_clear.setObjectName("Danger")
        self.btn_clear.clicked.connect(self._clear_all)
        row.addWidget(self.btn_remove)
        row.addWidget(self.btn_clear)
        left.body.addLayout(row)
        self.btn_stop_all = QPushButton("Stop all watching")
        self.btn_stop_all.clicked.connect(self._stop_all)
        left.body.addWidget(self.btn_stop_all)
        body.addWidget(left)

        right = Card()
        self.stack = QStackedWidget()
        self.empty = QLabel("Add a service on the left to begin.\n\n"
                            "Tip: run  systemctl list-units --type=service  in the Terminal page\n"
                            "to see the exact names on the Jetson.")
        self.empty.setAlignment(Qt.AlignCenter)
        self.empty.setObjectName("Hint")
        self.stack.addWidget(self.empty)
        right.body.addWidget(self.stack, 1)
        body.addWidget(right, 1)
        self.root.addLayout(body, 1)

        for name in ctx.config.services():
            self._create(name)
        if self.list.count():
            self.list.setCurrentRow(0)
        self._update_buttons()
        self._show_suggest_state()
        ctx.jetson_changed.connect(self._on_jetson_changed)

    def on_enter(self):
        self._load_suggestions()

    # ---------------------------------------------------------------- name suggestions
    def _load_suggestions(self):
        if self._loader is not None:
            return                                      # already loading
        profile = self.ctx.config.jetson()
        if not profile:
            self._jetson_services = {}
            self._fill_suggestions()
            self._show_suggest_state()
            return
        self._load_number += 1
        self._loader = ServiceListLoader(profile, self._load_number)
        self._loader.done.connect(self._on_suggestions)
        self._loader.start()
        self.btn_refresh.setEnabled(False)
        self.suggest_msg.setText("Loading service names from the Jetson…")

    def _on_suggestions(self, number, names, error):
        if number != self._load_number:
            return                                      # answer to an older request
        self._loader = None
        self.btn_refresh.setEnabled(True)
        if error:
            self.suggest_msg.setText(f"<span style='color:{theme.WARN}'>Could not load service names: "
                                     f"{escape(error)}</span> You can still type the full name.")
            return
        self._jetson_services = names
        self._fill_suggestions()
        self._show_suggest_state()

    def _show_suggest_state(self):
        if self._loader is not None:
            return
        if not self.ctx.config.jetson():
            self.suggest_msg.setText("Name suggestions need the Jetson login (Connection page).")
        elif self._jetson_services:
            self.suggest_msg.setText(f"{len(self._jetson_services)} Jetson services — type the first "
                                     "letters to see matching names.")
        else:
            self.suggest_msg.setText("Name suggestions are read from the Jetson when this page opens.")

    def _fill_suggestions(self):
        """Jetson services that are not already in the list, sorted by name."""
        self._suggest_model.clear()
        for name in sorted(self._jetson_services, key=str.lower):
            if name in self.panels:
                continue
            state = self._jetson_services[name]
            item = QStandardItem(f"{name}   —   {state}" if state else name)
            item.setData(name, Qt.UserRole)
            color = STATE_COLOR.get(state.split(" ")[0], theme.WARN) if state else theme.IDLE
            if color not in self._icons:
                self._icons[color] = _dot_icon(color)
            item.setIcon(self._icons[color])
            item.setEditable(False)
            self._suggest_model.appendRow(item)

    def _refill_suggestions_later(self):
        # Not at once: the suggestion list may still be handling the Enter key that added the name.
        QTimer.singleShot(0, self._fill_suggestions)

    def _pick_suggestion(self, name):
        # Choosing a suggestion adds it straight away (after the line edit has taken the text).
        QTimer.singleShot(0, lambda: self._add_picked(name))

    def _add_picked(self, name):
        if name in self.panels:              # Enter in the box has already added it
            if self.f_new.text() == name:
                self.f_new.clear()
            return
        self.f_new.setText(name)
        self._add()

    # ---------------------------------------------------------------- list mgmt
    def _list_item_text(self, name):
        panel = self.panels.get(name)
        watching = panel is not None and panel.is_watching()
        return f"{'● ' if watching else '○ '}{name}"

    def _create(self, name):
        panel = ServicePanel(self, name)
        self.panels[name] = panel
        self.stack.addWidget(panel)
        item = QListWidgetItem(self._list_item_text(name))
        item.setData(Qt.UserRole, name)
        self.list.addItem(item)
        return item

    def _add(self):
        try:
            name = ssh.normalize_service(self.f_new.text())
        except ValueError as e:
            self.add_msg.setText(f"<span style='color:{theme.ERR}'>{escape(str(e))}</span>")
            return
        if not self.ctx.config.add_service(name):
            self.add_msg.setText(f"<span style='color:{theme.WARN}'>“{escape(name)}” is already in the list.</span>")
            return
        item = self._create(name)
        self.list.setCurrentItem(item)
        self.f_new.clear()
        self.add_msg.setText(f"<span style='color:{theme.OK}'>Added and saved.</span>")
        self._update_buttons()
        self._refill_suggestions_later()
        self.ctx.services_changed.emit()

    def _select(self, row):
        if row < 0:
            self.stack.setCurrentWidget(self.empty)
            return
        name = self.list.item(row).data(Qt.UserRole)
        self.stack.setCurrentWidget(self.panels[name])
        self._update_buttons()

    def _remove(self):
        item = self.list.currentItem()
        if not item:
            return
        name = item.data(Qt.UserRole)
        if not confirm(self, "Remove service", f"Remove “{name}” from the list?\n\n"
                       "This only removes it from this app; the service on the Jetson is not touched.",
                       ok_text="Remove"):
            return
        self._drop(name)
        self.ctx.config.remove_service(name)
        self._update_buttons()
        self._refill_suggestions_later()
        self.ctx.services_changed.emit()

    def _clear_all(self):
        if not self.panels:
            return
        if not confirm(self, "Clear all services",
                       f"Remove all {len(self.panels)} services from the list?\n\n"
                       "Services on the Jetson are not touched.", ok_text="Clear all"):
            return
        for name in list(self.panels):
            self._drop(name)
        self.ctx.config.clear_services()
        self._update_buttons()
        self._refill_suggestions_later()
        self.ctx.services_changed.emit()

    def _drop(self, name):
        panel = self.panels.pop(name)
        panel.stop()
        self.stack.removeWidget(panel)
        panel.deleteLater()
        for i in range(self.list.count()):
            if self.list.item(i).data(Qt.UserRole) == name:
                self.list.takeItem(i)
                break
        self.watch_changed()

    def _stop_all(self):
        for panel in self.panels.values():
            panel.stop()

    def _update_buttons(self):
        has = bool(self.panels)
        self.btn_remove.setEnabled(self.list.currentItem() is not None)
        self.btn_clear.setEnabled(has)
        self.btn_stop_all.setEnabled(any(p.is_watching() for p in self.panels.values()))

    def _on_jetson_changed(self):
        # Other Jetson / login: forget the old names; read them again if this page is open.
        self._load_number += 1
        self._loader = None
        self.btn_refresh.setEnabled(True)
        self._jetson_services = {}
        self._fill_suggestions()
        self._show_suggest_state()
        if self.isVisible():
            self._load_suggestions()
        # Restart running watchers so they use the new login.
        for panel in self.panels.values():
            if panel.is_watching():
                panel.stop()
                if self.ctx.config.jetson():
                    panel.start()

    # ---------------------------------------------------------------- callbacks from panels
    def watch_changed(self):
        for i in range(self.list.count()):
            item = self.list.item(i)
            item.setText(self._list_item_text(item.data(Qt.UserRole)))
        n = sum(1 for p in self.panels.values() if p.is_watching())
        self.ctx.set_status("services", "ok" if n else "idle", f"Services watched: {n}")
        self._update_buttons()

    def state_changed(self, name, active):
        pass

    def shutdown(self):
        for panel in self.panels.values():
            if panel.watcher:
                panel.watcher.stop()
