import asyncio
import json
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import Mock

from fastapi.testclient import TestClient

from core.automation import AutomationStore, PROPOSAL_TTL, GRANT_TTL, MAX_RUNS
from core.reminders import ReminderStore
from core.intent import route_intent
from core.proposals import ProposalStream, TASK_MARKER
from core.tools import ToolRegistry, ToolSpec, ToolResult, ToolError
from core.knowledge import SQLiteKnowledge
from core.history import SQLiteHistory
from test_research import FakeSearch, ResearchBrain
from test_prototype import FakeBrain
from pi_client import FaceScreen, parse_command
import gateway


class PermissionTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "db"
        self.now = 1_800_000_000.0
        self.clock = lambda: self.now
        self.inbox = ReminderStore(self.path, clock=self.clock)
        self.store = AutomationStore(self.path, clock=self.clock)

    def propose(self, tool="research", argument="Pi news", schedule="in 5 seconds"):
        return self.store.propose(tool, argument, schedule, origin="model")

    def test_deny_before_approval_and_exact_single_use_scope(self):
        proposal = self.propose()
        self.now += 10
        self.assertIsNone(self.store.claim())
        self.assertFalse(self.store.authorized("unknown", "research", {"query": "Pi news"}))
        item = self.store.approve(proposal["id"])
        self.assertEqual(item["remaining"], 1)
        self.assertIsNone(self.store.claim())  # relative time from approval
        self.now += 5
        run = self.store.claim()
        self.assertFalse(self.store.authorized(run["id"], "research", {"query": "changed"}))
        self.assertFalse(self.store.authorized(run["id"], "clock", {"kind": "time"}))
        self.assertTrue(self.store.authorized(run["id"], run["tool"], run["args"]))
        self.assertFalse(self.store.authorized(run["id"], run["tool"], run["args"]))
        self.store.finish(run["id"], "succeeded", {"answer": "Completed", "events": []})
        self.assertEqual(self.store.tasks()[0]["status"], "completed")
        self.assertIsNone(self.store.claim())
        self.assertEqual(len(self.inbox.inbox()), 1)
        self.assertIn(run["id"], self.inbox.inbox()[0]["message"])
        self.inbox.acknowledge(self.inbox.inbox()[0]["id"])
        self.assertEqual(self.store.runs(run["id"])[0]["result"]["answer"], "Completed")

    def test_limits_expiry_rejection_revocation_recovery(self):
        for args in (("shell", "ls", "in 1 minute"), ("research", "Pi news", "every 1 minute"),
                     ("clock", "bad", "in 5 minutes"), ("research", "x", "in 40 days")):
            with self.assertRaises(ValueError):
                self.propose(*args)
        expired = self.propose()
        self.now += PROPOSAL_TTL
        with self.assertRaises(ValueError):
            self.store.approve(expired["id"])
        rejected = self.propose()
        self.store.change(rejected["id"], reject=True)
        with self.assertRaises(ValueError):
            self.store.approve(rejected["id"])
        recurring = self.propose("clock", "date", "every 1 hour")
        self.store.approve(recurring["id"])
        self.now += 3 * 3600
        run = self.store.claim()
        self.assertEqual(self.store.tasks()[0]["remaining"], MAX_RUNS - 1)
        self.store.change(recurring["id"])
        self.assertFalse(self.store.authorized(run["id"], run["tool"], run["args"]))
        restarted = AutomationStore(self.path, clock=self.clock)
        restarted.recover()
        self.assertEqual(restarted.runs(run["id"])[0]["status"], "interrupted")
        self.assertIsNone(restarted.claim())
        task = self.propose("clock", "date", "every 1 hour")
        self.store.approve(task["id"])
        self.now += GRANT_TTL + 60
        self.assertIsNone(self.store.claim())

    def test_run_cap_and_no_backlog_replay(self):
        proposal = self.propose("clock", "time", "every 1 hour")
        self.store.approve(proposal["id"])
        for _ in range(MAX_RUNS):
            self.now += 3 * 3600
            run = self.store.claim()
            self.assertTrue(self.store.authorized(run["id"], run["tool"], run["args"]))
            self.store.finish(run["id"], "succeeded", {"answer": "ok", "events": []})
            self.assertIsNone(self.store.claim())
        self.now += 3600
        self.assertIsNone(self.store.claim())
        self.assertEqual(self.store.tasks()[0]["status"], "completed")

    def test_parser_and_natural_route(self):
        parser = ProposalStream()
        result = "".join(parser.feed(c) for c in "May I schedule that?" + TASK_MARKER +
                         '{"tool":"clock","argument":"date","schedule":"in 5 seconds"}')
        self.assertEqual(result + parser.finish(), "May I schedule that?")
        self.assertEqual(parser.task()["tool"], "clock")
        self.assertIsNone(parser.key())
        invalid = ProposalStream()
        invalid.feed(TASK_MARKER + '{"tool":"clock","argument":"date","schedule":"in 5 seconds","approved":true}')
        self.assertIsNone(invalid.task())
        intent = route_intent("Research Pi news every day at 09:00")
        self.assertEqual(intent.tool, "task.propose")
        self.assertEqual(intent.arguments["argument"], "Pi news")
        self.assertEqual(parse_command("/task in 5 seconds | clock | date")["type"], "task.propose")


