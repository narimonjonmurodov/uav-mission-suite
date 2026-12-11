"""
Built-in xterm-style terminal (works the same on Linux and Windows).

* Emulation: pyte (VT100/xterm, 256 colours; full-screen tools like htop/nano/vim work).
* Transport : paramiko interactive shell (PTY "xterm-256color"), read in its own thread.
* Copy      : select with the mouse, then Ctrl+Shift+C (or right-click > Copy).
              Selected text is also put in the X11 primary selection on Linux.
* Paste     : Ctrl+Shift+V, Shift+Insert, middle click, or right-click > Paste.
* Ctrl+C    : sends interrupt (like a real Linux terminal), not copy.
* Scrollback: mouse wheel / Shift+PageUp / Shift+PageDown (5000 lines).
"""
import socket
import threading

import pyte
from PyQt5.QtCore import QObject, QPoint, QRect, Qt, QTimer, pyqtSignal
from PyQt5.QtGui import QClipboard, QColor, QFont, QFontDatabase, QFontMetrics, QGuiApplication, QPainter
from PyQt5.QtWidgets import QMenu, QWidget

from . import ssh

SCROLLBACK = 5000

BASE16 = {
    "black": "#1b1f27", "red": "#f87171", "green": "#4ade80", "brown": "#facc15",
    "yellow": "#facc15", "blue": "#60a5fa", "magenta": "#c084fc", "cyan": "#22d3ee",
    "white": "#d1d5db",
    "brightblack": "#6b7280", "brightred": "#fca5a5", "brightgreen": "#86efac",
    "brightbrown": "#fde68a", "brightyellow": "#fde68a", "brightblue": "#93c5fd",
    "brightmagenta": "#d8b4fe", "brightcyan": "#67e8f9", "brightwhite": "#ffffff",
}
DEFAULT_FG = QColor("#e5e7eb")
DEFAULT_BG = QColor("#06090d")
CURSOR = QColor("#3b82f6")
SELECTION = QColor(59, 130, 246, 110)

# private DEC modes as stored by pyte (mode << 5)
DECCKM = 1 << 5
BRACKETED_PASTE = 2004 << 5


def _color(name, default):
    if name == "default":
        return default
    if name in BASE16:
        return QColor(BASE16[name])
    if len(name) == 6:
        try:
            return QColor("#" + name)
        except Exception:
            return default
    return default


class _Screen(pyte.HistoryScreen):
    """HistoryScreen that answers terminal queries (cursor position etc.) back to the host."""

    def __init__(self, cols, rows, responder):
        super().__init__(cols, rows, history=SCROLLBACK, ratio=0.5)
        self._responder = responder

    def write_process_input(self, data):
        self._responder(data)


class SSHShell(QObject):
    data = pyqtSignal(bytes)
    closed = pyqtSignal(str)
    opened = pyqtSignal(str)

    def __init__(self, profile, cols, rows):
        super().__init__()
        self.profile, self.cols, self.rows = profile, cols, rows
        self.client = None
        self.chan = None
        self._stop = threading.Event()

    def start(self):
        threading.Thread(target=self._run, name="SSH-Terminal", daemon=True).start()

    def _run(self):
        reason = "Disconnected"
        try:
            self.client = ssh.connect(self.profile)
            self.chan = self.client.invoke_shell(term="xterm-256color", width=self.cols, height=self.rows)
            self.chan.settimeout(0.2)
            self.opened.emit(f"{self.profile['username']}@{self.profile['host']}")
            while not self._stop.is_set():
                try:
                    chunk = self.chan.recv(65536)
                except socket.timeout:  # (TimeoutError on Python 3.10+)
                    if self.chan.exit_status_ready() or self.chan.closed:
                        reason = "Session ended"
                        break
                    continue
                if not chunk:
                    reason = "Session ended (logout)"
                    break
                self.data.emit(chunk)
        except Exception as e:  # noqa: BLE001
            reason = str(e) if isinstance(e, ssh.SSHError) else f"{type(e).__name__}: {e}"
        finally:
            self.close()
            try:
                self.closed.emit(reason)
            except RuntimeError:
                pass

    def send(self, data):
        if isinstance(data, str):
            data = data.encode("utf-8")
        chan = self.chan
        if chan is not None and not chan.closed:
            try:
                chan.sendall(data)
            except Exception:
                pass

    def resize(self, cols, rows):
        self.cols, self.rows = cols, rows
        chan = self.chan
        if chan is not None and not chan.closed:
            try:
                chan.resize_pty(width=cols, height=rows)
            except Exception:
                pass

    def close(self):
        self._stop.set()
        for obj in (self.chan, self.client):
            try:
                if obj is not None:
                    obj.close()
            except Exception:
                pass


