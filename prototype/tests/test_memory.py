import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from core.conversation import Conversation, build_context, message_cost, TEMPLATE_RESERVE
from core.history import SQLiteHistory
from core.memory import ApprovedMemory, SQLiteMemory, SOURCE, rank_memories
from unittest.mock import patch
from pi_client import parse_command, print_memory_result

os.environ.setdefault("RIPLEY_DEVICE_KEY", "unit-test-only")
import gateway


class AssumptionBrain:
    def __init__(self):
        self.calls = []

    async def stream(self, messages):
        self.calls.append(messages)
        yield '/remember invented = Ripley assumes this is true'


class StoreTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "test.sqlite3"
        self.history = SQLiteHistory(self.path)
        self.memory = SQLiteMemory(self.path)

    def test_explicit_value_and_provenance_survive_reopen(self):
        item, replaced = self.memory.remember("Name", "Jordan")
        self.assertFalse(replaced)
        self.assertEqual((item.key, item.value, item.source), ("name", "Jordan", SOURCE))
        self.assertTrue(item.approved_at.endswith("Z"))
        self.assertEqual(SQLiteMemory(self.path).list(), [item])

    def test_replacement_and_forgetting_are_exact(self):
        self.memory.remember("colour", "green")
        item, replaced = self.memory.remember("COLOUR", "blue")
        self.assertTrue(replaced)
        self.assertEqual(self.memory.list(), [item])
        self.assertFalse(self.memory.forget("name"))
        self.assertTrue(self.memory.forget("colour"))
        self.assertEqual(SQLiteMemory(self.path).list(), [])

    def test_invalid_entries_do_not_write(self):
        for key, value in [
            ("bad key", "value"), ("", "value"), ("name", ""),
            ("name", "a" * 401), ("name", "line\nbreak"), ("name", 1),
            ("name", "\x1b[31m"),
        ]:
            with self.assertRaises(ValueError):
                self.memory.remember(key, value)
        self.assertEqual(self.memory.list(), [])

    def test_capacity_does_not_block_explicit_correction(self):
        with patch("core.memory.MAX_MEMORIES", 1):
            self.memory.remember("name", "Jordan")
            with self.assertRaises(ValueError):
                self.memory.remember("other", "value")
            item, replaced = self.memory.remember("name", "Jo")
            self.assertTrue(replaced)
            self.assertEqual(self.memory.list(), [item])

    def test_reset_history_leaves_approved_memory(self):
        self.history.append("User", "Reply")
        item, _ = self.memory.remember("name", "Jordan")
        self.history.clear()
        self.assertEqual(self.history.recent(10), [])
        self.assertEqual(self.memory.list(), [item])


class MemoryContextTests(unittest.TestCase):
    def test_relevant_key_before_recent_unrelated(self):
        newer = ApprovedMemory("food", "pizza", "2026-12-26")
        older = ApprovedMemory("favourite_colour", "green", "2026-12-25")
        self.assertEqual(rank_memories([newer, older], "What is my favourite colour?"),
                         [older, newer])

    def test_memory_stays_in_user_role_and_current_message_intact(self):
        item = ApprovedMemory("name", "Jordan", "2026-12-26")
        messages = build_context("System personality", [("Hi", "Hello")],
                                 "What is my name?", memories=[item])
        self.assertEqual(messages[0], {"role": "system", "content": "System personality"})
        self.assertEqual(messages[-1]["role"], "user")
        wrapped = json.loads(messages[-1]["content"])
        self.assertEqual(wrapped["current_user_message"], "What is my name?")
        self.assertEqual(wrapped["approved_memory"], [
            {"key": "name", "value": "Jordan", "source": "user_approved"}
        ])

    def test_memory_does_not_exceed_budget_or_truncate_prompt(self):
        items = [ApprovedMemory(f"key{i}", "x" * 400, "2026-12-26") for i in range(20)]
        messages = build_context("System", [], "Question", budget=900, memories=items)
        self.assertLessEqual(TEMPLATE_RESERVE + sum(message_cost(m["content"]) for m in messages), 900)
        wrapped = json.loads(messages[-1]["content"])
        self.assertEqual(wrapped["current_user_message"], "Question")
        self.assertEqual(len(wrapped["approved_memory"]), 1)


class GatewayMemoryTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "test.sqlite3"
        self.brain = AssumptionBrain()
        self.client = TestClient(gateway.create_app("key", self.path, brain=self.brain))
        self.client.__enter__()
        self.addCleanup(self.client.__exit__, None, None, None)
        self.headers = {"Authorization": "Bearer key"}

    def command(self, ws, message):
        ws.send_json(message)
        event = ws.receive_json()
        self.assertEqual(event["type"], "memory.result")
        self.assertEqual(ws.receive_json()["state"], "idle")
        return event

    def chat(self, ws, text):
        ws.send_json({"type": "chat", "text": text})
        self.assertEqual(ws.receive_json()["state"], "thinking")
        self.assertEqual(ws.receive_json()["type"], "text.delta")
        self.assertEqual(ws.receive_json()["type"], "text.done")
        self.assertEqual(ws.receive_json()["state"], "idle")

    def test_model_output_and_natural_language_cannot_write_memory(self):
        with self.client.websocket_connect("/ws", headers=self.headers) as ws:
            ws.receive_json()
            self.chat(ws, "Remember my name is Jordan")
            self.chat(ws, "/remember name = Jordan")
            result = self.command(ws, {"type": "memory.list"})
            self.assertEqual(result["items"], [])
        self.assertEqual(len(self.brain.calls), 2)

    def test_user_command_is_authoritative_and_does_not_call_model(self):
        with self.client.websocket_connect("/ws", headers=self.headers) as ws:
            ws.receive_json()
            result = self.command(ws, {
                "type": "memory.remember", "key": "name", "value": "Jordan",
                "source": "verified_fact",
            })
            self.assertEqual(result["item"]["source"], SOURCE)
            self.assertEqual(self.brain.calls, [])
            self.assertEqual(SQLiteHistory(self.path).recent(10), [])
            self.chat(ws, "What is my name?")
            envelope = json.loads(self.brain.calls[-1][-1]["content"])
            self.assertEqual(envelope["approved_memory"][0]["value"], "Jordan")
            self.assertEqual(SQLiteHistory(self.path).recent(10)[0][0], "What is my name?")
            ws.send_json({"type": "reset"})
            self.assertTrue(ws.receive_json()["history_reset"])
            self.assertEqual(len(self.command(ws, {"type": "memory.list"})["items"]), 1)

        # Restart the gateway, then update and delete the same entry.
        with TestClient(gateway.create_app("key", self.path, brain=AssumptionBrain())) as other:
            with other.websocket_connect("/ws", headers=self.headers) as ws:
                ws.receive_json()
                self.assertEqual(self.command(ws, {"type": "memory.list"})["items"][0]["value"], "Jordan")
                updated = self.command(ws, {"type": "memory.remember", "key": "name", "value": "Jo"})
                self.assertTrue(updated["replaced"])
                forgotten = self.command(ws, {"type": "memory.forget", "key": "name"})
                self.assertTrue(forgotten["removed"])
                self.assertEqual(self.command(ws, {"type": "memory.list"})["items"], [])

    def test_invalid_command_does_not_write_and_socket_remains_usable(self):
        with self.client.websocket_connect("/ws", headers=self.headers) as ws:
            ws.receive_json()
            ws.send_json({"type": "memory.remember", "key": "name", "value": ""})
            self.assertEqual(ws.receive_json()["type"], "error")
            self.assertEqual(self.command(ws, {"type": "memory.list"})["items"], [])

    def test_unauthorized_connection_cannot_manage_memory(self):
        with self.assertRaises(WebSocketDisconnect):
            with self.client.websocket_connect("/ws", headers={"Authorization": "Bearer wrong"}):
                pass
        self.assertEqual(SQLiteMemory(self.path).list(), [])


class ConsoleMemoryTests(unittest.TestCase):
    def test_only_explicit_console_commands(self):
        self.assertEqual(parse_command("/remember name = Jordan"),
                         {"type": "memory.remember", "key": "name", "value": "Jordan"})
        self.assertEqual(parse_command("/forget name"), {"type": "memory.forget", "key": "name"})
        self.assertEqual(parse_command("/memories"), {"type": "memory.list"})
        self.assertEqual(parse_command("Remember my name"), {"type": "chat", "text": "Remember my name"})
        for command in ("/remember", "/remember key", "/forget", "/memories junk"):
            with self.assertRaises(ValueError):
                parse_command(command)

    def test_receipt_prints_literal_saved_value(self):
        with redirect_stdout(io.StringIO()) as out:
            print_memory_result({"action": "remember", "item": {"key": "name", "value": "Jordan"}})
        self.assertIn("Saved approved memory: name = Jordan", out.getvalue())
