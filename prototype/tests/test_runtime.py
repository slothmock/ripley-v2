import json
import tempfile
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch, Mock

from fastapi.testclient import TestClient

from core.runtime import RuntimeState, SystemSampler, gpu_rows, STALE_AFTER
from core.reminders import ReminderStore
from core.automation import AutomationStore
from core.conversation import build_context, message_cost, TEMPLATE_RESERVE
from core.history import SQLiteHistory
from core.intent import route_intent
from pi_client import parse_command
from test_prototype import FakeBrain
from test_research import FakeSearch, ResearchBrain
import gateway


SAMPLE = {"cpu_percent": 12.5, "memory_used_mib": 8000, "memory_total_mib": 16384,
          "cpu_temperature_c": None, "gpus": [
              {"name": "GTX 1660", "utilization_percent": 40, "memory_used_mib": 4200,
               "memory_total_mib": 6144, "temperature_c": 62}
          ]}


class RuntimeStateTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "db"
        self.now = [datetime(2026, 12, 26, 21, 42, tzinfo=timezone.utc)]
        self.monotonic = [100.]
        self.clock = lambda: self.now[0].timestamp()
        self.reminders = ReminderStore(self.path, clock=self.clock)
        self.tasks = AutomationStore(self.path, clock=self.clock)
        self.state = RuntimeState(self.path, brain=FakeBrain(), research_configured=False,
                                  now=lambda: self.now[0], monotonic=lambda: self.monotonic[0])

    def test_measured_metrics_and_staleness(self):
        self.assertIn("unavailable", self.state.describe("metrics"))
        self.state.set_metrics(SAMPLE)
        self.monotonic[0] += 2
        result = self.state.describe("metrics")
        self.assertIn("2s ago", result)
        self.assertIn("12.5%", result)
        self.assertIn("unavailable", result)
        self.assertIn("GTX 1660", result)
        self.assertIn("62°C", result)
        self.assertEqual(self.state.compact()["gpu0_percent"], 40)
        self.monotonic[0] += STALE_AFTER
        self.assertIn("stale", self.state.describe("metrics"))
        self.assertNotIn("gpu0_percent", self.state.compact())

    def test_gpu_csv_no_fabrication(self):
        rows = gpu_rows("NVIDIA GTX 1660, 42, 2400, 6144, 60\nGPU 2, [N/A], NaN, 0, [Not Supported]")
        self.assertEqual(rows[0]["temperature_c"], 60)
        self.assertEqual(rows[0]["memory_used_mib"], 2400)
        self.assertIsNone(rows[1]["temperature_c"])
        self.assertIsNone(rows[1]["utilization_percent"])
        self.assertIsNone(rows[1]["memory_used_mib"])

    def test_sampler_uses_fixed_no_shell_query_and_missing_fields(self):
        sampler = SystemSampler()
        sampler.psutil = None
        sampler.nvidia = "/test/nvidia-smi"
        with patch("core.runtime.subprocess.run", return_value=Mock(stdout="GTX 1660, 40, 4200, 6144, 62")) as run:
            data = sampler()
        self.assertIsNone(data["cpu_percent"])
        self.assertEqual(data["gpus"][0]["temperature_c"], 62)
        self.assertEqual(run.call_args.args[0], [
            "/test/nvidia-smi", "--query-gpu=name,utilization.gpu,memory.used,memory.total,temperature.gpu",
            "--format=csv,noheader,nounits"])
        self.assertFalse(run.call_args.kwargs["shell"])
        self.assertEqual(run.call_args.kwargs["timeout"], 3)

    def test_read_only_counts_and_session_identity(self):
        self.state.connect("pi", "pi-service", "enabled")
        self.state.connect("other", "forged role", "garbage")
        self.monotonic[0] += 125
        item = self.tasks.propose("research", "private exact query", "in 1 hour", origin="user")
        self.tasks.approve(item["id"])
        self.reminders.create("in 1 minute", "private reminder")
        compact = self.state.compact()
        self.assertEqual(compact["gateway_uptime_s"], 125)
        self.assertEqual(compact["pi_sessions_reported"], 1)
        self.assertEqual(compact["counts"]["approved"], 1)
        self.assertEqual(compact["counts"]["reminders"], 1)
        self.assertNotIn("private", json.dumps(compact))
        self.assertIn("private exact query", self.state.describe("permissions"))
        self.assertIn("not Pi boot uptime", self.state.describe("status"))
        self.state.disconnect("pi")
        self.assertEqual(self.state.compact()["pi_sessions_reported"], 0)

    def test_audio_reporting_is_not_hardware_verification(self):
        self.state.speech_configured = True
        self.state.connect("pi", "pi-service", "enabled", audio=True)
        self.assertTrue(self.state.compact()["speech_configured"])
        self.assertEqual(self.state.compact()["audio_clients_reported"], 1)
        self.assertIn("readiness unverified", self.state.describe("capabilities"))
        self.assertIn("does not verify microphone", self.state.describe("status"))
        self.state.disconnect("pi")
        self.assertEqual(self.state.compact()["audio_clients_reported"], 0)

    def test_database_unavailable_not_zero(self):
        other = RuntimeState(self.path.parent / "empty", brain=FakeBrain(), research_configured=False)
        self.assertIsNone(other.compact()["counts"])
        self.assertIn("unavailable", other.describe("tasks"))


