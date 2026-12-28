"""Hardware-independent, bounded utterance detection on 30 ms PCM frames."""
from collections import deque
from dataclasses import dataclass

from core.audio import MAX_SECONDS, make_wav

FRAME_MS = 30
PRE_ROLL_FRAMES = 10       # 300 ms, including onset frames
START_FRAMES = 3           # 90 ms consecutive voiced frames
MIN_VOICED_FRAMES = 6      # 180 ms total after onset
END_FRAMES = 25            # 750 ms trailing silence
WAIT_FRAMES = 1000         # 30 seconds to start speaking
MAX_FRAMES = MAX_SECONDS * 1000 // FRAME_MS


@dataclass(frozen=True)
class CaptureResult:
    reason: str
    wav: bytes | None = None


class UtteranceDetector:
    """Consume classified frames; never keep an unbounded recording."""

    def __init__(self, rate=48000):
        if rate not in (16000, 48000):
            raise ValueError("Use 16 or 48 kHz mono PCM.")
        self.rate = rate
        self.frame_samples = rate * FRAME_MS // 1000
        self.pre_roll = deque(maxlen=PRE_ROLL_FRAMES)
        self.frames = []
        self.waited = 0
        self.onset = 0
        self.voiced = 0
        self.silence = 0
        self.active = False
        self.finished = False

    def feed(self, frame: bytes, speech: bool) -> CaptureResult | None:
        if self.finished:
            raise RuntimeError("Utterance is already finished.")
        if len(frame) != self.frame_samples * 2:
            raise ValueError("Expected exactly one 30 ms PCM frame.")
        if not self.active:
            self.waited += 1
            self.pre_roll.append(frame)
            self.onset = self.onset + 1 if speech else 0
            if self.onset >= START_FRAMES:
                self.active = True
                self.frames = list(self.pre_roll)
                self.pre_roll.clear()
                self.voiced = self.onset
            elif self.waited >= WAIT_FRAMES:
                return self._done("timeout")
            return None

        self.frames.append(frame)
        if speech:
            self.voiced += 1
            self.silence = 0
        else:
            self.silence += 1

        if self.silence >= END_FRAMES:
            if self.voiced < MIN_VOICED_FRAMES:
                # A brief false trigger is discarded, not transcribed.
                self.frames.clear()
                self.active = False
                self.onset = self.voiced = self.silence = 0
                if self.waited >= WAIT_FRAMES:
                    return self._done("timeout")
                return None
            return self._done("speech", make_wav(b"".join(self.frames), self.rate))
        if len(self.frames) >= MAX_FRAMES:
            # Do not submit a clipped utterance as a complete command.
            return self._done("too_long")
        return None

    def _done(self, reason, wav=None):
        self.finished = True
        self.frames.clear()
        self.pre_roll.clear()
        return CaptureResult(reason, wav)


def capture_utterance(read_frame, is_speech, stop, *, rate=48000, on_speech=None):
    """Read one utterance, with cooperative cancellation between frames."""
    detector = UtteranceDetector(rate)
    # Bound total capture even if short false starts keep resetting onset.
    for _ in range(WAIT_FRAMES + MAX_FRAMES):
        if stop.is_set():
            return CaptureResult("cancelled")
        frame = read_frame(detector.frame_samples)
        if stop.is_set():
            return CaptureResult("cancelled")
        was_active = detector.active
        result = detector.feed(frame, is_speech(frame, rate))
        if detector.active and not was_active and on_speech:
            on_speech()
        if result is not None:
            return result
    return CaptureResult("timeout")
