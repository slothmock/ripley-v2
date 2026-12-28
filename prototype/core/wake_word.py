"""Offline name detector. Only a boolean activation leaves the detector."""
import json
import math
from array import array
from pathlib import Path
import sys

WAKE_WORD = "ripley"
WAKE_RATE = 16000
DEFAULT_CONFIDENCE = 0.85


def downsample_48k(pcm):
    """48 kHz signed mono PCM -> 16 kHz, with a three-sample box filter."""
    if len(pcm) % 6:
        raise ValueError("Wake audio must contain complete groups of three PCM samples.")
    samples = array("h")
    samples.frombytes(pcm)
    if sys.byteorder != "little":
        samples.byteswap()
    out = array("h", ((samples[i] + samples[i + 1] + samples[i + 2]) // 3
                      for i in range(0, len(samples), 3)))
    if sys.byteorder != "little":
        out.byteswap()
    return out.tobytes()


def accepted_result(raw, threshold=DEFAULT_CONFIDENCE):
    """Require a single finalized word with confidence; never match partials."""
    try:
        result = json.loads(raw)
        words = result["result"]
        if result["text"].strip().casefold() != WAKE_WORD or len(words) != 1:
            return False
        word = words[0]
        confidence = word["conf"]
        return (word["word"].casefold() == WAKE_WORD
                and type(confidence) in (int, float)
                and math.isfinite(confidence)
                and threshold <= confidence <= 1)
    except (ValueError, TypeError, KeyError, AttributeError, IndexError, OverflowError):
        return False


class LocalWakeDetector:
    """A Vosk constrained recognizer, not a trained Ripley-specific KWS model."""
    def __init__(self, model_dir, threshold=DEFAULT_CONFIDENCE):
        path = Path(model_dir).expanduser()
        if not path.is_dir():
            raise ValueError("RIPLEY_WAKE_MODEL must point to an extracted local Vosk model.")
        if not 0 <= threshold <= 1 or not math.isfinite(threshold):
            raise ValueError("Wake confidence must be between zero and one.")
        try:
            import vosk
        except ImportError as exc:
            raise ValueError("Install requirements-wake.txt.") from exc
        # Explicit model_path prevents Vosk's automatic model downloads.
        vosk.SetLogLevel(-1)
        self.model = vosk.Model(model_path=str(path.resolve()))
        # Vosk silently skips unknown grammar words. Fail closed instead.
        if not hasattr(self.model, "vosk_model_find_word") or self.model.vosk_model_find_word(WAKE_WORD) < 0:
            raise ValueError("This local Vosk model cannot verify the word 'ripley'; use a model containing it.")
        if self.model.vosk_model_find_word("[unk]") < 0:
            raise ValueError("This local Vosk model lacks the unknown-word alternative; wake detection disabled.")
        self.recognizer_class = vosk.KaldiRecognizer
        self.threshold = threshold

    def new_session(self):
        # Unknown speech must have an alternative to the wake phrase.
        recognizer = self.recognizer_class(self.model, WAKE_RATE,
                                          json.dumps([WAKE_WORD, "[unk]"]))
        recognizer.SetWords(True)
        return recognizer

    def wait(self, read_frame, stop):
        """Discard every passive block, including the activation utterance."""
        recognizer = self.new_session()
        while not stop.is_set():
            pcm = read_frame(4320)  # 90 ms at the existing 48 kHz input rate.
            if stop.is_set():
                return False
            if len(pcm) != 8640:
                raise ValueError("Incomplete wake microphone block.")
            if recognizer.AcceptWaveform(downsample_48k(pcm)):
                if accepted_result(recognizer.Result(), self.threshold):
                    return True
        return False

if __name__ == "__main__":
    import os
    path = os.getenv("RIPLEY_WAKE_MODEL", "").strip()
    if not path:
        raise SystemExit("Set RIPLEY_WAKE_MODEL to an extracted local Vosk model.")
    try:
        LocalWakeDetector(path, float(os.getenv("RIPLEY_WAKE_CONFIDENCE", "0.85"))).new_session()
    except Exception as exc:
        raise SystemExit(f"Wake model check failed: {exc}") from None
    print("Local model loaded and Ripley vocabulary verified (microphone not opened).")