class TerminalWidget(QWidget):
    status = pyqtSignal(str, str)  # state, text

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setFocusPolicy(Qt.StrongFocus)
        self.setAttribute(Qt.WA_OpaquePaintEvent)
        self.setAttribute(Qt.WA_InputMethodEnabled, True)
        self.setCursor(Qt.IBeamCursor)
        self.setMinimumSize(400, 200)
        font = QFontDatabase.systemFont(QFontDatabase.FixedFont)
        for fam in ("JetBrains Mono", "DejaVu Sans Mono", "Ubuntu Mono", "Consolas", "Cascadia Mono"):
            if fam in QFontDatabase().families():
                font = QFont(fam)
                break
        font.setStyleHint(QFont.Monospace)
        font.setFixedPitch(True)
        font.setPointSize(11)
        self._font = font
        self._update_metrics()

        self.cols, self.rows = 100, 30
        self.screen = _Screen(self.cols, self.rows, self._respond)
        self.stream = pyte.ByteStream(self.screen)
        self.shell = None
        self.scroll_offset = 0       # lines scrolled back from the bottom
        self.sel_start = None        # (abs_line, col)
        self.sel_end = None
        self._selecting = False
        self._dirty = False
        self._cursor_on = True
        self._redraw = QTimer(self, timeout=self._maybe_repaint)
        self._redraw.start(16)
        self._blink = QTimer(self, timeout=self._toggle_cursor)
        self._blink.start(550)
        self._banner("Press “Connect” to open a shell on the Jetson.")

    # ------------------------------------------------------------ connection
    def connect_ssh(self, profile):
        self.disconnect_ssh()
        self.screen.reset()
        self.scroll_offset = 0
        self.shell = SSHShell(profile, self.cols, self.rows)
        self.shell.data.connect(self._on_data)
        self.shell.opened.connect(lambda who: self.status.emit("ok", f"Connected: {who}"))
        self.shell.closed.connect(self._on_closed)
        self.status.emit("busy", f"Connecting to {profile['host']}…")
        self.shell.start()
        self.setFocus()

    def disconnect_ssh(self):
        if self.shell is not None:
            sh, self.shell = self.shell, None
            for sig in (sh.data, sh.opened, sh.closed):
                try:
                    sig.disconnect()
                except TypeError:
                    pass
            sh.close()
            self._banner("Disconnected.")
            self.status.emit("idle", "Disconnected")

    def is_connected(self):
        return self.shell is not None

    def _on_closed(self, reason):
        self.shell = None
        self._banner(f"[{reason}]  Press “Connect” to reconnect.")
        self.status.emit("error" if "ended" not in reason.lower() else "idle", reason)

    def _banner(self, text):
        self.stream.feed(f"\r\n\x1b[38;5;244m{text}\x1b[0m\r\n".encode())
        self._dirty = True

    def _respond(self, text):
        if self.shell is not None:
            self.shell.send(text)

    def _on_data(self, chunk):
        self.stream.feed(chunk)
        self._dirty = True

    # ------------------------------------------------------------ geometry
    def _update_metrics(self):
        fm = QFontMetrics(self._font)
        self.cw = max(1, fm.horizontalAdvance("M"))
        self.ch = max(1, fm.height())
        self.ascent = fm.ascent()

    def set_font_size(self, delta):
        size = max(7, min(28, self._font.pointSize() + delta))
        self._font.setPointSize(size)
        self._update_metrics()
        self._resize_grid()

    def resizeEvent(self, e):
        super().resizeEvent(e)
        self._resize_grid()

    def _resize_grid(self):
        cols = max(20, (self.width() - 8) // self.cw)
        rows = max(5, (self.height() - 8) // self.ch)
        if (cols, rows) != (self.cols, self.rows):
            self.cols, self.rows = cols, rows
            self.screen.resize(rows, cols)
            if self.shell is not None:
                self.shell.resize(cols, rows)
            self._dirty = True

    # ------------------------------------------------------------ lines model
    def _all_lines(self):
        hist = list(self.screen.history.top)
        return hist, len(hist)

    def _line_at(self, abs_idx, hist, nhist):
        if abs_idx < nhist:
            return hist[abs_idx]
        y = abs_idx - nhist
        return self.screen.buffer[y] if 0 <= y < self.rows else {}

    def _first_visible(self, nhist):
        return max(0, nhist - self.scroll_offset)

    # ------------------------------------------------------------ painting
    def _maybe_repaint(self):
        if self._dirty:
            self._dirty = False
            self.update()

    def _toggle_cursor(self):
        self._cursor_on = not self._cursor_on
        self.update(self._cursor_rect())

    def _cursor_rect(self):
        c = self.screen.cursor
        return QRect(4 + c.x * self.cw, 4 + c.y * self.ch, self.cw, self.ch)

    def _sel_range(self):
        if self.sel_start is None or self.sel_end is None or self.sel_start == self.sel_end:
            return None
        a, b = sorted([self.sel_start, self.sel_end])
        return a, b

    def paintEvent(self, _):
        p = QPainter(self)
        p.fillRect(self.rect(), DEFAULT_BG)
        p.setFont(self._font)
        hist, nhist = self._all_lines()
        first = self._first_visible(nhist)
        sel = self._sel_range()
        for row in range(self.rows):
            abs_idx = first + row
            line = self._line_at(abs_idx, hist, nhist)
            y = 4 + row * self.ch
            x_col = 0
            while x_col < self.cols:
                ch = line[x_col] if x_col in line else self.screen.default_char
                fg = _color(ch.fg, DEFAULT_FG)
                bg = _color(ch.bg, DEFAULT_BG)
                if ch.reverse:
                    fg, bg = bg, fg
                if ch.bold and not ch.reverse and ch.fg in BASE16 and not ch.fg.startswith("bright"):
                    fg = QColor(BASE16.get("bright" + ch.fg, BASE16[ch.fg]))
                # group a run of chars with identical attributes
                run = [ch.data]
                key = (ch.fg, ch.bg, ch.bold, ch.reverse, ch.underscore, ch.italics)
                nx = x_col + 1
                while nx < self.cols:
                    c2 = line[nx] if nx in line else self.screen.default_char
                    if (c2.fg, c2.bg, c2.bold, c2.reverse, c2.underscore, c2.italics) != key:
                        break
                    run.append(c2.data)
                    nx += 1
                rect = QRect(4 + x_col * self.cw, y, (nx - x_col) * self.cw, self.ch)
                if bg != DEFAULT_BG:
                    p.fillRect(rect, bg)
                text = "".join(run)
                if text.strip():
                    f = p.font()
                    f.setBold(bool(ch.bold))
                    f.setItalic(bool(ch.italics))
                    f.setUnderline(bool(ch.underscore))
                    p.setFont(f)
                    p.setPen(fg)
                    # draw char by char on the grid so wide fonts never drift
                    for i, t in enumerate(run):
                        if t and t != " ":
                            p.drawText(4 + (x_col + i) * self.cw, y + self.ascent, t)
                x_col = nx
            if sel:
                (sl, sc), (el, ec) = sel
                if sl <= abs_idx <= el:
                    c0 = sc if abs_idx == sl else 0
                    c1 = ec if abs_idx == el else self.cols
                    if c1 > c0:
                        p.fillRect(QRect(4 + c0 * self.cw, y, (c1 - c0) * self.cw, self.ch), SELECTION)
        # cursor
        if (self.shell is not None and self.scroll_offset == 0 and not self.screen.cursor.hidden):
            r = self._cursor_rect()
            if self.hasFocus():
                if self._cursor_on:
                    p.fillRect(r, QColor(CURSOR.red(), CURSOR.green(), CURSOR.blue(), 170))
            else:
                p.setPen(CURSOR)
                p.drawRect(r.adjusted(0, 0, -1, -1))
        if self.scroll_offset:
            p.setPen(QColor("#fbbf24"))
            p.drawText(self.rect().adjusted(0, 4, -10, 0), Qt.AlignRight | Qt.AlignTop,
                       f"↑ scrolled back {self.scroll_offset} lines (type or scroll down to return)")

    # ------------------------------------------------------------ selection / clipboard
    def _cell_at(self, pos: QPoint):
        _, nhist = self._all_lines()
        col = min(self.cols, max(0, round((pos.x() - 4) / self.cw)))
        row = min(self.rows - 1, max(0, (pos.y() - 4) // self.ch))
        return self._first_visible(nhist) + row, col

    def selected_text(self):
        sel = self._sel_range()
        if not sel:
            return ""
        (sl, sc), (el, ec) = sel
        hist, nhist = self._all_lines()
        out = []
        for idx in range(sl, el + 1):
            line = self._line_at(idx, hist, nhist)
            c0 = sc if idx == sl else 0
            c1 = ec if idx == el else self.cols
            out.append("".join((line[c].data if c in line else " ") for c in range(c0, c1)).rstrip())
        return "\n".join(out)

    def copy(self):
        text = self.selected_text()
        if text:
            QGuiApplication.clipboard().setText(text, QClipboard.Clipboard)
            self.status.emit("ok", "Copied selection")

    def paste(self, mode=QClipboard.Clipboard):
        text = QGuiApplication.clipboard().text(mode)
        if not text or self.shell is None:
            return
        text = text.replace("\r\n", "\n").replace("\n", "\r")
        if BRACKETED_PASTE in self.screen.mode:
            text = "\x1b[200~" + text + "\x1b[201~"
        self._to_bottom()
        self.shell.send(text)

    def select_all(self):
        _, nhist = self._all_lines()
        self.sel_start, self.sel_end = (0, 0), (nhist + self.rows - 1, self.cols)
        self.update()

    def clear_screen(self):
        if self.shell is not None:
            self.shell.send("\x0c")  # Ctrl+L
        self.screen.history.top.clear()
        self.scroll_offset = 0
        self._dirty = True

    def mousePressEvent(self, e):
        self.setFocus()
        if e.button() == Qt.LeftButton:
            self.sel_start = self.sel_end = self._cell_at(e.pos())
            self._selecting = True
            self.update()
        elif e.button() == Qt.MiddleButton:
            self.paste(QClipboard.Selection if QGuiApplication.clipboard().supportsSelection()
                       else QClipboard.Clipboard)

    def mouseMoveEvent(self, e):
        if self._selecting:
            self.sel_end = self._cell_at(e.pos())
            self.update()

    def mouseReleaseEvent(self, e):
        if e.button() == Qt.LeftButton and self._selecting:
            self._selecting = False
            text = self.selected_text()
            cb = QGuiApplication.clipboard()
            if text and cb.supportsSelection():
                cb.setText(text, QClipboard.Selection)

    def mouseDoubleClickEvent(self, e):
        idx, col = self._cell_at(e.pos())
        hist, nhist = self._all_lines()
        line = self._line_at(idx, hist, nhist)
        txt = "".join((line[c].data if c in line else " ") for c in range(self.cols))
        if 0 <= col < len(txt) and not txt[col].isspace():
            a = col
            while a > 0 and not txt[a - 1].isspace():
                a -= 1
            b = col
            while b < len(txt) and not txt[b].isspace():
                b += 1
            self.sel_start, self.sel_end = (idx, a), (idx, b)
            self.update()

    def contextMenuEvent(self, e):
        m = QMenu(self)
        a_copy = m.addAction("Copy\tCtrl+Shift+C")
        a_copy.setEnabled(bool(self.selected_text()))
        a_paste = m.addAction("Paste\tCtrl+Shift+V")
        a_paste.setEnabled(self.shell is not None and bool(QGuiApplication.clipboard().text()))
        m.addSeparator()
        a_all = m.addAction("Select all")
        a_clear = m.addAction("Clear screen")
        act = m.exec_(e.globalPos())
        if act is a_copy:
            self.copy()
        elif act is a_paste:
            self.paste()
        elif act is a_all:
            self.select_all()
        elif act is a_clear:
            self.clear_screen()

    def wheelEvent(self, e):
        steps = e.angleDelta().y() // 40
        _, nhist = self._all_lines()
        self.scroll_offset = max(0, min(nhist, self.scroll_offset + steps))
        self.update()

    def _to_bottom(self):
        if self.scroll_offset:
            self.scroll_offset = 0
            self.update()

    # ------------------------------------------------------------ keyboard
    def focusNextPrevChild(self, nxt):
        return False  # keep Tab inside the terminal (shell completion)

    def inputMethodEvent(self, e):
        if e.commitString() and self.shell is not None:
            self._to_bottom()
            self.shell.send(e.commitString())

    def keyPressEvent(self, e):
        key, mods, text = e.key(), e.modifiers(), e.text()
        ctrl = bool(mods & Qt.ControlModifier)
        shift = bool(mods & Qt.ShiftModifier)
        alt = bool(mods & Qt.AltModifier)

        if ctrl and shift and key == Qt.Key_C:
            self.copy()
            return
        if (ctrl and shift and key == Qt.Key_V) or (shift and key == Qt.Key_Insert):
            self.paste()
            return
        if shift and key in (Qt.Key_PageUp, Qt.Key_PageDown):
            _, nhist = self._all_lines()
            delta = self.rows - 1 if key == Qt.Key_PageUp else -(self.rows - 1)
            self.scroll_offset = max(0, min(nhist, self.scroll_offset + delta))
            self.update()
            return
        if ctrl and key in (Qt.Key_Plus, Qt.Key_Equal):
            self.set_font_size(+1)
            return
        if ctrl and key == Qt.Key_Minus:
            self.set_font_size(-1)
            return
        if self.shell is None:
            return

        app_cursor = DECCKM in self.screen.mode
        arrows = {Qt.Key_Up: "A", Qt.Key_Down: "B", Qt.Key_Right: "C", Qt.Key_Left: "D",
                  Qt.Key_Home: "H", Qt.Key_End: "F"}
        tilde = {Qt.Key_Insert: "2", Qt.Key_Delete: "3", Qt.Key_PageUp: "5", Qt.Key_PageDown: "6"}
        fkeys = {Qt.Key_F1: "\x1bOP", Qt.Key_F2: "\x1bOQ", Qt.Key_F3: "\x1bOR", Qt.Key_F4: "\x1bOS",
                 Qt.Key_F5: "\x1b[15~", Qt.Key_F6: "\x1b[17~", Qt.Key_F7: "\x1b[18~", Qt.Key_F8: "\x1b[19~",
                 Qt.Key_F9: "\x1b[20~", Qt.Key_F10: "\x1b[21~", Qt.Key_F11: "\x1b[23~", Qt.Key_F12: "\x1b[24~"}
        mod_code = 1 + (1 if shift else 0) + (2 if alt else 0) + (4 if ctrl else 0)

        seq = None
        if key in arrows:
            if mod_code > 1:
                seq = f"\x1b[1;{mod_code}{arrows[key]}"
            else:
                seq = ("\x1bO" if app_cursor else "\x1b[") + arrows[key]
        elif key in tilde:
            seq = f"\x1b[{tilde[key]}~"
        elif key in fkeys:
            seq = fkeys[key]
        elif key in (Qt.Key_Return, Qt.Key_Enter):
            seq = "\r"
        elif key == Qt.Key_Backspace:
            seq = "\x08" if ctrl else "\x7f"
        elif key == Qt.Key_Tab:
            seq = "\t"
        elif key == Qt.Key_Backtab:
            seq = "\x1b[Z"
        elif key == Qt.Key_Escape:
            seq = "\x1b"
        elif ctrl and Qt.Key_A <= key <= Qt.Key_Z:
            seq = chr(key - Qt.Key_A + 1)          # Ctrl+C -> \x03 (interrupt) like Linux
        elif ctrl and key in (Qt.Key_BracketLeft,):
            seq = "\x1b"
        elif ctrl and key == Qt.Key_Backslash:
            seq = "\x1c"
        elif ctrl and key == Qt.Key_BracketRight:
            seq = "\x1d"
        elif ctrl and key == Qt.Key_Space:
            seq = "\x00"
        elif text:
            seq = ("\x1b" + text) if alt else text
        if seq:
            self._to_bottom()
            self.sel_start = self.sel_end = None
            self.shell.send(seq)
            self._cursor_on = True

    def shutdown(self):
        self._redraw.stop()
        self._blink.stop()
        if self.shell is not None:
            self.shell.close()
