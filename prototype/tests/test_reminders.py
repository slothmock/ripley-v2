import asyncio
import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import Mock

from fastapi.testclient import TestClient
from websockets.asyncio.server import serve

from core.reminders import ReminderStore, parse_schedule, next_calendar
from core.intent import route_intent
from core.history import SQLiteHistory
from device_service import DeviceServer
from pi_client import FaceScreen, GatewayConnection, parse_command
from test_pi_client import RecordingScreen, wait_until
from test_prototype import FakeBrain
import gateway


class StoreTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "db.sqlite"
        self.now = 1_800_000_000.0
        self.store = ReminderStore(self.path, clock=lambda: self.now)

    def test_one_off_offline_restart_and_ack(self):
        item = self.store.create("in 5 seconds", "Check kettle")
        self.store.tick()
        self.assertFalse(self.store.inbox())
        self.now += 10
        restarted = ReminderStore(self.path, clock=lambda: self.now)
        restarted.tick()
        restarted.tick()
        self.assertFalse(restarted.tasks())
        alert = restarted.inbox()[0]
        self.assertEqual(alert["task_id"], item["id"])
        self.assertEqual(alert["occurrences"], 1)
        self.assertEqual(alert["message"], "Check kettle")
        self.assertTrue(restarted.acknowledge(alert["id"]))
        self.assertFalse(restarted.acknowledge(alert["id"]))
        self.assertFalse(restarted.inbox())

    def test_repeating_catchup_and_cancel(self):
        task = self.store.create("every 2 minutes", "Stretch")
        self.now += 365
        self.store.tick()
        notice = self.store.inbox()[0]
        self.assertEqual(notice["occurrences"], 3)
        self.now += 120
        self.store.tick()
        self.assertEqual(self.store.inbox()[0]["id"], notice["id"])
        self.assertEqual(self.store.inbox()[0]["occurrences"], 4)
        self.assertTrue(self.store.cancel(task["id"]))
        self.now += 1000
        self.store.tick()
        self.assertEqual(self.store.inbox()[0]["occurrences"], 4)
        self.assertTrue(self.store.acknowledge(notice["id"]))

    def test_calendar_and_validation(self):
        now = datetime(2027, 1, 5, 12, 0).timestamp()
        stamp, rule = parse_schedule("every day at 09:00", now)
        self.assertEqual(datetime.fromtimestamp(stamp), datetime(2027, 1, 6, 9))
        self.assertEqual(rule, "daily 09:00")
        self.assertEqual(datetime.fromtimestamp(next_calendar(rule, stamp)), datetime(2027, 1, 7, 9))
        stamp, rule = parse_schedule("every monday at 09:00", now)
        self.assertEqual(datetime.fromtimestamp(stamp), datetime(2027, 1, 11, 9))
        self.assertEqual(datetime.fromtimestamp(parse_schedule("tomorrow at 09:15", now)[0]), datetime(2027, 1, 6, 9, 15))
        for spec in ("every 5 seconds", "in 0 minutes", "at 2020-01-01 09:00", "every day at 25:99", "some time"):
            with self.assertRaises(ValueError):
                self.store.create(spec, "test")
        with self.assertRaises(ValueError):
            self.store.create("in 1 minute", "bad\nmessage")

    def test_intent_and_commands(self):
        intent = route_intent("Ripley, remind me in 10 minutes to check the oven.")
        self.assertEqual(intent.tool, "reminder.create")
        self.assertEqual(intent.arguments, {"schedule": "in 10 minutes", "message": "check the oven."})
        self.assertEqual(route_intent("remind me eventually to check").tool, "reminder.help")
        self.assertIsNone(route_intent("Don't remind me in 2 minutes to check"))
        self.assertEqual(parse_command("/remind every day at 09:00 | check calendar"),
                         {"type": "reminder.create", "schedule": "every day at 09:00", "message": "check calendar"})
        self.assertEqual(parse_command("/ack abc"), {"type": "reminder.ack", "id": "abc"})


