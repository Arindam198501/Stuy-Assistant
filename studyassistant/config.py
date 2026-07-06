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

# Project root = the folder that contains config.yaml / .env / run.py.
# In a PyInstaller build, __file__ points inside the unpacked temp bundle, so
# use the folder containing the .exe instead — config/sessions live beside it.
if getattr(sys, "frozen", False):
    ROOT = Path(sys.executable).resolve().parent
else:
    ROOT = Path(__file__).resolve().parent.parent
CONFIG_PATH = ROOT / "config.yaml"
ENV_PATH = ROOT / ".env"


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


def load_config() -> AppConfig:
    """Load .env (if present) and config.yaml into a single AppConfig."""
    if ENV_PATH.exists():
        load_dotenv(ENV_PATH)

    raw: dict = {}
    if CONFIG_PATH.exists():
        with open(CONFIG_PATH, encoding="utf-8") as fh:
            raw = yaml.safe_load(fh) or {}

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
