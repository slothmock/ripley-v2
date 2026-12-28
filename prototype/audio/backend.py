"""Audio hardware contract; operations are blocking and cooperatively cancellable."""
from typing import Protocol
from threading import Event

from core.voice_activity import CaptureResult


class AudioBackend(Protocol):
    def capture(self, stop: Event, on_speech) -> CaptureResult: ...
    def record(self, seconds: int, stop: Event) -> bytes | None: ...
    def playback(self, wav: bytes, stop: Event) -> None: ...