class RegistryPermissionTests(unittest.IsolatedAsyncioTestCase):
    async def test_scheduled_origin_requires_ticket(self):
        calls = []
        async def handler(args, prompt):
            calls.append(args)
            return ToolResult("ok")
        registry = ToolRegistry([ToolSpec("research", frozenset({"query"}), frozenset({"scheduled"}), handler)],
                                scheduled_authorizer=lambda run_id, name, args: run_id == "ticket" and args == {"query": "exact"})
        for run_id, args in ((None, {"query": "exact"}), ("ticket", {"query": "different"})):
            with self.assertRaises(ToolError):
                await registry.invoke("research", args, origin="scheduled", prompt="", run_id=run_id)
        self.assertFalse(calls)
        await registry.invoke("research", {"query": "exact"}, origin="scheduled", prompt="", run_id="ticket")
        self.assertEqual(calls, [{"query": "exact"}])


class GatewayAutomationTests(unittest.TestCase):
    def test_model_proposal_approval_and_execution_without_console(self):
        class ProposingBrain(ResearchBrain):
            async def stream(self, messages, *, response_format=None):
                if response_format is None:
                    yield "I can propose that."
                    yield TASK_MARKER + '{"tool":"research","argument":"Pi public news","schedule":"in 5 seconds"}'
                else:
                    async for chunk in super().stream(messages, response_format=response_format):
                        yield chunk

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "db"
            now = [datetime(2026, 12, 26, 21, 42, tzinfo=timezone.utc)]
            brain, search = ProposingBrain(), FakeSearch()
            headers = {"Authorization": "Bearer key"}
            with TestClient(gateway.create_app("key", path, brain=brain, search_provider=search,
                                               clock=lambda: now[0])) as client:
                SQLiteHistory(path).append("private history", "private reply")
                with client.websocket_connect("/ws", headers=headers) as ws:
                    ws.receive_json()
                    ws.send_json({"type": "chat", "text": "Could you propose a weekly project?"})
                    ws.receive_json()
                    text = ws.receive_json()
                    self.assertNotIn(TASK_MARKER, text["text"])
                    self.assertEqual(ws.receive_json()["type"], "text.done")
                    proposal = ws.receive_json()["item"]
                    self.assertEqual(proposal["status"], "pending")
                    ws.receive_json()
                    self.assertFalse(search.queries)
                    ws.send_json({"type": "task.approve", "id": proposal["id"],
                                  "tool": "shell", "argument": "override", "schedule": "every 1 second"})
                    grant = ws.receive_json()["item"]
                    self.assertEqual(grant["args"], {"query": "Pi public news"})
                    ws.receive_json()
                now[0] += timedelta(seconds=10)
                store = AutomationStore(path, clock=lambda: now[0].timestamp())
                deadline = time.monotonic() + 4
                while not store.runs() or store.runs()[0]["status"] != "succeeded":
                    if time.monotonic() > deadline:
                        self.fail(f"No successful scheduled run: {store.runs()}")
                    time.sleep(0.02)
                self.assertEqual(search.queries, ["Pi public news"])
                self.assertNotIn("private", str(brain.calls))
                self.assertFalse(SQLiteKnowledge(path).list())
                self.assertEqual(len(ReminderStore(path).inbox()), 1)


