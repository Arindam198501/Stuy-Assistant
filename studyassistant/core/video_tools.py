"""Video editing: delete or keep portions, split, and merge — MP4, WMV & more.

Everything is one ffmpeg primitive, ``keep_ranges``: write a file holding only
some time ranges of a source, joined in order.

  * Delete a portion  = keep everything except it.
  * Keep only a part  = keep just that range (trim).
  * Split             = keep each piece, each into its own file.
  * Merge             = join several files end to end.

Cuts always re-encode, so they land exactly on the times given. (A lossless
stream-copy cut can only start on a keyframe; the app's recordings have one
every ~17 s, so it could silently keep a deleted portion or duplicate content.)
Merging is lossless automatically when every input has the same format; mixed
sizes/frame rates/containers (e.g. an .mp4 + a .wmv) are re-encoded to match.

Output formats: .mp4 (H.264/AAC) or .wmv (Windows Media: wmv2/wmav2). Any
format ffmpeg reads (.wmv, .mp4, .mkv, .mov, .avi, …) can be a source.

Only ffmpeg.exe is required (no ffprobe) — the packaged app ships just that.
"""
from __future__ import annotations

import re
import shutil
import subprocess
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional, Sequence

from ..utils.platform_ffmpeg import NO_WINDOW, ffmpeg_path
from .subtitles import _output_codecs

Progress = Optional[Callable[[int, str], None]]   # (percent 0-100, message)
Range = tuple[float, float]


class EditCancelled(Exception):
    """The user pressed Cancel."""


# ---------------------------------------------------------------------------
# probing
# ---------------------------------------------------------------------------
@dataclass
class VideoInfo:
    path: Path
    duration: float
    has_video: bool
    has_audio: bool
    vcodec: str = ""
    vprofile: str = ""   # e.g. "High" — MP4 stores ONE codec header per track
    pix_fmt: str = ""
    width: int = 0
    height: int = 0
    fps: float = 0.0
    acodec: str = ""
    sample_rate: int = 0
    channels: str = ""

    def same_format_as(self, other: "VideoInfo") -> bool:
        """Can the two be joined by stream copy (no re-encode)?

        Codec + size isn't enough: a joined MP4 keeps only the FIRST file's
        codec header, so e.g. High-profile frames after a Baseline header can
        show as corruption in strict players. Profile and pixel format must
        match too (true for recordings made by this app with the same
        settings, and for the parts of a paused recording)."""
        return (self.path.suffix.lower() == other.path.suffix.lower()
                and self.has_video == other.has_video
                and self.has_audio == other.has_audio
                and (self.vcodec, self.vprofile, self.pix_fmt, self.width, self.height)
                == (other.vcodec, other.vprofile, other.pix_fmt, other.width, other.height)
                and abs(self.fps - other.fps) < 0.01
                and (self.acodec, self.sample_rate, self.channels)
                == (other.acodec, other.sample_rate, other.channels))


