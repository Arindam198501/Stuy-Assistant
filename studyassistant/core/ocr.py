"""On-screen text capture + slide-change detection.

Runs in a background thread while recording. Every ``sample_interval`` seconds
it grabs the screen, compares a perceptual hash against the previous frame, and
when the picture changes "enough" it treats that as a slide change: saves the
frame, OCRs it, and emits a marker. The OCR text feeds the note extractor so
code/formulas/structured data shown on screen end up in the notes.
"""
from __future__ import annotations

import os
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Optional

try:
    import mss
    import imagehash
    from PIL import Image
    import pytesseract
    _OCR_OK = True
except Exception:  # pragma: no cover
    _OCR_OK = False


@dataclass
class SlideCapture:
    timestamp: float
    image_path: str
    text: str


@dataclass
class OCRResult:
    captures: list[SlideCapture] = field(default_factory=list)

    @property
    def all_text(self) -> str:
        return "\n\n".join(c.text for c in self.captures if c.text.strip())


class ScreenOCRWorker:
    """Background sampler. Start before recording, stop after."""

    def __init__(self, out_dir: Path, clock: Callable[[], float], *,
                 interval: float = 4.0, threshold: int = 12, lang: str = "eng",
                 on_slide: Optional[Callable[[SlideCapture], None]] = None,
                 region: Optional[dict] = None) -> None:
        self.out_dir = Path(out_dir)
        self.out_dir.mkdir(parents=True, exist_ok=True)
        self._clock = clock
        self.interval = interval
        self.threshold = threshold
        self.lang = lang
        self.on_slide = on_slide
        self.region = region
        self.result = OCRResult()
        self._thread: Optional[threading.Thread] = None
        self._stop = threading.Event()
        self._paused = threading.Event()  # recording paused: don't sample

        # Honour an explicit tesseract path if provided.
        if _OCR_OK and os.getenv("TESSERACT_CMD"):
            pytesseract.pytesseract.tesseract_cmd = os.getenv("TESSERACT_CMD")

    def start(self) -> None:
        if not _OCR_OK:
            return  # OCR deps not installed; degrade silently
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def set_paused(self, paused: bool) -> None:
        if paused:
            self._paused.set()
        else:
            self._paused.clear()

    def stop(self) -> OCRResult:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=self.interval + 5)
        return self.result

    # ---- internals ---------------------------------------------------
    def _run(self) -> None:
        prev_hash = None
        idx = 0
        with mss.mss() as sct:
            monitor = self._monitor(sct)
            while not self._stop.is_set():
                if self._paused.is_set():
                    self._stop.wait(self.interval)
                    continue
                try:
                    shot = sct.grab(monitor)
                    img = Image.frombytes("RGB", shot.size, shot.bgra, "raw", "BGRX")
                    h = imagehash.phash(img)
                    if prev_hash is None or (h - prev_hash) >= self.threshold:
                        prev_hash = h
                        idx += 1
                        self._capture(img, idx)
                except Exception:
                    # Never let an OCR hiccup kill the recording session.
                    pass
                self._stop.wait(self.interval)

    def _monitor(self, sct) -> dict:
        if self.region:
            r = self.region
            return {"left": r["x"], "top": r["y"],
                    "width": r["width"], "height": r["height"]}
        return sct.monitors[1]  # primary display

    def _capture(self, img, idx: int) -> None:
        ts = round(self._clock(), 2)
        path = self.out_dir / f"slide_{idx:03d}_{int(ts)}s.png"
        img.save(path)
        try:
            text = pytesseract.image_to_string(img, lang=self.lang).strip()
        except Exception:
            text = ""
        cap = SlideCapture(timestamp=ts, image_path=str(path), text=text)
        self.result.captures.append(cap)
        if self.on_slide:
            self.on_slide(cap)
