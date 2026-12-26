import asyncio
import io
import json
import unittest
from contextlib import redirect_stdout
from unittest.mock import Mock, patch

from websockets.asyncio.server import serve

from face import EXPRESSIONS
from pi_client import FaceScreen, receive_turn, run


class Socket:
    def __init__(self, events):
        self.events = iter(events)

    async def recv(self):
        return json.dumps(next(self.events))


class RecordingScreen:
    def __init__(self):
        self.states = []

    def set_status(self, state):
        self.states.append(state)


class ClientTests(unittest.IsolatedAsyncioTestCase):
    async def test_streaming_and_idle(self):
        socket = Socket([
            {"type": "state", "state": "thinking"},
            {"type": "text.delta", "text": "Hello"},
            {"type": "text.delta", "text": " there"},
            {"type": "text.done"},
            {"type": "state", "state": "idle"},
        ])
        screen = RecordingScreen()
        with redirect_stdout(io.StringIO()) as output:
            await receive_turn(socket, screen)
        self.assertEqual(screen.states, ["Thinking", "Replying", "Ready"])
        self.assertEqual(output.getvalue(), "Ripley: Hello there\n")

    async def test_inference_failure_preserves_error_on_idle(self):
        socket = Socket([
            {"type": "state", "state": "thinking"},
            {"type": "text.delta", "text": "Partial"},
            {"type": "error", "message": "Inference failed"},
            {"type": "state", "state": "idle"},
        ])
        screen = RecordingScreen()
        with redirect_stdout(io.StringIO()) as output:
            await receive_turn(socket, screen)
        self.assertEqual(screen.states, ["Thinking", "Replying", "Error", "Error"])
        self.assertIn("[Error] Inference failed", output.getvalue())

    async def test_validation_failure_and_reset(self):
        screen = RecordingScreen()
        with redirect_stdout(io.StringIO()):
            await receive_turn(Socket([{"type": "error", "message": "Invalid"}]), screen)
        await receive_turn(Socket([{"type": "state", "state": "idle"}]), screen)
        self.assertEqual(screen.states, ["Error", "Ready"])

    async def test_live_websocket_session(self):
        messages = []
        auth = []

        async def handler(socket):
            auth.append(socket.request.headers["Authorization"])
            await socket.send(json.dumps({"type": "state", "state": "idle"}))
            async for raw in socket:
                message = json.loads(raw)
                messages.append(message)
                if message["type"] == "chat":
                    for event in (
                        {"type": "state", "state": "thinking"},
                        {"type": "text.delta", "text": "Hello"},
                        {"type": "text.done"},
                    ):
                        await socket.send(json.dumps(event))
                await socket.send(json.dumps({"type": "state", "state": "idle"}))

        screen = RecordingScreen()
        async with serve(handler, "127.0.0.1", 0) as server:
            port = server.sockets[0].getsockname()[1]
            with patch("builtins.input", side_effect=["Hi", "/reset", "/exit"]):
                with redirect_stdout(io.StringIO()):
                    await asyncio.wait_for(run(f"ws://127.0.0.1:{port}", "test-key", screen), 5)
        self.assertEqual(auth, ["Bearer test-key"])
        self.assertEqual(messages, [{"type": "chat", "text": "Hi"}, {"type": "reset"}])
        self.assertEqual(screen.states, ["Connecting", "Ready", "Thinking",
                                        "Replying", "Ready", "Ready"])

    async def test_animation_runs_without_gateway_events(self):
        display = Mock()
        screen = FaceScreen(display, fps=30)
        task = asyncio.create_task(screen.animate())
        try:
            await asyncio.sleep(0.15)
            self.assertGreaterEqual(display.image.call_count, 2)
        finally:
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task


class StatusTests(unittest.TestCase):
    def test_four_expressions_and_status_mapping(self):
        screen = FaceScreen(Mock())
        self.assertEqual(set(EXPRESSIONS), {"neutral", "thinking", "replying", "error"})
        for state, expression in (
            ("Connecting", "thinking"), ("Ready", "neutral"),
            ("Thinking", "thinking"), ("Replying", "replying"),
            ("Error", "error"), ("Offline", "error"),
        ):
            screen.set_status(state)
            self.assertEqual(screen.face.expression, expression)

    def test_reply_hold_and_interruption(self):
        now = [0.0]
        screen = FaceScreen(Mock(), clock=lambda: now[0])
        screen.set_status("Replying")
        screen.set_status("Ready")
        self.assertEqual(screen.face.expression, "replying")
        now[0] = 0.7
        screen.frame()
        self.assertEqual(screen.face.expression, "neutral")
        screen.set_status("Replying")
        screen.set_status("Ready")
        screen.set_status("Error")
        now[0] = 2
        screen.frame()
        self.assertEqual(screen.face.expression, "error")