def probe(path) -> VideoInfo:
    """Read a video's length and stream formats from ffmpeg's banner."""
    path = Path(path)
    proc = subprocess.run([ffmpeg_path(), "-hide_banner", "-i", str(path)],
                          capture_output=True, text=True, errors="replace",
                          creationflags=NO_WINDOW)
    err = proc.stderr
    m = re.search(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", err)
    duration = (int(m[1]) * 3600 + int(m[2]) * 60 + float(m[3])) if m else 0.0
    info = VideoInfo(path, duration, has_video=False, has_audio=False)
    for line in err.splitlines():
        if ": Video: " in line and "attached pic" not in line and not info.has_video:
            info.has_video = True
            cm = re.search(r": Video: (\w+)(?: \(([^)]*)\))?", line)
            info.vcodec = cm[1] if cm else ""
            info.vprofile = (cm[2] or "") if cm else ""
            pm = re.search(r": Video: [^,]+, (\w+)", line)
            info.pix_fmt = pm[1] if pm else ""
            dm = re.search(r", (\d{2,5})x(\d{2,5})", line)
            if dm:
                info.width, info.height = int(dm[1]), int(dm[2])
            fm = re.search(r"([\d.]+) fps", line) or re.search(r"([\d.]+) tbr", line)
            info.fps = float(fm[1]) if fm else 0.0
        elif ": Audio: " in line and not info.has_audio:
            info.has_audio = True
            cm = re.search(r": Audio: (\w+)", line)
            info.acodec = cm[1] if cm else ""
            rm = re.search(r", (\d+) Hz, ([^,]+)", line)
            if rm:
                info.sample_rate, info.channels = int(rm[1]), rm[2].strip()
    if not (info.has_video or info.has_audio):
        raise RuntimeError(f"\"{path.name}\" isn't a video or audio file "
                           "ffmpeg can read.")
    return info


# ---------------------------------------------------------------------------
# time helpers
# ---------------------------------------------------------------------------
def parse_time(text: str) -> float:
    """'1:02:03', '62:03', '3723', '1:02:03.5' -> seconds."""
    t = text.strip()
    if not t:
        raise ValueError("empty time")
    try:
        parts = [float(p) for p in t.split(":")]
    except ValueError:
        raise ValueError(f"'{text.strip()}' isn't a time — use H:MM:SS or MM:SS")
    if len(parts) > 3 or any(p < 0 for p in parts):
        raise ValueError(f"'{text.strip()}' isn't a time — use H:MM:SS or MM:SS")
    sec = 0.0
    for p in parts:
        sec = sec * 60 + p
    return sec


def fmt_time(sec: float) -> str:
    s = int(round(sec))
    h, rem = divmod(s, 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def parse_ranges(text: str, duration: float) -> list[Range]:
    """'5:00-7:30, 41:10-43:00' -> sorted, merged, clamped ranges."""
    out: list[Range] = []
    for chunk in re.split(r"[,;\n]+", text):
        chunk = chunk.strip()
        if not chunk:
            continue
        ends = re.split(r"\s*(?:-|–|—|\bto\b)\s*", chunk)
        if len(ends) != 2:
            raise ValueError(f"'{chunk}' — write a portion as FROM-TO, "
                             "e.g. 5:00-7:30")
        a, b = parse_time(ends[0]), parse_time(ends[1])
        if b <= a:
            raise ValueError(f"'{chunk}' — the end must be after the start")
        if duration and a >= duration:
            raise ValueError(f"'{chunk}' starts after the video ends "
                             f"({fmt_time(duration)})")
        out.append((a, min(b, duration) if duration else b))
    if not out:
        raise ValueError("Enter at least one portion, e.g. 5:00-7:30")
    out.sort()
    merged = [out[0]]
    for a, b in out[1:]:
        if a <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], b))
        else:
            merged.append((a, b))
    return merged


def complement(ranges: Sequence[Range], duration: float) -> list[Range]:
    """Everything in [0, duration] not covered by ``ranges``."""
    keep, pos = [], 0.0
    for a, b in ranges:
        if a - pos > 0.05:
            keep.append((pos, a))
        pos = max(pos, b)
    if duration - pos > 0.05:
        keep.append((pos, duration))
    return keep