class RuntimeContextTests(unittest.TestCase):
    def test_context_preserves_prompt_and_budget(self):
        runtime = {"unread": 2, "gateway_uptime_s": 900}
        prompt = "How are things?"
        messages = build_context("identity", [("hi", "hello")], prompt, budget=500, runtime=runtime)
        data = json.loads(messages[-1]["content"])
        self.assertEqual(data["runtime_state"], runtime)
        self.assertEqual(data["current_user_message"], prompt)
        self.assertLessEqual(TEMPLATE_RESERVE + sum(message_cost(m["content"]) for m in messages), 500)
        messages = build_context("identity", [], "x" * 100, budget=460, runtime={"oversized": "x" * 1000})
        self.assertEqual(messages[-1]["content"], "x" * 100)

    def test_routes(self):
        for text, section in [
            ("What are you capable of?", "capabilities"),
            ("What tasks are you working on?", "tasks"),
            ("Have you got any outstanding notifications?", "notifications"),
            ("How long have you been online?", "status"),
            ("How's the mainframe performing?", "metrics"),
            ("What permissions have I given you?", "permissions"),
        ]:
            intent = route_intent(text)
            self.assertEqual(intent.tool, "runtime.inspect")
            self.assertEqual(intent.arguments, {"section": section})
        self.assertIsNone(route_intent("Don't tell me your status"))
        self.assertEqual(parse_command("/runtime metrics"), {"type": "runtime.inspect", "section": "metrics"})


class GatewayRuntimeTests(unittest.TestCase):
    def test_live_read_only_tools_and_ordinary_context(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "db"
            brain = FakeBrain()
            app = gateway.create_app("key", path, brain=brain, metrics_sampler=lambda: SAMPLE)
            with TestClient(app) as client:
                with client.websocket_connect("/ws", headers={"Authorization": "Bearer key",
                                                "X-Ripley-Client": "pi-service", "X-Ripley-Display": "enabled"}) as ws:
                    ws.receive_json()
                    deadline = time.monotonic() + 2
                    while app.state.runtime.sample_at is None and time.monotonic() < deadline:
                        time.sleep(0.01)
                    ws.send_json({"type": "runtime.inspect", "section": "metrics"})
                    self.assertIn("GTX 1660", ws.receive_json()["text"])
                    ws.receive_json()
                    ws.receive_json()
                    ws.send_json({"type": "chat", "text": "How long have you been online?"})
                    self.assertEqual(ws.receive_json()["state"], "thinking")
                    self.assertIn("reporting Pi device service: 1", ws.receive_json()["text"])
                    ws.receive_json()
                    ws.receive_json()
                    self.assertEqual(brain.calls, [])
                    self.assertFalse(SQLiteHistory(path).recent(10))
                    ws.send_json({"type": "chat", "text": "Hello Ripley"})
                    while ws.receive_json().get("state") != "idle":
                        pass
                    wrapped = json.loads(brain.calls[-1][-1]["content"])
                    self.assertEqual(wrapped["current_user_message"], "Hello Ripley")
                    self.assertEqual(wrapped["runtime_state"]["pi_sessions_reported"], 1)
                    self.assertEqual(SQLiteHistory(path).recent(1), [("Hello Ripley", "Hello there")])
                self.assertEqual(app.state.runtime.compact()["pi_sessions_reported"], 0)

    def test_research_never_gets_runtime_snapshot(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "db"
            brain, search = ResearchBrain(), FakeSearch()
            with TestClient(gateway.create_app("key", path, brain=brain, search_provider=search,
                                               metrics_sampler=lambda: SAMPLE)) as client:
                with client.websocket_connect("/ws", headers={"Authorization": "Bearer key"}) as ws:
                    ws.receive_json()
                    ws.send_json({"type": "research", "query": "device capacity"})
                    while ws.receive_json().get("state") != "idle":
                        pass
                    self.assertEqual(search.queries, ["device capacity"])
                    self.assertNotIn("runtime_state", str(brain.calls))
                    self.assertNotIn("GTX 1660", str(brain.calls))
