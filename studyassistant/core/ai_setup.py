"""Set up the local AI (Ollama + a model) on a new PC — only with permission.

Study Assistant's AI features (summaries, AI Prompt, study guides) use Ollama,
a free program that runs AI models on the computer. It isn't bundled in the
app's installer (it alone is ~2 GB), so on first launch the app checks for it
and, after the user agrees, does everything here:

  1. download Ollama's official Windows installer from ollama.com,
  2. verify its digital signature says "Ollama Inc." (refuse otherwise),
  3. install it silently — per-user, no admin rights needed,
  4. start it, and
  5. download the AI model (llama3.2, ~2 GB) through Ollama itself.

Each step reports progress and can be cancelled. If Ollama is already
installed but not running, it is just started; if only the model is missing,
only the model is downloaded.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Callable, Optional

from ..utils.platform_ffmpeg import NO_WINDOW

OLLAMA_INSTALLER_URL = "https://ollama.com/download/OllamaSetup.exe"
TRUSTED_SIGNER = "O=Ollama Inc."
Progress = Optional[Callable[[int, str], None]]   # (percent, message)


class SetupCancelled(Exception):
    """The user pressed Cancel."""


# ---------------------------------------------------------------------------
# status
# ---------------------------------------------------------------------------
def ollama_base(config) -> str:
    base = config.secret("OLLAMA_BASE_URL") or "http://localhost:11434/v1"
    return base.removesuffix("/v1").rstrip("/")


def model_name(config) -> str:
    return config.get("llm.ollama.model", "llama3.2")


def ollama_running(config, timeout: float = 2.0) -> bool:
    try:
        with urllib.request.urlopen(ollama_base(config) + "/api/tags",
                                    timeout=timeout) as r:
            return r.status == 200
    except (urllib.error.URLError, OSError):
        return False


def has_model(config) -> bool:
    try:
        with urllib.request.urlopen(ollama_base(config) + "/api/tags", timeout=3) as r:
            names = [m.get("name", "") for m in json.loads(r.read()).get("models", [])]
    except (urllib.error.URLError, OSError, ValueError):
        return False
    want = model_name(config)
    return any(n == want or n.split(":")[0] == want or n == f"{want}:latest"
               for n in names)


def ollama_exe() -> Optional[Path]:
    """Where Ollama is installed, if it is."""
    candidates = [
        Path(os.environ.get("LOCALAPPDATA", "")) / "Programs" / "Ollama" / "ollama.exe",
        Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "Ollama" / "ollama.exe",
    ]
    for c in candidates:
        if c.is_file():
            return c
    found = shutil.which("ollama")
    return Path(found) if found else None


def status(config) -> str:
    """'ready' | 'no_model' | 'not_running' (installed) | 'not_installed' |
    'cloud' (another LLM provider is configured — nothing to set up)."""
    if config.get("llm.provider", "ollama") != "ollama":
        return "cloud"
    if ollama_running(config):
        return "ready" if has_model(config) else "no_model"
    return "not_running" if ollama_exe() else "not_installed"


# ---------------------------------------------------------------------------
# steps
# ---------------------------------------------------------------------------
def start_ollama(config, wait: float = 30) -> bool:
    """Start the installed Ollama (its tray app, else the bare server)."""
    exe = ollama_exe()
    if exe is None:
        return False
    tray = exe.with_name("ollama app.exe")
    cmd = [str(tray)] if tray.is_file() else [str(exe), "serve"]
    subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                     stderr=subprocess.DEVNULL, creationflags=NO_WINDOW
                     | getattr(subprocess, "DETACHED_PROCESS", 0))
    deadline = time.monotonic() + wait
    while time.monotonic() < deadline:
        if ollama_running(config, timeout=1):
            return True
        time.sleep(1)
    return False


def _download(url: str, dest: Path, progress: Progress, cancel, lo: int, hi: int) -> None:
    req = urllib.request.Request(url, headers={"User-Agent": "StudyAssistant-setup"})
    with urllib.request.urlopen(req, timeout=60) as r, open(dest, "wb") as fh:
        total = int(r.headers.get("Content-Length") or 0)
        done, last = 0, -1
        while True:
            if cancel is not None and cancel.is_set():
                raise SetupCancelled()
            block = r.read(1 << 20)
            if not block:
                break
            fh.write(block)
            done += len(block)
            if total and progress:
                pct = lo + int((hi - lo) * done / total)
                if pct != last:
                    last = pct
                    progress(pct, f"Downloading Ollama… {done / 2**30:.2f} of "
                                  f"{total / 2**30:.2f} GB")
    if total and dest.stat().st_size != total:
        raise RuntimeError("The Ollama download was incomplete — please try again.")


def verify_signature(path: Path) -> str:
    """Return the signer if Windows reports a valid Ollama Inc. signature;
    raise otherwise (never run an unverified download)."""
    ps = (f"$s = Get-AuthenticodeSignature -LiteralPath '{path}'; "
          "[pscustomobject]@{status=$s.Status.ToString(); "
          "subject=$s.SignerCertificate.Subject} | ConvertTo-Json -Compress")
    out = subprocess.run(["powershell", "-NoProfile", "-Command", ps],
                         capture_output=True, text=True, timeout=60,
                         creationflags=NO_WINDOW)
    try:
        info = json.loads(out.stdout)
    except ValueError:
        raise RuntimeError("Couldn't check the installer's digital signature.")
    if info.get("status") != "Valid" or TRUSTED_SIGNER not in (info.get("subject") or ""):
        raise RuntimeError(
            "The downloaded Ollama installer is not validly signed by Ollama "
            f"Inc. (status: {info.get('status')}), so it was NOT run.")
    return info["subject"]


def pull_model(config, progress: Progress, cancel, lo: int = 0, hi: int = 100) -> None:
    """Download the AI model through Ollama, reporting its progress."""
    body = json.dumps({"name": model_name(config), "stream": True}).encode()
    req = urllib.request.Request(ollama_base(config) + "/api/pull", data=body,
                                 headers={"Content-Type": "application/json"})
    last = -1
    with urllib.request.urlopen(req, timeout=120) as r:
        for line in r:
            if cancel is not None and cancel.is_set():
                raise SetupCancelled()
            try:
                ev = json.loads(line)
            except ValueError:
                continue
            if ev.get("error"):
                raise RuntimeError(f"Ollama couldn't download the model: {ev['error']}")
            total, done = ev.get("total"), ev.get("completed")
            if total and done is not None and progress:
                pct = lo + int((hi - lo) * done / total)
                if pct != last:
                    last = pct
                    progress(pct, f"Downloading the AI model ({model_name(config)})… "
                                  f"{done / 2**30:.2f} of {total / 2**30:.2f} GB")
            elif progress and ev.get("status"):
                progress(max(last, lo), f"AI model: {ev['status']}")
    if not has_model(config):
        raise RuntimeError("The AI model didn't finish downloading — please try again.")


def setup_local_ai(config, progress: Progress = None, cancel=None) -> str:
    """Do whatever is missing: install Ollama, start it, get the model."""
    def say(pct: int, msg: str) -> None:
        if progress:
            progress(pct, msg)

    st = status(config)
    if st == "cloud":
        return "A cloud AI provider is configured — nothing to install."
    if st == "not_installed":
        work = Path(tempfile.mkdtemp(prefix="sa_ollama_"))
        try:
            setup_exe = work / "OllamaSetup.exe"
            say(0, "Downloading Ollama…")
            _download(OLLAMA_INSTALLER_URL, setup_exe, progress, cancel, 0, 45)
            say(45, "Checking the installer's digital signature…")
            verify_signature(setup_exe)
            if cancel is not None and cancel.is_set():
                raise SetupCancelled()
            say(47, "Installing Ollama (a few minutes)…")
            proc = subprocess.run(
                [str(setup_exe), "/VERYSILENT", "/SUPPRESSMSGBOXES", "/NORESTART",
                 "/SP-"], timeout=1800, creationflags=NO_WINDOW)
            if proc.returncode != 0 or ollama_exe() is None:
                raise RuntimeError(f"Ollama's installer failed (code {proc.returncode}).")
        finally:
            shutil.rmtree(work, ignore_errors=True)
        st = "not_running"
    if st == "not_running":
        say(55, "Starting Ollama…")
        if not ollama_running(config) and not start_ollama(config):
            raise RuntimeError("Ollama is installed but didn't start. Open "
                               "“Ollama” from the Start menu, then try again.")
        st = "ready" if has_model(config) else "no_model"
    if st == "no_model":
        say(56, f"Downloading the AI model ({model_name(config)}, about 2 GB)…")
        pull_model(config, progress, cancel, 56, 99)
    say(100, "The local AI is ready.")
    return "ready"
