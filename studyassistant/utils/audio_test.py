"""Audio device self-tests used by the Settings dialog.

Three checks, all built on the same ffmpeg binary the recorder uses:

  * mic test          — record a short clip from the mic device and report its
                        peak level, so the user knows the mic is live and loud
                        enough before committing to a full session.
  * system-audio test — play a tone through the DEFAULT output while recording
                        from the system-audio (loopback/cable) device. If the
                        tone registers, the whole routing chain works end to
                        end; if it comes back silent, playback is not routed
                        into the cable (the classic misconfiguration).
  * speaker test      — just play the tone. The user should hear it; with a
                        virtual cable as default output they only hear it when
                        "Listen to this device" is enabled on the cable.
"""
from __future__ import annotations

import re
import subprocess
import sys
import tempfile
from pathlib import Path

from .platform_ffmpeg import NO_WINDOW, ffmpeg_path, list_dshow_audio_devices

_TONE_SECONDS = 3


def list_audio_input_devices() -> list[str]:
    """Names of the capture devices ffmpeg can open (Windows/dshow only)."""
    if not sys.platform.startswith("win"):
        return []
    return re.findall(r'"([^"]+)" \(audio\)', list_dshow_audio_devices())


def _tone_file() -> Path | None:
    """Generate (once) and return the test-tone WAV, or None on failure.

    The tone is PULSED (0.6s on / 0.4s off) rather than continuous: a feedback
    loop echoes energy into the silent gaps, which _analyze_capture detects —
    a continuous tone fed back on itself would still look like a clean tone.
    """
    wav = Path(tempfile.gettempdir()) / "studyassistant_test_tone2.wav"
    if wav.exists():
        return wav
    try:
        import wave as wave_mod

        import numpy as np

        sr = 44100
        t = np.arange(int(sr * _TONE_SECONDS)) / sr
        signal = 0.6 * np.sin(2 * np.pi * 660.0 * t)
        gate = (t % 1.0) < 0.6  # 0.6s tone, 0.4s silence, repeating
        pcm = (signal * gate * 32767).astype(np.int16)
        with wave_mod.open(str(wav), "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(sr)
            w.writeframes(pcm.tobytes())
        return wav
    except Exception:
        return None


def play_test_tone(*, wait: bool = True) -> tuple[bool, str]:
    """Play the test tone through the system's default output device."""
    wav = _tone_file()
    if wav is None:
        return False, "Could not generate the test tone (is ffmpeg installed?)."
    try:
        if sys.platform.startswith("win"):
            import winsound
            flags = winsound.SND_FILENAME | (0 if wait else winsound.SND_ASYNC)
            winsound.PlaySound(str(wav), flags)
        elif sys.platform == "darwin":
            proc = subprocess.Popen(["afplay", str(wav)])
            if wait:
                proc.wait(timeout=_TONE_SECONDS + 5)
        else:
            proc = subprocess.Popen(["paplay", str(wav)])
            if wait:
                proc.wait(timeout=_TONE_SECONDS + 5)
        return True, ("Tone played through the default output. "
                      "If you did not hear it, check your output device "
                      "(with a virtual cable, enable 'Listen to this device').")
    except Exception as exc:
        return False, f"Could not play the tone: {exc}"


def measure_input_level(device: str, seconds: float = 2.5,
                        *, tone_during: bool = False) -> tuple[bool, str]:
    """Record ``seconds`` from ``device`` and classify its peak level.

    ``tone_during`` plays the test tone through the default output while
    recording — used by the system-audio test so there is guaranteed to be
    something to capture if the routing chain is correct.
    """
    if not device.strip():
        return False, "No device name configured."

    if sys.platform.startswith("win"):
        in_args = ["-f", "dshow", "-i", f"audio={device}"]
    elif sys.platform == "darwin":
        in_args = ["-f", "avfoundation", "-i", f":{device}"]
    else:
        in_args = ["-f", "pulse", "-i", device]

    if tone_during:
        play_test_tone(wait=False)

    cap = Path(tempfile.gettempdir()) / "studyassistant_devtest.wav"
    try:
        proc = subprocess.run(
            [ffmpeg_path(), "-y", *in_args, "-t", str(seconds),
             "-ar", "16000", "-ac", "1", str(cap)],
            capture_output=True, text=True, timeout=seconds + 20,
            creationflags=NO_WINDOW)
    except subprocess.TimeoutExpired:
        return False, "Timed out opening the device (is it in use by a recording?)."
    except OSError as exc:
        return False, f"Could not run ffmpeg: {exc}"

    if proc.returncode != 0 or not cap.exists():
        # The last non-empty stderr line normally names the actual problem
        # (device not found, busy, permission denied, …).
        lines = [ln.strip() for ln in proc.stderr.splitlines() if ln.strip()]
        detail = lines[-1] if lines else "unknown ffmpeg error"
        return False, f"Could not open the device: {detail}"

    peak_db, tone_ok = _analyze_capture(cap, expect_tone=tone_during)
    if peak_db <= -50:
        return False, (f"Silent (peak {peak_db:.0f} dB) — the device opens but "
                       "carries no signal. Check that audio is routed to it.")
    if tone_during and not tone_ok:
        # Loud signal that is NOT our clean pulsed tone: almost always the
        # cable feeding back on itself ('Listen' pointed back at the cable).
        return False, (f"Signal detected (peak {peak_db:.0f} dB) but it is "
                       "garbled — usually an audio feedback loop: in Sound "
                       "settings → Recording → CABLE Output → Listen, set "
                       "'Playback through this device' to your real headphones/"
                       "speakers (NOT 'Default Playback Device'). If other "
                       "audio was playing during this test, pause it and retest.")
    if peak_db <= -30:
        return True, (f"Quiet (peak {peak_db:.0f} dB) — signal detected but low; "
                      "transcription may miss words. Raise the source volume.")
    return True, f"OK — signal detected (peak {peak_db:.0f} dB)."


def measure_loopback_level(seconds: float = 3.5) -> tuple[bool, str]:
    """Self-test for WASAPI-loopback system audio capture (Windows).

    Plays the pulsed tone through the default output and simultaneously
    records the loopback of that same device — passing proves system-audio
    capture works with zero routing configuration.
    """
    if not sys.platform.startswith("win"):
        return False, "Loopback capture is only available on Windows."
    try:
        import numpy as np
        import soundcard as sc
        spk = sc.default_speaker()
        loop = sc.get_microphone(str(spk.name), include_loopback=True)
    except Exception as exc:
        return False, f"Loopback device unavailable: {exc}"

    play_test_tone(wait=False)
    try:
        with loop.recorder(samplerate=16000, channels=1) as rec:
            data = rec.record(numframes=int(16000 * seconds)).flatten()
    except Exception as exc:
        return False, f"Loopback capture failed: {exc}"

    peak_db, tone_ok = _analyze_array(data.astype("float64"), 16000,
                                      expect_tone=True)
    if peak_db <= -50:
        return False, ("Silent — the loopback opened but the test tone never "
                       "arrived. Check the output device isn't muted.")
    if not tone_ok:
        return True, (f"Signal detected (peak {peak_db:.0f} dB) but mixed "
                      "with other audio — pause other apps and retest for a "
                      "clean check. Capture itself is working.")
    return True, (f"OK — system audio loopback works (peak {peak_db:.0f} dB). "
                  f"Capturing output of: {spk.name}.")


def _analyze_capture(wav_path: Path, *, expect_tone: bool) -> tuple[float, bool]:
    """Return (peak dBFS, tone_recognized) for a 16kHz mono capture file."""
    import wave

    import numpy as np

    with wave.open(str(wav_path)) as w:
        sr = w.getframerate()
        data = np.frombuffer(w.readframes(w.getnframes()), dtype=np.int16)
    return _analyze_array(data.astype(np.float64) / 32768.0, sr,
                          expect_tone=expect_tone)


def _analyze_array(data, sr: int, *, expect_tone: bool) -> tuple[float, bool]:
    """Core analysis: (peak dBFS, tone_recognized) for float samples in [-1,1].

    ``tone_recognized`` only matters when the test tone was playing: we check
    that the dominant frequency is near the 660 Hz tone, reasonably pure, and
    that the pulse gaps stayed quiet — a feedback loop or competing audio
    fails this even at a healthy level.
    """
    import numpy as np

    if len(data) == 0:
        return -120.0, False
    peak = float(np.abs(data).max())
    peak_db = 20 * np.log10(peak) if peak > 0 else -120.0
    if not expect_tone:
        return peak_db, True
    spec = np.abs(np.fft.rfft(data * np.hanning(len(data))))
    freqs = np.fft.rfftfreq(len(data), 1.0 / sr)
    dom = float(freqs[int(np.argmax(spec))])
    # Purity: how much energy sits in a narrow band around the dominant peak.
    i = int(np.argmax(spec))
    band = spec[max(0, i - 50):i + 50].sum() / max(spec.sum(), 1e-12)
    # Gap check: the tone is pulsed (0.6s on / 0.4s off). A feedback loop (or
    # other playing audio) fills the gaps, so some 100ms windows must be quiet.
    win = max(1, sr // 10)
    n_win = len(data) // win
    rms = np.sqrt((data[:n_win * win].reshape(n_win, win) ** 2).mean(axis=1))
    quiet_fraction = float((rms < max(rms.max(), 1e-9) * 0.05).mean())
    tone_ok = abs(dom - 660.0) < 25.0 and band > 0.25 and quiet_fraction > 0.1
    return peak_db, tone_ok
