"""Orchestration: ties recorder + OCR worker + markers into one session, and
runs the (slow) post-processing — transcription, note extraction, summary — off
the UI thread.

Keeping this here means the UI just calls ``RecordingController`` and
``post_process`` and never has to know how the pieces fit together.
"""
from __future__ import annotations

import subprocess
import sys
import threading
from pathlib import Path
from typing import Callable, Optional

from ..utils.platform_ffmpeg import NO_WINDOW, ffmpeg_path
from ..utils.windows import window_region
from .dictation import PauseNoteTaker
from .live_transcribe import LiveTranscriber
from .loopback import LoopbackRecorder
from .markers import MarkerManager
from .notes import extract_notes
from .ocr import OCRResult, ScreenOCRWorker, SlideCapture
from .recorder import Recorder, RecordingStartError
from .session import Marker, Session
from .summarizer import generate_summary
from .transcriber import apply_diarization, build_transcriber, live_model


class RecordingController:
    """Drives one live recording: video/audio + screen OCR + markers."""

    def __init__(self, config, session: Session,
                 on_live_text: Optional[Callable[[float, str], None]] = None,
                 on_voice_note: Optional[Callable[[str], None]] = None) -> None:
        self.config = config
        self.session = session
        # [start, end] elapsed ranges where the user paused transcription.
        self.pause_ranges: list[list[float]] = []
        self._pause_started: Optional[float] = None
        # What to record: the full desktop, a fixed region from config.yaml,
        # or one app window (recorded as its on-screen area — see
        # utils/windows.py). OCR and notes use the same area automatically.
        capture = config.get("recording.capture", "screen")
        # "Screen video" switch: off = audio only (no screen video, no slide
        # OCR); transcript, notes and summary are unaffected.
        self.screen_video = bool(config.get("recording.screen_video", True))
        session.has_video = self.screen_video
        region = None
        if not self.screen_video:
            pass
        elif capture == "region":
            region = config.get("recording.region")
        elif capture == "window":
            win_title = config.get("recording.window_title", "") or ""
            region = window_region(win_title, bring_to_front=True)
            if region is None:
                raise RuntimeError(
                    f"Couldn't find the window \"{win_title}\". Make sure it is "
                    "open, then pick it again from the Record list "
                    "(or choose Full desktop).")
        self.capture_region = region

        # "Transcript" switch: off = record only (video + audio). No live
        # transcript, slide OCR, notes or summary — subtitles/transcript can
        # be made later from the review screen.
        self.transcribe = bool(config.get("recording.transcribe", True))
        session.transcribed = self.transcribe
        self.live_enabled = self.transcribe and bool(
            config.get("transcription.live_enabled", False))
        seg_secs = int(config.get("transcription.live_segment_seconds", 10))
        live_dir = str(Path(session.folder) / "live") if self.live_enabled else None

        # System audio: WASAPI loopback (Windows default) records whatever
        # plays on the default output — no virtual cable or routing needed.
        # "device" mode keeps the old behaviour (a named dshow/pulse device).
        use_loopback = (sys.platform.startswith("win") and
                        config.get("recording.system_audio_capture",
                                   "loopback") == "loopback")
        sys_device = ("" if use_loopback
                      else config.get("recording.system_audio_device", "") or "")
        self._loopback: Optional[LoopbackRecorder] = None
        if use_loopback:
            self._loopback = LoopbackRecorder(
                Path(session.folder) / "system_audio.wav",
                Path(live_dir) if live_dir else None,
                segment_seconds=seg_secs,
            )

        mic_device = (config.get("recording.mic_device", "") or ""
                      if config.get("recording.mic_enabled", True) else "")
        # Voice notes while paused: if the recording includes the mic, its
        # live chunks are re-routed to notes. If it does NOT, the mic is free —
        # a separate capture (below) picks it up during pauses instead.
        self._on_voice_note = on_voice_note
        self._has_mic = bool(mic_device)
        self._mic_name = config.get("recording.mic_device", "") or ""
        self._language = config.get("transcription.language", "en")
        self._pause_dictation: Optional[PauseNoteTaker] = None
        self.pending_voice_note = ""  # note flushed synchronously at stop()
        self.recorder = Recorder(
            session.recording_path,
            fps=int(config.get("recording.fps", 15)),
            region=region,
            mic_device=mic_device,
            system_audio_device=sys_device,
            live_segment_dir=live_dir,
            live_segment_time=seg_secs,
            video=self.screen_video,
        )
        self.markers = MarkerManager(clock=lambda: self.recorder.elapsed)

        # Auto slide-change markers are opt-in and debounced so a moving call
        # video doesn't flood the timeline. OCR text capture is unaffected.
        self._auto_slide = bool(config.get("ocr.auto_slide_markers", False))
        self._slide_gap = float(config.get("ocr.min_slide_marker_gap", 20))
        self._last_slide_ts = -1e9

        # Live transcription is optional and best-effort: if the transcriber
        # can't be built (e.g. missing API key), recording still proceeds.
        self._live: Optional[LiveTranscriber] = None
        if self.live_enabled and live_dir:
            try:
                self._live = LiveTranscriber(
                    Path(live_dir), build_transcriber(config, live_model(config)),
                    segment_seconds=seg_secs,
                    language=config.get("transcription.language", "en"),
                    on_text=on_live_text,
                    on_note=on_voice_note,
                )
            except Exception:
                self._live = None
        self._ocr: Optional[ScreenOCRWorker] = None
        if (self.screen_video and self.transcribe
                and config.get("ocr.enabled", True)):
            self._ocr = ScreenOCRWorker(
                Path(session.folder) / "ocr",
                clock=lambda: self.recorder.elapsed,
                interval=float(config.get("ocr.sample_interval", 4)),
                threshold=int(config.get("ocr.slide_change_threshold", 12)),
                lang=config.get("ocr.language", "eng"),
                on_slide=self._on_slide,
                region=region,
            )
        self.ocr_result = OCRResult()

    def _on_slide(self, cap: SlideCapture) -> None:
        # Only drop a marker if auto slide-markers are enabled, and not more than
        # one per ``min_slide_marker_gap`` seconds. (The frame is still captured
        # and OCR'd for notes regardless — that happens in the OCR worker.)
        if not self._auto_slide:
            return
        if (cap.timestamp - self._last_slide_ts) < self._slide_gap:
            return
        self._last_slide_ts = cap.timestamp
        self.markers.add(label="Slide change", kind="slide")

    # ---- lifecycle ---------------------------------------------------
    def start(self) -> None:
        self.mic_problem = ""
        self.mic_substitute = ""  # a working mic used instead of the configured one
        try:
            self.recorder.start()
        except RecordingStartError as exc:
            if not self._has_mic:
                raise RuntimeError(
                    "The screen recorder (ffmpeg) couldn't start:\n"
                    f"{exc.reason}") from exc
            # Most common cause on a new PC: the chosen microphone doesn't
            # exist / can't be opened. First try a microphone this PC does
            # have; failing that, record the screen + system audio anyway
            # rather than losing the whole recording.
            from ..config import _guess_microphone
            other = _guess_microphone()
            if other and other != self._mic_name:
                self.recorder.set_mic(other)
                try:
                    self.recorder.start()
                    self.mic_problem = (
                        f"Couldn't open the microphone “{self._mic_name}”, so "
                        f"“{other}” is being used instead. You can change it "
                        "in ⚙ Settings.")
                    self.mic_substitute = other
                    self._mic_name = other
                except RecordingStartError:
                    pass
            if not self.recorder.is_recording:
                self.mic_problem = (
                    f"Couldn't open the microphone “{self._mic_name}” — "
                    "recording the screen and system audio without your voice. "
                    f"Choose your microphone in ⚙ Settings.  (ffmpeg: {exc.reason})")
                self._has_mic = False
                self.recorder.drop_mic()
                try:
                    self.recorder.start()
                except RecordingStartError as exc2:
                    raise RuntimeError(
                        "The screen recorder (ffmpeg) couldn't start:\n"
                        f"{exc2.reason}") from exc2
        if self._loopback:
            self._loopback.start()
        if self._ocr:
            self._ocr.start()
        if self._live:
            self._live.start()

    def add_marker(self, label: str = "Marker", kind: str = "manual") -> Marker:
        return self.markers.add(label=label, kind=kind)

    # ---- recording pause ---------------------------------------------
    # Unlike a transcription pause (recording continues, transcript skips),
    # a recording pause captures NOTHING: no screen, mic or system audio. The
    # paused stretch simply doesn't exist in the saved video, the transcript or
    # any timestamp — recorder.elapsed freezes, so everything stays aligned.
    # Blocking (ffmpeg needs ~1s to finish/start a part): call off the GUI thread.
    @property
    def recording_paused(self) -> bool:
        return self.recorder.is_paused

    def pause_recording(self) -> bool:
        if not self.recorder.pause():
            return False
        if self._loopback:
            self._loopback.set_paused(True)
        if self._ocr:
            self._ocr.set_paused(True)
        return True

    def resume_recording(self) -> bool:
        if not self.recorder.is_paused:
            return False
        # Tell the live transcriber where the next part sits on the recorded
        # timeline BEFORE its first chunk can appear.
        if self._live:
            self._live.set_part_offset(self.recorder.part_count,
                                       self.recorder.elapsed)
        if not self.recorder.resume():
            return False
        if self._loopback:
            self._loopback.set_paused(False)
        if self._ocr:
            self._ocr.set_paused(False)
        return True

    def set_transcription_paused(self, paused: bool) -> None:
        """Pause/resume live transcription (the recording itself continues).

        While paused, mic speech is routed to the notes callback and the
        paused stretch is excluded from the final transcript.
        """
        now = self.recorder.elapsed
        if self._live:
            self._live.set_paused(paused, at_time=now)
        if paused and self._pause_started is None:
            self._pause_started = now
        elif not paused and self._pause_started is not None:
            self.pause_ranges.append([self._pause_started, now])
            self._pause_started = None
        # Mic-less recording: open the (free) mic just for the pause, so
        # voice notes still work.
        if not self._has_mic and self._mic_name:
            if paused and self._pause_dictation is None:
                try:
                    # Chunked: each ~5s of speech lands in the notes while
                    # the user is still talking, not only after Resume.
                    self._pause_dictation = PauseNoteTaker(
                        self._mic_name, build_transcriber(self.config),
                        self._language, on_note=self._on_voice_note,
                        start_elapsed=now,
                        get_reference=(self._live.reference_text
                                       if self._live else None))
                    self._pause_dictation.start()
                except Exception:
                    self._pause_dictation = None
            elif not paused:
                self._flush_pause_note_async()

    def _flush_pause_note_async(self) -> None:
        """Finish a pause-capture off-thread; deliver its final chunk."""
        taker, self._pause_dictation = self._pause_dictation, None
        if taker is None:
            return

        def run() -> None:
            try:
                text = taker.stop()  # last partial chunk, if any
            except Exception:
                return
            if text and self._on_voice_note:
                self._on_voice_note(text)

        threading.Thread(target=run, daemon=True).start()

    def stop(self) -> Session:
        duration = self.recorder.stop()
        if self._pause_started is not None:  # stopped while paused
            self.pause_ranges.append([self._pause_started, duration])
            self._pause_started = None
        # Stopped mid-pause on a mic-less recording: finish that capture
        # synchronously (we're on the worker thread) so the last chunk of the
        # note isn't lost. Earlier chunks were already delivered live.
        taker, self._pause_dictation = self._pause_dictation, None
        if taker is not None:
            try:
                self.pending_voice_note = taker.stop()
            except Exception:
                self.pending_voice_note = ""
        if self._loopback:
            self._loopback.stop()
        if self._ocr:
            self.ocr_result = self._ocr.stop()
        if self._live:
            self._live.stop()  # flushes the final audio segment
        self.session.duration = duration
        # Not transcribed until post_process finishes: if the app is closed
        # mid-way, the recording must show as untranscribed (so it can be
        # transcribed later) — not as "transcribed" with an empty transcript.
        self.session.transcribed = False
        self.session.paused_ranges = list(self.pause_ranges)
        self.session.markers = list(self.markers.markers)
        self.session.language = ("en" if self.config.get(
            "transcription.english_output", True)
            else self.config.get("transcription.language", "en"))
        self.session.save()
        return self.session

    @property
    def elapsed(self) -> float:
        return self.recorder.elapsed


