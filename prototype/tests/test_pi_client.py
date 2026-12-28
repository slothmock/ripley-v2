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


async def wait_until(predicate, timeout=3):
    async def poll():
        while not predicate():
            await asyncio.sleep(0.01)
    await asyncio.wait_for(poll(), timeout)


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

    async def test_memory_receipt_is_console_only(self):
        socket = Socket([
            {"type": "memory.result", "action": "remember",
             "item": {"key": "name", "value": "Jordan"}},
            {"type": "state", "state": "idle"},
        ])
        screen = RecordingScreen()
        with redirect_stdout(io.StringIO()) as output:
            await receive_turn(socket, screen)
        self.assertIn("Saved approved memory: name = Jordan", output.getvalue())
        self.assertEqual(screen.states, ["Ready"])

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

    async def test_reset_animation_only_on_ack(self):
        screen = RecordingScreen()
        with redirect_stdout(io.StringIO()):
            await receive_turn(Socket([{"type": "state", "state": "idle", "history_reset": True}]), screen)
            await receive_turn(Socket([{"type": "error", "message": "Reset failed"}]), screen)
        self.assertEqual(screen.states, ["Reset", "Error"])

    async def test_exit_sends_final_black_frame(self):
        now = [0.0]
        display = Mock()
        screen = FaceScreen(display, clock=lambda: now[0])

        async def advance(seconds):
            now[0] += seconds

        with patch("pi_client.asyncio.sleep", side_effect=advance):
            await screen.finish_exit()
        frame = display.image.call_args.args[0]
        self.assertEqual(frame.getcolors(), [(128 * 160, (0, 0, 0))])

    async def test_research_answer_appears_before_excerpts(self):
        screen = RecordingScreen()
        socket = Socket([
            {"type": "state", "state": "thinking"},
            {"type": "research.result", "query": "Question", "answer": "My answer [S1]",
             "sources": [{"id": "S1", "title": "Title", "url": "https://example.com",
                          "excerpt": "Evidence text"}], "draft": None},
            {"type": "state", "state": "idle"},
        ])
        with redirect_stdout(io.StringIO()) as output:
            await receive_turn(socket, screen)
        text = output.getvalue()
        self.assertLess(text.index("Ripley: My answer"), text.index("Evidence text"))
        self.assertEqual(screen.states, ["Thinking", "Replying", "Ready"])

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
        prompts = asyncio.Queue()
        async with serve(handler, "127.0.0.1", 0) as server:
            port = server.sockets[0].getsockname()[1]
            with redirect_stdout(io.StringIO()):
                task = asyncio.create_task(run(
                    f"ws://127.0.0.1:{port}", "test-key", screen,
                    prompt_reader=prompts.get,
                ))
                try:
                    await wait_until(lambda: "Ready" in screen.states)
                    for prompt in ("Hi", "/reset", "/exit"):
                        prompts.put_nowait(prompt)
                    await asyncio.wait_for(task, 5)
                finally:
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
        self.assertEqual(auth, ["Bearer test-key"])
        self.assertEqual(messages, [{"type": "chat", "text": "Hi"}, {"type": "reset"}])
        self.assertEqual(screen.states[:6], ["Connecting", "Ready", "Thinking",
                                            "Replying", "Ready", "Ready"])

    async def test_reconnect_idle_and_interrupt_without_replay(self):
        messages = []
        prompts = asyncio.Queue()
        screen = RecordingScreen()

        async def handler(socket):
            await socket.send(json.dumps({"type": "state", "state": "idle", "history": "persistent"}))
            async for raw in socket:
                message = json.loads(raw)
                messages.append(message["text"])
                await socket.send(json.dumps({"type": "state", "state": "thinking"}))
                if message["text"] == "interrupt me":
                    await socket.send(json.dumps({"type": "text.delta", "text": "Partial"}))
                    await socket.close()
                    return
                await socket.send(json.dumps({"type": "text.delta", "text": "Done"}))
                await socket.send(json.dumps({"type": "text.done"}))
                await socket.send(json.dumps({"type": "state", "state": "idle"}))

        server = await serve(handler, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        task = None
        with redirect_stdout(io.StringIO()) as output:
            try:
                task = asyncio.create_task(run(
                    f"ws://127.0.0.1:{port}", "test-key", screen,
                    prompt_reader=prompts.get, retry_initial=0.02, retry_max=0.08,
                ))
                await wait_until(lambda: screen.states.count("Ready") == 1)
                # Power off the gateway while stdin is still waiting for input.
                server.close()
                await server.wait_closed()
                await wait_until(lambda: screen.states[-1] == "Offline")
                prompts.put_nowait("offline message")
                await wait_until(lambda: "message not sent" in output.getvalue())
                await wait_until(lambda: "Mainframe unavailable" in output.getvalue())
                # Restart the server on its original address.
                server = await serve(handler, "127.0.0.1", port)
                await wait_until(lambda: screen.states.count("Ready") == 2)
                prompts.put_nowait("interrupt me")
                await wait_until(lambda: "Not resent" in output.getvalue())
                await wait_until(lambda: screen.states.count("Ready") == 3)
                prompts.put_nowait("after reconnect")
                await wait_until(lambda: screen.states.count("Ready") == 4)
                prompts.put_nowait("/exit")
                await asyncio.wait_for(task, 3)
            finally:
                if task:
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
                server.close()
                await server.wait_closed()
        self.assertEqual(messages, ["interrupt me", "after reconnect"])
        self.assertIn("Persistent history enabled", output.getvalue())
        self.assertNotIn("Starting a new conversation", output.getvalue())

    async def test_exit_during_initial_outage(self):
        # Bind then close to get a currently unused local port.
        server = await serve(lambda socket: socket.wait_closed(), "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        server.close()
        await server.wait_closed()
        screen = RecordingScreen()
        prompts = asyncio.Queue()
        with redirect_stdout(io.StringIO()):
            task = asyncio.create_task(run(
                f"ws://127.0.0.1:{port}", "test-key", screen,
                prompt_reader=prompts.get, retry_initial=10,
            ))
            try:
                await wait_until(lambda: "Offline" in screen.states)
                prompts.put_nowait("/exit")
                await asyncio.wait_for(task, 1)
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)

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

    def test_reset_effect_interrupts_on_new_state(self):
        screen = FaceScreen(Mock())
        screen.set_status("Reset")
        self.assertEqual(screen.face._effect, "reset")
        screen.set_status("Thinking")
        self.assertIsNone(screen.face._effect)
        self.assertEqual(screen.face.expression, "thinking")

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
