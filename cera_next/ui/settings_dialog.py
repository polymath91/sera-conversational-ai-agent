"""Settings dialog for Cera Next."""

from __future__ import annotations

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QSlider,
    QVBoxLayout,
)

from .. import config as cfg
from ..config import VOICE_OPTIONS, normalize_voice, save_api_key_local

ECHO_MODE_LABELS = [
    ("Full-duplex echo cancellation (AEC) — recommended", "aec"),
    ("Half-duplex — mic pauses while Cera speaks", "half_duplex"),
    ("Off — headphones, no echo guard", "off"),
]

LANGUAGE_OPTIONS = [
    ("Auto-detect", ""),
    ("English (India)", "en-IN"),
    ("Telugu", "te"),
    ("Telugu + English", "te,en-IN"),
]


def _list_devices() -> list[tuple[str, str]]:
    """[(label, device_name)] for input and output devices. Never raises."""
    try:
        import sounddevice as sd

        devices = sd.query_devices()
    except Exception:
        return []
    options: list[tuple[str, str]] = [("System default", "")]
    for idx, dev in enumerate(devices or []):
        name = str(dev.get("name", f"Device {idx}"))[:60]
        hostapi = str(dev.get("hostapi", idx))
        max_in = int(dev.get("max_input_channels", 0))
        max_out = int(dev.get("max_output_channels", 0))
        if max_in and max_out:
            io = "in/out"
        elif max_in:
            io = "in"
        elif max_out:
            io = "out"
        else:
            io = "-"
        options.append((f"{name}  [{io} · api {hostapi}]", name))
    return options


