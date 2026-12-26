import asyncio
import os
import tempfile
import unittest
from pathlib import Path

from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from core.conversation import (
    Conversation, ContextBudgetError, build_context, message_cost, TEMPLATE_RESERVE,
)
from core.history import SQLiteHistory

os.environ.setdefault("RIPLEY_DEVICE_KEY", "unit-test-only")
import gateway


class FakeBrain:
    def __init__(self, fail=False):
        self.fail = fail
        self.calls = []

    async def stream(self, messages):
        self.calls.append(messages)
        yield "Hello"
        if self.fail:
            raise RuntimeError("simulated failure")
        yield " there"


class ConversationTests(unittest.IsolatedAsyncioTestCase):
    async def test_history_and_reset(self):
        brain = FakeBrain()
        conversation = Conversation(brain)
        self.assertEqual([x async for x in conversation.reply("Hi")], ["Hello", " there"])
        self.assertEqual(conversation.history.recent(10), [("Hi", "Hello there")])
        await self._consume(conversation, "Again")
        self.assertEqual(len(brain.calls[-1]), 4)
        await conversation.reset()
        self.assertEqual(conversation.history.recent(10), [])

    async def _consume(self, conversation, prompt):
        return [x async for x in conversation.reply(prompt)]

    async def test_failure_does_not_commit(self):
        conversation = Conversation(FakeBrain(fail=True))
        with self.assertRaises(RuntimeError):
            await self._consume(conversation, "Hi")
        self.assertEqual(conversation.history.recent(10), [])

    async def test_closed_stream_does_not_commit(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "history.sqlite3"
            conversation = Conversation(FakeBrain(), history=SQLiteHistory(path))
            stream = conversation.reply("Hi")
            self.assertEqual(await anext(stream), "Hello")
            await stream.aclose()
            self.assertEqual(SQLiteHistory(path).recent(10), [])

    async def test_failed_durable_turn_keeps_prior_history(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "history.sqlite3"
            history = SQLiteHistory(path)
            history.append("Earlier", "Completed")
            conversation = Conversation(FakeBrain(fail=True), history=history)
            with self.assertRaises(RuntimeError):
                await self._consume(conversation, "Interrupted")
            self.assertEqual(SQLiteHistory(path).recent(10), [("Earlier", "Completed")])

    async def test_concurrent_turns_are_serialized(self):
        brain = FakeBrain()
        conv = Conversation(brain)
        await asyncio.gather(self._consume(conv, "First"), self._consume(conv, "Second"))
        self.assertEqual(conv.history.recent(10), [("First", "Hello there"), ("Second", "Hello there")])
        self.assertEqual(brain.calls[1][1]["content"], "First")


class ContextTests(unittest.TestCase):
    def test_keeps_complete_recent_turns_and_current_user(self):
        turns = [("old" * 300, "old answer"), ("new", "recent answer")]
        messages = build_context("identity", turns, "question", budget=500)
        self.assertEqual([m["role"] for m in messages], ["system", "user", "assistant", "user"])
        self.assertEqual([m["content"] for m in messages], ["identity", "new", "recent answer", "question"])
        self.assertLessEqual(TEMPLATE_RESERVE + sum(message_cost(m["content"]) for m in messages), 500)

    def test_oversized_current_prompt_is_not_silently_truncated(self):
        with self.assertRaises(ContextBudgetError):
            build_context("identity", [], "🙂" * 2000)

    def test_does_not_skip_large_middle_turn_to_reintroduce_old_context(self):
        messages = build_context("identity", [("old", "old answer"), ("large" * 500, "recent")],
                                 "question", budget=500)
        self.assertEqual([m["content"] for m in messages], ["identity", "question"])


class GatewayTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "history.sqlite3"
        self.brain = FakeBrain()
        self.app = gateway.create_app("test-key", self.path, brain=self.brain)
        self.client = TestClient(self.app)
        self.client.__enter__()
        self.addCleanup(self.client.__exit__, None, None, None)
        self.headers = {"Authorization": "Bearer test-key"}

    def test_health(self):
        self.assertEqual(self.client.get("/health").json(), {"status": "ok"})

    def test_reject_unauthenticated(self):
        with self.assertRaises(WebSocketDisconnect):
            with self.client.websocket_connect("/ws"):
                pass

    def turn(self, ws, prompt):
        ws.send_json({"type": "chat", "text": prompt})
        self.assertEqual(ws.receive_json()["state"], "thinking")
        self.assertEqual(ws.receive_json(), {"type": "text.delta", "text": "Hello"})
        self.assertEqual(ws.receive_json(), {"type": "text.delta", "text": " there"})
        self.assertEqual(ws.receive_json()["type"], "text.done")
        self.assertEqual(ws.receive_json()["state"], "idle")

    def test_stream_reset_and_validation(self):
        with self.client.websocket_connect("/ws", headers=self.headers) as ws:
            self.assertEqual(ws.receive_json(), {"type": "state", "state": "idle", "history": "persistent", "memory": "explicit",
                                                "knowledge": "user_reviewed", "proposals": "explicit", "reminders": "inbox-v1"})
            ws.send_json({"type": "chat", "text": ""})
            self.assertEqual(ws.receive_json()["type"], "error")
            self.turn(ws, "Hello")
            ws.send_json({"type": "reset"})
            self.assertEqual(ws.receive_json(), {"type": "state", "state": "idle", "history_reset": True})
        self.assertEqual(SQLiteHistory(self.path).recent(10), [])

    def test_reconnect_and_restart_keep_history(self):
        with self.client.websocket_connect("/ws", headers=self.headers) as ws:
            ws.receive_json()
            self.turn(ws, "My name is Jordan")
        with self.client.websocket_connect("/ws", headers=self.headers) as ws:
            ws.receive_json()
            self.turn(ws, "What is my name?")
        self.assertEqual(self.brain.calls[-1][1]["content"], "My name is Jordan")

        # Fresh app, lock and model object reading the same file, simulating restart.
        restarted_brain = FakeBrain()
        with TestClient(gateway.create_app("new-key", self.path, brain=restarted_brain)) as restarted:
            with restarted.websocket_connect("/ws", headers={"Authorization": "Bearer new-key"}) as ws:
                ws.receive_json()
                self.turn(ws, "After restart")
                self.assertEqual(restarted_brain.calls[-1][1]["content"], "My name is Jordan")
                ws.send_json({"type": "reset"})
                self.assertEqual(ws.receive_json()["state"], "idle")
        with TestClient(gateway.create_app("test-key", self.path, brain=FakeBrain())) as last:
            with last.websocket_connect("/ws", headers=self.headers) as ws:
                ws.receive_json()
                self.assertEqual(SQLiteHistory(self.path).recent(10), [])


if __name__ == "__main__":
    unittest.main()
