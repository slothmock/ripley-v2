import asyncio
import base64
import json
import os
import tempfile
import threading
import unittest
from pathlib import Path

from fastapi.testclient import TestClient

from audio.controller import AudioController, receive_turn
from core.audio import make_wav, MAX_TEXT
from core.history import SQLiteHistory
from core.speech_stream import SentenceBuffer, SentenceSpeech, MAX_SEGMENT_TEXT

os.environ.setdefault("RIPLEY_DEVICE_KEY", "unit-test-only")
import gateway


class SentenceTests(unittest.TestCase):
    def test_punctuation_across_tokens_and_decimal(self):
        buffer = SentenceBuffer()
        self.assertEqual(buffer.feed("Dr. "), [])
        self.assertEqual(buffer.feed("Smith measured 3."), [])
        self.assertEqual(buffer.feed("14 metres. "), ["Dr. Smith measured 3.14 metres."])
        self.assertEqual(buffer.feed('He said "Yes!" '), ['He said "Yes!"'])
        self.assertEqual(buffer.feed("Final fragment"), [])
        self.assertEqual(buffer.finish(), ["Final fragment"])

    def test_long_clause_forces_bounded_chunks(self):
        buffer = SentenceBuffer()
        text = "word " * 300
        pieces = buffer.feed(text) + buffer.finish()
        self.assertTrue(all(0 < len(part) <= MAX_SEGMENT_TEXT for part in pieces))
        self.assertEqual(" ".join(pieces), text.strip())

    def test_unbroken_text_is_bounded_and_not_dropped(self):
        buffer = SentenceBuffer()
        text = "x" * 1001
        pieces = buffer.feed(text) + buffer.finish()
        self.assertEqual("".join(pieces), text)
        self.assertTrue(all(len(part) <= MAX_SEGMENT_TEXT for part in pieces))


class Speech:
    def __init__(self, fail_on=None):
        self.spoken = []
        self.fail_on = fail_on

    def synthesize(self, text):
        self.spoken.append(text)
        if self.fail_on == len(self.spoken):
            raise RuntimeError("simulated failure")
        return make_wav(bytes([len(self.spoken), 0]) * 100, 22050)


class GatedBrain:
    def __init__(self, fail=False):
        self.release = threading.Event()
        self.fail = fail
        self.calls = 0

    async def stream(self, messages):
        self.calls += 1
        yield "First sentence. "
        # A real event dependency, not a timing-based assertion.
        if not await asyncio.to_thread(self.release.wait, 3):
            raise RuntimeError("client never received first audio")
        if self.fail:
            raise RuntimeError("model interrupted")
        yield "Second sentence. "
        yield "Final fragment"


class GatewayStreamingTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db = Path(tmp.name) / "history.sqlite3"
        self.brain = GatedBrain()
        self.speech = Speech()
        self.app = gateway.create_app("test-key", self.db, brain=self.brain,
                                      speech_backend=self.speech)
        self.client = TestClient(self.app)
        self.client.__enter__()
        self.addCleanup(self.client.__exit__, None, None, None)
        self.addCleanup(self.brain.release.set)
        self.headers = {"Authorization": "Bearer test-key", "X-Ripley-Audio": "wav-v1",
                        "X-Ripley-Audio-Stream": "sentence-v1"}

    def collect(self, ws, gate=True):
        events = []
        while True:
            event = ws.receive_json()
            events.append(event)
            if gate and event["type"] in ("audio.done", "audio.stream.abort"):
                self.brain.release.set()
            if event.get("state") == "idle":
                return events

    def run_turn(self):
        with self.client.websocket_connect("/ws", headers=self.headers) as ws:
            self.assertEqual(ws.receive_json()["state"], "idle")
            self.assertEqual(ws.receive_json()["stream"], "sentence-v1")
            ws.send_json({"type": "chat", "text": "Hi", "audio": True})
            return self.collect(ws)

    def test_first_audio_before_model_completion_with_order_and_history(self):
        events = self.run_turn()
        kinds = [e["type"] for e in events]
        self.assertLess(kinds.index("audio.done"), kinds.index("text.done"))
        self.assertEqual([e["segment"] for e in events if e["type"] == "audio.done"], [0, 1, 2])
        self.assertEqual(self.speech.spoken, ["First sentence.", "Second sentence.", "Final fragment"])
        self.assertEqual(next(e["segments"] for e in events if e["type"] == "audio.stream.done"), 3)
        self.assertEqual(SQLiteHistory(self.db).recent(10), [
            ("Hi", "First sentence. Second sentence. Final fragment")])

    def test_model_failure_aborts_audio_and_does_not_save_partial_turn(self):
        self.brain.fail = True
        events = self.run_turn()
        kinds = [e["type"] for e in events]
        self.assertIn("audio.done", kinds)
        self.assertIn("audio.stream.abort", kinds)
        self.assertNotIn("audio.stream.done", kinds)
        self.assertNotIn("text.done", kinds)
        self.assertEqual(SQLiteHistory(self.db).recent(10), [])

    def test_tts_failure_preserves_complete_text_and_aborts_audio(self):
        self.speech.fail_on = 1
        events = self.run_turn()
        kinds = [e["type"] for e in events]
        self.assertIn("audio.stream.abort", kinds)
        self.assertIn("text.done", kinds)
        self.assertEqual(self.speech.spoken, ["First sentence."])
        self.assertEqual(len(SQLiteHistory(self.db).recent(10)), 1)

    def test_legacy_clients_get_one_wav_after_text_done(self):
        self.brain.release.set()
        headers = dict(self.headers)
        del headers["X-Ripley-Audio-Stream"]
        with self.client.websocket_connect("/ws", headers=headers) as ws:
            ws.receive_json()
            self.assertNotIn("stream", ws.receive_json())
            ws.send_json({"type": "chat", "text": "Hi", "audio": True})
            events = self.collect(ws, gate=False)
        kinds = [e["type"] for e in events]
        self.assertLess(kinds.index("text.done"), kinds.index("audio.start"))
        self.assertNotIn("audio.stream.start", kinds)
        self.assertEqual(self.speech.spoken, ["First sentence. Second sentence. Final fragment"])

    def test_text_only_chat_does_not_start_stream(self):
        self.brain.release.set()
        with self.client.websocket_connect("/ws", headers=self.headers) as ws:
            ws.receive_json()
            ws.receive_json()
            ws.send_json({"type": "chat", "text": "Hi"})
            events = self.collect(ws)
        self.assertFalse(any(e["type"].startswith("audio.") for e in events))
        self.assertEqual(self.speech.spoken, [])


class FakeSocket:
    def __init__(self):
        self.inbox = asyncio.Queue()
        self.closed = asyncio.Event()
        self.messages = []

    async def recv(self):
        return json.dumps(await self.inbox.get())

    async def send(self, text):
        self.messages.append(json.loads(text))

    async def wait_closed(self):
        await self.closed.wait()

    def event(self, **value):
        self.inbox.put_nowait(value)

    def clip(self, n, wav):
        self.event(type="audio.start", segment=n, format="wav", bytes=len(wav))
        self.event(type="audio.chunk", segment=n, data=base64.b64encode(wav).decode())
        self.event(type="audio.done", segment=n)


class Playback:
    def __init__(self):
        self.started = threading.Event()
        self.release = threading.Event()
        self.stopped = threading.Event()
        self.clips = []

    def playback(self, wav, stop):
        self.clips.append(wav)
        self.started.set()
        while not self.release.wait(0.01):
            if stop.is_set():
                self.stopped.set()
                return


