"""Explicit, fixed-rate USB Audio Class endpoint; never fall back to another mic."""
import os

from audio.desktop import DesktopAudio, RATE


class RipleyAudio(DesktopAudio):
    def __init__(self, input_device, output_device):
        if not input_device or not output_device:
            raise ValueError("Set RIPLEY_AUDIO_INPUT and RIPLEY_AUDIO_OUTPUT to exact USB device names or indices.")
        super().__init__(input_device, output_device, RATE)

    @classmethod
    def from_environment(cls):
        return cls(os.getenv("RIPLEY_AUDIO_INPUT", "").strip(),
                   os.getenv("RIPLEY_AUDIO_OUTPUT", "").strip())

    def device(self, sd, *, input):
        selector = self.input_device if input else self.output_device
        devices = sd.query_devices()
        channels = "max_input_channels" if input else "max_output_channels"
        if selector.isdecimal():
            idx = int(selector)
            matches = [idx] if idx < len(devices) and devices[idx][channels] > 0 else []
        else:
            matches = [i for i, dev in enumerate(devices)
                       if dev["name"] == selector and dev[channels] > 0]
        if len(matches) != 1:
            raise ValueError("Configured RipleyAudio USB endpoint missing or ambiguous; no fallback.")
        return matches[0]