def split_points(duration: float, *, at: str = "", parts: int = 0,
                 every_min: float = 0.0) -> list[Range]:
    """Pieces for a split, from cut times, an equal-parts count or a length."""
    if duration <= 0:
        raise ValueError("Couldn't read the video's length.")
    if at.strip():
        pts = sorted({parse_time(p) for p in re.split(r"[,;\s]+", at)
                      if p.strip()})
        bad = [p for p in pts if p <= 0 or p >= duration]
        if bad:
            raise ValueError(f"{fmt_time(bad[0])} isn't inside the video "
                             f"(0:00–{fmt_time(duration)})")
    elif parts >= 2:
        pts = [duration * i / parts for i in range(1, parts)]
    elif every_min > 0:
        step = every_min * 60
        pts = [t for t in (step * i for i in range(1, int(duration // step) + 1))
               if duration - t > 1]
    else:
        raise ValueError("Say where to split.")
    edges = [0.0, *pts, duration]
    return [(edges[i], edges[i + 1]) for i in range(len(edges) - 1)]


# ---------------------------------------------------------------------------
# ffmpeg runner with progress + cancel
# ---------------------------------------------------------------------------
class _Job:
    """Overall progress across several ffmpeg runs (by output seconds)."""

    def __init__(self, total: float, progress: Progress, cancel, label: str):
        self.total = max(total, 0.001)
        self.done = 0.0
        self.progress = progress
        self.cancel = cancel
        self.label = label
        self._last = -1

    def check(self) -> None:
        if self.cancel is not None and self.cancel.is_set():
            raise EditCancelled()

    def report(self, sec_in_step: float, label: str | None = None) -> None:
        if not self.progress:
            return
        pct = min(99, int((self.done + sec_in_step) * 100 / self.total))
        if pct != self._last:
            self._last = pct
            self.progress(pct, f"{label or self.label}… {pct}%")

    def run(self, args: list[str], step_seconds: float,
            label: str | None = None) -> None:
        self.check()
        cmd = [ffmpeg_path(), "-y", "-hide_banner", "-nostats",
               "-progress", "pipe:1", *args]
        proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                text=True, errors="replace",
                                creationflags=NO_WINDOW)
        tail: list[str] = []

        def drain() -> None:  # stderr must be read or ffmpeg can block
            for line in proc.stderr:
                tail.append(line)
                del tail[:-25]
        threading.Thread(target=drain, daemon=True).start()
        cancelled = False
        try:
            for line in proc.stdout:
                if self.cancel is not None and self.cancel.is_set():
                    cancelled = True
                    proc.terminate()
                    break
                if line.startswith(("out_time_us=", "out_time_ms=")):
                    try:
                        sec = int(line.split("=", 1)[1]) / 1_000_000
                    except ValueError:
                        continue
                    self.report(min(sec, step_seconds), label)
            proc.wait()
        finally:
            if proc.poll() is None:
                proc.kill()
        if cancelled:
            raise EditCancelled()
        if proc.returncode != 0:
            raise RuntimeError("ffmpeg failed:\n" + "".join(tail[-6:]).strip())
        self.done += step_seconds


def _tmp_for(dest: Path) -> Path:
    return dest.with_name(f"{dest.stem}.part{dest.suffix}")


def _even() -> str:
    # H.264 / WMV need even width and height; any picked file may be odd.
    return "scale=trunc(iw/2)*2:trunc(ih/2)*2"


def _concat_list(files: Sequence[Path], listing: Path) -> None:
    def esc(p: Path) -> str:
        return p.resolve().as_posix().replace("'", "'\\''")
    listing.write_text("".join(f"file '{esc(f)}'\n" for f in files),
                       encoding="utf-8")


def _finish(tmp: Path, dest: Path) -> Path:
    if not tmp.exists() or tmp.stat().st_size == 0:
        raise RuntimeError("ffmpeg produced no output.")
    tmp.replace(dest)
    return dest


# ---------------------------------------------------------------------------
# the primitive
# ---------------------------------------------------------------------------
def keep_ranges(src, ranges: Sequence[Range], dest, *,
                progress: Progress = None, cancel=None,
                _job: Optional[_Job] = None, label: str = "Cutting") -> Path:
    """Write ``dest`` with only ``ranges`` of ``src``, joined in order."""
    src, dest = Path(src), Path(dest)
    if dest.resolve() == src.resolve():
        raise RuntimeError("Choose a different file name — the original "
                           "can't be overwritten.")
    info = probe(src)
    ranges = [(a, b) for a, b in ranges if b - a > 0.05]
    if not ranges:
        raise RuntimeError("Nothing would be left of the video.")
    total = sum(b - a for a, b in ranges)
    job = _job or _Job(total, progress, cancel, label)
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = _tmp_for(dest)
    maps = (["-map", "0:v:0"] if info.has_video else []) + \
           (["-map", "0:a:0"] if info.has_audio else [])
    try:
        if len(ranges) == 1:
            a, b = ranges[0]
            job.run(["-ss", f"{a:.3f}", "-i", str(src), "-t", f"{b - a:.3f}",
                     *maps, *(["-vf", _even()] if info.has_video else []),
                     *_output_codecs(dest, copy_audio=False), str(tmp)],
                    b - a, label)
        else:
            # One pass: trim each range from split copies of the streams,
            # then concat them. Exact to the frame / sample.
            n, parts = len(ranges), []
            if info.has_video:
                parts.append(f"[0:v:0]split={n}" + "".join(f"[sv{i}]" for i in range(n)))
            if info.has_audio:
                parts.append(f"[0:a:0]asplit={n}" + "".join(f"[sa{i}]" for i in range(n)))
            joins = ""
            for i, (a, b) in enumerate(ranges):
                if info.has_video:
                    parts.append(f"[sv{i}]trim=start={a:.3f}:end={b:.3f},"
                                 f"setpts=PTS-STARTPTS[v{i}]")
                    joins += f"[v{i}]"
                if info.has_audio:
                    parts.append(f"[sa{i}]atrim=start={a:.3f}:end={b:.3f},"
                                 f"asetpts=PTS-STARTPTS[a{i}]")
                    joins += f"[a{i}]"
            v, a_ = int(info.has_video), int(info.has_audio)
            outs = ("[vc]" if v else "") + ("[ac]" if a_ else "")
            parts.append(f"{joins}concat=n={n}:v={v}:a={a_}{outs}")
            out_maps = []
            if v:
                parts.append(f"[vc]{_even()}[vout]")
                out_maps += ["-map", "[vout]"]
            if a_:
                out_maps += ["-map", "[ac]"]
            job.run(["-i", str(src), "-filter_complex", ";".join(parts),
                     *out_maps, *_output_codecs(dest, copy_audio=False),
                     str(tmp)], total, label)
        return _finish(tmp, dest)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def _join_copy(files: Sequence[Path], dest_tmp: Path, job: _Job,
               label: str) -> None:
    listing = dest_tmp.with_name(f"{dest_tmp.stem}.list.txt")
    _concat_list(files, listing)
    try:
        has_audio = probe(files[0]).has_audio
        extra = ["-movflags", "+faststart"] if dest_tmp.suffix.lower() == ".mp4" else []
        job.run(["-f", "concat", "-safe", "0", "-i", str(listing),
                 "-map", "0:v:0?", *(["-map", "0:a:0"] if has_audio else []),
                 "-c", "copy", *extra, str(dest_tmp)],
                sum(probe(f).duration for f in files), label)
    finally:
        listing.unlink(missing_ok=True)


# ---------------------------------------------------------------------------
# the three tools
# ---------------------------------------------------------------------------
def delete_portions(src, portions: Sequence[Range], dest, *,
                    progress: Progress = None, cancel=None) -> Path:
    """Remove ``portions`` and join what's left."""
    info = probe(src)
    keep = complement(portions, info.duration)
    return keep_ranges(src, keep, dest, progress=progress, cancel=cancel,
                       label="Deleting the portion")


def split(src, pieces: Sequence[Range], out_dir, base_name: str, ext: str, *,
          progress: Progress = None, cancel=None) -> list[Path]:
    """One file per piece: '<base> (part N).<ext>'."""
    out_dir = Path(out_dir)
    job = _Job(sum(b - a for a, b in pieces), progress, cancel, "Splitting")
    outs: list[Path] = []
    try:
        for i, rng in enumerate(pieces, 1):
            dest = out_dir / f"{base_name} (part {i}){ext}"
            keep_ranges(src, [rng], dest, _job=job,
                        label=f"Splitting — part {i} of {len(pieces)}")
            outs.append(dest)
    except BaseException:
        for p in outs:          # don't leave a half-finished set behind
            p.unlink(missing_ok=True)
        raise
    return outs


def merge_plan(files: Sequence[Path], dest_ext: str) -> tuple[bool, str]:
    """(lossless?, short explanation) for joining ``files`` into dest_ext."""
    infos = [probe(f) for f in files]
    if any(not i.has_video for i in infos):
        names = ", ".join(i.path.name for i in infos if not i.has_video)
        raise RuntimeError(f"These have no picture and can't be merged as "
                           f"video: {names}")
    first = infos[0]
    same = all(first.same_format_as(i) for i in infos[1:])
    if same and first.path.suffix.lower() == dest_ext.lower():
        return True, "joined losslessly (all the same format) — quick"
    return False, ("re-encoded to match — sizes/formats differ, or the output "
                   "type differs; takes a while")


def merge(files: Sequence, dest, *, progress: Progress = None,
          cancel=None) -> Path:
    """Join ``files`` end to end into ``dest``."""
    files = [Path(f) for f in files]
    dest = Path(dest)
    if len(files) < 2:
        raise RuntimeError("Add at least two videos to merge.")
    if any(dest.resolve() == f.resolve() for f in files):
        raise RuntimeError("Choose a different file name — an input can't be "
                           "overwritten.")
    lossless, _ = merge_plan(files, dest.suffix)
    infos = [probe(f) for f in files]
    total = sum(i.duration for i in infos)
    job = _Job(total, progress, cancel, "Merging")
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = _tmp_for(dest)
    try:
        if lossless:
            _join_copy(files, tmp, job, "Merging")
        else:
            # Normalise every input to the first one's size and frame rate
            # (letterboxed, never stretched) and to one audio format, then
            # concat. Inputs without sound get matching silence.
            first = infos[0]
            w = (first.width or 1280) // 2 * 2
            h = (first.height or 720) // 2 * 2
            fps = first.fps if 1 <= first.fps <= 60 else 30
            any_audio = any(i.has_audio for i in infos)
            args: list[str] = []
            for f in files:
                args += ["-i", str(f)]
            silent: dict[int, int] = {}
            for idx, i in enumerate(infos):
                if any_audio and not i.has_audio:
                    silent[idx] = len(files) + len(silent)
                    args += ["-f", "lavfi", "-t", f"{i.duration:.3f}",
                             "-i", "anullsrc=r=44100:cl=stereo"]
            chains, joins = [], ""
            for idx in range(len(files)):
                chains.append(
                    f"[{idx}:v:0]scale={w}:{h}:force_original_aspect_ratio=decrease,"
                    f"pad={w}:{h}:(ow-iw)/2:(oh-ih)/2,setsar=1,fps={fps:g},"
                    f"format=yuv420p[v{idx}]")
                joins += f"[v{idx}]"
                if any_audio:
                    a_in = f"[{silent[idx]}:a]" if idx in silent else f"[{idx}:a:0]"
                    chains.append(f"{a_in}aresample=44100,aformat=sample_fmts=fltp:"
                                  f"channel_layouts=stereo[a{idx}]")
                    joins += f"[a{idx}]"
            a_ = int(any_audio)
            chains.append(f"{joins}concat=n={len(files)}:v=1:a={a_}[v]"
                          + ("[a]" if a_ else ""))
            args += ["-filter_complex", ";".join(chains), "-map", "[v]",
                     *(["-map", "[a]"] if a_ else []),
                     *_output_codecs(dest, copy_audio=False), str(tmp)]
            job.run(args, total, "Merging (re-encoding to match)")
        return _finish(tmp, dest)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


# ---------------------------------------------------------------------------
# library: save a result as a recording, carrying the transcript over
# ---------------------------------------------------------------------------
def remap_transcript(segments, keep: Sequence[Range]):
    """Transcript of a video made by keeping ``keep`` ranges of the source:
    drop speech in removed parts, shift the rest onto the new timeline."""
    from .session import TranscriptSegment
    out, offset = [], 0.0
    for a, b in keep:
        for s in segments:
            mid = (s.start + s.end) / 2
            if a <= mid < b:
                out.append(TranscriptSegment(
                    start=max(0.0, s.start - a) + offset,
                    end=min(s.end, b) - a + offset,
                    text=s.text, speaker=s.speaker))
        offset += b - a
    return out


def add_to_library(video: Path, folder: Path, title: str, *,
                   transcript=None, user_notes: str = "",
                   source_language: str = "", language: str = "en"):
    """Move ``video`` into a new recording in ``folder`` and return it.

    With a (remapped) transcript the recording is ready to summarise at once;
    without one, 'CC Make subtitles' on its page transcribes it."""
    from .notes import extract_notes
    from .ocr import OCRResult
    from .session import Session
    video = Path(video)
    info = probe(video)
    s = Session.new(Path(folder), title)
    target = Path(s.folder) / f"recording{video.suffix.lower()}"
    shutil.move(str(video), str(target))
    s.recording_path = str(target)
    s.duration = info.duration
    s.has_video = info.has_video
    s.language = language
    s.source_language = source_language
    s.user_notes = user_notes
    if transcript:
        s.transcript = list(transcript)
        s.transcribed = True
        s.notes = extract_notes(s.transcript, OCRResult())
    else:
        s.transcribed = False
    s.save()
    return s