class ClientStreamingTests(unittest.IsolatedAsyncioTestCase):
    async def test_playback_overlaps_receiving_and_keeps_order(self):
        ws = FakeSocket()
        backend = Playback()
        states = []
        seen = []
        async def emit(event):
            seen.append(event)
        client = AudioController(backend, status=states.append, emit=emit, guard=0)
        task = asyncio.create_task(client.reply(ws, "Hi"))
        self.addAsyncCleanup(self.cleanup, task, backend)
        first = make_wav(b"\x01\x00" * 10, 22050)
        second = make_wav(b"\x02\x00" * 10, 22050)
        ws.event(type="state", state="thinking")
        ws.event(type="audio.stream.start", format="wav")
        ws.clip(0, first)
        self.assertTrue(await asyncio.to_thread(backend.started.wait, 1))
        self.assertFalse(task.done())
        ws.event(type="text.delta", text="Second sentence")
        ws.clip(1, second)
        ws.event(type="text.done")
        ws.event(type="audio.stream.done", segments=2)
        ws.event(type="state", state="idle")
        for _ in range(100):
            if any(e["type"] == "text.done" for e in seen):
                break
            await asyncio.sleep(0.005)
        self.assertTrue(any(e["type"] == "text.done" for e in seen))
        self.assertFalse(task.done())
        self.assertEqual(backend.clips, [first])
        backend.release.set()
        await asyncio.wait_for(task, 2)
        self.assertEqual(backend.clips, [first, second])
        self.assertEqual(states[-1], "Ready")

    async def test_abort_stops_current_playback_and_discards_queued_clip(self):
        ws = FakeSocket()
        backend = Playback()
        client = AudioController(backend, guard=0)
        task = asyncio.create_task(client.reply(ws, "Hi"))
        self.addAsyncCleanup(self.cleanup, task, backend)
        wav = make_wav(bytes(20), 22050)
        ws.event(type="audio.stream.start", format="wav")
        ws.clip(0, wav)
        self.assertTrue(await asyncio.to_thread(backend.started.wait, 1))
        ws.clip(1, wav)
        ws.event(type="audio.stream.abort")
        ws.event(type="state", state="idle")
        await asyncio.wait_for(task, 2)
        self.assertTrue(backend.stopped.is_set())
        self.assertEqual(len(backend.clips), 1)

    async def test_invalid_sequence_rejected(self):
        ws = FakeSocket()
        ws.event(type="audio.stream.start", format="wav")
        ws.clip(1, make_wav(bytes(20), 22050))
        async def clip(wav):
            self.fail("Invalid segment must not play.")
        with self.assertRaises(ValueError):
            await receive_turn(ws, on_clip=clip)

    async def test_incomplete_stream_rejected(self):
        ws = FakeSocket()
        ws.event(type="audio.stream.start", format="wav")
        ws.event(type="state", state="idle")
        with self.assertRaises(ValueError):
            await receive_turn(ws, on_clip=lambda wav: None)

    async def cleanup(self, task, backend):
        backend.release.set()
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)


class StreamLimitTests(unittest.IsolatedAsyncioTestCase):
    async def test_abort_sent_before_noninterruptible_synthesis_finishes(self):
        started, release, aborted = asyncio.Event(), asyncio.Event(), asyncio.Event()
        events = []
        async def send(event):
            events.append(event)
            if event["type"] == "audio.stream.abort":
                aborted.set()
        class Adapter:
            async def synthesize(self, text):
                started.set()
                try:
                    await asyncio.Event().wait()
                except asyncio.CancelledError:
                    await release.wait()
                    raise
        stream = SentenceSpeech(Adapter(), send)
        await stream.start()
        await stream.feed("First. ")
        await asyncio.wait_for(started.wait(), 1)
        finish = asyncio.create_task(stream.finish(False))
        try:
            await asyncio.wait_for(aborted.wait(), 1)
            self.assertFalse(finish.done())
        finally:
            release.set()
            await asyncio.wait_for(finish, 1)
            await stream.close()
        self.assertNotIn("audio.start", [e["type"] for e in events])


    async def test_long_text_limit_does_not_silently_truncate(self):
        events = []
        async def send(event):
            events.append(event)
        speech = Speech()
        class Adapter:
            async def synthesize(self, text):
                return speech.synthesize(text)
        stream = SentenceSpeech(Adapter(), send)
        await stream.start()
        try:
            await stream.feed("First. ")
            await stream.feed("X" * MAX_TEXT)
            await stream.finish(True)
        finally:
            await stream.close()
        self.assertEqual(speech.spoken, ["First."])
        self.assertIn("audio.error", [e["type"] for e in events])
        self.assertEqual(events[-1]["type"], "audio.stream.done")
