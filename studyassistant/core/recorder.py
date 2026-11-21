"""Screen + audio recording via a managed ffmpeg subprocess.

We launch ffmpeg with a pipe on stdin so we can stop it *gracefully* by sending
"q" — that lets ffmpeg finalise the MP4 moov atom (otherwise the file is
unplayable). Elapsed time is tracked from a monotonic clock for the UI timer.
"""
from __future__ import annotations

import subprocess
import threading
import time
from typing import Optional

from ..utils.platform_ffmpeg import NO_WINDOW, build_capture_command, ffmpeg_available


class Recorder:
    """Owns the ffmpeg process for one recording."""

    def __init__(self, output_path: str, *, fps: int = 15, region=None,
                 mic_device: str = "", system_audio_device: str = "",
                 live_segment_dir: str | None = None,
                 live_segment_time: int = 10, video: bool = True) -> None:
        self.output_path = output_path
        self._cmd = build_capture_command(
            output_path,
            fps=fps,
            region=region,
            mic_device=mic_device,
            system_audio_device=system_audio_device,
            live_segment_dir=live_segment_dir,
            live_segment_time=live_segment_time,
            video=video,
        )
        self._proc: Optional[subprocess.Popen] = None
        self._start_time: float = 0.0
        self._stop_time: float = 0.0
        self._lock = threading.Lock()

    # ---- lifecycle ---------------------------------------------------
    def start(self) -> None:
        if not ffmpeg_available():
            raise RuntimeError(
                "ffmpeg was not found. Install it and ensure it is on PATH "
                "(or set FFMPEG_CMD in .env). See README."
            )
        with self._lock:
            if self._proc is not None:
                return
            self._proc = subprocess.Popen(
                self._cmd,
                stdin=subprocess.PIPE,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=NO_WINDOW,  # no console pop-up on Start
            )
            self._start_time = time.monotonic()

    def stop(self) -> float:
        """Gracefully stop ffmpeg and return the recording duration (seconds)."""
        with self._lock:
            if self._proc is None:
                return 0.0
            self._stop_time = time.monotonic()
            try:
                # "q" tells ffmpeg to quit and finalise the container cleanly.
                if self._proc.stdin:
                    self._proc.stdin.write(b"q")
                    self._proc.stdin.flush()
                self._proc.wait(timeout=10)
            except (subprocess.TimeoutExpired, OSError):
                self._proc.terminate()
                try:
                    self._proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    self._proc.kill()
            finally:
                self._proc = None
            return self.elapsed

    # ---- status ------------------------------------------------------
    @property
    def is_recording(self) -> bool:
        return self._proc is not None

    @property
    def elapsed(self) -> float:
        if self._start_time == 0.0:
            return 0.0
        end = self._stop_time if not self.is_recording and self._stop_time else time.monotonic()
        return end - self._start_time

    @property
    def command(self) -> list[str]:
        """Exposed for logging/debugging the exact ffmpeg invocation."""
        return list(self._cmd)