def extract_audio(config, video_path: str, audio_path: str,
                  extra_audio: str | None = None) -> bool:
    """Pull a mono 16kHz wav from the recording for the transcriber.

    ``extra_audio`` (the loopback system-audio wav, when present) is mixed in
    so the transcript covers both the mic and what was playing on the system.
    speechnorm levels the result: mixing halves each source's volume, and
    quiet audio makes the STT models miss words.
    """
    extra = Path(extra_audio) if extra_audio else None
    if extra is not None and (not extra.exists() or extra.stat().st_size < 1024):
        extra = None
    try:
        if extra is not None:
            cmd = [ffmpeg_path(), "-y", "-i", video_path, "-i", str(extra),
                   "-filter_complex",
                   "[0:a][1:a]amix=inputs=2:duration=longest,speechnorm[a]",
                   "-map", "[a]", "-vn", "-ac", "1", "-ar", "16000", audio_path]
            proc = subprocess.run(cmd, stdout=subprocess.DEVNULL,
                                  stderr=subprocess.DEVNULL,
                                  creationflags=NO_WINDOW)
            if proc.returncode == 0 and Path(audio_path).exists():
                return True
            # Mic track may be missing entirely (blank mic device) — fall back
            # to the system audio alone rather than failing the transcript.
            proc = subprocess.run(
                [ffmpeg_path(), "-y", "-i", str(extra), "-vn", "-ac", "1",
                 "-ar", "16000", "-af", "speechnorm", audio_path],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                creationflags=NO_WINDOW)
            if proc.returncode == 0 and Path(audio_path).exists():
                return True
        subprocess.run(
            [ffmpeg_path(), "-y", "-i", video_path, "-vn",
             "-ac", "1", "-ar", "16000", "-af", "speechnorm", audio_path],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True,
            creationflags=NO_WINDOW,
        )
        return Path(audio_path).exists()
    except (OSError, subprocess.CalledProcessError):
        return False


