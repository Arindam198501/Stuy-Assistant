"""Screen + audio recording via a managed ffmpeg subprocess.

We launch ffmpeg with a pipe on stdin so we can stop it *gracefully* by sending
"q" — that lets ffmpeg finalise the MP4 moov atom (otherwise the file is
unplayable). Elapsed time is tracked from a monotonic clock for the UI timer.

Pause/resume: ffmpeg cannot pause a live capture, so pausing finishes the
current part and resuming starts a new one. The first part is written straight
to ``output_path`` (an un-paused recording works exactly as before); later parts
go to ``<name>.partNN.mp4`` and are joined losslessly (stream copy, no
re-encode) into ``output_path`` on stop. ``elapsed`` counts recorded time only,
so the timer — and every timestamp derived from it — matches the joined video.
"""
from __future__ import annotations

import os
import subprocess
import threading
import time
from pathlib import Path
from typing import Optional

from ..utils.platform_ffmpeg import (
    NO_WINDOW, build_capture_command, ffmpeg_available, ffmpeg_path,
)

# Live-transcript chunk numbers of recording part k start at k * this, so the
# live transcriber can tell which part (and therefore which point on the
# recorded timeline) a chunk belongs to.
LIVE_PART_STRIDE = 100_000


class RecordingStartError(RuntimeError):
    """ffmpeg exited right after launch (e.g. a microphone that can't be
    opened). ``reason`` is ffmpeg's own last error line."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class Recorder:
    """Owns the ffmpeg process(es) for one recording."""

    def __init__(self, output_path: str, *, fps: int = 15, region=None,
                 mic_device: str = "", system_audio_device: str = "",
                 live_segment_dir: str | None = None,
                 live_segment_time: int = 10, video: bool = True) -> None:
        self.output_path = output_path
        self._capture_kw = dict(
            fps=fps,
            region=region,
            mic_device=mic_device,
            system_audio_device=system_audio_device,
            live_segment_dir=live_segment_dir,
            live_segment_time=live_segment_time,
            video=video,
        )
        self._parts: list[str] = []          # files written, in order
        self._proc: Optional[subprocess.Popen] = None
        self._active = 0.0                   # recorded seconds, closed parts
        self._span_start: Optional[float] = None  # monotonic start of open part
        self._finished = False
        self._lock = threading.Lock()
        self._cmd = self._command_for(0)

    # ---- helpers -----------------------------------------------------
    def _part_path(self, k: int) -> str:
        if k == 0:
            return self.output_path
        out = Path(self.output_path)
        return str(out.with_name(f"{out.stem}.part{k:02d}{out.suffix}"))

    def _command_for(self, k: int) -> list[str]:
        return build_capture_command(
            self._part_path(k), **self._capture_kw,
            live_segment_start=k * LIVE_PART_STRIDE)

    @property
    def log_path(self) -> Path:
        """ffmpeg's warnings/errors for this recording (for diagnosing a PC
        where capture fails)."""
        return Path(self.output_path).with_name("ffmpeg.log")

    def _launch(self) -> None:
        k = len(self._parts)
        cmd = self._command_for(k)
        # Quiet but not silent: keep warnings/errors in ffmpeg.log.
        self._cmd = [cmd[0], "-hide_banner", "-nostats", "-loglevel", "warning",
                     *cmd[1:]]
        part = Path(self._part_path(k))
        log = open(self.log_path, "a", encoding="utf-8", errors="replace")
        log.write(f"\n--- part {k} ---\n")
        log.flush()
        self._proc = subprocess.Popen(
            self._cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=log,
            creationflags=NO_WINDOW,  # no console pop-up on Start
        )
        log.close()  # the child keeps its own handle
        # ffmpeg opens every input (screen, mic, …) BEFORE it creates the
        # output file — so the file appearing means capture really started,
        # and an early exit means an input failed (most often a microphone
        # that doesn't exist or can't be opened on this PC).
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline:
            if self._proc.poll() is not None:
                self._proc = None
                part.unlink(missing_ok=True)
                raise RecordingStartError(self._last_error())
            if part.exists():
                break
            time.sleep(0.1)
        self._parts.append(str(part))
        self._span_start = time.monotonic()

    def _last_error(self) -> str:
        try:
            lines = [ln.strip() for ln in self.log_path.read_text(
                encoding="utf-8", errors="replace").splitlines() if ln.strip()]
        except OSError:
            lines = []
        useful = [ln for ln in lines if not ln.startswith("---")
                  and "Error opening input files" not in ln]
        return useful[-1] if useful else "ffmpeg stopped immediately"

    def set_mic(self, mic_device: str) -> None:
        """Use a different microphone, or none ('') — only before the
        recording starts (after the first one failed to open)."""
        with self._lock:
            if self._parts or self._proc is not None:
                raise RuntimeError("set_mic() only before the recording starts")
            self._capture_kw["mic_device"] = mic_device
            self._cmd = self._command_for(0)

    def drop_mic(self) -> None:
        self.set_mic("")

    @property
    def crashed(self) -> Optional[str]:
        """ffmpeg's error if it died while it should be recording, else None."""
        proc = self._proc
        if proc is not None and proc.poll() is not None:
            return self._last_error()
        return None

    def _close_open_part(self) -> None:
        """Gracefully end the running ffmpeg and bank its recorded time."""
        proc, self._proc = self._proc, None
        if self._span_start is not None:
            self._active += time.monotonic() - self._span_start
            self._span_start = None
        if proc is None:
            return
        try:
            # "q" tells ffmpeg to quit and finalise the container cleanly.
            if proc.stdin:
                proc.stdin.write(b"q")
                proc.stdin.flush()
            proc.wait(timeout=10)
        except (subprocess.TimeoutExpired, OSError):
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()

    def _join_parts(self) -> None:
        """Losslessly concatenate all parts into ``output_path``."""
        out = Path(self.output_path)
        # Part 0 was written to output_path itself; move it aside to join.
        first = out.with_name(f"{out.stem}.part00{out.suffix}")
        if not out.exists():
            return
        os.replace(out, first)
        files = [first] + [Path(p) for p in self._parts[1:]]
        # A part paused within a fraction of a second of starting may hold no
        # frames (and no valid MP4 index) — leave those out of the join.
        files = [f for f in files if f.exists() and f.stat().st_size > 4096]
        listing = out.with_name(f"{out.stem}.parts.txt")
        # Relative names resolve against the list file's own folder.
        listing.write_text("".join(f"file '{f.name}'\n" for f in files),
                           encoding="utf-8")
        proc = subprocess.run(
            [ffmpeg_path(), "-y", "-f", "concat", "-safe", "0",
             "-i", str(listing), "-c", "copy", str(out)],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            creationflags=NO_WINDOW)
        if proc.returncode == 0 and out.exists() and out.stat().st_size > 0:
            for f in [first, *map(Path, self._parts[1:]), listing]:
                try:
                    f.unlink()
                except OSError:
                    pass
        else:
            # Join failed: keep the first part as the recording and leave the
            # other parts beside it, so nothing recorded is lost.
            if out.exists():
                out.unlink()
            os.replace(first, out)
            try:
                listing.unlink()
            except OSError:
                pass

    # ---- lifecycle ---------------------------------------------------
    def start(self) -> None:
        if not ffmpeg_available():
            raise RuntimeError(
                "ffmpeg was not found. Install it and ensure it is on PATH "
                "(or set FFMPEG_CMD in .env). See README."
            )
        with self._lock:
            if self._parts or self._finished:
                return
            self._launch()  # raises RecordingStartError if ffmpeg can't start

    def pause(self) -> bool:
        """Stop capturing; the time until resume() is left out entirely."""
        with self._lock:
            if self._proc is None or self._finished:
                return False
            self._close_open_part()
            return True

    def resume(self) -> bool:
        """Start capturing again into a new part."""
        with self._lock:
            if self._proc is not None or self._finished or not self._parts:
                return False
            self._launch()
            return True

    def stop(self) -> float:
        """Stop, join any paused parts, and return the recorded seconds."""
        with self._lock:
            if not self._parts:
                return 0.0
            if self._finished:
                return self._active
            self._close_open_part()
            self._finished = True
            if len(self._parts) > 1:
                self._join_parts()
            return self._active

    # ---- status ------------------------------------------------------
    @property
    def is_recording(self) -> bool:
        return self._proc is not None

    @property
    def is_paused(self) -> bool:
        return bool(self._parts) and self._proc is None and not self._finished

    @property
    def part_count(self) -> int:
        return len(self._parts)

    @property
    def elapsed(self) -> float:
        """Recorded seconds — frozen while paused."""
        span = self._span_start
        open_part = time.monotonic() - span if span is not None else 0.0
        return self._active + open_part

    @property
    def command(self) -> list[str]:
        """Exposed for logging/debugging the exact ffmpeg invocation."""
        return list(self._cmd)
