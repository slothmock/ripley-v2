import asyncio
import base64
import json
import threading
import time
import unittest
from types import SimpleNamespace
from unittest.mock import Mock

from websockets.asyncio.server import serve

from audio.desktop import pcm_blocks
from audio.ripley_audio import RipleyAudio
from core.audio import make_wav, validate_wav
from core.voice_activity import CaptureResult
from device_service import DeviceServer
from pi_client import GatewayConnection
from test_pi_client import RecordingScreen, wait_until


class FakeBackend:
    def __init__(self):
        self.captures = 0
        self.played = []
        self.block = False
        self.closed = threading.Event()
        self.wake_count = 0
        self.wake_trigger = threading.Event()
        self.wake_closed = threading.Event()

    def capture(self, stop, on_speech):
        self.captures += 1
        try:
            if self.block:
                while not stop.wait(0.01):
                    pass
                return CaptureResult("cancelled")
            if self.captures == 1:
                return CaptureResult("speech", make_wav(bytes(320), 16000))
            return CaptureResult("timeout")
        finally:
            self.closed.set()

    def wait_for_wake(self, stop):
        self.wake_count += 1
        self.wake_closed.clear()
        try:
            while not stop.is_set():
                if self.wake_trigger.wait(0.01):
                    self.wake_trigger.clear()
                    return not stop.is_set()
            return False
        finally:
            self.wake_closed.set()

    def playback(self, wav, stop):
        self.played.append(wav)


class AudioHardwareTests(unittest.TestCase):
    def test_resample_22050_to_usb_48000(self):
        original = (b"\x00\x00\x10\x00" * 11025)
        result = b"".join(pcm_blocks(original, 22050, 48000))
        self.assertEqual(len(result), 96000)
        self.assertEqual(result[:2], b"\x00\x00")

    def test_native_rate_keeps_samples(self):
        pcm = b"\x01\x00" * 501
        self.assertEqual(b"".join(pcm_blocks(pcm, 48000, 48000)), pcm)

    def test_endpoint_exact_and_no_fallback(self):
        sd = SimpleNamespace(query_devices=lambda: [
            {"name": "Other microphone", "max_input_channels": 1, "max_output_channels": 0},
            {"name": "Ripley USB", "max_input_channels": 1, "max_output_channels": 1}])
        backend = RipleyAudio("Ripley USB", "Ripley USB")
        self.assertEqual(backend.device(sd, input=True), 1)
        self.assertEqual(backend.device(sd, input=False), 1)
        with self.assertRaises(ValueError):
            RipleyAudio("Ripley", "Ripley USB").device(sd, input=True)
        with self.assertRaises(ValueError):
            RipleyAudio("0", "0").device(sd, input=False)


class PiAudioServiceTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.backend = FakeBackend()
        self.screen = RecordingScreen()
        self.messages = []
        self.connections = 0
        self.confirm = False
        self.streaming = False
        self.wav = make_wav(bytes(200), 22050)
        self.gateway = await serve(self.gateway_handler, "127.0.0.1", 0)
        port = self.gateway.sockets[0].getsockname()[1]
        self.connection = GatewayConnection(f"ws://127.0.0.1:{port}", "test-key",
                                            self.screen, background=True, audio=True,
                                            retry_initial=0.02, retry_max=0.05)
        self.device = DeviceServer(self.connection, self.backend)
        self.network = asyncio.create_task(self.connection.maintain())
        await wait_until(lambda: self.connection.socket is not None)

    async def asyncTearDown(self):
        await self.device.stop_voice()
        self.network.cancel()
        await asyncio.gather(self.network, return_exceptions=True)
        self.gateway.close()
        await self.gateway.wait_closed()

    async def gateway_handler(self, ws):
        self.connections += 1
        self.assertEqual(ws.request.headers["X-Ripley-Audio-Mode"], "continuous-v1")
        self.assertEqual(ws.request.headers["X-Ripley-Audio-Stream"], "sentence-v1")
        async def send(event):
            await ws.send(json.dumps(event))
        await send({"type": "state", "state": "idle", "reminders": "inbox-v1"})
        await send({"type": "audio.capabilities", "enabled": True, "continuous": True, "stream": "sentence-v1"})
        async for raw in ws:
            msg = json.loads(raw)
            self.messages.append(msg["type"])
            if msg["type"] == "audio.transcribe":
                validate_wav(base64.b64decode(msg["data"]))
                await send({"type": "audio.transcript", "text": "Research cats" if self.confirm else "Hello",
                            "requires_confirmation": self.confirm})
            elif msg["type"] in ("audio.continue", "chat"):
                await send({"type": "state", "state": "thinking"})
                await send({"type": "text.delta", "text": "Hello"})
                if self.streaming:
                    await send({"type": "audio.stream.start", "format": "wav"})
                    for i in range(2):
                        await send({"type": "audio.start", "bytes": len(self.wav), "format": "wav", "segment": i})
                        await send({"type": "audio.chunk", "data": base64.b64encode(self.wav).decode(), "segment": i})
                        await send({"type": "audio.done", "segment": i})
                    await send({"type": "text.done"})
                    await send({"type": "audio.stream.done", "segments": 2})
                else:
                    await send({"type": "text.done"})
                    await send({"type": "audio.start", "bytes": len(self.wav), "format": "wav"})
                    await send({"type": "audio.chunk", "data": base64.b64encode(self.wav).decode()})
                    await send({"type": "audio.done"})
            elif msg["type"] == "reminder.inbox":
                await send({"type": "reminder.inbox", "items": []})
            await send({"type": "state", "state": "idle"})

    async def command(self, command):
        events = []
        async def emit(event):
            events.append(event)
        async def error(message):
            events.append({"type": "error", "message": message})
        emit.error = error
        await self.device.voice_command(command, emit)
        return events

    async def test_passive_wake_keeps_gateway_available_and_rearms(self):
        await self.command("/wake")
        await wait_until(lambda: self.backend.wake_count == 1)
        self.assertFalse(self.device.user_busy)
        self.assertEqual(self.device.voice_state, "armed")
        self.assertFalse(self.messages)
        await self.device.refresh_notifications()
        self.assertEqual(self.messages, ["reminder.inbox"])
        self.backend.wake_trigger.set()
        await wait_until(lambda: self.backend.wake_count == 2)
        self.assertEqual(self.messages, ["reminder.inbox", "audio.transcribe", "audio.continue"])
        self.assertFalse(self.device.user_busy)
        await self.command("/stop-listening")
        self.assertTrue(self.backend.wake_closed.is_set())
        self.assertEqual(self.connections, 1)
        self.assertEqual(self.backend.wake_count, 2)

    async def test_wake_draft_pauses_arming_and_never_executes(self):
        self.confirm = True
        await self.command("/wake")
        await wait_until(lambda: self.backend.wake_count == 1)
        self.backend.wake_trigger.set()
        await wait_until(lambda: self.device.voice_task is None)
        self.assertEqual(self.messages, ["audio.transcribe", "audio.discard"])
        self.assertEqual(self.device.current_draft()[1], "Research cats")
        self.assertEqual(self.backend.wake_count, 1)

    async def test_passive_disconnect_closes_mic_and_does_not_rearm(self):
        await self.command("/wake")
        await wait_until(lambda: self.backend.wake_count == 1)
        await self.connection.socket.close()
        await wait_until(lambda: self.device.voice_task is None and self.connections >= 2)
        self.assertTrue(self.backend.wake_closed.is_set())
        self.assertEqual(self.backend.wake_count, 1)
        self.assertFalse(self.messages)

    async def test_opt_in_session_and_screen_playback(self):
        self.assertEqual(self.backend.captures, 0)
        self.assertTrue(self.connection.audio_supported)
        await self.command("/listen")
        await wait_until(lambda: not self.device.user_busy, timeout=3)
        self.assertEqual(self.messages, ["audio.transcribe", "audio.continue"])
        self.assertEqual(self.backend.played, [self.wav])
        self.assertIn("Listening", self.screen.states)
        self.assertIn("Speaking", self.screen.states)
        self.assertEqual(self.connections, 1)
        await self.device.refresh_notifications()
        self.assertEqual(self.messages[-1], "reminder.inbox")

    async def test_sentence_stream_on_pi_service(self):
        self.streaming = True
        await self.command("/listen")
        await wait_until(lambda: not self.device.user_busy, timeout=3)
        self.assertEqual(self.messages, ["audio.transcribe", "audio.continue"])
        self.assertEqual(self.backend.played, [self.wav, self.wav])
        self.assertEqual(self.connections, 1)
        self.assertEqual(self.device.voice_state, "idle")

    async def test_deferred_confirmation_never_auto_submitted(self):
        self.confirm = True
        await self.command("/listen")
        await wait_until(lambda: not self.device.user_busy, timeout=3)
        self.assertEqual(self.messages, ["audio.transcribe", "audio.discard"])
        events = await self.command("/voice-status")
        self.assertEqual(events[0]["draft"], "Research cats")
        await self.command("/voice-confirm Research kittens")
        await wait_until(lambda: not self.device.user_busy, timeout=3)
        self.assertEqual(self.messages[-1], "chat")
        self.assertEqual(self.backend.played, [self.wav])
        self.assertIsNone(self.device.current_draft())

    async def test_stop_closes_capture_and_reconnects_without_replay(self):
        self.backend.block = True
        await self.command("/listen")
        await wait_until(lambda: self.backend.captures == 1)
        self.assertTrue(self.device.user_busy)
        await self.device.refresh_notifications()
        self.assertFalse(self.messages)
        await self.command("/stop-listening")
        self.assertTrue(self.backend.closed.is_set())
        await wait_until(lambda: self.connection.socket is not None and self.connections >= 2, timeout=3)
        self.assertFalse(self.device.user_busy)
        self.assertEqual(self.backend.captures, 1)
        self.assertFalse(self.messages)

    async def test_pending_draft_invalidated_by_connection_loss(self):
        self.confirm = True
        await self.command("/listen")
        await wait_until(lambda: not self.device.user_busy, timeout=3)
        await self.connection.socket.close()
        await wait_until(lambda: self.connections >= 2 and self.connection.socket is not None, timeout=3)
        self.assertIsNone(self.device.current_draft())
        events = await self.command("/voice-confirm")
        self.assertEqual(events[0]["type"], "error")
        self.assertNotIn("chat", self.messages)