def _remux_with_mixed_audio(video_path: str, mixed_audio: str) -> None:
    """Replace the MP4's mic-only track with the full mic+system mix so the
    saved recording plays back with the lecture audio included."""
    video = Path(video_path)
    tmp = video.with_name(video.stem + "_mix.mp4")
    proc = subprocess.run(
        [ffmpeg_path(), "-y", "-i", str(video), "-i", mixed_audio,
         "-map", "0:v", "-map", "1:a", "-c:v", "copy",
         "-c:a", "aac", "-b:a", "96k", str(tmp)],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        creationflags=NO_WINDOW)
    if proc.returncode == 0 and tmp.exists() and tmp.stat().st_size > 0:
        tmp.replace(video)
    elif tmp.exists():
        tmp.unlink()


def transcribe_audio(config, session: Session, audio_path: str,
                     say: Callable[[str], None]) -> list:
    """Run the configured transcriber on ``audio_path`` (+ optional speaker
    diarization) and drop speech from paused stretches."""
    english = bool(config.get("transcription.english_output", True))
    say("Transcribing (this can take a while)…" if not english else
        "Transcribing in English — translating if another language is spoken "
        "(this can take a while)…")
    transcriber = build_transcriber(config)
    segments = transcriber.transcribe(
        audio_path, language=config.get("transcription.language", "en"))
    session.source_language = getattr(transcriber, "last_language", "") or ""
    if english:
        session.language = "en"  # the text is English, whatever was spoken
    # Optional diarization for engines that don't already provide speakers.
    if (config.get("transcription.diarization.enabled", False)
            and segments and segments[0].speaker is None):
        say("Identifying speakers…")
        token = config.secret("HUGGINGFACE_TOKEN") or ""
        segments = apply_diarization(segments, audio_path, token)
    # Honour transcription pauses: drop segments whose midpoint falls in a
    # paused range (that speech went to voice notes instead).
    if session.paused_ranges:
        def _paused(seg) -> bool:
            mid = (seg.start + seg.end) / 2
            return any(a <= mid <= b for a, b in session.paused_ranges)
        segments = [s for s in segments if not _paused(s)]
    return segments