class GatewayReminderTests(unittest.TestCase):
    def test_schedule_background_without_client_and_reconnect(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "db.sqlite"
            now = [datetime(2026, 12, 26, 21, 42, tzinfo=timezone.utc)]
            clock = lambda: now[0]
            brain = FakeBrain()
            headers = {"Authorization": "Bearer key"}
            with TestClient(gateway.create_app("key", path, brain=brain, clock=clock)) as client:
                with client.websocket_connect("/ws", headers=headers) as ws:
                    self.assertEqual(ws.receive_json()["reminders"], "inbox-v1")
                    ws.send_json({"type": "chat", "text": "Remind me in 5 seconds to check the kettle"})
                    self.assertEqual(ws.receive_json()["state"], "thinking")
                    self.assertIn("Reminder set", ws.receive_json()["text"])
                    self.assertEqual(ws.receive_json()["type"], "text.done")
                    self.assertEqual(ws.receive_json()["state"], "idle")
                    ws.send_json({"type": "reset"})
                    self.assertTrue(ws.receive_json()["history_reset"])
                self.assertEqual(brain.calls, [])
                now[0] += timedelta(seconds=10)
                # Wait for the independent scheduler, without a client connected.
                import time
                deadline = time.monotonic() + 3
                while not ReminderStore(path, clock=lambda: now[0].timestamp()).inbox() and time.monotonic() < deadline:
                    time.sleep(0.02)
                self.assertTrue(ReminderStore(path, clock=lambda: now[0].timestamp()).inbox())
            with TestClient(gateway.create_app("key", path, brain=brain, clock=clock)) as client:
                with client.websocket_connect("/ws", headers=headers) as ws:
                    ws.receive_json()
                    ws.send_json({"type": "reminder.inbox"})
                    report = ws.receive_json()
                    self.assertEqual(report["items"][0]["message"], "check the kettle")
                    ws.receive_json()
                    ws.send_json({"type": "reminder.ack", "id": report["items"][0]["id"]})
                    self.assertIn("acknowledged", ws.receive_json()["text"])
                    ws.receive_json()
                    ws.receive_json()
                    ws.send_json({"type": "reminder.inbox"})
                    self.assertEqual(ws.receive_json()["items"], [])
                    ws.receive_json()
            self.assertFalse(SQLiteHistory(path).recent(10))


class DeviceReminderTests(unittest.IsolatedAsyncioTestCase):
    async def test_poll_is_independent_and_preserves_chat_and_cached_inbox(self):
        notice = {"id": "abc", "message": "private reminder", "due": "tomorrow", "occurrences": 1}
        started, release = asyncio.Event(), asyncio.Event()

        async def handler(ws):
            await ws.send(json.dumps({"type": "state", "state": "idle", "reminders": "inbox-v1"}))
            async for raw in ws:
                msg = json.loads(raw)
                if msg["type"] == "reminder.inbox":
                    started.set()
                    await release.wait()
                    await ws.send(json.dumps({"type": "reminder.inbox", "items": [notice]}))
                else:
                    await ws.send(json.dumps({"type": "text.delta", "text": "chat reply"}))
                await ws.send(json.dumps({"type": "state", "state": "idle"}))

        async with serve(handler, "127.0.0.1", 0) as server:
            port = server.sockets[0].getsockname()[1]
            screen = RecordingScreen()
            connection = GatewayConnection(f"ws://127.0.0.1:{port}", "key", screen, background=True)
            device = DeviceServer(connection)
            network = asyncio.create_task(connection.maintain())
            local = await asyncio.start_server(device.handle, "127.0.0.1", 0)
            local_port = local.sockets[0].getsockname()[1]

            async def request(cmd):
                reader, writer = await asyncio.open_connection("127.0.0.1", local_port)
                writer.write((json.dumps({"command": cmd}) + "\n").encode())
                await writer.drain()
                result = [json.loads(line) for line in (await reader.read()).splitlines()]
                writer.close()
                await writer.wait_closed()
                return result

            try:
                await wait_until(lambda: connection.socket is not None)
                with redirect_stdout(io.StringIO()) as journal:
                    poll = asyncio.create_task(device.refresh_notifications())
                    await asyncio.wait_for(started.wait(), 2)
                    chat = asyncio.create_task(request("Hello"))
                    await wait_until(lambda: device.user_busy)
                    release.set()
                    await poll
                    self.assertEqual((await chat)[0]["text"], "chat reply")
                self.assertNotIn("private reminder", journal.getvalue())
                self.assertEqual((await request("/notifications"))[0]["items"], [notice])
                connection.offline(connection.socket)
                self.assertTrue((await request("/notifications"))[0]["cached"])
            finally:
                release.set()
                local.close()
                await local.wait_closed()
                network.cancel()
                await asyncio.gather(network, return_exceptions=True)

    async def test_face_indicator_and_exit(self):
        screen = FaceScreen(Mock())
        screen.set_status("Ready")
        screen.set_notifications(1)
        self.assertEqual(screen.frame().getpixel((116, 12)), (255, 183, 65))
        screen.set_notifications(0)
        self.assertNotEqual(screen.frame().getpixel((116, 12)), (255, 183, 65))
