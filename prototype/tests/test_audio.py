import base64
import os
import tempfile
import unittest
from pathlib import Path

from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from core.audio import MAX_INPUT, decode_input, make_wav, validate_wav
from core.history import SQLiteHistory

os.environ.setdefault("RIPLEY_DEVICE_KEY", "unit-test-only")
import gateway


class Brain:
    async def stream(self, messages):
        yield "Hello"
        yield " there"


class Speech:
    def __init__(self):
        self.text = "Remind me in 1 minute to check the door"
        self.spoken = []
        self.fail = False

    def transcribe(self, wav):
        return self.text

    def synthesize(self, text):
        self.spoken.append(text)
        if self.fail:
            raise RuntimeError("simulate failure")
        return make_wav(b"\x01\x00" * 100, 22050)


class AudioTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db = Path(tmp.name) / "history.sqlite3"
        self.backend = Speech()
        self.client = TestClient(gateway.create_app("test-key", self.db, brain=Brain(),
                                                    speech_backend=self.backend))
        self.client.__enter__()
        self.addCleanup(self.client.__exit__, None, None, None)
        self.headers = {"Authorization": "Bearer test-key", "X-Ripley-Audio": "wav-v1"}
        self.wav = make_wav(b"\x00\x00" * 100, 48000)

    def handshake(self, ws):
        self.assertEqual(ws.receive_json()["state"], "idle")
        self.assertEqual(ws.receive_json(), {"type": "audio.capabilities", "enabled": True})

    def collect(self, ws):
        events = []
        while True:
            event = ws.receive_json()
            events.append(event)
            if event.get("state") == "idle":
                return events

    def test_transcript_draft_cannot_schedule_or_persist(self):
        with self.client.websocket_connect("/ws", headers=self.headers) as ws:
            self.handshake(ws)
            ws.send_json({"type": "audio.transcribe", "data": base64.b64encode(self.wav).decode()})
            events = self.collect(ws)
            self.assertEqual(events[0]["state"], "transcribing")
            self.assertEqual(events[1], {"type": "audio.transcript", "text": self.backend.text})
            ws.send_json({"type": "reminder.list"})
            self.assertEqual(ws.receive_json()["items"], [])
            self.assertEqual(ws.receive_json()["state"], "idle")
        self.assertEqual(SQLiteHistory(self.db).recent(10), [])

    def test_confirmed_chat_streams_text_then_audio(self):
        with self.client.websocket_connect("/ws", headers=self.headers) as ws:
            self.handshake(ws)
            ws.send_json({"type": "chat", "text": "Hi", "audio": True})
            events = self.collect(ws)
        kinds = [e["type"] for e in events]
        self.assertLess(kinds.index("text.done"), kinds.index("audio.start"))
        self.assertEqual(self.backend.spoken, ["Hello there"])
        reconstructed = b"".join(base64.b64decode(e["data"]) for e in events if e["type"] == "audio.chunk")
        self.assertEqual(validate_wav(reconstructed, input_audio=False)[0], 22050)
        self.assertEqual(SQLiteHistory(self.db).recent(10), [("Hi", "Hello there")])

    def test_synthesis_failure_keeps_completed_text(self):
        self.backend.fail = True
        with self.client.websocket_connect("/ws", headers=self.headers) as ws:
            self.handshake(ws)
            ws.send_json({"type": "chat", "text": "Hi", "audio": True})
            events = self.collect(ws)
            self.assertIn("audio.error", [e["type"] for e in events])
        self.assertEqual(SQLiteHistory(self.db).recent(10), [("Hi", "Hello there")])

    def test_bad_audio_rejected_and_session_stays_open(self):
        with self.client.websocket_connect("/ws", headers=self.headers) as ws:
            self.handshake(ws)
            ws.send_json({"type": "audio.transcribe", "data": "not base64"})
            self.assertEqual(ws.receive_json()["type"], "audio.error")
            self.assertEqual(ws.receive_json()["state"], "idle")
            ws.send_json({"type": "chat", "text": "Hi"})
            self.assertNotIn("audio.start", [e["type"] for e in self.collect(ws)])

    def test_auth_and_opt_in(self):
        with self.assertRaises(WebSocketDisconnect):
            with self.client.websocket_connect("/ws", headers={"X-Ripley-Audio": "wav-v1"}):
                pass
        with self.client.websocket_connect("/ws", headers={"Authorization": "Bearer test-key"}) as ws:
            ws.receive_json()
            ws.send_json({"type": "audio.transcribe", "data": ""})
            self.assertEqual(ws.receive_json()["type"], "audio.error")
            self.assertEqual(ws.receive_json()["state"], "idle")

    def test_wav_limits(self):
        self.assertEqual(decode_input(base64.b64encode(self.wav).decode()), self.wav)
        for invalid in (b"not wav", make_wav(b"\x00\x00" * 16001 * 15, 16000),
                        make_wav(b"\x00\x00", 8000), b"x" * (MAX_INPUT + 1)):
            with self.subTest(length=len(invalid)):
                with self.assertRaises(ValueError):
                    decode_input(base64.b64encode(invalid).decode())


if __name__ == "__main__":
    unittest.main()
