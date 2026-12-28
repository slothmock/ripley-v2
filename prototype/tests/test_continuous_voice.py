import asyncio
import base64
import os
import tempfile
import unittest
import sys
import time
import threading
from types import SimpleNamespace
from pathlib import Path
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient
from core.audio import make_wav
from core.history import SQLiteHistory
from core.voice_activity import CaptureResult

os.environ.setdefault("RIPLEY_DEVICE_KEY", "unit-test-only")
import gateway
from audio.controller import AudioController
from audio.desktop import DesktopAudio


class Brain:
    async def stream(self, messages):
        yield "Hello."
        # Even if an unconfirmed utterance prompts this, no proposal is made.
        yield '[[MEMORY_PROPOSAL]]{"key":"example"}'


class Speech:
    text = "How are you?"

    def transcribe(self, wav):
        return self.text

    def synthesize(self, text):
        return make_wav(b"\x01\x00" * 100, 22050)


class ContinuousGatewayTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db = Path(tmp.name) / "history.sqlite3"
        self.backend = Speech()
        self.client = TestClient(gateway.create_app("test-key", self.db, brain=Brain(),
                                                    speech_backend=self.backend))
        self.client.__enter__()
        self.addCleanup(self.client.__exit__, None, None, None)
        self.headers = {"Authorization": "Bearer test-key", "X-Ripley-Audio": "wav-v1",
                        "X-Ripley-Audio-Mode": "continuous-v1"}

    def connect(self):
        return self.client.websocket_connect("/ws", headers=self.headers)

    def handshake(self, ws):
        self.assertEqual(ws.receive_json()["state"], "idle")
        self.assertTrue(ws.receive_json()["continuous"])

    def collect(self, ws):
        events = []
        while True:
            e = ws.receive_json()
            events.append(e)
            if e.get("state") == "idle":
                return events

    def draft(self, ws, text):
        self.backend.text = text
        data = base64.b64encode(make_wav(b"\x00\x00" * 100, 48000)).decode()
        ws.send_json({"type": "audio.transcribe", "data": data})
        events = self.collect(ws)
        return next(e for e in events if e["type"] == "audio.transcript")

    def auto(self, ws):
        ws.send_json({"type": "audio.continue"})
        return self.collect(ws)

    def test_automatic_chat_uses_server_draft_once_and_no_proposals(self):
        with self.connect() as ws:
            self.handshake(ws)
            self.assertFalse(self.draft(ws, "How are you?")["requires_confirmation"])
            ws.send_json({"type": "audio.continue", "text": "Research secret data"})
            result = self.collect(ws)
            self.assertIn("audio.done", [e["type"] for e in result])
            # Replay without a new transcription is denied.
            self.assertEqual(self.auto(ws)[0]["type"], "audio.error")
            ws.send_json({"type": "memory.proposals"})
            self.assertEqual(ws.receive_json()["items"], [])
            self.assertEqual(ws.receive_json()["state"], "idle")
        self.assertEqual(SQLiteHistory(self.db).recent(10), [("How are you?", "Hello.")])

    def test_action_requires_confirmation_on_server(self):
        with self.connect() as ws:
            self.handshake(ws)
            self.assertTrue(self.draft(ws, "Remind me in 1 minute to check the door")["requires_confirmation"])
            self.assertEqual(self.auto(ws)[0]["type"], "audio.error")
            ws.send_json({"type": "reminder.list"})
            self.assertEqual(ws.receive_json()["items"], [])
            self.assertEqual(ws.receive_json()["state"], "idle")
        self.assertEqual(SQLiteHistory(self.db).recent(10), [])

    def test_explicit_confirmation_uses_existing_reminder_path(self):
        with self.connect() as ws:
            self.handshake(ws)
            text = "Remind me in 1 minute to check the door"
            self.assertTrue(self.draft(ws, text)["requires_confirmation"])
            ws.send_json({"type": "chat", "text": text, "audio": True})
            self.collect(ws)
            ws.send_json({"type": "reminder.list"})
            self.assertEqual(len(ws.receive_json()["items"]), 1)
            self.assertEqual(ws.receive_json()["state"], "idle")

    def test_discard_and_other_messages_invalidate_draft(self):
        with self.connect() as ws:
            self.handshake(ws)
            self.draft(ws, "Hello")
            ws.send_json({"type": "audio.discard"})
            self.assertEqual(ws.receive_json()["state"], "idle")
            self.assertEqual(self.auto(ws)[0]["type"], "audio.error")
            self.draft(ws, "Hello")
            ws.send_json({"type": "reminder.list"})
            self.collect(ws)
            self.assertEqual(self.auto(ws)[0]["type"], "audio.error")

    def test_reconnect_never_replays_draft(self):
        with self.connect() as ws:
            self.handshake(ws)
            self.draft(ws, "Hello")
        with self.connect() as ws:
            self.handshake(ws)
            self.assertEqual(self.auto(ws)[0]["type"], "audio.error")

    def test_no_automatic_turn_from_legacy_client(self):
        headers = dict(self.headers)
        del headers["X-Ripley-Audio-Mode"]
        with self.client.websocket_connect("/ws", headers=headers) as ws:
            self.assertEqual(ws.receive_json()["state"], "idle")
            self.assertNotIn("continuous", ws.receive_json())
            self.assertNotIn("requires_confirmation", self.draft(ws, "Hi"))
            self.assertEqual(self.auto(ws)[0]["type"], "audio.error")


class ClientLoopTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.controller = AudioController(DesktopAudio(), guard=0)

    async def test_turns_are_sequential_until_timeout(self):
        events = []
        clip = CaptureResult("speech", b"wav")
        captures = iter([clip, clip, CaptureResult("timeout")])
        async def listen(ws):
            events.append("listen")
            return next(captures)
        async def transcribe(ws, wav):
            events.append("transcribe")
            return "Hello", False
        async def reply(ws, prompt=None):
            events.append("reply")
            await asyncio.sleep(0)
            events.append("playback_done")
        with patch.object(self.controller, "listen_once", listen), \
             patch.object(self.controller, "transcribe", transcribe), \
             patch.object(self.controller, "reply", reply):
            await self.controller.continuous(object())
        self.assertEqual(events, ["listen", "transcribe", "reply", "playback_done",
                                  "listen", "transcribe", "reply", "playback_done", "listen"])

    async def test_disconnect_waits_for_microphone_close(self):
        opened, closed = threading.Event(), threading.Event()

        class Stream:
            def __init__(self, **kwargs):
                pass
            def __enter__(self):
                opened.set()
                return self
            def __exit__(self, *args):
                closed.set()
            def read(self, samples):
                time.sleep(0.01)
                return bytes(samples * 2), False

        class Socket:
            async def wait_closed(self):
                await asyncio.to_thread(opened.wait, 1)

        modules = {"sounddevice": SimpleNamespace(RawInputStream=Stream),
                   "webrtcvad": SimpleNamespace(Vad=lambda mode:
                                                SimpleNamespace(is_speech=lambda *args: False))}
        with patch.dict(sys.modules, modules):
            with self.assertRaises(ConnectionError):
                await self.controller.listen_once(Socket())
        self.assertTrue(closed.is_set())

    async def test_stop_phrase_discards_without_reply(self):
        ws = AsyncMock()
        reply = AsyncMock()
        with patch.object(self.controller, "listen_once", AsyncMock(return_value=CaptureResult("speech", b"wav"))), \
             patch.object(self.controller, "transcribe", AsyncMock(return_value=("Ripley, stop listening.", False))), \
             patch.object(self.controller, "receive", AsyncMock(return_value=(None, None, True))), \
             patch.object(self.controller, "reply", reply):
            await self.controller.continuous(ws)
        reply.assert_not_awaited()
        ws.send.assert_awaited_once()

    async def test_action_is_confirmed_before_reply(self):
        ws = AsyncMock()
        reply = AsyncMock()
        captures = [CaptureResult("speech", b"wav"), CaptureResult("timeout")]
        confirm = AsyncMock(return_value="Research kittens")
        with patch.object(self.controller, "listen_once", AsyncMock(side_effect=captures)), \
             patch.object(self.controller, "transcribe", AsyncMock(return_value=("Research cats", True))), \
             patch.object(self.controller, "reply", reply):
            await self.controller.continuous(ws, confirm)
        confirm.assert_awaited_once_with("Research cats")
        reply.assert_awaited_once_with(ws, "Research kittens")
