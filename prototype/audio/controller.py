"""Shared half-duplex controller and WAV v1 transport (one socket reader)."""
import asyncio
import base64
import json
import re
import threading

from core.audio import MAX_OUTPUT, validate_wav
from core.speech_stream import MAX_SEGMENTS, MAX_SEGMENT_BYTES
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


async def receive_turn(ws, emit=None, *, on_clip=None, on_abort=None):
    transcript = None
    confirmation = True
    buffer = None
    expected = 0
    wav = None
    streaming = False
    terminal = False
    sequence = 0
    total = 0
    while True:
        event = json.loads(await ws.recv())
        if not isinstance(event, dict):
            raise ValueError("Expected a gateway event.")
        kind = event.get("type")
        if kind == "state" and event.get("state") == "idle":
            if buffer is not None or (streaming and not terminal):
                raise ValueError("Incomplete audio response.")
            return transcript, wav, confirmation
        if kind == "audio.transcript":
            transcript = event["text"]
            confirmation = event.get("requires_confirmation") is not False
        elif kind == "audio.stream.start":
            if streaming or buffer is not None or wav is not None or on_clip is None or event.get("format") != "wav":
                raise ValueError("Unexpected speech stream.")
            streaming = True
        elif kind == "audio.stream.abort":
            if not streaming or terminal:
                raise ValueError("Unexpected speech stream cancellation.")
            terminal = True
            buffer = None
            if on_abort is not None:
                await on_abort()
        elif kind == "audio.stream.done":
            if not streaming or terminal or buffer is not None or type(event.get("segments")) is not int or event["segments"] != sequence:
                raise ValueError("Incomplete speech stream.")
            terminal = True
        elif kind in ("audio.start", "audio.chunk", "audio.done"):
            if terminal or (streaming and (type(event.get("segment")) is not int or event["segment"] != sequence)) or (not streaming and "segment" in event):
                raise ValueError("Unexpected audio segment sequence.")
            if kind == "audio.start":
                expected = event["bytes"]
                limit = MAX_SEGMENT_BYTES if streaming else MAX_OUTPUT
                if (buffer is not None or wav is not None or type(expected) is not int
                        or not 0 < expected <= limit or total + expected > MAX_OUTPUT
                        or (streaming and sequence >= MAX_SEGMENTS) or event.get("format") != "wav"):
                    raise ValueError("Invalid audio response size or format.")
                buffer = bytearray()
            elif kind == "audio.chunk":
                if buffer is None:
                    raise ValueError("Unexpected audio chunk.")
                buffer.extend(base64.b64decode(event["data"], validate=True))
                if len(buffer) > expected:
                    raise ValueError("Oversized audio response.")
            else:
                if buffer is None or len(buffer) != expected:
                    raise ValueError("Incomplete audio response.")
                clip = bytes(buffer)
                buffer = None
                validate_wav(clip, input_audio=False)
                total += len(clip)
                if streaming:
                    sequence += 1
                    await on_clip(clip)
                else:
                    wav = clip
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

    async def receive(self, ws, *, on_clip=None, on_abort=None):
        async def event(value):
            if value.get("type") == "state":
                self.status("Thinking")
            if self.emit is not None:
                await self.emit(value)
        return await receive_turn(ws, event, on_clip=on_clip, on_abort=on_abort)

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
        # Receiver and playback run concurrently. The wire protocol bounds
        # the complete queue to MAX_SEGMENTS and MAX_OUTPUT, so abort can be
        # read immediately even when the speaker has a backlog.
        queue = asyncio.Queue(MAX_SEGMENTS + 1)
        played = False
        aborted = False

        async def playback():
            nonlocal played
            while True:
                clip = await queue.get()
                if clip is None:
                    return
                played = True
                self.status("Speaking")
                await hardware_call(ws, self.backend.playback, clip)
                if queue.empty():
                    self.status("Thinking")

        player = asyncio.create_task(playback())

        async def enqueue(clip):
            queue.put_nowait(clip)

        async def abort():
            nonlocal aborted
            aborted = True
            player.cancel()
            await asyncio.gather(player, return_exceptions=True)
            while not queue.empty():
                queue.get_nowait()
            self.status("Thinking")

        async def receive():
            # Legacy gateways return one WAV after idle; streaming gateways
            # enqueue each completed sentence as it arrives.
            _, wav, _ = await self.receive(ws, on_clip=enqueue, on_abort=abort)
            if not aborted:
                if wav:
                    await enqueue(wav)
                queue.put_nowait(None)

        receiver = asyncio.create_task(receive())
        try:
            done, _ = await asyncio.wait((receiver, player), return_when=asyncio.FIRST_COMPLETED)
            if player in done and not aborted:
                player.result()
            await receiver
            if not aborted:
                await player
        finally:
            for task in (receiver, player):
                if not task.done():
                    task.cancel()
            await asyncio.gather(receiver, player, return_exceptions=True)
        if played:
            await asyncio.sleep(self.guard)
        self.status("Ready")

    async def wait_for_wake(self, ws):
        self.status("Wake")
        try:
            return await hardware_call(ws, self.backend.wait_for_wake)
        finally:
            self.status("Ready")

    async def wake_loop(self, ws, confirm=None, *, conversation=None,
                        notice=lambda message: None, transcript_notice=lambda text: None):
        """Re-arm only after an explicitly initiated wake session's active turn."""
        while await self.wait_for_wake(ws):
            # No passive audio or word transcript is sent to the gateway.
            notice("Wake word detected. Wait for Listening, then speak.")
            if conversation is not None:
                draft = await conversation()
            else:
                draft = await self.continuous(ws, confirm, notice=notice,
                                              transcript_notice=transcript_notice)
            if draft:
                return draft
        return None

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
