"""Mute/unmute a microphone at the Windows device level (via pycaw).

Used for mid-recording mute: ffmpeg's inputs are fixed once started, so the
only way to truly silence the mic in the recording is to mute the device
itself. Note this mutes it system-wide — other apps (Zoom) go quiet too.
"""
from __future__ import annotations

import warnings


def set_mic_mute(device_name: str, mute: bool) -> tuple[bool, str]:
    """Mute/unmute the capture device whose name matches ``device_name``."""
    if not device_name.strip():
        return False, "No microphone configured."
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            from ctypes import POINTER, cast

            from comtypes import CLSCTX_ALL
            from pycaw.pycaw import AudioUtilities, IAudioEndpointVolume

            for dev in AudioUtilities.GetAllDevices():
                if (dev.state.name == "Active" and dev.FriendlyName
                        and device_name.lower() in dev.FriendlyName.lower()):
                    iface = dev._dev.Activate(
                        IAudioEndpointVolume._iid_, CLSCTX_ALL, None)
                    vol = cast(iface, POINTER(IAudioEndpointVolume))
                    vol.SetMute(1 if mute else 0, None)
                    return True, dev.FriendlyName
        return False, f"Device not found: {device_name}"
    except Exception as exc:
        return False, str(exc)