class SettingsDialog(QDialog):
    """Edits Settings; also stores an API key into %LOCALAPPDATA%\\Cera\\.env.

    ``preview_requested`` (str: voice name) lets the main window audition a
    voice with a short live session while this dialog is open.
    """

    preview_requested = Signal(str)

    def __init__(self, settings: cfg.Settings, parent=None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Cera — Settings")
        self.setMinimumWidth(420)
        self._settings = settings

        layout = QVBoxLayout(self)
        form = QFormLayout()
        form.setLabelAlignment(Qt.AlignRight)
        layout.addLayout(form)

        self.name_edit = QLineEdit(settings.user_name)
        form.addRow("Your name", self.name_edit)

        voice_row = QHBoxLayout()
        self.voice_combo = QComboBox()
        self.voice_combo.addItems(VOICE_OPTIONS)  # female voices only
        self.voice_combo.setCurrentText(normalize_voice(settings.voice_name))
        voice_row.addWidget(self.voice_combo, 1)
        self.preview_btn = QPushButton("Preview")
        self.preview_btn.setToolTip(
            "Play a short sample of this voice (opens a brief live session)"
        )
        self.preview_btn.clicked.connect(
            lambda: self.preview_requested.emit(self.voice_combo.currentText())
        )
        voice_row.addWidget(self.preview_btn)
        form.addRow("Voice", voice_row)

        self.language_combo = QComboBox()
        for label, code in LANGUAGE_OPTIONS:
            self.language_combo.addItem(label, code)
        for i in range(self.language_combo.count()):
            if self.language_combo.itemData(i) == settings.language_hint:
                self.language_combo.setCurrentIndex(i)
        form.addRow("Language", self.language_combo)

        self.in_device = QComboBox()
        self.out_device = QComboBox()
        for combo in (self.in_device, self.out_device):
            for label, name in _list_devices():
                combo.addItem(label, name)
        self._select(self.in_device, settings.input_device)
        self._select(self.out_device, settings.output_device)
        form.addRow("Microphone", self.in_device)
        form.addRow("Speaker", self.out_device)

        self.duck_check = QCheckBox("Lower Cera's volume while I speak")
        self.duck_check.setChecked(settings.duck_enabled)
        form.addRow("", self.duck_check)

        self.echo_combo = QComboBox()
        for label, mode in ECHO_MODE_LABELS:
            self.echo_combo.addItem(label, mode)
        self._select(self.echo_combo, settings.echo_mode)
        form.addRow("Echo guard", self.echo_combo)

        self.gain_slider = QSlider(Qt.Horizontal)
        self.gain_slider.setRange(10, 300)
        self.gain_slider.setValue(int(settings.mic_gain * 100))
        self.gain_slider.setToolTip("Microphone gain")
        form.addRow("Mic gain", self.gain_slider)

        self.reconnect_check = QCheckBox("Automatically reconnect the live session")
        self.reconnect_check.setChecked(settings.auto_reconnect)
        form.addRow("", self.reconnect_check)

        self.dirs_edit = QLineEdit(settings.approved_dirs)
        self.dirs_edit.setPlaceholderText(
            "Extra folders Cera may read/write, separated by ; (the workspace is always allowed)"
        )
        self.dirs_edit.setToolTip(
            "Cera can read and write files only inside approved folders. "
            "Deleting files always asks for confirmation."
        )
        form.addRow("Approved folders", self.dirs_edit)

        self.autopilot_check=QCheckBox("Enable Trusted Autopilot for unattended routines")
        self.autopilot_check.setChecked(settings.trusted_autopilot)
        self.autopilot_check.setToolTip("Explicitly permits bounded routine tasks. Emergency Stop remains authoritative. Sensitive actions still require direct review.")
        form.addRow("Trusted Autopilot",self.autopilot_check)
        self.autopilot_roots_edit=QLineEdit(settings.autopilot_roots)
        self.autopilot_roots_edit.setPlaceholderText("Explicit project folders, separated by semicolons")
        self.autopilot_roots_edit.setToolTip("Use specific project folders, not a drive root or entire user profile. These must also be approved in the ordinary file scope.")
        form.addRow("Autopilot project folders",self.autopilot_roots_edit)
        self.autopilot_commands_edit=QLineEdit(settings.autopilot_commands)
        self.autopilot_commands_edit.setPlaceholderText("git status; git diff --stat; python --version; git --version")
        self.autopilot_commands_edit.setToolTip("Only these exact supported read-only development command forms can be enabled. Arbitrary shell commands are excluded.")
        form.addRow("Trusted dev commands",self.autopilot_commands_edit)
        autopilot_note=QLabel("Autopilot never grants permission for deletion, payments, credentials, security changes or external submissions. Protected steps stop for direct review.")
        autopilot_note.setWordWrap(True)
        form.addRow("",autopilot_note)

        # API key: stored outside the repo, never echoed back.
        key_note = QLabel(
            "API key comes from the GEMINI_API_KEY environment variable. You can "
            "also store one below in Windows' local app-data folder (never in the repo)."
        )
        key_note.setWordWrap(True)
        form.addRow("Gemini API key", key_note)
        self.key_edit = QLineEdit()
        self.key_edit.setEchoMode(QLineEdit.Password)
        self.key_edit.setPlaceholderText("Paste once to store — leave empty to keep current")
        form.addRow("", self.key_edit)

        diagnostics_btn=QPushButton('Diagnostics and self-check')
        diagnostics_btn.clicked.connect(self._show_diagnostics)
        layout.addWidget(diagnostics_btn)
        buttons = QDialogButtonBox(QDialogButtonBox.Save | QDialogButtonBox.Cancel)
        buttons.accepted.connect(self._on_save)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def _show_diagnostics(self):
        from PySide6.QtWidgets import QDialog,QVBoxLayout,QPlainTextEdit
        from PySide6.QtCore import QTimer
        from concurrent.futures import ThreadPoolExecutor
        from ..diagnostics import formatted_check
        dialog=QDialog(self)
        dialog.setWindowTitle('CERA v1.0 - Diagnostics')
        dialog.resize(620,480)
        layout=QVBoxLayout(dialog)
        view=QPlainTextEdit(dialog)
        view.setReadOnly(True)
        layout.addWidget(view)
        refresh=QPushButton('Refresh self-check')
        layout.addWidget(refresh)
        pool=ThreadPoolExecutor(max_workers=1,thread_name_prefix='cera-diagnostics')
        timer=QTimer(dialog)
        timer.setInterval(150)
        future=None
        def start():
            nonlocal future
            if future is not None and not future.done(): return
            view.setPlainText('Running local self-check...')
            refresh.setEnabled(False)
            future=pool.submit(formatted_check)
            timer.start()
        def collect():
            if future is None or not future.done(): return
            timer.stop()
            try: view.setPlainText(future.result())
            except Exception as exc: view.setPlainText('Self-check failed: '+type(exc).__name__)
            refresh.setEnabled(True)
        refresh.clicked.connect(start)
        timer.timeout.connect(collect)
        start()
        try: dialog.exec()
        finally:
            timer.stop()
            pool.shutdown(wait=False,cancel_futures=True)

    @staticmethod
    def _select(combo: QComboBox, name: str) -> None:
        for i in range(combo.count()):
            if combo.itemData(i) == name:
                combo.setCurrentIndex(i)
                return

    def _on_save(self) -> None:
        key = self.key_edit.text().strip()
        if key:
            try:
                save_api_key_local(key)
            except cfg.ConfigError as exc:
                QMessageBox.warning(self, "Cera", str(exc))
                return
            self.key_edit.clear()
        self.accept()

    def result_settings(self) -> cfg.Settings:
        return cfg.Settings(
            user_name=self.name_edit.text().strip() or "Nick",
            voice_name=normalize_voice(self.voice_combo.currentText()),
            model=self._settings.model,
            language_hint=self.language_combo.currentData() or "",
            echo_mode=self.echo_combo.currentData() or "aec",
            half_duplex_tail_ms=self._settings.half_duplex_tail_ms,
            mic_gain=self.gain_slider.value() / 100.0,
            duck_enabled=self.duck_check.isChecked(),
            duck_gain=self._settings.duck_gain,
            duck_threshold=self._settings.duck_threshold,
            auto_reconnect=self.reconnect_check.isChecked(),
            input_device=self.in_device.currentData() or "",
            output_device=self.out_device.currentData() or "",
            setup_timeout_s=self._settings.setup_timeout_s,
            shutdown_timeout_s=self._settings.shutdown_timeout_s,
            # Phase 2 settings are preserved as-is; the dialog only exposes
            # the approved-folder scope for now.
            full_auto=self._settings.full_auto,
            text_model=self._settings.text_model,
            approved_dirs=self.dirs_edit.text().strip(),
            trusted_autopilot=self.autopilot_check.isChecked(),
            autopilot_roots=self.autopilot_roots_edit.text().strip(),
            autopilot_commands=self.autopilot_commands_edit.text().strip(),
            gateway_url=self._settings.gateway_url,
            gateway_key=self._settings.gateway_key,
            gateway_model=self._settings.gateway_model,
        ).clamped()
