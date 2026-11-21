"""Subtitles for a recorded video.

Turns a session's transcript into an .srt subtitle file saved next to the
video with the same name (recording.mp4 -> recording.srt), which VLC, Windows
Media Player and Films & TV load automatically. Optionally the subtitles are
also embedded in the MP4 as a switchable CC track, so a copy saved anywhere
keeps them.

If the session was recorded as video only (Transcript switch off), the video
is transcribed first — the same transcription a normal recording gets.
"""
from __future__ import annotations

import math
import subprocess
import textwrap
from pathlib import Path
from typing import Callable, Optional

from ..utils.platform_ffmpeg import NO_WINDOW, ffmpeg_path
from .session import Session


def subtitle_cues(segments, *, max_words: int = 12,
                  line_width: int = 42) -> list[tuple[float, float, str]]:
    """Short on-screen captions from transcript segments: long segments are
    split into chunks of at most ``max_words`` words (timed in proportion),
    captions never linger long after the words, and never overlap."""
    cues: list[tuple[float, float, str]] = []
    for seg in segments:
        words = (seg.text or "").split()
        if not words:
            continue
        start, end = float(seg.start), float(seg.end)
        dur = max(end - start, 0.5)
        n = max(1, math.ceil(len(words) / max_words))
        size = math.ceil(len(words) / n)
        chunks = [words[i:i + size] for i in range(0, len(words), size)]
        n = len(chunks)
        for i, chunk in enumerate(chunks):
            s = start + dur * i / n
            e = start + dur * (i + 1) / n
            # A one-word segment can span a 25 s silence: don't show it all
            # that time — about reading speed, but at least 1.5 s.
            e = min(e, s + max(1.5, 0.5 * len(chunk) + 1.0))
            text = " ".join(chunk)
            if seg.speaker and i == 0:
                text = f"{seg.speaker}: {text}"
            cues.append((s, e, _wrap(text, line_width)))
    cues.sort(key=lambda c: c[0])
    for i in range(len(cues) - 1):  # trim overlaps
        s, e, t = cues[i]
        nxt = cues[i + 1][0]
        if e > nxt:
            cues[i] = (s, max(s + 0.3, nxt - 0.01), t)
    return cues


def _wrap(text: str, line_width: int) -> str:
    """Split into lines of similar length (no lone word on line two)."""
    if len(text) <= line_width:
        return text
    lines = math.ceil(len(text) / line_width)
    width = math.ceil(len(text) / lines) + 4
    return "\n".join(textwrap.wrap(text, width)[:3])


def _ts(sec: float) -> str:
    ms = int(round(max(sec, 0) * 1000))
    h, ms = divmod(ms, 3_600_000)
    m, ms = divmod(ms, 60_000)
    s, ms = divmod(ms, 1000)
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


def write_srt(segments, path: Path) -> int:
    """Write an .srt file; returns the number of captions."""
    cues = subtitle_cues(segments)
    with open(path, "w", encoding="utf-8") as fh:
        for i, (s, e, text) in enumerate(cues, 1):
            fh.write(f"{i}\n{_ts(s)} --> {_ts(e)}\n{text}\n\n")
    return len(cues)


