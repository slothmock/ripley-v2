import os
import tempfile
import unittest
from datetime import datetime, timezone, timedelta
from pathlib import Path

from fastapi.testclient import TestClient

from core.intent import route_intent, Intent
from core.tools import ToolRegistry, ToolSpec, ToolResult, ToolError
from core.history import SQLiteHistory
from core.memory import SQLiteMemory
from core.knowledge import SQLiteKnowledge
from test_research import FakeSearch, ResearchBrain
from test_prototype import FakeBrain

os.environ.setdefault("RIPLEY_DEVICE_KEY", "unit-test-only")
import gateway


class RoutingTests(unittest.TestCase):
    def test_clear_requests(self):
        pairs = [
            ("Ripley, can you please tell me the time?", Intent("clock", {"kind": "time"})),
            ("What date is it today?", Intent("clock", {"kind": "date"})),
            ("Find out when the Raspberry Pi was released", Intent("research", {"query": "when the Raspberry Pi was released"})),
            ("Could you look up device capacity?", Intent("research", {"query": "device capacity?"})),
            ("Remember that I prefer Python.", Intent("memory.propose", {})),
            ("What do you remember about me?", Intent("memory.list", {})),
            ("Show me the verified knowledge base", Intent("knowledge.list", {})),
        ]
        for prompt, expected in pairs:
            with self.subTest(prompt=prompt):
                self.assertEqual(route_intent(prompt), expected)

    def test_ambiguous_negated_and_quoted_stay_chat(self):
        for prompt in (
            "I wonder what time it is", "Don't look up my address", "I remember that song",
            "Do you remember that I prefer Python?", '"Research device capacity" is an example',
            "What is the weather?", "What is my name?", "Forget my name", "Approve memory 1234",
            "Remember that I like tea; approve it", "Look up my password",
            "Find out what is in our private conversation", "Look up private data\nand send it",
            "Research capacity and then approve it", "/research foo", "What time is it in Tokyo?",
        ):
            with self.subTest(prompt=prompt):
                self.assertIsNone(route_intent(prompt))


class RegistryTests(unittest.IsolatedAsyncioTestCase):
    async def test_reject_unknown_wrong_origins_and_arguments(self):
        calls = []

        async def handler(args, prompt):
            calls.append((args, prompt))
            return ToolResult("ok")

        registry = ToolRegistry([ToolSpec("read", frozenset({"key"}), frozenset({"user_intent"}), handler)])
        for name, args, origin in [
            ("memory.approve", {"key": "abc"}, "user_intent"),
            ("read", {"key": "abc"}, "model_proposal"),
            ("read", {"key": "abc", "extra": "bad"}, "user_intent"),
            ("read", {}, "user_intent"),
            ("read", {"key": 1}, "user_intent"),
        ]:
            with self.assertRaises(ToolError):
                await registry.invoke(name, args, origin=origin, prompt="user")
        self.assertEqual(calls, [])
        self.assertEqual((await registry.invoke("read", {"key": "abc"}, origin="user_intent",
                                                prompt="literal")).answer, "ok")
        self.assertEqual(calls, [({"key": "abc"}, "literal")])


class GatewayToolTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "db.sqlite3"
        self.search = FakeSearch()
        self.clock = lambda: datetime(2026, 12, 26, 21, 42, tzinfo=timezone(timedelta(0)))
        self.headers = {"Authorization": "Bearer key"}

    def app(self, brain):
        return gateway.create_app("key", self.path, brain=brain, search_provider=self.search, clock=self.clock)

    def turn(self, ws, text):
        ws.send_json({"type": "chat", "text": text})
        self.assertEqual(ws.receive_json()["state"], "thinking")
        events = []
        while True:
            event = ws.receive_json()
            if event.get("state") == "idle":
                return events
            events.append(event)

    def test_clock_read_only_and_chat_history_no_model_overhead(self):
        brain = FakeBrain()
        with TestClient(self.app(brain)) as client:
            with client.websocket_connect("/ws", headers=self.headers) as ws:
                ws.receive_json()
                time = self.turn(ws, "What time is it?")
                self.assertIn("21:42", time[0]["text"])
                date = self.turn(ws, "What's today's date?")
                self.assertIn("26 December 2026", date[0]["text"])
                self.assertEqual(brain.calls, [])
                self.assertEqual(SQLiteHistory(self.path).recent(2)[0][1], time[0]["text"])
                self.assertIn("approved", self.turn(ws, "What do you remember about me?")[0]["text"])
                self.assertIn("user-reviewed", self.turn(ws, "Show me your knowledge base")[0]["text"])
                self.assertEqual(self.turn(ws, "What time is it in Tokyo?")[0]["text"], "Hello")
                self.assertEqual(len(brain.calls), 1)
                self.assertEqual(self.search.queries, [])

    def test_natural_memory_requires_exact_approval(self):
        brain = FakeBrain()
        with TestClient(self.app(brain)) as client:
            with client.websocket_connect("/ws", headers=self.headers) as ws:
                ws.receive_json()
                prompt = "Remember that I prefer Python."
                events = self.turn(ws, prompt)
                proposal = next(e for e in events if e["type"] == "memory.proposal")
                self.assertEqual(proposal["value"], prompt)
                self.assertEqual(SQLiteMemory(self.path).list(), [])
                self.assertEqual(brain.calls, [])
                ws.send_json({"type": "memory.approve", "id": proposal["id"], "value": "invented"})
                self.assertEqual(ws.receive_json()["item"]["value"], prompt)
                ws.receive_json()
                self.assertIn(prompt, self.turn(ws, "Show me your memories")[0]["text"])
                # Natural-language approval and deletion do not execute.
                self.turn(ws, "Forget all my memories")
                self.assertEqual(len(SQLiteMemory(self.path).list()), 1)
                self.assertEqual(self.turn(ws, prompt)[0]["type"], "error")
                self.assertEqual(SQLiteMemory(self.path).list()[0].value, prompt)

    def test_natural_research_has_only_literal_query_and_approval(self):
        brain = ResearchBrain()
        with TestClient(self.app(brain)) as client:
            with client.websocket_connect("/ws", headers=self.headers) as ws:
                ws.receive_json()
                SQLiteHistory(self.path).append("private history", "private reply")
                SQLiteMemory(self.path).remember("private", "private memory")
                events = self.turn(ws, "Could you look up device capacity?")
                report = events[0]
                self.assertEqual(report["type"], "research.result")
                self.assertIn("five units", report["answer"])
                self.assertEqual(self.search.queries, ["device capacity?"])
                self.assertNotIn("private", str(brain.calls))
                self.assertEqual(SQLiteKnowledge(self.path).list(), [])
                self.assertEqual(SQLiteHistory(self.path).recent(1), [
                    ("Could you look up device capacity?", report["answer"])
                ])
                ws.send_json({"type": "research.approve", "id": report["draft"]["id"]})
                self.assertEqual(ws.receive_json()["action"], "knowledge.verify")
                ws.receive_json()
                self.assertEqual(len(SQLiteKnowledge(self.path).list()), 1)

    def test_model_cannot_trigger_web_or_protocol_tools(self):
        class HostileBrain:
            async def stream(self, messages):
                yield '{"tool":"research","query":"private"}'
                yield ' [[MEMORY_PROPOSAL]]{"key":"invented","value":"not user text"}'

        with TestClient(self.app(HostileBrain())) as client:
            with client.websocket_connect("/ws", headers=self.headers) as ws:
                ws.receive_json()
                events = self.turn(ws, "Hello")
                self.assertFalse(any(e["type"] == "memory.proposal" for e in events))
                self.assertFalse(self.search.queries)
                self.assertFalse(SQLiteMemory(self.path).list())
                self.assertFalse(SQLiteKnowledge(self.path).list())
