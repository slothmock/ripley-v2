import asyncio
import os
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from core.conversation import Conversation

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
        self.assertEqual(conversation._messages[-1]["content"], "Hello there")
        await self._consume(conversation, "Again")
        self.assertEqual(len(brain.calls[-1]), 4)
        conversation.reset()
        self.assertEqual(len(conversation._messages), 1)

    async def _consume(self, conversation, prompt):
        return [x async for x in conversation.reply(prompt)]

    async def test_failure_does_not_commit(self):
        conversation = Conversation(FakeBrain(fail=True))
        with self.assertRaises(RuntimeError):
            await self._consume(conversation, "Hi")
        self.assertEqual(len(conversation._messages), 1)


class GatewayTests(unittest.TestCase):
    def setUp(self):
        self.client = TestClient(gateway.app)

    def test_health(self):
        self.assertEqual(self.client.get("/health").json(), {"status": "ok"})

    def test_reject_unauthenticated(self):
        with self.assertRaises(WebSocketDisconnect):
            with self.client.websocket_connect("/ws"):
                pass

    def test_stream_reset_and_validation(self):
        with patch.object(gateway, "Conversation", side_effect=lambda: Conversation(FakeBrain())):
            with self.client.websocket_connect(
                "/ws", headers={"Authorization": f"Bearer {gateway.DEVICE_KEY}"}
            ) as ws:
                self.assertEqual(ws.receive_json()["state"], "idle")
                ws.send_json({"type": "chat", "text": ""})
                self.assertEqual(ws.receive_json()["type"], "error")
                ws.send_json({"type": "chat", "text": "Hello"})
                self.assertEqual(ws.receive_json()["state"], "thinking")
                self.assertEqual(ws.receive_json(), {"type": "text.delta", "text": "Hello"})
                self.assertEqual(ws.receive_json(), {"type": "text.delta", "text": " there"})
                self.assertEqual(ws.receive_json()["type"], "text.done")
                self.assertEqual(ws.receive_json()["state"], "idle")
                ws.send_json({"type": "reset"})
                self.assertEqual(ws.receive_json()["state"], "idle")


if __name__ == "__main__":
    unittest.main()