def write_smi(segments, path: Path, title: str = "", lang: str = "en-US") -> int:
    """SAMI captions (.smi) — the only subtitle format the classic Windows
    Media Player (WMP 12) reads. Same name as the video, same folder."""
    import html
    cues = subtitle_cues(segments)
    out = [
        "<SAMI>", "<HEAD>", f"<TITLE>{html.escape(title, quote=False)}</TITLE>",
        '<STYLE TYPE="text/css"><!--',
        "P { margin-left: 8pt; margin-right: 8pt; margin-bottom: 2pt; "
        "text-align: center; font-family: Arial, sans-serif; "
        "font-size: 18pt; color: white; background-color: black; }",
        f".CC {{ Name: Subtitles; lang: {lang}; SAMIType: CC; }}",
        "--></STYLE>", "</HEAD>", "<BODY>",
    ]
    for i, (s, e, text) in enumerate(cues):
        body = "<br>".join(html.escape(line, quote=False) for line in text.split("\n"))
        out.append(f"<SYNC Start={int(s * 1000)}><P Class=CC>{body}</P></SYNC>")
        nxt = cues[i + 1][0] if i + 1 < len(cues) else None
        if nxt is None or nxt - e > 0.05:  # clear the caption in gaps
            out.append(f"<SYNC Start={int(e * 1000)}><P Class=CC>&nbsp;</P></SYNC>")
    out += ["</BODY>", "</SAMI>"]
    # WMP reads SAMI reliably as UTF-8 with a BOM.
    Path(path).write_text("\n".join(out) + "\n", encoding="utf-8-sig")
    return len(cues)


def embed_srt(video: Path, srt: Path, language: str = "eng") -> bool:
    """Put the subtitles inside the MP4 as a switchable CC track (replacing
    any earlier subtitle track). Video/audio are copied, not re-encoded."""
    tmp = video.with_name(video.stem + "_subs" + video.suffix)
    proc = subprocess.run(
        [ffmpeg_path(), "-y", "-i", str(video), "-i", str(srt),
         "-map", "0:v?", "-map", "0:a?", "-map", "1:0",
         "-c:v", "copy", "-c:a", "copy", "-c:s", "mov_text",
         "-metadata:s:s:0", f"language={language}",
         "-disposition:s:0", "default", str(tmp)],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        creationflags=NO_WINDOW)
    if proc.returncode == 0 and tmp.exists() and tmp.stat().st_size > 0:
        tmp.replace(video)
        return True
    if tmp.exists():
        tmp.unlink()
    return False


class BurnCancelled(Exception):
    """The user pressed Cancel during a burn-in."""


