"""Build OS-specific ffmpeg capture commands.

Screen + audio capture uses a completely different input backend on each OS:

  * Windows  -> gdigrab (screen)  + dshow  (audio devices)
  * macOS    -> avfoundation (screen + audio in one backend)
  * Linux    -> x11grab (screen) + pulse  (audio)

We isolate that here so the recorder logic stays platform-agnostic.
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Optional


# Hide the console window ffmpeg would otherwise pop up when launched from a
# GUI process (pythonw / the packaged exe). No-op on non-Windows.
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def ffmpeg_path() -> str:
    """Resolve the ffmpeg binary, honouring a FFMPEG_CMD override.

    A packaged (PyInstaller) build ships ffmpeg.exe next to the app exe, so
    installs on machines without ffmpeg on PATH work out of the box.
    """
    if env := os.getenv("FFMPEG_CMD"):
        return env
    if getattr(sys, "frozen", False):
        bundled = Path(sys.executable).resolve().parent / "ffmpeg.exe"
        if bundled.exists():
            return str(bundled)
    return shutil.which("ffmpeg") or "ffmpeg"


def ffmpeg_available() -> bool:
    try:
        subprocess.run(
            [ffmpeg_path(), "-version"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=True,
            creationflags=NO_WINDOW,
        )
        return True
    except (OSError, subprocess.CalledProcessError):
        return False


def list_dshow_audio_devices() -> str:
    """Windows helper: return ffmpeg's dshow device listing (for Settings UI)."""
    try:
        proc = subprocess.run(
            [ffmpeg_path(), "-list_devices", "true", "-f", "dshow", "-i", "dummy"],
            capture_output=True,
            text=True,
            creationflags=NO_WINDOW,
        )
        # ffmpeg prints the device list to stderr.
        return proc.stderr
    except OSError as exc:  # pragma: no cover
        return f"Could not query devices: {exc}"


def build_capture_command(
    output_path: str,
    *,
    fps: int = 15,
    region: Optional[dict] = None,
    mic_device: str = "",
    system_audio_device: str = "",
    live_segment_dir: Optional[str] = None,
    live_segment_time: int = 10,
    video: bool = True,
    live_segment_start: int = 0,
) -> list[str]:
    """Return the full ffmpeg argv for recording screen + audio to ``output_path``.

    ``region`` (dict with x/y/width/height) restricts capture; ``None`` = full
    screen. Microphone and system-audio inputs are mixed into one track when both
    are supplied (using amix), otherwise whichever single source is present.

    When ``live_segment_dir`` is given, a *second* audio-only output is added to
    the same ffmpeg process, splitting audio into ``live_segment_time``-second
    16 kHz mono WAV chunks (``live_%05d.wav``). Reusing the one capture process
    avoids opening the audio device twice (which fails on Windows dshow).

    ``video=False`` (the "Screen video" switch is off) records no screen: a tiny
    black 1 fps picture stands in for it, so the MP4 and every later step
    (transcription, notes, summary, export) work exactly as before.
    """
    ff = ffmpeg_path()
    plat = sys.platform
    cmd: list[str] = [ff, "-y"]
    audio_indices: list[int] = []  # ffmpeg input indices that carry audio

    # ----- inputs (order defines the indices used below) --------------
    if not video:
        # -re paces the generated picture at real time, in step with the
        # live audio devices (otherwise lavfi races ahead and buffers up).
        cmd += ["-re", "-f", "lavfi", "-i", "color=c=black:s=640x360:r=1"]  # input 0
        fps = 1

    if plat.startswith("win"):
        if video:
            cmd += ["-f", "gdigrab", "-framerate", str(fps)]
            if region:
                cmd += [
                    "-offset_x", str(region["x"]),
                    "-offset_y", str(region["y"]),
                    "-video_size", f"{region['width']}x{region['height']}",
                ]
            cmd += ["-i", "desktop"]  # input 0 = video
        idx = 1
        for dev in (mic_device, system_audio_device):
            if dev:
                cmd += ["-f", "dshow", "-i", f"audio={dev}"]
                audio_indices.append(idx)
                idx += 1

    elif plat == "darwin":
        # avfoundation carries video + audio in a single input ("screen:audio").
        if video:
            cmd += ["-f", "avfoundation", "-framerate", str(fps)]
            cmd += ["-i", f"1:{mic_device or '0'}"]
            audio_indices.append(0)  # 0:a
        else:
            cmd += ["-f", "avfoundation", "-i", f":{mic_device or '0'}"]
            audio_indices.append(1)  # 1:a

    else:  # linux / x11
        if video:
            cmd += ["-f", "x11grab", "-framerate", str(fps)]
            display = os.getenv("DISPLAY", ":0.0")
            if region:
                cmd += ["-video_size", f"{region['width']}x{region['height']}"]
                cmd += ["-i", f"{display}+{region['x']},{region['y']}"]
            else:
                cmd += ["-i", display]
        idx = 1
        for dev in (mic_device or "default", system_audio_device):
            if dev:
                cmd += ["-f", "pulse", "-i", dev]
                audio_indices.append(idx)
                idx += 1

    # ----- resolve the audio stream(s) to map -------------------------
    # audio_main feeds the MP4; audio_live feeds the segmented live output.
    n = len(audio_indices)
    audio_main: Optional[str] = None
    audio_live: Optional[str] = None
    if n == 1:
        # A plain input stream may be mapped to multiple outputs directly.
        src = f"{audio_indices[0]}:a"
        audio_main = src
        audio_live = src if live_segment_dir else None
    elif n >= 2:
        ins = "".join(f"[{i}:a]" for i in audio_indices)
        if live_segment_dir:
            # asplit duplicates the mixed track so both outputs can consume it.
            # speechnorm levels the live branch: amix halves each input's volume
            # and quiet audio makes small STT models miss speech entirely.
            cmd += ["-filter_complex",
                    f"{ins}amix=inputs={n}:duration=longest,asplit=2[amain][pre];"
                    f"[pre]speechnorm[alive]"]
            audio_main, audio_live = "[amain]", "[alive]"
        else:
            cmd += ["-filter_complex",
                    f"{ins}amix=inputs={n}:duration=longest[amain]"]
            audio_main = "[amain]"

    # ----- main MP4 output --------------------------------------------
    cmd += ["-map", "0:v"]
    if audio_main:
        cmd += ["-map", audio_main]
    cmd += ["-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
            "-r", str(fps)]
    if audio_main:
        cmd += ["-c:a", "aac", "-b:a", "128k"]
    cmd.append(output_path)

    # ----- second, segmented audio-only output for live transcription -
    if live_segment_dir and audio_live:
        cmd += ["-map", audio_live, "-vn", "-ar", "16000", "-ac", "1"]
        if not audio_live.startswith("["):
            # Single plain input (no filter_complex): level it here instead.
            cmd += ["-af", "speechnorm"]
        cmd += ["-f", "segment", "-segment_time", str(live_segment_time),
                "-reset_timestamps", "1"]
        if live_segment_start:
            # A resumed recording part continues numbering in its own range
            # so its chunks never overwrite the earlier part's.
            cmd += ["-segment_start_number", str(live_segment_start)]
        cmd.append(os.path.join(live_segment_dir, "live_%05d.wav"))
    return cmd