def post_process(config, session: Session, ocr_result: OCRResult,
                 progress: Optional[Callable[[str], None]] = None,
                 transcribe: bool = True) -> Session:
    """Transcribe, extract notes, and store OCR text. (No LLM call here — the
    summary is triggered separately so the user controls when it runs / costs.)
    """
    def say(msg: str) -> None:
        if progress:
            progress(msg)

    folder = Path(session.folder)

    # 1) audio extraction (mixes in loopback system audio when present)
    say("Extracting audio…")
    audio_path = str(folder / "audio.wav")
    system_wav = folder / "system_audio.wav"
    has_audio = extract_audio(
        config, session.recording_path, audio_path,
        extra_audio=str(system_wav) if system_wav.exists() else None)
    if has_audio and system_wav.exists():
        # Also fold the system audio back into the saved MP4 for playback.
        _remux_with_mixed_audio(session.recording_path, audio_path)

    # Video only (Transcript switch off): keep the recording, skip the rest.
    if not transcribe:
        session.transcribed = False
        session.save()
        say("Done.")
        return session

    # 2) transcription
    if has_audio:
        session.transcript = transcribe_audio(config, session, audio_path, say)
        session.transcribed = True
    else:
        say("No audio track found — skipping transcription.")

    # 3) note extraction (heuristic, offline)
    say("Extracting notes…")
    session.notes = extract_notes(session.transcript, ocr_result)

    # 4) persist OCR text alongside the session for reference
    if ocr_result.all_text:
        (folder / "ocr" / "ocr_text.txt").write_text(
            ocr_result.all_text, encoding="utf-8")

    session.save()
    say("Done.")
    return session


def run_summary(config, session: Session, ocr_text: str = "",
                progress: Optional[Callable[[str], None]] = None) -> Session:
    """Run the LLM summary and persist it. Safe to call repeatedly (regenerate)."""
    if progress:
        progress("Searching past recordings…")
    # RAG: pull excerpts of earlier sessions related to this one, so the
    # summary can note continuity ("continues the topic from …").
    past_context = ""
    try:
        from .rag import TranscriptIndex, format_chunks
        seed = (session.title + " "
                + " ".join(s.text for s in session.transcript[:25]))[:1500]
        hits = TranscriptIndex(config.sessions_dir).search(
            seed, k=3, exclude=str(session.folder) if session.folder else None)
        past_context = format_chunks(hits, limit_each=350)
    except Exception:
        pass  # retrieval is best-effort; the summary works without it
    if progress:
        progress("Generating AI summary…")
    session.summary = generate_summary(
        config, session.title, session.transcript, session.markers, ocr_text,
        past_context=past_context)
    session.save()
    if progress:
        progress("Summary ready.")
    return session