def _probe_duration(video: Path) -> float:
    """Length of the video in seconds (0 if unknown), via ffmpeg's banner."""
    proc = subprocess.run([ffmpeg_path(), "-i", str(video)],
                          capture_output=True, text=True, errors="replace",
                          creationflags=NO_WINDOW)
    import re
    m = re.search(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", proc.stderr)
    return (int(m[1]) * 3600 + int(m[2]) * 60 + float(m[3])) if m else 0.0


def _output_codecs(dest: Path, copy_audio: bool) -> list[str]:
    """Encoder settings for the saved copy, by its file type."""
    if dest.suffix.lower() == ".wmv":
        # Windows Media (plays in classic Windows Media Player everywhere).
        return ["-c:v", "wmv2", "-q:v", "3", "-pix_fmt", "yuv420p",
                "-c:a", "wmav2", "-b:a", "160k"]
    if dest.suffix.lower() == ".mkv":
        return ["-c:v", "libx264", "-preset", "veryfast", "-crf", "23",
                "-pix_fmt", "yuv420p", "-c:a", "copy" if copy_audio else "aac"]
    return ["-c:v", "libx264", "-preset", "veryfast", "-crf", "23",
            "-pix_fmt", "yuv420p",
            *(["-c:a", "copy"] if copy_audio else ["-c:a", "aac", "-b:a", "160k"]),
            "-movflags", "+faststart"]


SAVE_FILTER = "MP4 video (*.mp4);;Windows Media video (*.wmv)"


def burn_in(video: Path, srt: Path, dest: Path,
            progress: Optional[Callable[[str], None]] = None,
            cancel=None, copy_audio: bool = True) -> Path:
    """Write ``dest``: a copy of ``video`` with the subtitles drawn into the
    picture ("burned in"), so they show in every player and can't be turned
    off. The original is untouched. Re-encodes the video, so it takes a while
    (roughly 5–15 minutes per hour of recording, depending on the PC).
    ``cancel`` is a threading.Event; set it to stop early."""
    video, srt, dest = Path(video), Path(srt), Path(dest)
    if dest.resolve() == video.resolve():
        raise RuntimeError("Choose a different file name — the original "
                           "recording can't be overwritten.")
    dest.parent.mkdir(parents=True, exist_ok=True)
    duration = _probe_duration(video)
    tmp = dest.with_name(dest.stem + ".part" + dest.suffix)
    # White text on a semi-transparent dark box: readable on slides too.
    style = ("FontName=Arial,FontSize=16,PrimaryColour=&H00FFFFFF,"
             "OutlineColour=&H50000000,BorderStyle=3,Outline=3,Shadow=0,MarginV=18")
    # The subtitles filter needs the .srt path inside a filter expression,
    # where Windows drive letters/backslashes need escaping. Running ffmpeg in
    # the .srt's folder and passing just its name sidesteps that entirely.
    cmd = [ffmpeg_path(), "-y", "-nostats", "-progress", "pipe:1",
           "-i", str(video.resolve()),
           # (scale keeps width/height even — H.264 needs it; any video
           # picked from disk may have odd dimensions)
           "-vf", f"subtitles={srt.name}:charenc=UTF-8:force_style='{style}',"
                  "scale=trunc(iw/2)*2:trunc(ih/2)*2",
           "-map", "0:v:0", "-map", "0:a:0?",
           *_output_codecs(dest, copy_audio), str(tmp.resolve())]
    proc = subprocess.Popen(cmd, cwd=str(srt.parent), stdin=subprocess.DEVNULL,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            text=True, errors="replace", creationflags=NO_WINDOW)
    err_tail: list[str] = []
    import threading as _th

    def drain_err() -> None:  # keep stderr from filling up and blocking
        for line in proc.stderr:
            err_tail.append(line)
            del err_tail[:-30]
    _th.Thread(target=drain_err, daemon=True).start()

    last_pct = -1
    try:
        for line in proc.stdout:
            if cancel is not None and cancel.is_set():
                proc.terminate()
                break
            if line.startswith("out_time_us=") or line.startswith("out_time_ms="):
                try:
                    sec = int(line.split("=", 1)[1]) / 1_000_000
                except ValueError:
                    continue
                if duration > 0 and progress:
                    pct = min(99, int(sec * 100 / duration))
                    if pct != last_pct:
                        last_pct = pct
                        progress(f"Burning in subtitles… {pct}%")
        proc.wait()
    finally:
        if proc.poll() is None:
            proc.kill()
    if cancel is not None and cancel.is_set():
        tmp.unlink(missing_ok=True)
        raise BurnCancelled()
    if proc.returncode != 0 or not tmp.exists() or tmp.stat().st_size == 0:
        tmp.unlink(missing_ok=True)
        tail = "".join(err_tail).lower()
        if "no such filter" in tail and "subtitles" in tail:
            raise RuntimeError(
                "Your ffmpeg doesn't include subtitle drawing (libass). Install "
                "the full build: winget install Gyan.FFmpeg — then try again.")
        raise RuntimeError("ffmpeg couldn't burn in the subtitles:\n"
                           + "".join(err_tail[-6:]))
    tmp.replace(dest)
    if progress:
        progress("Subtitles burned in.")
    return dest


class _EnglishConfig:
    """View of the app config with 'Always English' forced on."""
    def __init__(self, base) -> None:
        self._base = base

    def get(self, key, default=None):
        if key == "transcription.english_output":
            return True
        return self._base.get(key, default)

    def __getattr__(self, name):
        return getattr(self._base, name)


VIDEO_FILTER = ("Videos (*.mp4 *.mkv *.mov *.avi *.webm *.wmv *.m4v *.flv "
                "*.mpg *.mpeg *.3gp *.ts);;All files (*)")


def subtitle_video_file(config, video: Path, dest: Path,
                        progress: Optional[Callable[[str], None]] = None,
                        cancel=None) -> tuple[Path, Path, str]:
    """Any video on disk -> a copy with ENGLISH subtitles burned in.

    The audio is transcribed with Whisper; speech in another language is
    translated to English. Also saves <dest>.srt beside the copy (switchable
    subtitles for players that support them). The original is not changed.
    Returns (dest, srt_path, detected_source_language).
    """
    import shutil
    import tempfile
    from . import pipeline  # late import: heavy modules

    def say(msg: str) -> None:
        if progress:
            progress(msg)

    def check_cancel() -> None:
        if cancel is not None and cancel.is_set():
            raise BurnCancelled()

    video, dest = Path(video), Path(dest)
    if dest.resolve() == video.resolve():
        raise RuntimeError("Choose a different file name — the original "
                           "video can't be overwritten.")
    cfg = _EnglishConfig(config)
    work = Path(tempfile.mkdtemp(prefix="sa_subs_"))
    try:
        say("Reading the audio…")
        audio = work / "audio.wav"
        if not pipeline.extract_audio(cfg, str(video), str(audio)):
            raise RuntimeError("This video has no audio track to transcribe.")
        check_cancel()
        say("Transcribing in English (translating if needed) — this can "
            "take a while…")
        transcriber = pipeline.build_transcriber(cfg)
        segments = transcriber.transcribe(
            str(audio), language=config.get("transcription.language", "en"))
        source = getattr(transcriber, "last_language", "") or ""
        check_cancel()
        if not segments:
            raise RuntimeError("No speech was found in this video.")
        say("Writing subtitles…")
        srt = dest.with_suffix(".srt")
        dest.parent.mkdir(parents=True, exist_ok=True)
        write_srt(segments, srt)
        burn_in(video, srt, dest, progress, cancel, copy_audio=False)
        return dest, srt, source
    finally:
        shutil.rmtree(work, ignore_errors=True)


_LANG3 = {"en": "eng", "hi": "hin", "bn": "ben", "ta": "tam", "te": "tel",
          "mr": "mar", "kn": "kan", "ml": "mal", "gu": "guj", "fr": "fra",
          "de": "deu", "es": "spa"}


def make_subtitles(config, session: Session,
                   progress: Optional[Callable[[str], None]] = None) -> tuple[Session, Path, bool]:
    """Transcribe the session if it has no transcript yet, then write
    <video>.srt next to the video and (if enabled) embed it in the MP4.
    Returns (session, srt_path, embedded)."""
    from . import pipeline  # late import: pipeline imports heavy modules

    def say(msg: str) -> None:
        if progress:
            progress(msg)

    folder = Path(session.folder)
    video = Path(session.recording_path)
    if not video.is_file():
        video = folder / "recording.mp4"
    if not video.is_file():
        raise RuntimeError("This session has no recording file.")

    if not session.transcript:
        say("Extracting audio…")
        audio = folder / "audio.wav"
        if not audio.exists():
            sys_wav = folder / "system_audio.wav"
            if not pipeline.extract_audio(
                    config, str(video), str(audio),
                    extra_audio=str(sys_wav) if sys_wav.exists() else None):
                raise RuntimeError("The recording has no audio to transcribe.")
        session.transcript = pipeline.transcribe_audio(
            config, session, str(audio), say)
        session.transcribed = True
        session.notes = pipeline.extract_notes(session.transcript, pipeline.OCRResult())
        session.save()
    if not session.transcript:
        raise RuntimeError("No speech was found in the recording.")

    say("Writing subtitles…")
    srt = video.with_suffix(".srt")
    write_srt(session.transcript, srt)
    # Classic Windows Media Player can't read .srt — give it .smi as well.
    write_smi(session.transcript, video.with_suffix(".smi"), session.title,
              {"en": "en-US"}.get((session.language or "en")[:2], "en-US"))

    embedded = False
    if config.get("subtitles.embed_in_video", True):
        say("Adding subtitles to the video…")
        lang = _LANG3.get((session.language or "en")[:2], "eng")
        embedded = embed_srt(video, srt, lang)
    say("Subtitles ready.")
    return session, srt, embedded
