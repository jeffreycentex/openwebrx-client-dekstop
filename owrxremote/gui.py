# SPDX-License-Identifier: GPL-3.0-or-later
"""PySide6 desktop GUI for OpenWebRX+ Remote.

Matches the visual design, themes, and layout conventions of KiwiSDR Remote
and Icom Remote Next, adapted for wide-band SDRPlay OpenWebRX+ receivers
(MHz frequency display, SDR profiles, squelch, Quick Tune presets, and
extensible Digital Voice metadata bar).
"""

from __future__ import annotations

from collections import deque
import csv
import logging
import math
import os
from pathlib import Path
import sys
from typing import Any

from PySide6.QtCore import QBuffer, QByteArray, QEvent, QObject, QSettings, QSize, QStandardPaths, Qt, QTimer, QUrl, QUrlQuery, Signal
from PySide6.QtGui import (
    QAction,
    QActionGroup,
    QDesktopServices,
    QFont,
    QFontDatabase,
    QImageReader,
    QKeySequence,
    QPalette,
    QPixmap,
)
from PySide6.QtWidgets import (
    QAbstractItemView,
    QAbstractSpinBox,
    QApplication,
    QButtonGroup,
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QDoubleSpinBox,
    QFileDialog,
    QFormLayout,
    QGridLayout,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QInputDialog,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMenu,
    QMessageBox,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QSlider,
    QSpinBox,
    QSplitter,
    QStatusBar,
    QTabWidget,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from . import __version__, themes
from .api import ApiServer
from .dsp import DEFAULT_AUDIO_BANDPASS, DEFAULT_AUDIO_NOTCH, HAVE_SCIPY
from .dv import DvLogEntry
from .meshcore import DEFAULT_HASHTAGS, normalize_hashtag
from .radio import CONNECTED, IDLE
from .rigctld import RigctldServer
from .service import PACKET_LOG_LIMIT, OwrxService, default_record_dir
from .sinks import HAVE_PYAV, HAVE_SOUNDDEVICE, default_output_device_key, list_output_devices, sounddevice_error
from .state import (
    ALL_MODES,
    ANALOG_MODES,
    DECODERS,
    DIGITAL_VOICE_MODES,
    MIN_FREQ_HZ,
    Bookmark,
    DvMetadata,
    HdImage,
    ModeSpec,
    PacketMessage,
    ProfileInfo,
    TuneState,
    is_digital_voice,
    normalize_mode,
)
from .waterfall import WaterfallModel
from .waterfall_view import WaterfallWidget

log = logging.getLogger(__name__)

DEFAULT_WINDOW_SIZE = (720, 820)
STEPS_HZ = [10, 100, 500, 1000, 5000, 6250, 12500, 25000, 50000, 100000, 200000, 1000000]
MAX_HISTORY = 15
MAX_PRESETS = 30
PRESET_COLUMNS = 6
MAX_PRESET_FILE_BYTES = 16384
MAX_LOG_LINES = 2000
HD_ART_SIZE = 72
MAX_HD_ART_PIXELS = 4096 * 4096

PRESET_HEADER = (
    '# OpenWebRX+ Remote quick-tune buttons: one per line:\n'
    '#   name, frequency in MHz[, mode]\n'
    '# Up to 30 buttons (5 rows of 6); names up to 10 characters. Lines starting with # are ignored.\n'
    '# Saved changes show up in the running app. Delete this file to hide the buttons.\n'
)

DEFAULT_PRESETS: list[tuple[str, float, str]] = [
    # NOAA NWS Weather Radio (7 channels)
    ("WX1", 162.400, "NFM"),
    ("WX2", 162.425, "NFM"),
    ("WX3", 162.450, "NFM"),
    ("WX4", 162.475, "NFM"),
    ("WX5", 162.500, "NFM"),
    ("WX6", 162.525, "NFM"),
    ("WX7", 162.550, "NFM"),
    # FRS / GMRS shared channels 1-7
    ("FRS/GMRS 1", 462.5625, "NFM"),
    ("FRS/GMRS 2", 462.5875, "NFM"),
    ("FRS/GMRS 3", 462.6125, "NFM"),
    ("FRS/GMRS 4", 462.6375, "NFM"),
    ("FRS/GMRS 5", 462.6625, "NFM"),
    ("FRS/GMRS 6", 462.6875, "NFM"),
    ("FRS/GMRS 7", 462.7125, "NFM"),
    # FRS channels 8-14
    ("FRS 8", 467.5625, "NFM"),
    ("FRS 9", 467.5875, "NFM"),
    ("FRS 10", 467.6125, "NFM"),
    ("FRS 11", 467.6375, "NFM"),
    ("FRS 12", 467.6625, "NFM"),
    ("FRS 13", 467.6875, "NFM"),
    ("FRS 14", 467.7125, "NFM"),
    # FRS / GMRS channels 15-22
    ("GMRS 15", 462.550, "NFM"),
    ("GMRS 16", 462.575, "NFM"),
    ("GMRS 17", 462.600, "NFM"),
    ("GMRS 18", 462.625, "NFM"),
    ("GMRS 19", 462.650, "NFM"),
    ("GMRS 20", 462.675, "NFM"),
    ("GMRS 21", 462.700, "NFM"),
    ("GMRS 22", 462.725, "NFM"),
]


def csv_field(value: Any) -> str:
    """Disarm text a spreadsheet would run as a formula: callsigns and messages
    come from strangers over the air."""
    text = "" if value is None else str(value)
    if text[:1] in ("=", "+", "-", "@", "\t", "\r"):
        try:
            float(text)
        except ValueError:
            return "'" + text
    return text


def decode_hd_art(data: bytes) -> QPixmap:
    """A picture at most HD_ART_SIZE wide and high; a null pixmap if it can't be read.
    Images come from strangers over the air, so huge ones are refused."""
    buffer = QBuffer()
    buffer.setData(QByteArray(data))
    reader = QImageReader(buffer)
    size = reader.size()
    if not size.isValid() or size.width() * size.height() > MAX_HD_ART_PIXELS:
        return QPixmap()
    reader.setScaledSize(size.scaled(QSize(HD_ART_SIZE, HD_ART_SIZE), Qt.KeepAspectRatio))
    return QPixmap.fromImage(reader.read())


def map_url(pkt: PacketMessage) -> QUrl | None:
    if pkt.lat is None or pkt.lon is None or not (abs(pkt.lat) <= 90 and abs(pkt.lon) <= 180):
        return None
    url = QUrl("https://www.openstreetmap.org/")
    query = QUrlQuery()
    query.addQueryItem("mlat", f"{pkt.lat:.5f}")
    query.addQueryItem("mlon", f"{pkt.lon:.5f}")
    url.setQuery(query)
    url.setFragment(f"map=12/{pkt.lat:.5f}/{pkt.lon:.5f}")
    return url


class _EventBridge(QObject):
    event = Signal(str, object)


class _LogBuffer(logging.Handler):
    def __init__(self) -> None:
        super().__init__()
        self.pending: deque[str] = deque(maxlen=MAX_LOG_LINES)
        self.setFormatter(
            logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s", datefmt="%Y-%m-%d %H:%M:%S")
        )

    def emit(self, record: logging.LogRecord) -> None:
        self.pending.append(self.format(record))

    def drain(self) -> str:
        with self.lock:
            batch = "\n".join(self.pending)
            self.pending.clear()
        return batch


def _system_is_dark(app: QApplication | None) -> bool:
    hints = app.styleHints() if app is not None else None
    if hints is not None and hasattr(hints, "colorScheme"):
        scheme = hints.colorScheme()
        if scheme == Qt.ColorScheme.Dark:
            return True
        if scheme == Qt.ColorScheme.Light:
            return False
    if app is not None:
        if not hasattr(_system_is_dark, "fallback"):
            _system_is_dark.fallback = app.palette().color(QPalette.Window).lightness() < 128  # type: ignore[attr-defined]
        return bool(_system_is_dark.fallback)  # type: ignore[attr-defined]
    return False


def _set_color_scheme(app: QApplication | None, scheme) -> None:
    if app is None:
        return
    hints = app.styleHints()
    if hasattr(hints, "setColorScheme") and hints.colorScheme() != scheme:
        hints.setColorScheme(scheme)


def apply_theme(app: QApplication | None, name: str = themes.DEFAULT) -> themes.Theme:
    if name in themes.THEMES:
        theme = themes.THEMES[name]
        _set_color_scheme(app, Qt.ColorScheme.Dark if theme.dark else Qt.ColorScheme.Light)
    else:
        if hasattr(Qt, "ColorScheme"):
            _set_color_scheme(app, Qt.ColorScheme.Unknown)
        theme = themes.THEMES["dark" if _system_is_dark(app) else "light"]
    if app is not None:
        app.setStyle("Fusion")
        app.setPalette(themes.palette(theme))
    return theme


def parse_quick_tune_with_problems(text: str) -> tuple[list[tuple[str, float, str | None]], list[str]]:
    """Parse quicktune.txt entries: 'Name, freq_mhz[, mode]' and collect warnings."""
    entries: list[tuple[str, float, str | None]] = []
    problems: list[str] = []
    for number, raw in enumerate(text.splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        parts = [p.strip() for p in line.split(",")]
        label = parts[0] if parts else ""
        try:
            if len(parts) < 2 or not label:
                raise ValueError("expected a name and frequency in MHz")
            mhz = float(parts[1])
            if not math.isfinite(mhz) or mhz < MIN_FREQ_HZ / 1_000_000.0:
                raise ValueError("expected a name and frequency in MHz")
            mode = None
            if len(parts) >= 3 and parts[2]:
                mode = normalize_mode(parts[2], allow_dv=True)
                if mode is None:
                    raise ValueError(f"unsupported mode {parts[2]!r}")
        except ValueError as err:
            msg = f"quicktune.txt line {number}: {err}"
            log.warning("%s", msg)
            problems.append(msg)
            continue
        entries.append((label[:10], mhz, mode))
        if len(entries) >= MAX_PRESETS:
            break
    return entries, problems


def parse_quick_tune_lines(text: str) -> list[tuple[str, float, str | None]]:
    """Parse quicktune.txt entries: 'Name, freq_mhz[, mode]'."""
    return parse_quick_tune_with_problems(text)[0]


class FreqSpinBox(QDoubleSpinBox):
    """Frequency entry that selects its whole text when clicked, so a new value can be typed at once.

    The first click after the box gained focus, or after a value was committed with Enter,
    selects everything; a further click places the cursor for editing as usual.
    """

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._select_on_click = True
        self.lineEdit().installEventFilter(self)
        self.editingFinished.connect(self._arm_select)

    def _arm_select(self) -> None:
        self._select_on_click = True

    def focusOutEvent(self, event) -> None:
        self._select_on_click = True
        super().focusOutEvent(event)

    def eventFilter(self, obj, event) -> bool:
        if obj is self.lineEdit() and event.type() == QEvent.MouseButtonRelease and self._select_on_click:
            self._select_on_click = False
            if not self.lineEdit().hasSelectedText():   # leave a drag-selection alone
                QTimer.singleShot(0, self.selectAll)
        return super().eventFilter(obj, event)


class MainWindow(QMainWindow):
    _STATE_BADGES: dict[str, tuple[str, str]] = {
        "idle": ("IDLE", "#475569"),
        "connected": ("CONNECTED", "#1d4ed8"),
        "connecting": ("CONNECTING…", "#b45309"),
        "reconnecting": ("RECONNECTING…", "#b45309"),
        "busy": ("BUSY", "#b45309"),
        "failed": ("FAILED", "#b91c1c"),
    }

    def __init__(self, service: OwrxService | None = None, settings: QSettings | None = None) -> None:
        super().__init__()
        app = QApplication.instance()
        self.setWindowTitle(f"OpenWebRX+ Remote {__version__}")
        self._settings = settings or QSettings("OpenWebRX-Remote", "OpenWebRX Remote")
        self._theme_choice = str(self._settings.value("theme", themes.DEFAULT))
        if self._theme_choice not in themes.CHOICES:
            self._theme_choice = themes.DEFAULT
        self.theme: themes.Theme | None = None
        self._apply_theme(app)
        if app is not None and hasattr(app.styleHints(), "colorSchemeChanged"):
            app.styleHints().colorSchemeChanged.connect(lambda *_: self._apply_theme(app))

        self._preset_path = (
            Path(QStandardPaths.writableLocation(QStandardPaths.AppConfigLocation)) / "quicktune.txt"
        )
        self._preset_file: bytes | None = None
        self._preset_entries: list[tuple[str, float, str | None]] = []

        self._bridge = _EventBridge()
        self._bridge.event.connect(self._handle_event, Qt.QueuedConnection)

        self._wf_model = WaterfallModel()
        self.service = service or OwrxService(on_event=lambda k, p: self._bridge.event.emit(k, p))
        self.service.radio.set_waterfall_callback(self._wf_model.push_line)

        self._api_server: ApiServer | None = None
        self._rig_server: RigctldServer | None = None
        self._updating_ui = False
        self._available_dv_modes: set[str] = set()
        self._available_decoders: set[str] = set(DECODERS)   # until a receiver says otherwise
        self._live_key: tuple[int, str, int] | None = None
        self._last_smeter_db: float | None = None
        self._squelch_auto_margin: float = 10.0
        self._sq_timer = QTimer(self)
        self._sq_timer.setSingleShot(True)
        self._sq_timer.setInterval(60)
        self._sq_timer.timeout.connect(self._flush_squelch)

        self._build_ui()
        self._build_menu_and_shortcuts()

        self._log_buffer = _LogBuffer()
        logging.getLogger().addHandler(self._log_buffer)
        self._load_settings()
        self._ensure_default_presets()
        self._reload_quick_tune()

        self._timer = QTimer(self, interval=500, timeout=self._tick)
        self._timer.start()

    # ------------------------------------------------------------------
    # Theme & Status Pill
    # ------------------------------------------------------------------

    def _set_state_badge(self, state: str, tooltip: str | None = None) -> None:
        label, color = self._STATE_BADGES.get(state, (state.upper(), "#475569"))
        self._state_badge.setText(label)
        self._state_badge.setStyleSheet(
            f"background: {color}; color: white; border-radius: 6px; padding: 6px 12px; font-weight: 600;"
        )
        self._state_badge.setToolTip(tooltip or label.capitalize())

    def _apply_theme(self, app: QApplication | None) -> None:
        if app is None or getattr(self, "_applying_theme", False):
            return
        self._applying_theme = True
        try:
            self.theme = apply_theme(app, self._theme_choice)
            self.setStyleSheet(themes.stylesheet(self.theme))
        finally:
            self._applying_theme = False

    def _on_theme_changed(self, choice: str) -> None:
        self._theme_choice = choice if choice in themes.CHOICES else themes.DEFAULT
        self._settings.setValue("theme", self._theme_choice)
        if self._theme_choice in getattr(self, "theme_actions", {}):
            self.theme_actions[self._theme_choice].setChecked(True)
        self._apply_theme(QApplication.instance())

    # ------------------------------------------------------------------
    # UI Construction (matching KiwiSDR Remote)
    # ------------------------------------------------------------------

    def _build_ui(self) -> None:
        self.resize(*DEFAULT_WINDOW_SIZE)
        self.setMinimumSize(560, 460)

        central = QWidget()
        root = QVBoxLayout(central)
        root.setContentsMargins(10, 8, 10, 6)
        root.setSpacing(6)

        # Top header bar (bold title left, state badge right)
        header = QHBoxLayout()
        title = QLabel("OpenWebRX+ Remote")
        tfont = QFont(title.font())
        tfont.setPointSize(tfont.pointSize() + 3)
        tfont.setBold(True)
        title.setFont(tfont)
        header.addWidget(title)
        header.addStretch(1)
        self._state_badge = QLabel()
        self._state_badge.setAccessibleName("Receiver connection state")
        self._state_badge.setMinimumWidth(140)
        self._state_badge.setAlignment(Qt.AlignCenter)
        self._set_state_badge("idle")
        header.addWidget(self._state_badge)
        root.addLayout(header)

        self._tabs = QTabWidget()
        root.addWidget(self._tabs, 1)

        for tab_title, builders in (
            ("Listen", (self._build_server_box, self._build_tune_box, self._build_dv_box)),
            ("Presets", (self._build_presets_tab_box,)),
            ("Audio", (self._build_audio_box, self._build_record_box)),
            ("DSP", (self._build_server_dsp_box, self._build_audio_bandpass_box, self._build_manual_notch_box)),
            ("Automation", (self._build_rigctl_box, self._build_api_box)),
        ):
            page = QWidget()
            layout = QVBoxLayout(page)
            layout.setContentsMargins(6, 6, 6, 6)
            layout.setSpacing(6)
            for builder in builders:
                layout.addWidget(builder())
            if tab_title == "Listen":
                layout.addWidget(self._build_waterfall_box(), 100)
            layout.addStretch(1)
            scroll = QScrollArea()
            scroll.setWidgetResizable(True)
            scroll.setFrameShape(QScrollArea.NoFrame)
            scroll.setWidget(page)
            self._tabs.addTab(scroll, tab_title)

        self._tabs.addTab(self._build_dv_log_tab(), "DV Log")
        self._tabs.addTab(self._build_packet_tab(), "Messages")
        self._tabs.addTab(self._build_log_tab(), "Log")

        self.setCentralWidget(central)
        self.setStatusBar(QStatusBar())
        self.statusBar().showMessage("Ready · Select a receiver to begin")

    def _build_menu_and_shortcuts(self) -> None:
        bar = self.menuBar()
        file_menu = bar.addMenu("&File")
        self.exit_action = file_menu.addAction("E&xit", self.close)
        self.exit_action.setShortcut(QKeySequence.Quit)
        self.exit_action.setMenuRole(QAction.QuitRole)

        presets_menu = bar.addMenu("&Presets")
        self.edit_presets_action = presets_menu.addAction("&Edit presets…", self._edit_quick_tune)
        self.import_presets_action = presets_menu.addAction("&Import presets…", self._import_quick_tune)
        self.export_presets_action = presets_menu.addAction("E&xport presets…", self._export_quick_tune)
        presets_menu.addSeparator()
        self.reset_presets_action = presets_menu.addAction("&Reset to NOAA / FRS / GMRS defaults", self._reset_default_presets)

        theme_menu = bar.addMenu("&Theme")
        self.theme_action_group = QActionGroup(self)
        self.theme_action_group.setExclusive(True)
        self.theme_actions: dict[str, QAction] = {}
        for key, label in (("system", "System"),) + tuple((k, t.label) for k, t in themes.THEMES.items()):
            act = theme_menu.addAction(label)
            act.setCheckable(True)
            act.setData(key)
            act.setChecked(key == self._theme_choice)
            act.triggered.connect(lambda _=False, k=key: self._on_theme_changed(k))
            self.theme_action_group.addAction(act)
            self.theme_actions[key] = act

        self._shortcuts = []
        for title, keys, callback in (
            ("Focus receiver", "Ctrl+L", lambda: self._focus_control(self._server_combo)),
            ("Focus frequency", "Ctrl+F", lambda: self._focus_control(self._freq_spin)),
            ("Start or stop recording", "Ctrl+R", self._rec_btn.click),
            ("Connect or disconnect", "Ctrl+Return", self._connect_btn.click),
        ):
            act = QAction(title, self)
            act.setShortcut(QKeySequence(keys))
            act.triggered.connect(callback)
            self.addAction(act)
            self._shortcuts.append(act)

    def _focus_control(self, widget: QWidget) -> None:
        self._tabs.setCurrentIndex(0)
        widget.setFocus()
        if hasattr(widget, "selectAll"):
            widget.selectAll()  # type: ignore[attr-defined]
        elif isinstance(widget, QComboBox) and widget.lineEdit():
            widget.lineEdit().selectAll()

    # ------------------------------------------------------------------
    # Listen Tab Boxes
    # ------------------------------------------------------------------

    def _build_server_box(self) -> QGroupBox:
        box = QGroupBox("OpenWebRX+ server")
        g = QGridLayout(box)

        self._server_combo = QComboBox(editable=True)
        self._server_combo.setInsertPolicy(QComboBox.NoInsert)
        self._server_combo.lineEdit().setPlaceholderText("host:8073 or https://sdr.example.com")
        self._server_combo.lineEdit().returnPressed.connect(self._on_connect_clicked)

        self._connect_btn = QPushButton("Connect")
        self._connect_btn.setObjectName("connectAction")
        self._connect_btn.clicked.connect(self._on_connect_clicked)

        self._key_edit = QLineEdit()
        self._key_edit.setEchoMode(QLineEdit.Password)
        self._key_edit.setPlaceholderText("(optional magic key)")

        self._profile_combo = QComboBox()
        self._profile_combo.currentIndexChanged.connect(self._on_profile_selected)

        self._smeter_bar = QProgressBar()
        self._smeter_bar.setRange(-130, -10)
        self._smeter_bar.setValue(-130)
        self._smeter_bar.setFormat("—")

        g.addWidget(QLabel("Server"), 0, 0)
        g.addWidget(self._server_combo, 0, 1, 1, 2)
        g.addWidget(self._connect_btn, 0, 3)

        g.addWidget(QLabel("Profile"), 1, 0)
        g.addWidget(self._profile_combo, 1, 1)
        g.addWidget(QLabel("Key"), 1, 2)
        g.addWidget(self._key_edit, 1, 3)

        g.addWidget(QLabel("Signal"), 2, 0)
        g.addWidget(self._smeter_bar, 2, 1, 1, 3)
        g.setColumnStretch(1, 2)
        return box

    def _build_tune_box(self) -> QGroupBox:
        box = QGroupBox("Tuning")
        v = QVBoxLayout(box)

        # Big bold MHz frequency readout flanked by large − / + step buttons + Step selector
        row = QHBoxLayout()
        self._freq_spin = FreqSpinBox()
        self._freq_spin.setDecimals(6)
        self._freq_spin.setRange(0.001, 2000.0)
        self._freq_spin.setSuffix(" MHz")
        self._freq_spin.setSingleStep(0.001)
        self._freq_spin.setValue(7.074)
        self._freq_spin.setKeyboardTracking(False)          # commit on Enter / arrows / wheel only
        self._freq_spin.setAccelerated(True)
        self._freq_spin.setButtonSymbols(QAbstractSpinBox.NoButtons)
        ffont = QFont(self._freq_spin.font())
        ffont.setPointSize(ffont.pointSize() + 8)
        ffont.setBold(True)
        self._freq_spin.setFont(ffont)
        self._freq_spin.setMinimumWidth(220)
        self._freq_spin.valueChanged.connect(self._on_freq_edited)

        btn_font = QFont(self._freq_spin.font())
        btn_font.setBold(True)
        self._tune_down_btn = QPushButton("−")
        self._tune_down_btn.setFont(btn_font)
        self._tune_down_btn.setMinimumSize(46, 36)
        self._tune_down_btn.setAutoRepeat(True)
        self._tune_down_btn.setAccessibleName("Tune down")
        self._tune_down_btn.setToolTip("Tune down by one step")
        self._tune_down_btn.clicked.connect(lambda: self._freq_spin.stepBy(-1))

        self._tune_up_btn = QPushButton("+")
        self._tune_up_btn.setFont(btn_font)
        self._tune_up_btn.setMinimumSize(46, 36)
        self._tune_up_btn.setAutoRepeat(True)
        self._tune_up_btn.setAccessibleName("Tune up")
        self._tune_up_btn.setToolTip("Tune up by one step")
        self._tune_up_btn.clicked.connect(lambda: self._freq_spin.stepBy(1))

        self._step_combo = QComboBox()
        for hz in STEPS_HZ:
            if hz < 1000:
                label = f"{hz} Hz"
            elif hz < 100_000:
                label = f"{hz / 1000:g} kHz"
            else:
                label = f"{hz / 1_000_000:g} MHz"
            self._step_combo.addItem(label, hz)
        self._step_combo.setCurrentIndex(3)  # 1 kHz
        self._step_combo.currentIndexChanged.connect(self._on_step_changed)

        row.addWidget(self._tune_down_btn)
        row.addWidget(self._freq_spin, 1)
        row.addWidget(self._tune_up_btn)
        row.addWidget(QLabel("Step"))
        row.addWidget(self._step_combo)
        v.addLayout(row)

        # Checkable mode push buttons with 2 px accent border (analog row + DV row when advertised)
        mode_row = QHBoxLayout()
        mode_row.setSpacing(4)
        self._mode_group = QButtonGroup(self)
        self._mode_buttons: dict[str, QPushButton] = {}
        for name in ANALOG_MODES:
            b = QPushButton(name, checkable=True)
            b.setObjectName("modeButton")
            b.setMinimumWidth(48)
            b.setProperty("mode", name)
            if name == "HDR":
                b.setToolTip("HD Radio (NRSC-5)")
            self._mode_group.addButton(b)
            self._mode_buttons[name] = b
            mode_row.addWidget(b)
        mode_row.addStretch(1)
        v.addLayout(mode_row)

        self._dv_mode_row_widget = QWidget()
        dv_mode_row = QHBoxLayout(self._dv_mode_row_widget)
        dv_mode_row.setContentsMargins(0, 0, 0, 0)
        dv_mode_row.setSpacing(4)
        dv_lbl = QLabel("Digital")
        dv_lbl.setObjectName("subtleText")
        dv_mode_row.addWidget(dv_lbl)
        for name in DIGITAL_VOICE_MODES:
            b = QPushButton(name, checkable=True)
            b.setObjectName("modeButton")
            b.setMinimumWidth(52)
            b.setProperty("mode", name)
            b.setToolTip(f"{name} digital voice (server-decoded)")
            b.setVisible(False)
            self._mode_group.addButton(b)
            self._mode_buttons[name] = b
            dv_mode_row.addWidget(b)
        dv_mode_row.addStretch(1)
        self._dv_mode_row_widget.setVisible(False)
        v.addWidget(self._dv_mode_row_widget)

        self._decoder_row_widget = QWidget()
        decoder_row = QHBoxLayout(self._decoder_row_widget)
        decoder_row.setContentsMargins(0, 0, 0, 0)
        decoder_row.setSpacing(4)
        decoder_lbl = QLabel("Decode")
        decoder_lbl.setObjectName("subtleText")
        decoder_row.addWidget(decoder_lbl)
        self._decoder_buttons: dict[str, QPushButton] = {}
        for key, dec in DECODERS.items():
            b = QPushButton(dec.label, checkable=True)
            b.setObjectName("modeButton")
            b.setMinimumWidth(52)
            b.setToolTip(
                f"Decode {dec.label} on this frequency (decoded by the receiver)."
                + (" No audio while it runs." if dec.raw else "")
                + " Common channels are on the Messages tab."
            )
            b.clicked.connect(lambda checked, k=key: self._tune_decoder(k if checked else ""))
            self._decoder_buttons[key] = b
            decoder_row.addWidget(b)
        decoder_row.addStretch(1)
        v.addWidget(self._decoder_row_widget)

        self._mode_buttons["USB"].setChecked(True)
        self._mode_group.buttonClicked.connect(self._on_mode_clicked)

        # Bandwidth + Squelch
        row2 = QHBoxLayout()
        row2.addWidget(QLabel("Bandwidth"))
        self._bw_spin = QSpinBox()
        self._bw_spin.setRange(50, 400000)
        self._bw_spin.setSingleStep(100)
        self._bw_spin.setSuffix(" Hz")
        self._bw_spin.setValue(2600)
        self._bw_spin.setKeyboardTracking(False)
        self._bw_spin.valueChanged.connect(self._on_bw_changed)
        row2.addWidget(self._bw_spin)

        row2.addSpacing(12)
        row2.addWidget(QLabel("Squelch"))
        self._sq_auto_btn = QPushButton("Auto")
        self._sq_auto_btn.setToolTip("Set squelch automatically above the current signal floor")
        self._sq_auto_btn.clicked.connect(self._on_squelch_auto)
        row2.addWidget(self._sq_auto_btn)
        self._sq_slider = QSlider(Qt.Horizontal)
        self._sq_slider.setRange(-150, 0)
        self._sq_slider.setValue(-150)
        self._sq_slider.valueChanged.connect(self._on_squelch_changed)
        self._sq_slider.sliderReleased.connect(self._flush_squelch)
        row2.addWidget(self._sq_slider, 1)
        self._sq_lbl = QLabel("Off")
        self._sq_lbl.setMinimumWidth(48)
        row2.addWidget(self._sq_lbl)
        v.addLayout(row2)
        return box

    def _build_presets_tab_box(self) -> QGroupBox:
        box = QGroupBox("Quick Tune Presets")
        v = QVBoxLayout(box)
        v.setSpacing(8)
        self._presets_empty_lbl = QLabel("No presets configured. Use Edit presets… or Reset defaults below.")
        self._presets_empty_lbl.setObjectName("subtleText")
        self._presets_empty_lbl.hide()
        v.addWidget(self._presets_empty_lbl)
        v.addWidget(self._build_quick_tune())

        actions = QHBoxLayout()
        edit_btn = QPushButton("Edit presets…")
        edit_btn.clicked.connect(self._edit_quick_tune)
        import_btn = QPushButton("Import…")
        import_btn.clicked.connect(self._import_quick_tune)
        export_btn = QPushButton("Export…")
        export_btn.clicked.connect(self._export_quick_tune)
        reset_btn = QPushButton("Reset to NOAA / FRS / GMRS")
        reset_btn.clicked.connect(self._reset_default_presets)
        actions.addWidget(edit_btn)
        actions.addWidget(import_btn)
        actions.addWidget(export_btn)
        actions.addStretch(1)
        actions.addWidget(reset_btn)
        v.addLayout(actions)
        return box

    def _build_quick_tune(self) -> QWidget:
        self._quick_tune_box = QWidget()
        self._quick_tune_box.setAccessibleName("Quick Tune")
        layout = QGridLayout(self._quick_tune_box)
        layout.setContentsMargins(0, 2, 0, 0)
        layout.setSpacing(4)
        self._quick_tune_buttons: list[QPushButton] = []
        for idx in range(MAX_PRESETS):
            btn = QPushButton()
            btn.clicked.connect(lambda _c=False, b=btn: self._on_preset_clicked(b))
            layout.addWidget(btn, idx // PRESET_COLUMNS, idx % PRESET_COLUMNS)
            btn.hide()
            self._quick_tune_buttons.append(btn)
        self._quick_tune_box.hide()
        return self._quick_tune_box

    def _build_dv_box(self) -> QGroupBox:
        self._dv_box = QGroupBox("Digital Voice")
        v = QVBoxLayout(self._dv_box)
        v.setSpacing(4)

        top = QHBoxLayout()
        self._hd_art_lbl = QLabel()
        self._hd_art_lbl.setAccessibleName("HD Radio artwork")
        self._hd_art_lbl.setVisible(False)
        top.addWidget(self._hd_art_lbl)
        self._dv_info_lbl = QLabel("Waiting for digital voice frame…")
        self._dv_info_lbl.setTextFormat(Qt.PlainText)
        self._dv_info_lbl.setWordWrap(True)
        top.addWidget(self._dv_info_lbl, 1)
        self._dmr_slot_combo = QComboBox()
        self._dmr_slot_combo.addItem("TS1 + TS2", 3)
        self._dmr_slot_combo.addItem("TS1 only", 1)
        self._dmr_slot_combo.addItem("TS2 only", 2)
        self._dmr_slot_combo.currentIndexChanged.connect(self._on_dmr_slot_changed)
        top.addWidget(self._dmr_slot_combo)
        self._hdr_prog_combo = QComboBox()
        for pid in range(4):
            self._hdr_prog_combo.addItem(f"HD{pid + 1}", pid)
        self._hdr_prog_combo.setToolTip("HD Radio subchannel program")
        self._hdr_prog_combo.currentIndexChanged.connect(self._on_hdr_program_changed)
        self._hdr_prog_combo.setVisible(False)
        top.addWidget(self._hdr_prog_combo)
        v.addLayout(top)

        # Dual timeslot row for DMR (TS1 & TS2 independently)
        self._dmr_slots_widget = QWidget()
        sl = QHBoxLayout(self._dmr_slots_widget)
        sl.setContentsMargins(0, 0, 0, 0)
        self._ts1_lbl = QLabel("TS1: Idle")
        self._ts1_lbl.setObjectName("subtleText")
        self._ts2_lbl = QLabel("TS2: Idle")
        self._ts2_lbl.setObjectName("subtleText")
        sl.addWidget(self._ts1_lbl, 1)
        sl.addWidget(self._ts2_lbl, 1)
        v.addWidget(self._dmr_slots_widget)

        self._dv_box.setVisible(False)
        return self._dv_box

    def _build_waterfall_box(self) -> QGroupBox:
        wf_box = QGroupBox("Waterfall")
        wf_box.setObjectName("waterfallBox")
        wfl = QVBoxLayout(wf_box)
        wfl.setContentsMargins(6, 4, 6, 4)
        wfl.setSpacing(5)

        wf_ctrl = QHBoxLayout()
        wf_ctrl.setContentsMargins(0, 0, 2, 0)
        wf_ctrl.setSpacing(5)
        self._span_lbl = QLabel("")
        self._span_lbl.setObjectName("subtleText")
        self._span_lbl.setMinimumWidth(90)
        wf_ctrl.addWidget(self._span_lbl)
        wf_ctrl.addStretch(1)

        z_out = QPushButton("−")
        z_out.setToolTip("Zoom out")
        z_out.setMinimumWidth(30)
        z_out.clicked.connect(lambda: self._wf_model.zoom_by(0.75))
        z_in = QPushButton("+")
        z_in.setToolTip("Zoom in")
        z_in.setMinimumWidth(30)
        z_in.clicked.connect(lambda: self._wf_model.zoom_by(1.33))
        z_full = QPushButton("Full")
        z_full.setToolTip("Show the full profile span")
        z_full.clicked.connect(self._wf_model.reset_view)
        self._wf_auto_cb = QCheckBox("Auto levels")
        self._wf_auto_cb.setChecked(True)
        self._wf_auto_cb.toggled.connect(self._wf_model.set_auto_levels)

        wf_ctrl.addWidget(z_out)
        wf_ctrl.addWidget(z_in)
        wf_ctrl.addWidget(z_full)
        wf_ctrl.addWidget(self._wf_auto_cb)
        wfl.addLayout(wf_ctrl)

        self._wf_view = WaterfallWidget(self._wf_model)
        self._wf_view.tuneRequested.connect(self._on_waterfall_tune)
        self._wf_view.bookmarkRequested.connect(self._on_bookmark_clicked)
        wfl.addWidget(self._wf_view, 1)
        return wf_box

    # ------------------------------------------------------------------
    # Audio Tab Boxes (matching KiwiSDR Remote 1:1)
    # ------------------------------------------------------------------

    def _build_audio_box(self) -> QGroupBox:
        box = QGroupBox("Audio output device (virtual cable / speakers)")
        g = QGridLayout(box)

        self._play_cbs: list[QCheckBox] = []
        self._play_combos: list[QComboBox] = []
        self._play_sliders: list[QSlider] = []
        self._play_gain_lbls: list[QLabel] = []

        for slot, label in enumerate(("Play to", "Also play to")):
            base_row = slot * 2
            cb = QCheckBox(label)
            combo = QComboBox()
            slider = QSlider(Qt.Horizontal)
            slider.setRange(0, 200)
            slider.setValue(100)
            glbl = QLabel("100%")
            glbl.setMinimumWidth(42)
            glbl.setAlignment(Qt.AlignRight | Qt.AlignVCenter)

            cb.toggled.connect(lambda _c, i=slot: self._apply_play_slot(i))
            combo.currentIndexChanged.connect(lambda _x, i=slot: self._apply_play_slot(i))
            slider.valueChanged.connect(lambda v, i=slot, lbl=glbl: self._on_gain_changed(i, v, lbl))

            g.addWidget(cb, base_row, 0)
            g.addWidget(combo, base_row, 1)
            if slot == 0:
                ref_btn = QPushButton("Refresh")
                ref_btn.clicked.connect(self._refresh_audio_devices)
                g.addWidget(ref_btn, base_row, 2)
            g.addWidget(QLabel("Gain"), base_row + 1, 0)
            g.addWidget(slider, base_row + 1, 1)
            g.addWidget(glbl, base_row + 1, 2)

            self._play_cbs.append(cb)
            self._play_combos.append(combo)
            self._play_sliders.append(slider)
            self._play_gain_lbls.append(glbl)

        g.setColumnStretch(1, 1)
        self._refresh_audio_devices()
        if not HAVE_SOUNDDEVICE:
            for cb in self._play_cbs:
                cb.setEnabled(False)
                cb.setToolTip(f"PortAudio not available: {sounddevice_error()}")
        return box

    def _build_record_box(self) -> QGroupBox:
        box = QGroupBox("Record to file")
        g = QGridLayout(box)

        self._rec_fmt_combo = QComboBox()
        self._rec_fmt_combo.addItem("WAV (16-bit PCM, native rate)", ".wav")
        if HAVE_PYAV:
            self._rec_fmt_combo.addItem("M4A (AAC, 64 kbit/s)", ".m4a")

        self._rec_dir_edit = QLineEdit(default_record_dir())
        choose_btn = QPushButton("Choose…")
        choose_btn.clicked.connect(self._on_browse_rec_dir)
        open_btn = QPushButton("Open")
        open_btn.clicked.connect(self._on_open_rec_dir)

        self._rec_btn = QPushButton("● Record")
        self._rec_btn.setObjectName("recordAction")
        self._rec_btn.setCheckable(True)
        self._rec_btn.clicked.connect(self._on_record_toggled)
        self._rec_status_lbl = QLabel("Ready to record")
        self._rec_status_lbl.setObjectName("subtleText")

        g.addWidget(QLabel("Format"), 0, 0)
        g.addWidget(self._rec_fmt_combo, 0, 1, 1, 3)

        g.addWidget(QLabel("Folder"), 1, 0)
        g.addWidget(self._rec_dir_edit, 1, 1)
        g.addWidget(choose_btn, 1, 2)
        g.addWidget(open_btn, 1, 3)

        rec_row = QHBoxLayout()
        rec_row.addWidget(self._rec_btn)
        rec_row.addWidget(self._rec_status_lbl, 1)
        g.addLayout(rec_row, 2, 0, 1, 4)
        g.setColumnStretch(1, 1)
        return box

    # ------------------------------------------------------------------
    # DSP, Automation, Log Tabs
    # ------------------------------------------------------------------

    def _build_server_dsp_box(self) -> QGroupBox:
        box = QGroupBox("OpenWebRX+ Noise Reduction")
        layout = QFormLayout(box)
        self._nr_cb = QCheckBox("Enable server noise reduction")
        self._nr_thresh = QSpinBox()
        self._nr_thresh.setRange(-100, 100)
        self._nr_thresh.setValue(0)
        self._nr_thresh.setKeyboardTracking(False)
        self._nr_cb.toggled.connect(self._apply_dsp)
        self._nr_thresh.valueChanged.connect(self._apply_dsp)
        layout.addRow(self._nr_cb)
        row = QHBoxLayout()
        row.addWidget(QLabel("Threshold"))
        row.addWidget(self._nr_thresh)
        row.addStretch(1)
        layout.addRow(row)
        return box

    def _build_audio_bandpass_box(self) -> QGroupBox:
        en, center, width = DEFAULT_AUDIO_BANDPASS
        box = QGroupBox("Audio Bandpass")
        layout = QFormLayout(box)
        self._bp_cb = QCheckBox("Enable audio bandpass", checked=en)
        self._bp_center = QSpinBox(minimum=50, maximum=20000, singleStep=50, value=center, suffix=" Hz")
        self._bp_width = QSpinBox(minimum=50, maximum=20000, singleStep=50, value=width, suffix=" Hz")
        self._bp_center.setKeyboardTracking(False)
        self._bp_width.setKeyboardTracking(False)
        for w in (self._bp_cb, self._bp_center, self._bp_width):
            (w.toggled if isinstance(w, QCheckBox) else w.valueChanged).connect(self._apply_dsp)
        layout.addRow(self._bp_cb)
        row = QHBoxLayout()
        row.addWidget(QLabel("Center"))
        row.addWidget(self._bp_center)
        row.addWidget(QLabel("Width"))
        row.addWidget(self._bp_width)
        row.addStretch(1)
        layout.addRow(row)
        box.setEnabled(HAVE_SCIPY)
        return box

    def _build_manual_notch_box(self) -> QGroupBox:
        en, center, width = DEFAULT_AUDIO_NOTCH
        box = QGroupBox("Manual Notch")
        layout = QFormLayout(box)
        self._notch_cb = QCheckBox("Enable manual notch", checked=en)
        self._notch_center = QSpinBox(minimum=50, maximum=20000, singleStep=10, value=center, suffix=" Hz")
        self._notch_width = QSpinBox(minimum=10, maximum=2000, singleStep=10, value=width, suffix=" Hz")
        self._notch_center.setKeyboardTracking(False)
        self._notch_width.setKeyboardTracking(False)
        for w in (self._notch_cb, self._notch_center, self._notch_width):
            (w.toggled if isinstance(w, QCheckBox) else w.valueChanged).connect(self._apply_dsp)
        layout.addRow(self._notch_cb)
        row = QHBoxLayout()
        row.addWidget(QLabel("Frequency"))
        row.addWidget(self._notch_center)
        row.addWidget(QLabel("Width"))
        row.addWidget(self._notch_width)
        row.addStretch(1)
        layout.addRow(row)
        box.setEnabled(HAVE_SCIPY)
        return box

    def _build_rigctl_box(self) -> QGroupBox:
        box = QGroupBox("Hamlib rigctld (NET rigctl model 2)")
        rl = QHBoxLayout(box)
        self._rig_cb = QCheckBox("Enable on 127.0.0.1, port")
        self._rig_port = QSpinBox(minimum=1024, maximum=65535, value=4532)
        self._rig_cb.toggled.connect(self._toggle_rigctld)
        rl.addWidget(self._rig_cb)
        rl.addWidget(self._rig_port)
        rl.addStretch(1)
        return box

    def _build_api_box(self) -> QGroupBox:
        box = QGroupBox("Remote control API (/api/v1)")
        al = QHBoxLayout(box)
        self._api_cb = QCheckBox("API on 127.0.0.1, port")
        self._api_port = QSpinBox(minimum=1024, maximum=65535, value=7373)
        self._api_token = QLineEdit()
        self._api_token.setPlaceholderText("Optional bearer token")
        self._api_cb.toggled.connect(self._toggle_api)
        al.addWidget(self._api_cb)
        al.addWidget(self._api_port)
        al.addWidget(self._api_token, 1)
        return box

    def _build_dv_log_tab(self) -> QWidget:
        page = QWidget()
        lay = QVBoxLayout(page)
        self._dv_table = QTableWidget(0, 7)
        self._dv_table.setHorizontalHeaderLabels(["UTC", "MHz", "Mode", "Slot", "Source", "Target", "Info"])
        self._dv_table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self._dv_table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self._dv_table.verticalHeader().setVisible(False)
        hdr = self._dv_table.horizontalHeader()
        hdr.setSectionResizeMode(QHeaderView.ResizeToContents)
        hdr.setStretchLastSection(True)
        lay.addWidget(self._dv_table, 1)

        btns = QHBoxLayout()
        btns.addStretch(1)
        clear_btn = QPushButton("Clear")
        clear_btn.clicked.connect(self._on_clear_dv_log)
        export_btn = QPushButton("Export CSV…")
        export_btn.clicked.connect(self._on_export_dv_csv)
        btns.addWidget(clear_btn)
        btns.addWidget(export_btn)
        lay.addLayout(btns)
        return page

    def _on_clear_dv_log(self) -> None:
        self.service.clear_dv_log()
        self._dv_table.setRowCount(0)

    def _on_export_dv_csv(self) -> None:
        path, _ = QFileDialog.getSaveFileName(self, "Export DV Log", "dv_log.csv", "CSV files (*.csv)")
        if not path:
            return
        try:
            with open(path, "w", encoding="utf-8", newline="") as f:
                w = csv.writer(f)
                w.writerow(["timestamp_utc", "freq_mhz", "protocol", "slot", "source", "target", "alias", "mode"])
                for e in self.service.dv.log_entries():
                    w.writerow(map(csv_field, [
                        e.timestamp_utc,
                        f"{e.freq_hz / 1_000_000.0:.6f}",
                        e.protocol,
                        f"TS{e.slot + 1}" if e.slot is not None else "",
                        e.source,
                        e.target,
                        e.alias,
                        e.mode,
                    ]))
        except OSError as e:
            QMessageBox.warning(self, "Export DV Log", str(e))

    def _append_dv_log_row(self, entry: DvLogEntry) -> None:
        self._dv_table.insertRow(0)
        vals = [
            entry.timestamp_utc.replace("T", " ").rstrip("Z"),
            f"{entry.freq_hz / 1_000_000.0:.4f}",
            entry.protocol,
            f"TS{entry.slot + 1}" if entry.slot is not None else "—",
            entry.source or "—",
            entry.target or "—",
            " · ".join(p for p in (entry.mode, entry.alias) if p),
        ]
        for col, text in enumerate(vals):
            self._dv_table.setItem(0, col, QTableWidgetItem(text))
        if self._dv_table.rowCount() > 200:
            self._dv_table.setRowCount(200)

    def _update_dv_ui_visibility(self, mode: str, decoder: str = "") -> None:
        dv = is_digital_voice(mode)
        hdr = mode == "HDR"
        self._dv_box.setVisible(dv or hdr)
        self._dv_box.setTitle("HD Radio" if hdr else "Digital Voice")
        if hdr and "digital voice" in self._dv_info_lbl.text().lower():
            self._dv_info_lbl.setText("Waiting for HD Radio sync…")
        self._dmr_slot_combo.setVisible(mode == "DMR")
        self._dmr_slots_widget.setVisible(mode == "DMR")
        self._hdr_prog_combo.setVisible(hdr)
        automatic = dv or hdr or bool(decoder)
        self._sq_slider.setEnabled(not automatic)
        self._sq_auto_btn.setEnabled(not automatic)
        tip = "Off while decoding" if decoder else "Handled automatically in digital modes" if automatic else ""
        self._sq_slider.setToolTip(tip)
        self._sq_auto_btn.setToolTip(tip or "Set squelch automatically above the current signal floor")

    def _build_packet_tab(self) -> QWidget:
        page = QWidget()
        lay = QVBoxLayout(page)

        row = QHBoxLayout()
        row.addWidget(QLabel("Decoder"))
        self._channel_combo = QComboBox()
        for key, dec in DECODERS.items():
            self._channel_combo.addItem(dec.label, key)
        self._channel_combo.currentIndexChanged.connect(self._refresh_channels)
        row.addWidget(self._channel_combo)
        self._channel_buttons: list[QPushButton] = []
        for _ in range(max(len(d.channels) for d in DECODERS.values())):
            btn = QPushButton(checkable=True)
            btn.setObjectName("modeButton")
            btn.clicked.connect(lambda checked, b=btn: self._on_channel_clicked(b, checked))
            row.addWidget(btn)
            self._channel_buttons.append(btn)
        row.addStretch(1)
        self._mesh_channels_btn = QPushButton("Channels…")
        self._mesh_channels_btn.setToolTip("Choose which MeshCore hashtag channels to read")
        self._mesh_channels_btn.clicked.connect(self._edit_mesh_channels)
        row.addWidget(self._mesh_channels_btn)
        lay.addLayout(row)
        self._decoder_hint_lbl = QLabel()
        self._decoder_hint_lbl.setObjectName("subtleText")
        self._decoder_hint_lbl.setWordWrap(True)
        lay.addWidget(self._decoder_hint_lbl)

        self._pkt_table = QTableWidget(0, 7)
        self._pkt_table.setHorizontalHeaderLabels(["UTC", "MHz", "Decoder", "From", "To / Path", "Type", "Message"])
        self._pkt_table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self._pkt_table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self._pkt_table.setSelectionMode(QAbstractItemView.SingleSelection)
        self._pkt_table.setWordWrap(False)
        self._pkt_table.verticalHeader().setVisible(False)
        hdr = self._pkt_table.horizontalHeader()
        hdr.setSectionResizeMode(QHeaderView.ResizeToContents)
        hdr.setStretchLastSection(True)
        for col, width in ((4, 110), (5, 110)):     # leave the room to the message
            hdr.setSectionResizeMode(col, QHeaderView.Interactive)
            self._pkt_table.setColumnWidth(col, width)
        self._pkt_table.itemSelectionChanged.connect(self._show_selected_packet)
        self._pkt_table.setContextMenuPolicy(Qt.CustomContextMenu)
        self._pkt_table.customContextMenuRequested.connect(self._on_packet_menu)

        # Aircraft messages can run to dozens of lines: the selected one is shown in full.
        self._pkt_detail = QPlainTextEdit(readOnly=True)
        self._pkt_detail.setAccessibleName("Selected message")
        self._pkt_detail.setPlaceholderText("Select a message to read all of it.")
        self._pkt_detail.setFont(QFontDatabase.systemFont(QFontDatabase.FixedFont))
        split = QSplitter(Qt.Vertical)
        split.addWidget(self._pkt_table)
        split.addWidget(self._pkt_detail)
        split.setStretchFactor(0, 3)
        split.setStretchFactor(1, 1)
        lay.addWidget(split, 1)

        btns = QHBoxLayout()
        self._pkt_map_btn = QPushButton("Show on map")
        self._pkt_map_btn.setToolTip("Open the selected message's position in OpenStreetMap")
        self._pkt_map_btn.setEnabled(False)
        self._pkt_map_btn.clicked.connect(self._open_packet_map)
        btns.addWidget(self._pkt_map_btn)
        btns.addStretch(1)
        clear_btn = QPushButton("Clear")
        clear_btn.clicked.connect(self._on_clear_packet_log)
        export_btn = QPushButton("Export CSV…")
        export_btn.clicked.connect(self._on_export_packet_csv)
        btns.addWidget(clear_btn)
        btns.addWidget(export_btn)
        lay.addLayout(btns)
        self._refresh_channels()
        return page

    def _tune_decoder(self, decoder: str, freq_hz: int | None = None) -> None:
        try:
            self.service.tune(freq_hz=freq_hz, secondary_mod=decoder)
        except Exception as e:
            self._append_log(f"Decoder error: {e}")

    def _on_channel_clicked(self, btn: QPushButton, checked: bool) -> None:
        if checked:
            self._tune_decoder(self._channel_combo.currentData(), btn.property("hz"))
        else:
            self._tune_decoder("")

    def _refresh_channels(self) -> None:
        """Show the chosen decoder's channels, with the running one highlighted."""
        key = self._channel_combo.currentData()
        dec = DECODERS[key]
        tune = self.service.radio.tune
        usable = key in self._available_decoders
        for i, btn in enumerate(self._channel_buttons):
            btn.setVisible(i < len(dec.channels))
            if i < len(dec.channels):
                btn.setText(f"{dec.channels[i] / 1e6:.3f}")
                btn.setProperty("hz", dec.channels[i])
                btn.setAccessibleName(f"{dec.label} on {dec.channels[i] / 1e6:.3f} megahertz")
                btn.setChecked(tune.secondary_mod == key and tune.freq_hz == dec.channels[i])
                btn.setEnabled(usable)
        self._mesh_channels_btn.setVisible(key == "meshcore")
        running = DECODERS.get(tune.secondary_mod)
        if not usable:
            hint = f"This receiver doesn't decode {dec.label}."
        elif running is not None:
            hint = f"Decoding {running.label} on {tune.freq_hz / 1e6:.4f} MHz. Click the channel again to stop."
        else:
            hint = f"For another frequency, tune to it and choose {dec.label} on the Listen tab."
        self._decoder_hint_lbl.setText(hint)

    def _edit_mesh_channels(self) -> None:
        text, ok = QInputDialog.getMultiLineText(
            self, "MeshCore channels",
            "Hashtag channels to read, one per line. Capital letters matter.\nPublic is always read.",
            "\n".join(self._mesh_channels),
        )
        if ok:
            self._set_mesh_channels(text)
            self._settings.setValue("mesh_channels", "\n".join(self._mesh_channels))

    def _set_mesh_channels(self, text: str) -> None:
        names = (normalize_hashtag(line) for line in text.splitlines())
        self._mesh_channels = list(dict.fromkeys(n for n in names if n))
        self.service.set_mesh_channels(self._mesh_channels)

    def _selected_packet(self) -> PacketMessage | None:
        rows = self._pkt_table.selectionModel().selectedRows()
        return self._pkt_table.item(rows[0].row(), 0).data(Qt.UserRole) if rows else None

    @staticmethod
    def _packet_text(pkt: PacketMessage) -> str:
        """The whole message, for reading and copying."""
        who = " · ".join(p for p in (pkt.flight, pkt.source) if p) or pkt.mode
        if pkt.destination:
            who += f" → {pkt.destination}"
        details = [pkt.timestamp_utc, f"{pkt.freq_hz / 1e6:.4f} MHz", pkt.mode, pkt.kind, pkt.path]
        if pkt.lat is not None and pkt.lon is not None:
            details.append(f"{pkt.lat:.4f}, {pkt.lon:.4f}")
        return "\n".join(p for p in (who, " · ".join(d for d in details if d), pkt.comment) if p)

    def _show_selected_packet(self) -> None:
        pkt = self._selected_packet()
        self._pkt_detail.setPlainText(self._packet_text(pkt) if pkt else "")
        self._pkt_map_btn.setEnabled(pkt is not None and map_url(pkt) is not None)

    def _on_packet_menu(self, pos) -> None:
        pkt = self._selected_packet()
        if pkt is None:
            return
        menu = QMenu(self)
        menu.addAction("Copy", lambda: QApplication.clipboard().setText(self._packet_text(pkt)))
        if map_url(pkt) is not None:
            menu.addAction("Show on map", self._open_packet_map)
        menu.exec(self._pkt_table.viewport().mapToGlobal(pos))

    def _open_packet_map(self) -> None:
        pkt = self._selected_packet()
        url = map_url(pkt) if pkt is not None else None
        if url is not None:
            QDesktopServices.openUrl(url)

    def _on_clear_packet_log(self) -> None:
        self.service.clear_packet_log()
        self._pkt_table.setRowCount(0)
        self._show_selected_packet()

    def _on_export_packet_csv(self) -> None:
        path, _ = QFileDialog.getSaveFileName(self, "Export messages", "messages.csv", "CSV files (*.csv)")
        if not path:
            return
        columns = ["mode", "source", "destination", "path", "lat", "lon", "comment", "flight", "kind"]
        try:
            with open(path, "w", encoding="utf-8", newline="") as f:
                w = csv.writer(f)
                w.writerow(["timestamp_utc", "freq_mhz"] + columns[:-1] + ["type"])
                for p in self.service.packet_log():
                    w.writerow([p["timestamp_utc"], f"{p['freq_hz'] / 1_000_000.0:.6f}"] + [csv_field(p[c]) for c in columns])
        except OSError as e:
            QMessageBox.warning(self, "Export messages", str(e))

    def _append_packet_row(self, pkt: PacketMessage) -> None:
        self._pkt_table.insertRow(0)
        dest_path = pkt.destination
        if pkt.path:
            dest_path = f"{dest_path} via {pkt.path}" if dest_path else pkt.path
        vals = [
            pkt.timestamp_utc[11:19],
            f"{pkt.freq_hz / 1_000_000.0:.3f}",
            pkt.mode,
            " · ".join(p for p in (pkt.flight, pkt.source) if p) or "—",
            dest_path or "—",
            pkt.kind or "—",
            " ".join(pkt.comment.split()),
        ]
        for col, text in enumerate(vals):
            self._pkt_table.setItem(0, col, QTableWidgetItem(text))
        self._pkt_table.item(0, 0).setData(Qt.UserRole, pkt)
        if self._pkt_table.rowCount() > PACKET_LOG_LIMIT:
            self._pkt_table.setRowCount(PACKET_LOG_LIMIT)

    def _build_log_tab(self) -> QWidget:
        page = QWidget()
        lay = QVBoxLayout(page)
        self._log_view = QPlainTextEdit(readOnly=True, maximumBlockCount=MAX_LOG_LINES)
        self._log_view.setAccessibleName("Application log")
        lay.addWidget(self._log_view, 1)
        export_btn = QPushButton("Export log…")
        export_btn.clicked.connect(self._on_export_log)
        lay.addWidget(export_btn, alignment=Qt.AlignRight)
        return page

    # ------------------------------------------------------------------
    # Quick Tune Presets (MHz)
    # ------------------------------------------------------------------

    def _format_quick_tune(self, entries: list[tuple[str, float, str | None]]) -> str:
        lines = []
        for label, mhz, mode in entries:
            lines.append(f"{label}, {mhz:g}, {mode}\n" if mode else f"{label}, {mhz:g}\n")
        return PRESET_HEADER + "".join(lines)

    def _ensure_default_presets(self) -> None:
        if self._preset_path.exists():
            return
        try:
            self._preset_path.parent.mkdir(parents=True, exist_ok=True)
            self._preset_path.write_text(self._format_quick_tune(DEFAULT_PRESETS), encoding="utf-8")
        except OSError as exc:
            log.warning("Could not write default presets to %s: %s", self._preset_path, exc)

    def _reset_default_presets(self) -> None:
        try:
            self._preset_path.parent.mkdir(parents=True, exist_ok=True)
            self._preset_path.write_text(self._format_quick_tune(DEFAULT_PRESETS), encoding="utf-8")
        except OSError as exc:
            QMessageBox.warning(self, "Reset presets", str(exc))
            return
        self._preset_file = None
        self._reload_quick_tune()
        self.statusBar().showMessage(f"Loaded {len(DEFAULT_PRESETS)} NOAA / FRS / GMRS presets", 5000)

    def _edit_quick_tune(self) -> None:
        self._reload_quick_tune()
        dlg = QDialog(self)
        dlg.setWindowTitle("Edit presets")
        dlg.resize(440, 320)
        layout = QVBoxLayout(dlg)
        table = QTableWidget(0, 3)
        table.setHorizontalHeaderLabels(["Name", "Freq (MHz)", "Mode"])
        table.horizontalHeader().setSectionResizeMode(QHeaderView.Stretch)
        table.setSelectionBehavior(QAbstractItemView.SelectRows)
        layout.addWidget(table)

        def _add_row(entry: tuple[str, float, str | None] | None = None) -> None:
            r = table.rowCount()
            if r >= MAX_PRESETS:
                return
            table.insertRow(r)
            label, mhz, mode = entry if entry is not None else ("", None, None)
            table.setItem(r, 0, QTableWidgetItem(label))
            table.setItem(r, 1, QTableWidgetItem(f"{mhz:g}" if mhz is not None else ""))
            mode_cb = QComboBox()
            mode_cb.addItem("", "")
            for m in ALL_MODES:
                mode_cb.addItem(m, m)
            if mode:
                mode_cb.setCurrentText(mode)
            table.setCellWidget(r, 2, mode_cb)

        for entry in self._preset_entries:
            _add_row(entry)

        btns = QHBoxLayout()
        add_btn = QPushButton("Add")
        add_btn.clicked.connect(lambda: _add_row(None))
        del_btn = QPushButton("Remove")
        del_btn.clicked.connect(lambda: table.removeRow(table.currentRow()) if table.currentRow() >= 0 else None)
        btns.addWidget(add_btn)
        btns.addWidget(del_btn)
        btns.addStretch(1)
        layout.addLayout(btns)
        box = QDialogButtonBox(QDialogButtonBox.Save | QDialogButtonBox.Cancel)
        box.accepted.connect(dlg.accept)
        box.rejected.connect(dlg.reject)
        layout.addWidget(box)
        if dlg.exec() != QDialog.Accepted:
            return
        lines = []
        for r in range(table.rowCount()):
            name = (table.item(r, 0).text() if table.item(r, 0) else "").strip()
            mhz = (table.item(r, 1).text() if table.item(r, 1) else "").strip()
            if not name and not mhz:
                continue
            mode = table.cellWidget(r, 2).currentData() or ""
            parts = [name, mhz]
            if mode:
                parts.append(mode)
            lines.append(", ".join(parts))
        entries, problems = parse_quick_tune_with_problems("\n".join(lines))
        if problems:
            QMessageBox.warning(self, "Edit presets", "\n".join(problems))
        try:
            self._preset_path.parent.mkdir(parents=True, exist_ok=True)
            self._preset_path.write_text(self._format_quick_tune(entries), encoding="utf-8")
        except OSError as exc:
            QMessageBox.warning(self, "Edit presets", str(exc))
            return
        self._preset_file = None
        self._reload_quick_tune()

    def _import_quick_tune(self) -> None:
        path, _ = QFileDialog.getOpenFileName(
            self, "Import presets", "", "Frequency files (*.txt *.csv);;All files (*)"
        )
        if not path:
            return
        try:
            with open(path, "rb") as source:
                contents = source.read(MAX_PRESET_FILE_BYTES + 1)
        except OSError as exc:
            QMessageBox.warning(self, "Import presets", str(exc))
            return
        if len(contents) > MAX_PRESET_FILE_BYTES:
            QMessageBox.warning(self, "Import presets", f"Preset file exceeds {MAX_PRESET_FILE_BYTES} bytes.")
            return
        entries, _ = parse_quick_tune_with_problems(contents.decode("utf-8-sig", errors="replace"))
        if not entries:
            QMessageBox.warning(self, "Import presets", "No valid 'name, MHz' entries were found.")
            return
        try:
            self._preset_path.parent.mkdir(parents=True, exist_ok=True)
            self._preset_path.write_bytes(contents)
        except OSError as exc:
            QMessageBox.warning(self, "Import presets", str(exc))
            return
        self._preset_file = None
        self._reload_quick_tune()
        suffix = "" if len(entries) == 1 else "s"
        self.statusBar().showMessage(f"Imported {len(entries)} preset{suffix}", 5000)

    def _export_quick_tune(self) -> None:
        self._reload_quick_tune()
        if not self._preset_entries:
            QMessageBox.information(self, "Export presets", "There are no presets to export.")
            return
        path, _ = QFileDialog.getSaveFileName(
            self, "Export presets", "quicktune.txt", "Frequency files (*.txt *.csv);;All files (*)"
        )
        if not path:
            return
        try:
            text = (
                self._preset_file.decode("utf-8-sig", errors="replace")
                if self._preset_file
                else self._format_quick_tune(self._preset_entries)
            )
            Path(path).write_text(text, encoding="utf-8")
        except OSError as exc:
            QMessageBox.warning(self, "Export presets", str(exc))
            return
        self.statusBar().showMessage(f"Presets exported to {path}", 5000)

    def _reload_quick_tune(self) -> None:
        try:
            with self._preset_path.open("rb") as f:
                contents = f.read(MAX_PRESET_FILE_BYTES + 1)
        except FileNotFoundError:
            contents = b""
        except OSError:
            return
        if contents == self._preset_file:
            return
        self._preset_file = contents
        if len(contents) > MAX_PRESET_FILE_BYTES:
            log.warning("quicktune.txt exceeds %d bytes", MAX_PRESET_FILE_BYTES)
            return

        entries, _ = parse_quick_tune_with_problems(contents.decode("utf-8-sig", errors="replace"))
        self._preset_entries = entries
        for btn, (label, mhz, mode) in zip(self._quick_tune_buttons, entries):
            btn.setText(label.replace("&", "&&"))
            btn.setProperty("mhz", mhz)
            btn.setProperty("mode", mode or "")
            tip = f"{label} · {mhz:g} MHz" + (f" · {mode}" if mode else "")
            btn.setToolTip(tip)
            btn.show()
        for btn in self._quick_tune_buttons[len(entries):]:
            btn.hide()
        self._quick_tune_box.setVisible(bool(entries))
        self._wf_view.set_presets([
            Bookmark(name=label, freq_hz=round(mhz * 1e6), modulation=mode or "") for label, mhz, mode in entries
        ])
        if hasattr(self, "_presets_empty_lbl"):
            self._presets_empty_lbl.setVisible(not entries)

    def _on_preset_clicked(self, btn: QPushButton) -> None:
        mhz = btn.property("mhz")
        mode = btn.property("mode") or None
        if mhz is None:
            return
        try:
            self.service.tune(freq_hz=float(mhz) * 1_000_000.0, mode=mode)
        except Exception as e:
            self._append_log(f"Preset tune error: {e}")

    # ------------------------------------------------------------------
    # Actions & Event Handling
    # ------------------------------------------------------------------

    def _tick(self) -> None:
        batch = self._log_buffer.drain()
        if batch:
            self._log_view.appendPlainText(batch)
        self._reload_quick_tune()

    def _populate_modes(self) -> None:
        any_dv = False
        for name in DIGITAL_VOICE_MODES:
            btn = self._mode_buttons.get(name)
            if btn is not None:
                vis = name in self._available_dv_modes
                btn.setVisible(vis)
                any_dv = any_dv or vis
        if hasattr(self, "_dv_mode_row_widget"):
            self._dv_mode_row_widget.setVisible(any_dv)

    def _populate_decoders(self) -> None:
        for key, btn in self._decoder_buttons.items():
            btn.setVisible(key in self._available_decoders)
        self._decoder_row_widget.setVisible(bool(self._available_decoders))
        self._refresh_channels()

    def _sync_mode_buttons(self, tune: TuneState) -> None:
        """Highlight the mode and decoder. Raw decoders use no mode, so none is highlighted."""
        self._mode_group.setExclusive(False)
        for name, btn in self._mode_buttons.items():
            btn.setChecked(name == tune.mode and not tune.is_raw)
        self._mode_group.setExclusive(True)
        for key, btn in self._decoder_buttons.items():
            btn.setChecked(key == tune.secondary_mod)
        self._bw_spin.setEnabled(not tune.is_raw)

    def _show_hd_art(self, image: HdImage | None) -> None:
        pixmap = decode_hd_art(image.data) if image is not None else QPixmap()
        self._hd_art_lbl.setPixmap(pixmap)
        self._hd_art_lbl.setVisible(not pixmap.isNull())
        self._hd_art_lbl.setToolTip("" if image is None else "Station logo" if image.is_logo else "Artwork")

    def _reset_live_info(self, tune: TuneState) -> None:
        """Forget the last station's or transmission's details after tuning away."""
        key = (tune.freq_hz, tune.mode, tune.audio_service_id)
        if key != self._live_key:
            self._live_key = key
            self._dv_info_lbl.setText(
                "Waiting for HD Radio sync…" if tune.mode == "HDR" else "Waiting for digital voice frame…"
            )

    def _append_log(self, text: str) -> None:
        self._log_view.appendPlainText(text)

    def _remember_server(self, addr: str) -> None:
        if not addr:
            return
        existing = [self._server_combo.itemText(i) for i in range(self._server_combo.count())]
        if addr in existing:
            existing.remove(addr)
        existing.insert(0, addr)
        existing = existing[:MAX_HISTORY]
        self._server_combo.blockSignals(True)
        self._server_combo.clear()
        self._server_combo.addItems(existing)
        self._server_combo.setCurrentText(addr)
        self._server_combo.blockSignals(False)

    def _on_connect_clicked(self) -> None:
        if self.service.radio.state != IDLE:
            self.service.disconnect()
            return
        addr = self._server_combo.currentText().strip()
        if not addr:
            self.statusBar().showMessage("Enter a receiver address first.")
            return
        self._remember_server(addr)
        try:
            self.service.connect(addr, magic_key=self._key_edit.text())
        except Exception as e:
            self._append_log(f"Connect error: {e}")

    def _on_profile_selected(self) -> None:
        if self._updating_ui:
            return
        pid = self._profile_combo.currentData()
        if pid:
            try:
                self.service.select_profile(pid)
            except Exception as e:
                self._append_log(f"Profile error: {e}")

    def _on_step_changed(self) -> None:
        step_hz = int(self._step_combo.currentData() or 1000)
        self._freq_spin.setSingleStep(step_hz / 1_000_000.0)
        self._wf_view.set_step_hz(step_hz)

    def _on_freq_edited(self, value: float) -> None:
        if self._updating_ui:
            return
        try:
            self.service.tune(freq_hz=float(value) * 1_000_000.0)
        except Exception as e:
            self._append_log(f"Tune error: {e}")

    def _on_mode_clicked(self, button: QPushButton) -> None:
        if self._updating_ui:
            return
        mode = button.property("mode") or button.text()
        self._update_dv_ui_visibility(mode)
        try:
            self.service.tune(mode=mode)
        except Exception as e:
            self._append_log(f"Mode error: {e}")

    def _on_bw_changed(self, bw: int) -> None:
        if self._updating_ui:
            return
        try:
            self.service.tune(passband=int(bw))
        except Exception as e:
            self._append_log(f"Bandwidth error: {e}")

    def _on_dmr_slot_changed(self) -> None:
        if self._updating_ui:
            return
        dmr_filter = int(self._dmr_slot_combo.currentData() or 3)
        try:
            self.service.tune(dmr_filter=dmr_filter)
        except Exception as e:
            self._append_log(f"DMR slot error: {e}")

    def _on_hdr_program_changed(self) -> None:
        if self._updating_ui:
            return
        prog = int(self._hdr_prog_combo.currentData() or 0)
        try:
            self.service.tune(audio_service_id=prog)
        except Exception as e:
            self._append_log(f"HD Radio program error: {e}")

    def _on_squelch_changed(self, val: int) -> None:
        self._sq_lbl.setText("Off" if val <= -150 else f"{val} dB")
        if self._updating_ui:
            return
        if self._sq_slider.isSliderDown():
            self._sq_timer.start()
        else:
            self._flush_squelch()

    def _flush_squelch(self) -> None:
        self._sq_timer.stop()
        val = int(self._sq_slider.value())
        try:
            self.service.tune(squelch_level=float(val))
        except Exception as e:
            self._append_log(f"Squelch error: {e}")

    def _on_squelch_auto(self) -> None:
        if self._last_smeter_db is None:
            self.statusBar().showMessage("Connect to a receiver first to auto-set squelch.", 4000)
            return
        target = int(max(-150, min(0, round(self._last_smeter_db + self._squelch_auto_margin))))
        self._sq_slider.setValue(target)
        self._flush_squelch()

    def _on_waterfall_tune(self, freq_hz: int) -> None:
        try:
            self.service.tune(freq_hz=freq_hz)
        except Exception as e:
            self._append_log(f"Waterfall tune error: {e}")

    def _on_bookmark_clicked(self, bm: Bookmark) -> None:
        try:
            if bm.decoder:
                self.service.tune(freq_hz=bm.freq_hz, secondary_mod=bm.decoder)
            else:
                self.service.tune(freq_hz=bm.freq_hz, mode=normalize_mode(bm.modulation))
        except Exception as e:
            self._append_log(f"Bookmark error: {e}")

    def _refresh_audio_devices(self) -> None:
        devs = list_output_devices() if HAVE_SOUNDDEVICE else []
        for combo in self._play_combos:
            cur = combo.currentData()
            combo.blockSignals(True)
            combo.clear()
            for key, label in devs:
                combo.addItem(label, key)
            idx = combo.findData(cur)
            if idx >= 0:
                combo.setCurrentIndex(idx)
            combo.blockSignals(False)

    def _on_gain_changed(self, slot: int, val: int, lbl: QLabel) -> None:
        lbl.setText(f"{val}%")
        self._save_play_slot(slot)
        if self._play_cbs[slot].isChecked():
            self._apply_play_slot(slot)

    def _apply_play_slot(self, slot: int) -> None:
        self._save_play_slot(slot)
        if not self._play_cbs[slot].isChecked():
            self.service.set_play_device(slot, None)
            return
        key = self._play_combos[slot].currentData()
        if not key:
            return
        gain = self._play_sliders[slot].value() / 100.0
        try:
            self.service.set_play_device(slot, key, gain=gain)
        except Exception as e:
            self._append_log(f"Audio output {slot + 1} error: {e}")
            self._play_cbs[slot].setChecked(False)

    def _on_browse_rec_dir(self) -> None:
        d = QFileDialog.getExistingDirectory(self, "Recording folder", self._rec_dir_edit.text())
        if d:
            self._rec_dir_edit.setText(d)

    def _on_open_rec_dir(self) -> None:
        d = self._rec_dir_edit.text().strip() or default_record_dir()
        os.makedirs(d, exist_ok=True)
        QDesktopServices.openUrl(QUrl.fromLocalFile(d))

    def _on_record_toggled(self, checked: bool) -> None:
        if checked:
            ext = self._rec_fmt_combo.currentData() or ".wav"
            try:
                self.service.record_start(
                    directory=self._rec_dir_edit.text().strip() or default_record_dir(),
                    ext=ext,
                    allowed_formats=(".wav", ".m4a", ".mp4"),
                )
            except Exception as e:
                self._append_log(f"Record error: {e}")
                self._rec_btn.setChecked(False)
        else:
            self.service.record_stop()

    def _apply_dsp(self) -> None:
        self.service.set_server_nr(self._nr_cb.isChecked(), self._nr_thresh.value())
        self.service.set_audio_bandpass(self._bp_cb.isChecked(), self._bp_center.value(), self._bp_width.value())
        self.service.set_audio_notch(self._notch_cb.isChecked(), self._notch_center.value(), self._notch_width.value())

    def _toggle_rigctld(self, enabled: bool) -> None:
        if self._rig_server is not None:
            self._rig_server.stop()
            self._rig_server = None
        if enabled:
            try:
                self._rig_server = RigctldServer(self.service, host="127.0.0.1", port=self._rig_port.value())
                self._rig_server.start()
                self._append_log(f"rigctld started on 127.0.0.1:{self._rig_port.value()}")
            except Exception as e:
                self._append_log(f"rigctld error: {e}")
                self._rig_cb.setChecked(False)

    def _toggle_api(self, enabled: bool) -> None:
        if self._api_server is not None:
            self._api_server.stop()
            self._api_server = None
        if enabled:
            try:
                self._api_server = ApiServer(
                    self.service, host="127.0.0.1", port=self._api_port.value(), token=self._api_token.text().strip()
                )
                self._api_server.start()
                self._append_log(f"API started on http://127.0.0.1:{self._api_port.value()}/api/v1")
            except Exception as e:
                self._append_log(f"API error: {e}")
                self._api_cb.setChecked(False)

    def _on_export_log(self) -> None:
        path, _ = QFileDialog.getSaveFileName(self, "Export log", "owrxremote.log", "Log files (*.log *.txt)")
        if path:
            try:
                with open(path, "w", encoding="utf-8") as f:
                    f.write(self._log_view.toPlainText())
            except OSError as e:
                QMessageBox.warning(self, "Export log", str(e))

    def _handle_event(self, kind: str, payload: Any) -> None:
        if kind == "state":
            st, detail = payload
            self._set_state_badge(st, detail or None)
            self._connect_btn.setText("Disconnect" if st != IDLE else "Connect")
            msg = f"{st.capitalize()}{': ' + detail if detail else ''}"
            self.statusBar().showMessage(msg if st != IDLE else "Ready · Select a receiver to begin")
        elif kind == "profiles":
            self._updating_ui = True
            try:
                cur_pid = self.service.radio.tune.profile_id
                self._profile_combo.clear()
                # Without the SDR's name when every profile starts with the same one.
                names = [p.name for p in payload]
                prefix = names[0].partition(" ")[0] + " " if len(names) > 1 else ""
                cut = len(prefix) if all(n.startswith(prefix) and len(n) > len(prefix) for n in names) else 0
                for p in payload:
                    if isinstance(p, ProfileInfo):
                        self._profile_combo.addItem(p.name[cut:], p.id)
                idx = self._profile_combo.findData(cur_pid)
                if idx >= 0:
                    self._profile_combo.setCurrentIndex(idx)
            finally:
                self._updating_ui = False
        elif kind == "modes":
            dv = {m.canonical for m in payload if isinstance(m, ModeSpec) and m.category == "digital_voice" and m.canonical}
            if dv != self._available_dv_modes:
                self._available_dv_modes = dv
                self._populate_modes()
            decoders = {m.modulation for m in payload if isinstance(m, ModeSpec)} & set(DECODERS)
            if decoders != self._available_decoders:
                self._available_decoders = decoders
                self._populate_decoders()
        elif kind == "config":
            cf = payload.get("center_freq")
            sr = payload.get("samp_rate")
            if cf is not None and sr is not None:
                lo = (cf - sr / 2) / 1e6
                hi = (cf + sr / 2) / 1e6
                self._span_lbl.setText(f"{lo:.3f}–{hi:.3f} MHz")
            margin = payload.get("squelch_auto_margin")
            if isinstance(margin, (int, float)) and math.isfinite(margin):
                self._squelch_auto_margin = float(margin)
        elif kind == "bookmarks":
            self._wf_view.set_bookmarks(payload)
        elif kind == "tune" and isinstance(payload, TuneState):
            self._updating_ui = True
            try:
                self._freq_spin.setValue(payload.freq_hz / 1_000_000.0)
                self._sync_mode_buttons(payload)
                self._bw_spin.setValue(max(50, payload.passband))
                if not self._sq_slider.isSliderDown():
                    sq = int(round(payload.squelch_level))
                    self._sq_slider.setValue(sq)
                    self._sq_lbl.setText("Off" if sq <= -150 else f"{sq} dB")
                pidx = self._profile_combo.findData(payload.profile_id)
                if pidx >= 0:
                    self._profile_combo.setCurrentIndex(pidx)
                self._update_dv_ui_visibility(payload.mode, payload.secondary_mod)
                self._reset_live_info(payload)
                if payload.secondary_mod in DECODERS:
                    self._channel_combo.setCurrentIndex(self._channel_combo.findData(payload.secondary_mod))
                self._refresh_channels()
                self._wf_view.set_tune(payload)
            finally:
                self._updating_ui = False
        elif kind == "smeter":
            db = float(payload)
            self._last_smeter_db = db
            self._smeter_bar.setValue(int(max(-130, min(-10, round(db)))))
            self._smeter_bar.setFormat(f"{db:.1f} dB")
        elif kind == "dv_metadata" and isinstance(payload, DvMetadata):
            if normalize_mode(payload.protocol) != self.service.radio.tune.mode:
                return                    # RDS, or left over from the previous mode
            self._dv_box.setVisible(True)
            if payload.protocol == "HDR":
                self._dv_box.setTitle("HD Radio")
                self._hdr_prog_combo.setVisible(True)
                self._dmr_slot_combo.setVisible(False)
                self._dmr_slots_widget.setVisible(False)
                services = payload.raw.get("audio_services")
                if isinstance(services, list) and services:
                    cur_pid = self._hdr_prog_combo.currentData()
                    self._updating_ui = True
                    try:
                        self._hdr_prog_combo.clear()
                        for svc_item in services:
                            if isinstance(svc_item, dict) and "id" in svc_item:
                                pid = int(svc_item["id"])
                                raw_name = str(svc_item.get("name") or "").strip()
                                if raw_name and raw_name.lower() not in ("none", "null", "unknown"):
                                    label = f"HD{pid + 1} - {raw_name}"
                                else:
                                    label = f"HD{pid + 1}"
                                self._hdr_prog_combo.addItem(label, pid)
                        target_pid = payload.slot if payload.slot is not None else cur_pid
                        if target_pid is not None:
                            idx = self._hdr_prog_combo.findData(target_pid)
                            if idx >= 0:
                                self._hdr_prog_combo.setCurrentIndex(idx)
                    finally:
                        self._updating_ui = False
                prog_tag = f"HD{payload.slot + 1}" if payload.slot is not None else ""
                station = " · ".join(p for p in (prog_tag, payload.source, payload.mode) if p)
                lines = [p for p in (station, payload.alias, payload.target) if p]
                self._dv_info_lbl.setText("\n".join(lines) if lines else "HD Radio synced")
                return
            if payload.protocol == "DMR":
                self._dmr_slots_widget.setVisible(True)
                self._dmr_slot_combo.setVisible(True)
                slots = self.service.dv.snapshot()["dmr_slots"]
                for s_key, lbl in (("1", self._ts1_lbl), ("2", self._ts2_lbl)):
                    info = slots.get(s_key)
                    if info and info.get("active"):
                        tgt = f" → TG {info['target']}" if info.get("target") else ""
                        lbl.setText(f"TS{s_key}: {info.get('source') or '—'}{tgt}")
                        lbl.setObjectName("")
                    else:
                        lbl.setText(f"TS{s_key}: Idle")
                        lbl.setObjectName("subtleText")
            if payload.active:
                slot = f" TS{payload.slot + 1}" if payload.slot is not None else ""
                parts = [f"{payload.protocol}{slot}", payload.source or "—"]
                if payload.target:
                    parts.append(f"→ {payload.target}")
                if payload.alias and payload.alias != payload.source:
                    parts.append(f"({payload.alias})")
                self._dv_info_lbl.setText("  ".join(parts))
            else:
                self._dv_info_lbl.setText(f"{payload.protocol}: Idle")
        elif kind == "hd_art":
            self._show_hd_art(payload)
        elif kind == "dv_log_entry" and isinstance(payload, DvLogEntry):
            self._append_dv_log_row(payload)
        elif kind == "packet" and isinstance(payload, PacketMessage):
            self._append_packet_row(payload)
        elif kind == "recording":
            active = bool(payload.get("active"))
            self._rec_btn.setChecked(active)
            self._rec_btn.setText("■ Stop" if active else "● Record")
            if active:
                self._rec_status_lbl.setText(f"Recording {os.path.basename(payload.get('path') or '')}")
            else:
                self._rec_status_lbl.setText("Ready to record")
        elif kind in ("log", "recording_error"):
            self._append_log(str(payload))

    def _load_settings(self) -> None:
        history = self._settings.value("server_history", [])
        if isinstance(history, str):
            history = [history] if history else []
        if history:
            self._server_combo.addItems([str(h) for h in history[:MAX_HISTORY]])
        last = str(self._settings.value("server", ""))
        if last:
            self._server_combo.setCurrentText(last)
        rec_dir = str(self._settings.value("record_dir", ""))
        if rec_dir:
            self._rec_dir_edit.setText(rec_dir)
        self._set_mesh_channels(str(self._settings.value("mesh_channels", "\n".join(DEFAULT_HASHTAGS)) or ""))
        self._load_audio_settings()

    def _load_audio_settings(self) -> None:
        """Restore both "Play to" slots. On first run, play to the system default output device."""
        s = self._settings
        first_run = s.value("play_device0") is None
        for slot, (cb, combo, slider) in enumerate(zip(self._play_cbs, self._play_combos, self._play_sliders)):
            key = s.value(f"play_device{slot}")
            if first_run and slot == 0:
                key = default_output_device_key()
            idx = combo.findData(key) if key else -1
            if idx >= 0:
                combo.blockSignals(True)
                combo.setCurrentIndex(idx)
                combo.blockSignals(False)
            gain = max(slider.minimum(), min(slider.maximum(), s.value(f"play_gain{slot}", 100, type=int)))
            slider.blockSignals(True)
            slider.setValue(gain)
            slider.blockSignals(False)
            self._play_gain_lbls[slot].setText(f"{gain}%")
            enabled = (first_run and slot == 0) or s.value(f"play_enabled{slot}", False, type=bool)
            # Only turn a slot on if its saved device is present now; otherwise sound would go somewhere unexpected.
            if enabled and idx >= 0 and cb.isEnabled():
                cb.setChecked(True)

    def _save_play_slot(self, slot: int) -> None:
        # Saved as the user changes things (not at quit), so a device missing at startup keeps its saved choice.
        key = self._play_combos[slot].currentData()
        if not key:
            return
        s = self._settings
        s.setValue(f"play_device{slot}", key)
        s.setValue(f"play_enabled{slot}", self._play_cbs[slot].isChecked())
        s.setValue(f"play_gain{slot}", self._play_sliders[slot].value())

    def closeEvent(self, event) -> None:
        history = [self._server_combo.itemText(i) for i in range(self._server_combo.count())]
        self._settings.setValue("server_history", history[:MAX_HISTORY])
        self._settings.setValue("server", self._server_combo.currentText().strip())
        self._settings.setValue("record_dir", self._rec_dir_edit.text().strip())
        self._settings.setValue("theme", self._theme_choice)
        if self._rig_server is not None:
            self._rig_server.stop()
        if self._api_server is not None:
            self._api_server.stop()
        self.service.close()
        super().closeEvent(event)


def main(argv: list[str] | None = None) -> int:
    debug = "--debug" in (argv or [])
    logging.basicConfig(
        level=logging.DEBUG if debug else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    app = QApplication(sys.argv)
    win = MainWindow()
    win.show()
    return app.exec()
