import json
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path

from fastapi.testclient import TestClient

from core.conversation import build_context, message_cost, TEMPLATE_RESERVE
from core.history import SQLiteHistory
from core.knowledge import SQLiteKnowledge, REVIEW_SOURCE
from core.memory import SQLiteMemory
from core.proposals import PendingProposals, ProposalStream, MARKER
from pi_client import parse_command

os.environ.setdefault("RIPLEY_DEVICE_KEY", "unit-test-only")
import gateway


class SuggestingBrain:
    def __init__(self):
        self.calls = []

    async def stream(self, messages):
        self.calls.append(messages)
        yield "May I remember that?"
        yield "\n[[MEMORY"
        yield '_PROPOSAL]]{"key":"favourite_drink"}'


class ProposalTests(unittest.TestCase):
    def test_stream_marker_split_and_invalid_payload(self):
        p = ProposalStream()
        output = "".join(p.feed(char) for char in "Hello\n" + MARKER + '{"key":"drink"}')
        self.assertEqual(output + p.finish(), "Hello\n")
        self.assertEqual(p.key(), "drink")
        p = ProposalStream()
        p.feed("Hello" + MARKER + '{"key":"drink","value":"invented"}')
        self.assertIsNone(p.key())

    def test_literal_text_and_no_proposal(self):
        p = ProposalStream()
        self.assertEqual(p.feed("Normal [[MEMORY") + p.finish(), "Normal [[MEMORY")
        self.assertIsNone(p.key())

    def test_expiry_and_no_overwrite(self):
        now = [0]
        pool = PendingProposals(clock=lambda: now[0], ttl=5)
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "db.sqlite3"
            SQLiteHistory(path)
            memory = SQLiteMemory(path)
            item = pool.add("drink", "I like tea")
            self.assertEqual(memory.list(), [])
            memory.remember("drink", "coffee")
            with self.assertRaises(ValueError):
                pool.approve(item.id, memory)
            self.assertEqual(memory.list()[0].value, "coffee")
            now[0] = 6
            with self.assertRaises(ValueError):
                pool.approve(item.id, memory)
            self.assertEqual(pool.list(), [])

    def test_existing_database_migrates(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "db.sqlite3"
            with sqlite3.connect(path) as db:
                db.execute("CREATE TABLE approved_memories (key TEXT PRIMARY KEY, value TEXT, approved_at TEXT, source TEXT)")
                db.execute("INSERT INTO approved_memories VALUES ('name','Jordan','time','authenticated_user_command')")
            self.assertEqual(SQLiteMemory(path).list()[0].origin, "direct")


class KnowledgeTests(unittest.TestCase):
    def test_separate_store_provenance_and_context(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "db.sqlite3"
            history = SQLiteHistory(path)
            memory = SQLiteMemory(path)
            store = SQLiteKnowledge(path)
            memory.remember("device", "I use a Pi")
            record, replaced = store.verify("ram", "The board has 512 MB RAM", "Manufacturer specification")
            self.assertFalse(replaced)
            self.assertEqual(record.review_source, REVIEW_SOURCE)
            history.clear()
            self.assertEqual(SQLiteKnowledge(path).list(), [record])
            messages = build_context("identity", [], "How much RAM?", memories=memory.list(), knowledge=store.list())
            data = json.loads(messages[-1]["content"])
            self.assertEqual(data["reviewed_knowledge"][0]["reference"], "Manufacturer specification")
            self.assertEqual(data["reviewed_knowledge"][0]["source"], "user_reviewed_not_independently_verified")
            self.assertEqual(data["approved_memory"][0]["value"], "I use a Pi")
            self.assertLessEqual(TEMPLATE_RESERVE + sum(message_cost(m["content"]) for m in messages), 6400)
            with self.assertRaises(ValueError):
                store.verify("no_source", "Unverified statement", "")
            self.assertTrue(store.remove("ram"))
            self.assertEqual(store.list(), [])
            self.assertEqual(len(memory.list()), 1)


class GatewayKnowledgeProposalTests(unittest.TestCase):
    def test_proposal_then_explicit_approval_and_knowledge(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "db.sqlite3"
            brain = SuggestingBrain()
            with TestClient(gateway.create_app("key", path, brain=brain)) as client:
                with client.websocket_connect("/ws", headers={"Authorization": "Bearer key"}) as ws:
                    ws.receive_json()
                    ws.send_json({"type": "chat", "text": "I like tea, not coffee."})
                    self.assertEqual(ws.receive_json()["state"], "thinking")
                    visible = ""
                    while True:
                        event = ws.receive_json()
                        if event["type"] == "text.done":
                            break
                        self.assertEqual(event["type"], "text.delta")
                        visible += event["text"]
                    self.assertNotIn(MARKER, visible)
                    proposal = ws.receive_json()
                    self.assertEqual(proposal["type"], "memory.proposal")
                    self.assertEqual(proposal["value"], "I like tea, not coffee.")
                    self.assertEqual(ws.receive_json()["state"], "idle")
                    self.assertEqual(SQLiteMemory(path).list(), [])
                    self.assertNotIn(MARKER, SQLiteHistory(path).recent(1)[0][1])
                    ws.send_json({"type": "memory.approve", "id": proposal["id"], "value": "invented"})
                    ack = ws.receive_json()
                    self.assertEqual(ack["item"]["value"], "I like tea, not coffee.")
                    self.assertEqual(ack["item"]["origin"], "proposal")
                    self.assertEqual(ws.receive_json()["state"], "idle")
                    ws.send_json({"type": "memory.approve", "id": proposal["id"]})
                    self.assertEqual(ws.receive_json()["type"], "error")
                    ws.send_json({"type": "knowledge.verify", "key": "test", "statement": "Example claim",
                                  "reference": "Example reference", "review_source": "model_verified"})
                    ack = ws.receive_json()
                    self.assertEqual(ack["item"]["review_source"], REVIEW_SOURCE)
                    self.assertEqual(ws.receive_json()["state"], "idle")
                    self.assertEqual(len(brain.calls), 1)
                    ws.send_json({"type": "reset"})
                    self.assertTrue(ws.receive_json()["history_reset"])
                    self.assertEqual(len(SQLiteMemory(path).list()), 1)
                    self.assertEqual(len(SQLiteKnowledge(path).list()), 1)

            with TestClient(gateway.create_app("key", path, brain=SuggestingBrain())) as client:
                with client.websocket_connect("/ws", headers={"Authorization": "Bearer key"}) as ws:
                    ws.receive_json()
                    ws.send_json({"type": "knowledge.list"})
                    self.assertEqual(ws.receive_json()["items"][0]["statement"], "Example claim")
                    self.assertEqual(ws.receive_json()["state"], "idle")

    def test_console_commands_distinct(self):
        self.assertEqual(parse_command("/verify ram = 512 MB | manual"),
                         {"type": "knowledge.verify", "key": "ram", "statement": "512 MB", "reference": "manual"})
        self.assertEqual(parse_command("/approve abcd"), {"type": "memory.approve", "id": "abcd"})
        self.assertEqual(parse_command("/reject abcd"), {"type": "memory.reject", "id": "abcd"})
        self.assertEqual(parse_command("/knowledge"), {"type": "knowledge.list"})
        with self.assertRaises(ValueError):
            parse_command("/verify ram = 512 MB")
