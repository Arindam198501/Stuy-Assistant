"""Configuration loading: merges config.yaml with secrets from .env.

The rest of the app reads everything through a single ``AppConfig`` object so
there is exactly one place that knows about file layout and environment keys.
"""
from __future__ import annotations

import os
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml
from dotenv import load_dotenv

# APP_DIR holds the program; ROOT holds the user's data (config.yaml, .env,
# sessions/, ai_chat.json, logs/).
#   * From source: both are the project folder.
#   * Portable build (unzipped folder with a config.yaml beside the .exe):
#     both are the .exe's folder, as before.
#   * Installed build (MSI → C:\Program Files, which apps can't write to):
#     data goes to %LOCALAPPDATA%\StudyAssistant, seeded on first run from
#     default_config.yaml shipped beside the .exe. Uninstalling the app never
#     touches the user's recordings.
if getattr(sys, "frozen", False):
    APP_DIR = Path(sys.executable).resolve().parent
    if (APP_DIR / "config.yaml").exists():
        ROOT = APP_DIR
    else:
        ROOT = Path(os.environ.get("LOCALAPPDATA") or Path.home()) / "StudyAssistant"
        ROOT.mkdir(parents=True, exist_ok=True)
else:
    APP_DIR = Path(__file__).resolve().parent.parent
    ROOT = APP_DIR
CONFIG_PATH = ROOT / "config.yaml"
ENV_PATH = ROOT / ".env"
DEFAULT_CONFIG = APP_DIR / "default_config.yaml"


def _deep_get(d: dict, path: str, default: Any = None) -> Any:
    """Fetch a nested value with a dotted path, e.g. "llm.openai.model"."""
    cur: Any = d
    for key in path.split("."):
        if not isinstance(cur, dict) or key not in cur:
            return default
        cur = cur[key]
    return cur


@dataclass
class AppConfig:
    """Typed-ish accessor over the raw YAML plus environment secrets."""

    raw: dict = field(default_factory=dict)

    # -- generic dotted-path access -------------------------------------
    def get(self, path: str, default: Any = None) -> Any:
        return _deep_get(self.raw, path, default)

    # -- secrets (env only, never persisted to yaml) --------------------
    @staticmethod
    def secret(name: str, default: str | None = None) -> str | None:
        val = os.getenv(name, default)
        return val or None

    # -- convenient resolved paths --------------------------------------
    @property
    def sessions_dir(self) -> Path:
        p = Path(self.get("app.sessions_dir", "./sessions"))
        if not p.is_absolute():
            p = ROOT / p
        p.mkdir(parents=True, exist_ok=True)
        return p

    @property
    def export_dir(self) -> Path | None:
        d = self.get("app.default_export_dir") or ""
        return Path(d).expanduser() if d else None

    @property
    def theme(self) -> str:
        return self.get("app.theme", "dark")

    def save(self) -> None:
        """Persist the in-memory config back to config.yaml.

        Used by the Settings dialog. Secrets are intentionally excluded —
        they live in .env and are never written here.
        """
        with open(CONFIG_PATH, "w", encoding="utf-8") as fh:
            yaml.safe_dump(self.raw, fh, sort_keys=False, allow_unicode=True)


def _guess_microphone() -> str:
    """First real microphone ffmpeg can see (skips virtual cables / loopback
    devices); '' if none or not on Windows."""
    try:
        from .utils.audio_test import list_audio_input_devices
        devices = list_audio_input_devices()
    except Exception:
        return ""
    virtual = ("cable", "stereo mix", "vb-audio", "virtual", "voicemeeter")
    real = [d for d in devices if not any(v in d.lower() for v in virtual)]
    # Prefer devices that call themselves a microphone.
    real.sort(key=lambda d: "microphone" not in d.lower())
    return real[0] if real else ""


def load_config() -> AppConfig:
    """Load .env (if present) and config.yaml into a single AppConfig."""
    if ENV_PATH.exists():
        load_dotenv(ENV_PATH)

    # First run of an installed copy: start from the shipped defaults.
    if not CONFIG_PATH.exists() and DEFAULT_CONFIG.exists():
        import shutil
        shutil.copyfile(DEFAULT_CONFIG, CONFIG_PATH)

    raw: dict = {}
    if CONFIG_PATH.exists():
        with open(CONFIG_PATH, encoding="utf-8") as fh:
            raw = yaml.safe_load(fh) or {}

    # New computer: no microphone chosen yet. Pick the likeliest real one so
    # the user's voice is recorded out of the box (changeable in Settings).
    rec = raw.setdefault("recording", {})
    if not rec.get("mic_device"):
        if picked := _guess_microphone():
            rec["mic_device"] = picked
            AppConfig(raw=raw).save()

    # Allow optional binary-path overrides from .env to take effect globally.
    if tess := os.getenv("TESSERACT_CMD"):
        os.environ["TESSERACT_CMD"] = tess
    # Whisper (and other tools) shell out to a bare `ffmpeg`, so if the user
    # pointed FFMPEG_CMD at a binary that isn't on PATH, add its folder to PATH
    # for this process — otherwise transcription fails even though recording works.
    if ff := os.getenv("FFMPEG_CMD"):
        ff_dir = str(Path(ff).parent)
        if ff_dir and ff_dir not in os.environ.get("PATH", ""):
            os.environ["PATH"] = ff_dir + os.pathsep + os.environ.get("PATH", "")
    return AppConfig(raw=raw)
