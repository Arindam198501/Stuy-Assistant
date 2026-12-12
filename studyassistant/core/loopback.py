"""System-audio capture via WASAPI loopback (Windows).

Records whatever is playing on the default output device (YouTube, Zoom, any
app) WITHOUT a virtual cable, without touching the default device, and while
the user keeps hearing everything normally. This removes the whole class of
routing misconfigurations (silent cable, listen-feedback loops) that plagued
the virtual-cable approach.

Output:
  * ``full_wav``     — one 16 kHz mono WAV covering the whole recording, used
                       by post-processing for the final transcript.
  * ``segment_dir``  — optional live segments ``sys_00000.wav`` … for the live
                       transcriber. Each segment is written to a temp name and
                       renamed when complete, so a segment that exists is
                       always safe to read.
"""
from __future__ import annotations

import os
import tempfile
import threading
import warnings
import wave
from pathlib import Path
from typing import Optional

import numpy as np

_SR = 16000
_BLOCK = _SR // 4  # 250ms read granularity


def _silence_file() -> Optional[Path]:
    """A 1s silent WAV, looped during recording as a keep-alive: WASAPI
    loopback delivers no frames while nothing renders, which would stall the
    capture and desync its timeline. Playing silence keeps the stream hot."""
    wav = Path(tempfile.gettempdir()) / "studyassistant_silence.wav"
    if wav.exists():
        return wav
    try:
        with wave.open(str(wav), "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(44100)
            w.writeframes(b"\x00\x00" * 44100)
        return wav
    except OSError:
        return None


class LoopbackRecorder:
    def __init__(self, full_wav: Path, segment_dir: Optional[Path] = None,
                 *, segment_seconds: int = 5) -> None:
        self.full_wav = Path(full_wav)
        self.segment_dir = Path(segment_dir) if segment_dir else None
        self.segment_seconds = max(1, int(segment_seconds))
        self._stop = threading.Event()
        self._paused = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self.failed_reason: Optional[str] = None

    # ---- lifecycle ---------------------------------------------------
    def start(self) -> None:
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def set_paused(self, paused: bool) -> None:
        """Recording paused: keep draining the stream but write nothing, so
        system_audio.wav and the sys_ chunks cover recorded time only."""
        if paused:
            self._paused.set()
        else:
            self._paused.clear()

    def stop(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=10)

    # ---- internals ---------------------------------------------------
    def _run(self) -> None:
        try:
            import soundcard as sc
            warnings.filterwarnings(
                "ignore", category=sc.SoundcardRuntimeWarning)
            spk = sc.default_speaker()
            loop = sc.get_microphone(str(spk.name), include_loopback=True)
        except Exception as exc:  # no loopback on this platform/device
            self.failed_reason = f"loopback unavailable: {exc}"
            return

        # Keep-alive: loop inaudible silence so the loopback stream never
        # stalls during quiet periods (see _silence_file).
        keepalive = False
        try:
            import winsound
            silence = _silence_file()
            if silence is not None:
                winsound.PlaySound(
                    str(silence),
                    winsound.SND_FILENAME | winsound.SND_ASYNC
                    | winsound.SND_LOOP | winsound.SND_NODEFAULT)
                keepalive = True
        except Exception:
            pass

        if self.segment_dir:
            self.segment_dir.mkdir(parents=True, exist_ok=True)

        seg_frames_target = self.segment_seconds * _SR
        seg_buf: list[np.ndarray] = []
        seg_frames = 0
        seg_index = 0

        try:
            full = wave.open(str(self.full_wav), "wb")
            full.setnchannels(1)
            full.setsampwidth(2)
            full.setframerate(_SR)
        except OSError as exc:
            self.failed_reason = f"cannot write {self.full_wav}: {exc}"
            return

        try:
            with loop.recorder(samplerate=_SR, channels=1) as rec:
                while not self._stop.is_set():
                    data = rec.record(numframes=_BLOCK)  # float32 [-1, 1]
                    if self._paused.is_set():
                        continue
                    pcm = (np.clip(data.flatten(), -1.0, 1.0)
                           * 32767).astype(np.int16)
                    full.writeframes(pcm.tobytes())
                    if self.segment_dir is None:
                        continue
                    seg_buf.append(pcm)
                    seg_frames += len(pcm)
                    if seg_frames >= seg_frames_target:
                        self._write_segment(seg_index, np.concatenate(seg_buf))
                        seg_index += 1
                        seg_buf, seg_frames = [], 0
            # flush the final partial segment so post-stop drains see it
            if self.segment_dir is not None and seg_buf:
                self._write_segment(seg_index, np.concatenate(seg_buf))
        except Exception as exc:
            self.failed_reason = f"loopback capture stopped: {exc}"
        finally:
            full.close()
            if keepalive:
                try:
                    import winsound
                    winsound.PlaySound(None, 0)  # stop the silence loop
                except Exception:
                    pass

    def _write_segment(self, index: int, pcm: np.ndarray) -> None:
        assert self.segment_dir is not None
        tmp = self.segment_dir / f".sys_{index:05d}.tmp"
        final = self.segment_dir / f"sys_{index:05d}.wav"
        with wave.open(str(tmp), "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(_SR)
            w.writeframes(pcm.tobytes())
        os.replace(tmp, final)  # atomic: readers only ever see complete files
