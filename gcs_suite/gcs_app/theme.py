"""Single dark theme for the whole suite (high contrast, readable in sunlight on a field laptop)."""

BG = "#0b0f15"
SURFACE = "#121821"
SURFACE_2 = "#18202c"
BORDER = "#263041"
TEXT = "#e6edf3"
MUTED = "#8b949e"
ACCENT = "#3b82f6"
ACCENT_HOVER = "#5b9bff"
OK = "#22c55e"
WARN = "#f59e0b"
ERR = "#ef4444"
INFO = "#38bdf8"
IDLE = "#4b5563"

def rgba(hex_color, alpha):
    """Qt style sheets read 8-digit hex as #AARRGGBB, so build rgba() explicitly."""
    h = hex_color.lstrip("#")
    r, g, b = int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16)
    return f"rgba({r},{g},{b},{alpha})"


MONO = "'JetBrains Mono', 'DejaVu Sans Mono', 'Consolas', 'Menlo', monospace"

STYLESHEET = f"""
* {{ font-family: 'Segoe UI', 'Ubuntu', 'Noto Sans', sans-serif; font-size: 13px; }}
QMainWindow, QWidget#Root {{ background: {BG}; color: {TEXT}; }}
QWidget {{ color: {TEXT}; }}
QToolTip {{ background: {SURFACE_2}; color: {TEXT}; border: 1px solid {BORDER}; padding: 6px; }}

/* ---------- top bar ---------- */
QFrame#TopBar {{ background: {SURFACE}; border-bottom: 1px solid {BORDER}; }}
QLabel#AppTitle {{ font-size: 15px; font-weight: 700; color: {TEXT}; }}
QLabel#AppSubtitle {{ font-size: 11px; color: {MUTED}; }}
QPushButton#NavButton {{
    background: transparent; border: none; border-bottom: 3px solid transparent;
    color: {MUTED}; padding: 14px 16px 11px 16px; font-weight: 600; font-size: 13px; border-radius: 0;
}}
QPushButton#NavButton:hover {{ color: {TEXT}; background: {SURFACE_2}; }}
QPushButton#NavButton:checked {{ color: {TEXT}; border-bottom: 3px solid {ACCENT}; }}

/* ---------- status bar ---------- */
QFrame#StatusStrip {{ background: {SURFACE}; border-top: 1px solid {BORDER}; }}
QLabel#StatusItem {{ color: {MUTED}; font-size: 12px; }}

/* ---------- cards ---------- */
QFrame#Card {{ background: {SURFACE}; border: 1px solid {BORDER}; border-radius: 10px; }}
QFrame#InnerCard {{ background: {SURFACE_2}; border: 1px solid {BORDER}; border-radius: 8px; }}
QLabel#CardTitle {{ font-size: 14px; font-weight: 700; color: {TEXT}; }}
QLabel#SectionLabel {{ font-size: 11px; font-weight: 700; color: {MUTED}; letter-spacing: 1px; }}
QLabel#Hint {{ color: {MUTED}; font-size: 12px; }}
QLabel#PageTitle {{ font-size: 20px; font-weight: 700; }}
QLabel#PageSubtitle {{ color: {MUTED}; font-size: 13px; }}
QLabel#BigValue {{ font-size: 22px; font-weight: 700; }}

/* ---------- inputs ---------- */
QLineEdit, QSpinBox, QDoubleSpinBox, QComboBox, QPlainTextEdit {{
    background: {BG}; border: 1px solid {BORDER}; border-radius: 6px; padding: 7px 10px;
    selection-background-color: {ACCENT}; color: {TEXT};
}}
QLineEdit:focus, QSpinBox:focus, QDoubleSpinBox:focus, QComboBox:focus {{ border: 1px solid {ACCENT}; }}
QLineEdit:disabled {{ color: {MUTED}; }}
QComboBox::drop-down {{ border: none; width: 24px; }}
QComboBox QAbstractItemView {{ background: {SURFACE_2}; border: 1px solid {BORDER}; selection-background-color: {ACCENT}; }}
QPlainTextEdit#LogView {{ font-family: {MONO}; font-size: 12px; background: #06090d; border-radius: 6px; }}

/* ---------- buttons ---------- */
QPushButton {{
    background: {SURFACE_2}; border: 1px solid {BORDER}; border-radius: 6px;
    padding: 8px 14px; font-weight: 600; color: {TEXT};
}}
QPushButton:hover {{ border-color: {MUTED}; background: #1f2937; }}
QPushButton:pressed {{ background: #111827; }}
QPushButton:disabled {{ color: #5b6470; border-color: #1c2430; background: {SURFACE}; }}
QPushButton#Primary {{ background: {ACCENT}; border: 1px solid {ACCENT}; color: white; }}
QPushButton#Primary:hover {{ background: {ACCENT_HOVER}; }}
QPushButton#Primary:disabled {{ background: #1e3a66; border-color: #1e3a66; color: #9fb4d6; }}
QPushButton#Success {{ background: #15803d; border: 1px solid {OK}; color: white; }}
QPushButton#Success:hover {{ background: {OK}; }}
QPushButton#Success:disabled, QPushButton#Stop:disabled {{ background: {SURFACE}; border-color: #1c2430; color: #5b6470; }}
QPushButton#Danger:disabled {{ border-color: #1c2430; color: #5b6470; }}
QPushButton#Danger {{ background: transparent; border: 1px solid #7f1d1d; color: #fca5a5; }}
QPushButton#Danger:hover {{ background: #7f1d1d; color: white; }}
QPushButton#Stop {{ background: #b91c1c; border: 1px solid {ERR}; color: white; }}
QPushButton#Stop:hover {{ background: {ERR}; }}
QPushButton#Big {{ font-size: 15px; padding: 14px 22px; }}
QPushButton#Chip {{ padding: 5px 10px; font-size: 12px; border-radius: 12px; }}

/* ---------- lists / sliders / scroll ---------- */
QListWidget {{ background: {SURFACE}; border: 1px solid {BORDER}; border-radius: 8px; padding: 4px; outline: none; }}
QListWidget::item {{ padding: 10px; border-bottom: 1px solid #1c2430; border-radius: 4px; }}
QListWidget::item:selected {{ background: {ACCENT}; color: white; }}
QSlider::groove:horizontal {{ background: {BORDER}; height: 6px; border-radius: 3px; }}
QSlider::sub-page:horizontal {{ background: {ACCENT}; border-radius: 3px; }}
QSlider::handle:horizontal {{ background: white; width: 16px; height: 16px; margin: -5px 0; border-radius: 8px; }}
QScrollArea {{ border: none; background: transparent; }}
QScrollBar:vertical {{ background: transparent; width: 10px; margin: 2px; }}
QScrollBar::handle:vertical {{ background: #2d3748; border-radius: 4px; min-height: 30px; }}
QScrollBar::add-line, QScrollBar::sub-line {{ height: 0; width: 0; }}
QScrollBar:horizontal {{ background: transparent; height: 10px; margin: 2px; }}
QScrollBar::handle:horizontal {{ background: #2d3748; border-radius: 4px; min-width: 30px; }}
QCheckBox {{ spacing: 8px; }}
QSplitter::handle {{ background: {BG}; }}
QMessageBox {{ background: {SURFACE}; }}
QMenu {{ background: {SURFACE_2}; border: 1px solid {BORDER}; padding: 4px; }}
QMenu::item {{ padding: 6px 22px; border-radius: 4px; }}
QMenu::item:selected {{ background: {ACCENT}; }}
"""
