"""Shared half-duplex controller and WAV v1 transport (one socket reader)."""
import asyncio
import base64
import json
import re
import threading

from core.audio import MAX_OUTPUT
from audio.backend import AudioBackend

PLAYBACK_GUARD_SECONDS = 0.35


async def hardware_call(ws, fn, *args):
    """Wait for device closure even when the socket drops or the task is cancelled."""
    stop = threading.Event()
    task = asyncio.create_task(asyncio.to_thread(fn, *args, stop))
    closed = asyncio.create_task(ws.wait_closed())
    try:
        done, _ = await asyncio.wait((task, closed), return_when=asyncio.FIRST_COMPLETED)
        if closed in done:
            raise ConnectionError("Gateway disconnected; audio interrupted and not replayed.")
        return task.result()
    finally:
        stop.set()
        closed.cancel()
        await asyncio.gather(closed, return_exceptions=True)
        await asyncio.gather(asyncio.shield(task), return_exceptions=True)


async def receive_turn(ws, emit=None):
    transcript = None
    confirmation = True
    buffer = None
    expected = 0
    wav = None
    while True:
        event = json.loads(await ws.recv())
        if not isinstance(event, dict):
            raise ValueError("Expected a gateway event.")
        kind = event.get("type")
        if kind == "state" and event.get("state") == "idle":
            if buffer is not None:
                raise ValueError("Incomplete audio response.")
            return transcript, wav, confirmation
        if kind == "audio.transcript":
            transcript = event["text"]
            confirmation = event.get("requires_confirmation") is not False
        elif kind == "audio.start":
            expected = event["bytes"]
            if buffer is not None or wav is not None or type(expected) is not int or not 0 < expected <= MAX_OUTPUT or event.get("format") != "wav":
                raise ValueError("Invalid audio response size or format.")
            buffer = bytearray()
        elif kind == "audio.chunk":
            if buffer is None:
                raise ValueError("Unexpected audio chunk.")
            buffer.extend(base64.b64decode(event["data"], validate=True))
            if len(buffer) > expected:
                raise ValueError("Oversized audio response.")
        elif kind == "audio.done":
            if buffer is None or len(buffer) != expected:
                raise ValueError("Incomplete audio response.")
            wav = bytes(buffer)
            buffer = None
        elif emit is not None:
            # Audio data and draft transcripts never go to the event/log sink.
            await emit(event)


def stop_phrase(text):
    return re.fullmatch(r"(?:ripley[ ,]+)?stop listening[.!?]*", text.strip(), re.I) is not None


class AudioController:
    def __init__(self, backend: AudioBackend, *, status=lambda state: None, emit=None, guard=PLAYBACK_GUARD_SECONDS):
        self.backend = backend
        self.status = status
        self.emit = emit
        self.guard = guard

    async def listen_once(self, ws):
        self.status("Listening")
        try:
            return await hardware_call(ws, lambda stop: self.backend.capture(stop, None))
        finally:
            self.status("Thinking")

    async def record(self, ws, seconds):
        self.status("Listening")
        try:
            return await hardware_call(ws, self.backend.record, seconds)
        finally:
            self.status("Thinking")

    async def receive(self, ws):
        async def event(value):
            if value.get("type") == "state":
                self.status("Thinking")
            if self.emit is not None:
                await self.emit(value)
        return await receive_turn(ws, event)

    async def transcribe(self, ws, wav):
        self.status("Thinking")
        await ws.send(json.dumps({"type": "audio.transcribe", "data": base64.b64encode(wav).decode("ascii")}))
        draft, _, confirmation = await self.receive(ws)
        return draft, confirmation

    async def discard(self, ws):
        await ws.send(json.dumps({"type": "audio.discard"}))
        await self.receive(ws)

    async def reply(self, ws, prompt=None):
        self.status("Thinking")
        if prompt is None:
            message = {"type": "audio.continue"}
        else:
            if not prompt.strip() or len(prompt) > 2000:
                raise ValueError("Use 1–2000 characters.")
            message = {"type": "chat", "text": prompt, "audio": True}
        await ws.send(json.dumps(message))
        _, wav, _ = await self.receive(ws)
        if wav:
            self.status("Speaking")
            await hardware_call(ws, self.backend.playback, wav)
            await asyncio.sleep(self.guard)
        self.status("Ready")

    async def continuous(self, ws, confirm=None, *, notice=lambda message: None, transcript_notice=lambda text: None):
        """If confirm is absent, discard server draft and return it for local review."""
        while True:
            result = await self.listen_once(ws)
            if result.reason == "too_long":
                notice("Recording exceeded 15 seconds; discarded.")
                continue
            if result.reason != "speech":
                self.status("Ready")
                return None
            draft, confirmation = await self.transcribe(ws, result.wav)
            del result
            if not draft:
                notice("No speech recognised.")
                continue
            if stop_phrase(draft):
                await self.discard(ws)
                self.status("Ready")
                return None
            if confirmation:
                self.status("Confirming")
                if confirm is None:
                    await self.discard(ws)
                    self.status("Confirming")
                    return draft
                prompt = await confirm(draft)
                if prompt is None:
                    await self.discard(ws)
                    continue
                await self.reply(ws, prompt)
            else:
                transcript_notice(draft)
                await self.reply(ws)