class NotificationGazeTests(unittest.TestCase):
    def test_looks_up_right_then_releases_and_keeps_dot(self):
        now = [0.]
        screen = FaceScreen(Mock(), clock=lambda: now[0])
        screen.set_status("Ready")
        screen.set_notifications(1)
        screen.frame()
        now[0] = 0.3
        frame = screen.frame()
        self.assertEqual(screen.face._gaze(now[0]), (10., -16.))
        self.assertEqual(frame.getpixel((116, 12)), (255, 183, 65))
        screen.set_status("Thinking")
        screen.frame()
        now[0] = 0.6
        self.assertEqual(screen.face._gaze(now[0]), (0., 0.))
        screen.set_status("Ready")
        screen.frame()
        now[0] = 1.
        screen.frame()
        self.assertEqual(screen.face._gaze(now[0]), (10., -16.))
        screen.set_notifications(0)
        screen.frame()
        now[0] = 1.3
        self.assertEqual(screen.face._gaze(now[0]), (0., 0.))


    def test_notification_gaze_alternates_without_restarting_on_polls(self):
        now = [0.]
        screen = FaceScreen(Mock(), clock=lambda: now[0])
        screen.set_status("Ready")
        screen.set_notifications(1)
        screen.frame()
        glance_end = screen._notification_glance_until
        self.assertTrue(0.9 <= glance_end <= 1.4)
        now[0] = 0.4
        screen.frame()
        screen.set_notifications(1)
        self.assertEqual(screen._notification_glance_until, glance_end)
        self.assertEqual(screen.face._gaze(now[0]), (10., -16.))

        now[0] = glance_end
        screen.frame()
        forward_end = screen._notification_glance_until
        self.assertTrue(3.0 <= forward_end - glance_end <= 6.0)
        now[0] += 0.4
        frame = screen.frame()
        self.assertEqual(screen.face._gaze(now[0]), (0., 0.))
        self.assertEqual(frame.getpixel((116, 12)), (255, 183, 65))

        now[0] = forward_end
        screen.frame()
        now[0] += 0.4
        screen.frame()
        self.assertEqual(screen.face._gaze(now[0]), (10., -16.))
        screen.set_notifications(0)
        frame = screen.frame()
        self.assertIsNone(screen.face._gaze_target)
        self.assertIsNone(screen._notification_glance_until)
        self.assertNotEqual(frame.getpixel((116, 12)), (255, 183, 65))

    def test_conversation_interrupts_even_during_forward_pause(self):
        now = [0.]
        screen = FaceScreen(Mock(), clock=lambda: now[0])
        screen.set_status("Ready")
        screen.set_notifications(1)
        screen.frame()
        now[0] = screen._notification_glance_until
        screen.frame()
        self.assertEqual(screen.face._gaze_target, (0., 0.))
        screen.set_status("Thinking")
        frame = screen.frame()
        self.assertIsNone(screen.face._gaze_target)
        self.assertIsNone(screen._notification_glance_until)
        self.assertNotEqual(frame.getpixel((116, 12)), (255, 183, 65))
        screen.set_status("Ready")
        screen.frame()
        self.assertEqual(screen.face._gaze_target, (10., -16.))
