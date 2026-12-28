"""PortAudio backend shared by the desktop and USB-audio endpoint."""
from array import array
import os
import sys

from core.audio import make_wav, validate_wav, MAX_SECONDS
from core.voice_activity import capture_utterance

RATE = 48000


def pcm_blocks(pcm, source_rate, target_rate):
    """Yield <=20 ms PCM blocks, resampling mono PCM with linear interpolation."""
    if source_rate == target_rate:
        size = max(1, target_rate // 50) * 2
        for offset in range(0, len(pcm), size):
            yield pcm[offset:offset + size]
        return
    samples = array("h")
    samples.frombytes(pcm)
    if sys.byteorder != "little":
        samples.byteswap()
    count = (len(samples) * target_rate + source_rate - 1) // source_rate
    block = max(1, target_rate // 50)
    for start in range(0, count, block):
        out = array("h")
        for i in range(start, min(start + block, count)):
            idx, fraction = divmod(i * source_rate, target_rate)
            a = samples[idx]
            b = samples[min(idx + 1, len(samples) - 1)]
            out.append((a * (target_rate - fraction) + b * fraction) // target_rate)
        if sys.byteorder != "little":
            out.byteswap()
        yield out.tobytes()


class DesktopAudio:
    def __init__(self, input_device=None, output_device=None, output_rate=None):
        self.input_device = input_device
        self.output_device = output_device
        self.output_rate = output_rate
        self._wake_detector = None

    def device(self, sd, *, input):
        return self.input_device if input else self.output_device

    def input_stream(self, sd):
        return sd.RawInputStream(samplerate=RATE, channels=1, dtype="int16",
                                 blocksize=RATE * 30 // 1000, device=self.device(sd, input=True))

    @staticmethod
    def read(stream, samples):
        data, overflow = stream.read(samples)
        if overflow:
            raise ValueError("Microphone overflow; recording discarded.")
        return bytes(data)

    def capture(self, stop, on_speech):
        import sounddevice as sd
        try:
            import webrtcvad
        except ImportError as exc:
            raise ValueError("Install requirements-audio-client.txt.") from exc
        vad = webrtcvad.Vad(2)
        with self.input_stream(sd) as stream:
            return capture_utterance(lambda n: self.read(stream, n), vad.is_speech,
                                     stop, rate=RATE, on_speech=on_speech)

    def wait_for_wake(self, stop):
        import sounddevice as sd
        from core.wake_word import LocalWakeDetector
        if self._wake_detector is None:
            path = os.getenv("RIPLEY_WAKE_MODEL", "").strip()
            if not path:
                raise ValueError("Set RIPLEY_WAKE_MODEL to a local Vosk model directory.")
            threshold = float(os.getenv("RIPLEY_WAKE_CONFIDENCE", "0.85"))
            self._wake_detector = LocalWakeDetector(path, threshold)
        if stop.is_set():
            return False
        with self.input_stream(sd) as stream:
            return self._wake_detector.wait(lambda n: self.read(stream, n), stop)

    def record(self, seconds, stop):
        import sounddevice as sd
        if not 1 <= seconds <= MAX_SECONDS:
            raise ValueError("Recording duration must be 1–15 seconds.")
        data = bytearray()
        with self.input_stream(sd) as stream:
            remaining = seconds * RATE
            while remaining and not stop.is_set():
                n = min(remaining, RATE * 30 // 1000)
                data.extend(self.read(stream, n))
                remaining -= n
        return None if stop.is_set() else make_wav(bytes(data), RATE)

    def playback(self, wav, stop):
        import sounddevice as sd
        rate, pcm = validate_wav(wav, input_audio=False)
        target = self.output_rate or rate
        with sd.RawOutputStream(samplerate=target, channels=1, dtype="int16",
                                blocksize=target // 50, device=self.device(sd, input=False)) as stream:
            for block in pcm_blocks(pcm, rate, target):
                if stop.is_set():
                    stream.abort()
                    return
                stream.write(block)
            if stop.is_set():
                stream.abort()
