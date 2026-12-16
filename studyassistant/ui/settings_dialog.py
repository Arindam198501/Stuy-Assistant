"""Settings dialog.

Edits the non-secret options in config.yaml (engines, providers, hotkeys, export
folder, theme). API *keys* are deliberately NOT edited here — they live in .env.
The dialog shows whether each required key is present (loaded from the
environment) so the user knows what still needs configuring, without exposing or
storing the secret value in config.yaml.
"""
from __future__ import annotations

import threading

from PyQt6.QtCore import pyqtSignal
from PyQt6.QtWidgets import (
    QCheckBox, QComboBox, QDialog, QDialogButtonBox, QFileDialog, QFormLayout,
    QHBoxLayout, QLabel, QLineEdit, QPushButton, QSpinBox, QVBoxLayout, QWidget,
)

from ..utils.audio_test import (
    list_audio_input_devices, measure_input_level, measure_loopback_level,
    play_test_tone,
)


class SettingsDialog(QDialog):
    # Audio tests run on a worker thread; results come back via this signal so
    # the labels are only ever touched on the GUI thread.
    _audio_test_done = pyqtSignal(str, bool, str)  # target, ok, message

    def __init__(self, config, parent=None) -> None:
        super().__init__(parent)
        self.config = config
        self.setWindowTitle("Settings")
        self.setMinimumWidth(520)
        self._build()
        self._audio_test_done.connect(self._show_audio_result)

    def _build(self) -> None:
        root = QVBoxLayout(self)
        form = QFormLayout()

        # Theme
        self.theme = QComboBox()
        self.theme.addItems(["dark", "light"])
        self.theme.setCurrentText(self.config.get("app.theme", "dark"))
        form.addRow("Theme", self.theme)

        # Transcription engine + language
        self.engine = QComboBox()
        self.engine.addItems(["whisper", "deepgram", "assemblyai"])
        self.engine.setCurrentText(self.config.get("transcription.engine", "whisper"))
        form.addRow("Transcription engine", self.engine)

        self.language = QLineEdit(self.config.get("transcription.language", "en"))
        form.addRow("Language (ISO / 'auto')", self.language)

        self.english_output = QCheckBox(
            "Always English — translate other languages (Japanese, Hindi…)")
        self.english_output.setChecked(
            bool(self.config.get("transcription.english_output", True)))
        self.english_output.setToolTip(
            "Transcript, live feed, notes, summary and subtitles are always in "
            "English. English speech is transcribed as normal; any other "
            "language is detected and translated by Whisper.\n"
            "Works with the 'whisper' engine. Translation is much better with "
            "the 'small' or 'medium' model than 'base'.")
        form.addRow("Output language", self.english_output)

        self.whisper_model = QComboBox()
        self.whisper_model.addItems(["tiny", "base", "small", "medium", "large"])
        self.whisper_model.setCurrentText(self.config.get("transcription.whisper.model", "base"))
        form.addRow("Whisper model", self.whisper_model)

        self.live = QCheckBox("Transcribe live during the call")
        self.live.setChecked(bool(self.config.get("transcription.live_enabled", False)))
        form.addRow("Live transcription", self.live)

        self.auto_slides = QCheckBox("Auto-mark slide changes on the timeline")
        self.auto_slides.setChecked(bool(self.config.get("ocr.auto_slide_markers", False)))
        form.addRow("Slide markers", self.auto_slides)

        # LLM provider + model
        self.provider = QComboBox()
        self.provider.addItems(["openai", "anthropic", "ollama"])
        self.provider.setCurrentText(self.config.get("llm.provider", "openai"))
        form.addRow("LLM provider", self.provider)
        ai_btn = QPushButton("🤖 Set up local AI (Ollama)…")
        ai_btn.setToolTip("Download and install Ollama and the AI model on this "
                          "computer (asks first; about 4 GB), or check it's ready.")
        ai_btn.clicked.connect(self._open_ai_setup)
        form.addRow("", ai_btn)

        # Hotkeys
        self.marker_hotkey = QLineEdit(self.config.get("hotkeys.marker", "ctrl+m"))
        form.addRow("Marker hotkey", self.marker_hotkey)

        # Export folder
        export_row = QHBoxLayout()
        self.export_dir = QLineEdit(self.config.get("app.default_export_dir", ""))
        browse = QPushButton("Browse…")
        browse.clicked.connect(self._pick_dir)
        export_row.addWidget(self.export_dir)
        export_row.addWidget(browse)
        wrap = QWidget(); wrap.setLayout(export_row)
        form.addRow("Default export folder", wrap)

        root.addLayout(form)

        # Audio devices + self-tests ------------------------------------
        root.addWidget(QLabel("<b>Audio devices</b>"))
        audio_form = QFormLayout()
        devices = list_audio_input_devices()

        self.mic_combo = self._device_combo(
            devices, self.config.get("recording.mic_device", "") or "")
        self.mic_status = QLabel("")
        self.mic_test_btn = QPushButton("Test")
        self.mic_test_btn.clicked.connect(lambda: self._test_audio("mic"))
        audio_form.addRow("Microphone", self._row(self.mic_combo, self.mic_test_btn))
        audio_form.addRow("", self.mic_status)

        self.loopback = QCheckBox(
            "Capture system audio automatically (loopback — recommended)")
        self.loopback.setToolTip(
            "Records whatever plays on your default output (YouTube, Zoom, …) "
            "with no virtual cable or routing setup. Untick only to record "
            "from a specific named device instead.")
        self.loopback.setChecked(
            self.config.get("recording.system_audio_capture", "loopback")
            == "loopback")
        audio_form.addRow("", self.loopback)

        self.sys_combo = self._device_combo(
            devices, self.config.get("recording.system_audio_device", "") or "")
        self.sys_status = QLabel("")
        self.sys_test_btn = QPushButton("Test")
        self.sys_test_btn.clicked.connect(lambda: self._test_audio("system"))
        audio_form.addRow("System audio", self._row(self.sys_combo, self.sys_test_btn))
        audio_form.addRow("", self.sys_status)
        self.sys_combo.setEnabled(not self.loopback.isChecked())
        self.loopback.toggled.connect(
            lambda on: self.sys_combo.setEnabled(not on))

        self.spk_status = QLabel("")
        self.spk_test_btn = QPushButton("Play test tone")
        audio_form.addRow("Speakers", self._row(None, self.spk_test_btn))
        audio_form.addRow("", self.spk_status)
        self.spk_test_btn.clicked.connect(lambda: self._test_audio("speaker"))

        hint = QLabel(
            "Mic test: records 2.5s and reports the level — speak while it runs.\n"
            "System audio test: plays a tone and checks it arrives on the device "
            "above (verifies your cable routing end to end).\n"
            "Speaker test: you should hear the tone; if not, check 'Listen to "
            "this device' on the cable.")
        hint.setWordWrap(True)
        hint.setStyleSheet("color: gray; font-size: 11px;")
        audio_form.addRow("", hint)
        root.addLayout(audio_form)

        # Key status (read-only, from environment) ----------------------
        root.addWidget(QLabel("<b>API keys</b> (set these in your <code>.env</code> file)"))
        for label, env in [("OpenAI", "OPENAI_API_KEY"),
                           ("Anthropic", "ANTHROPIC_API_KEY"),
                           ("Deepgram", "DEEPGRAM_API_KEY"),
                           ("AssemblyAI", "ASSEMBLYAI_API_KEY")]:
            present = bool(self.config.secret(env))
            status = "✅ set" if present else "— not set"
            root.addWidget(QLabel(f"{label}: <code>{env}</code> &nbsp; {status}"))

        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(self._save)
        buttons.rejected.connect(self.reject)
        root.addWidget(buttons)

    def _pick_dir(self) -> None:
        d = QFileDialog.getExistingDirectory(self, "Choose export folder")
        if d:
            self.export_dir.setText(d)

    # ---- audio self-tests ---------------------------------------------
    @staticmethod
    def _device_combo(devices: list[str], current: str) -> QComboBox:
        combo = QComboBox()
        combo.setEditable(True)  # allow names ffmpeg didn't list (or blank)
        combo.addItems(devices)
        combo.setCurrentText(current)
        return combo

    @staticmethod
    def _row(widget, button) -> QWidget:
        lay = QHBoxLayout()
        lay.setContentsMargins(0, 0, 0, 0)
        if widget is not None:
            lay.addWidget(widget, stretch=1)
        else:
            lay.addStretch(1)
        lay.addWidget(button)
        wrap = QWidget()
        wrap.setLayout(lay)
        return wrap

    def _test_audio(self, target: str) -> None:
        status = {"mic": self.mic_status, "system": self.sys_status,
                  "speaker": self.spk_status}[target]
        status.setStyleSheet("color: gray;")
        status.setText("Testing…" if target != "mic" else "Testing — speak now…")
        for btn in (self.mic_test_btn, self.sys_test_btn, self.spk_test_btn):
            btn.setEnabled(False)

        mic_dev = self.mic_combo.currentText().strip()
        sys_dev = self.sys_combo.currentText().strip()
        use_loopback = self.loopback.isChecked()

        def work() -> None:
            if target == "mic":
                ok, msg = measure_input_level(mic_dev)
            elif target == "system":
                if use_loopback:
                    ok, msg = measure_loopback_level()
                else:
                    # Tone through the default output + capture from the named
                    # device = end-to-end routing check for cable setups.
                    ok, msg = measure_input_level(sys_dev, tone_during=True)
            else:
                ok, msg = play_test_tone()
            self._audio_test_done.emit(target, ok, msg)

        threading.Thread(target=work, daemon=True).start()

    def _show_audio_result(self, target: str, ok: bool, msg: str) -> None:
        status = {"mic": self.mic_status, "system": self.sys_status,
                  "speaker": self.spk_status}[target]
        icon = "✅" if ok else "❌"
        color = "#2e8b57" if ok else "#cc3333"
        if ok and ("Quiet" in msg or "did not hear" in msg):
            icon, color = "⚠️", "#cc8800"
        status.setStyleSheet(f"color: {color};")
        status.setText(f"{icon} {msg}")
        status.setWordWrap(True)
        for btn in (self.mic_test_btn, self.sys_test_btn, self.spk_test_btn):
            btn.setEnabled(True)

    def _open_ai_setup(self) -> None:
        from ..core import ai_setup
        from .ai_setup_dialog import AISetupDialog
        if self.provider.currentText() != "ollama":
            self.config.raw.setdefault("llm", {})["provider"] = "ollama"
        AISetupDialog(self, self.config, ai_setup.status(self.config)).exec()

    def _save(self) -> None:
        c = self.config
        c.raw.setdefault("app", {})["theme"] = self.theme.currentText()
        c.raw["app"]["default_export_dir"] = self.export_dir.text().strip()
        c.raw.setdefault("transcription", {})["engine"] = self.engine.currentText()
        c.raw["transcription"]["language"] = self.language.text().strip() or "en"
        c.raw["transcription"]["english_output"] = self.english_output.isChecked()
        c.raw["transcription"].setdefault("whisper", {})["model"] = self.whisper_model.currentText()
        c.raw["transcription"]["live_enabled"] = self.live.isChecked()
        c.raw.setdefault("ocr", {})["auto_slide_markers"] = self.auto_slides.isChecked()
        c.raw.setdefault("recording", {})["mic_device"] = self.mic_combo.currentText().strip()
        c.raw["recording"]["system_audio_device"] = self.sys_combo.currentText().strip()
        c.raw["recording"]["system_audio_capture"] = (
            "loopback" if self.loopback.isChecked() else "device")
        c.raw.setdefault("llm", {})["provider"] = self.provider.currentText()
        c.raw.setdefault("hotkeys", {})["marker"] = self.marker_hotkey.text().strip() or "ctrl+m"
        c.save()
        self.accept()
