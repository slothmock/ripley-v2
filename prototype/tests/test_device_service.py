import asyncio
import io
import json
import os
import socket
import stat
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

from websockets.asyncio.server import serve
from device_ipc import SocketLease
from device_service import DeviceServer, serve_device
from pi_client import GatewayConnection
from console_client import submit
from test_pi_client import RecordingScreen, wait_until


def unix_available():
    if os.name != "posix":
        return False
    try:
        with socket.socket(socket.AF_UNIX):
            return True
    except OSError:
        return False


class DeviceTests(unittest.IsolatedAsyncioTestCase):
    use_unix = False

    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "device.sock"
        if self.use_unix:
            self.lease = SocketLease(self.path)
            self.lease.__enter__()
            self.addCleanup(self.lease.__exit__, None, None, None)
        self.screen = RecordingScreen()
        self.stop = asyncio.Event()
        self.messages = []
        self.auth = []
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        self.gateway = await serve(self.gateway_handler, "127.0.0.1", 0)
        self.port = self.gateway.sockets[0].getsockname()[1]
        url = f"ws://127.0.0.1:{self.port}"
        if self.use_unix:
            self.service = asyncio.create_task(serve_device(
                url, "test-key", self.screen, self.path, self.stop,
                retry_initial=0.02, retry_max=0.08,
            ))
        else:
            # Exercise the exact IPC request handler over a loopback stream
            # where the test environment prohibits AF_UNIX socket creation.
            connection = GatewayConnection(url, "test-key", self.screen,
                                           retry_initial=0.02, retry_max=0.08, background=True)
            self.device = DeviceServer(connection)
            self.local = await asyncio.start_server(self.device.handle, "127.0.0.1", 0)
            self.local_port = self.local.sockets[0].getsockname()[1]
            self.service = asyncio.create_task(connection.maintain())
        await wait_until(lambda: "Ready" in self.screen.states)

    async def asyncTearDown(self):
        self.release.set()
        self.stop.set()
        if self.use_unix:
            await asyncio.wait_for(self.service, 3)
        else:
            self.local.close()
            await self.local.wait_closed()
            self.service.cancel()
            await asyncio.gather(self.service, return_exceptions=True)
        self.gateway.close()
        await self.gateway.wait_closed()

    async def gateway_handler(self, ws):
        self.auth.append(ws.request.headers["Authorization"])
        await ws.send(json.dumps({"type": "state", "state": "idle", "history": "persistent"}))
        async for raw in ws:
            message = json.loads(raw)
            self.messages.append(message)
            if message["type"] == "reset":
                await ws.send(json.dumps({"type": "state", "state": "idle", "history_reset": True}))
                continue
            await ws.send(json.dumps({"type": "state", "state": "thinking"}))
            if message.get("text") == "slow":
                self.started.set()
                await self.release.wait()
            if message.get("text") == "interrupt":
                await ws.close()
                return
            await ws.send(json.dumps({"type": "text.delta", "text": "private reply"}))
            await ws.send(json.dumps({"type": "state", "state": "idle"}))

    async def request(self, command):
        if self.use_unix:
            reader, writer = await asyncio.open_unix_connection(str(self.path))
        else:
            reader, writer = await asyncio.open_connection("127.0.0.1", self.local_port)
        writer.write((json.dumps({"command": command}) + "\n").encode())
        await writer.drain()
        return reader, writer

    async def events(self, command):
        reader, writer = await self.request(command)
        try:
            return [json.loads(line) for line in (await asyncio.wait_for(reader.read(), 3)).splitlines()]
        finally:
            writer.close()
            await writer.wait_closed()

    async def test_console_sessions_share_gateway_and_reset(self):
        if self.use_unix:
            self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), 0o600)
        with redirect_stdout(io.StringIO()) as journal:
            result = await self.events("private prompt")
            self.assertEqual(result[1]["text"], "private reply")
            self.assertEqual((await self.events("/status"))[0],
                             {"type": "device.status", "connected": True, "busy": False})
            await self.events("/reset")
        self.assertNotIn("private", journal.getvalue())
        self.assertEqual(self.auth, ["Bearer test-key"])
        self.assertEqual(self.messages, [{"type": "chat", "text": "private prompt"}, {"type": "reset"}])
        self.assertIn("Reset", self.screen.states)
        if self.use_unix:
            with redirect_stdout(io.StringIO()) as console:
                await submit(self.path, "another")
            self.assertIn("Ripley: private reply", console.getvalue())

    async def test_busy_and_abandoned_console(self):
        reader, writer = await self.request("slow")
        await asyncio.wait_for(self.started.wait(), 2)
        self.assertEqual(json.loads(await reader.readline())["state"], "thinking")
        self.assertTrue((await self.events("/status"))[0]["busy"])
        self.assertIn("busy", (await self.events("second"))[0]["message"])
        writer.close()
        await writer.wait_closed()
        self.release.set()
        for _ in range(100):
            if not (await self.events("/status"))[0]["busy"]:
                break
            await asyncio.sleep(0.01)
        result = await self.events("third")
        self.assertEqual(result[1]["text"], "private reply")
        self.assertEqual([m["text"] for m in self.messages], ["slow", "third"])
        self.assertEqual(len(self.auth), 1)

    async def test_reconnect_without_console_and_no_replay(self):
        self.gateway.close()
        await self.gateway.wait_closed()
        await wait_until(lambda: self.screen.states[-1] == "Offline")
        self.assertFalse((await self.events("/status"))[0]["connected"])
        self.assertIn("not sent", (await self.events("offline"))[0]["message"])
        self.gateway = await serve(self.gateway_handler, "127.0.0.1", self.port)
        await wait_until(lambda: self.screen.states[-1] == "Ready")
        result = await self.events("interrupt")
        self.assertTrue(any("Not resent" in e.get("message", "") for e in result))
        await wait_until(lambda: self.screen.states[-1] == "Ready")
        await self.events("after reconnect")
        self.assertEqual([m["text"] for m in self.messages], ["interrupt", "after reconnect"])

    async def test_invalid_commands_stay_local(self):
        for command in ("", "x" * 2001, "/help", "/exit", "/remember"):
            self.assertEqual((await self.events(command))[0]["type"], "error")
        self.assertFalse(self.messages)
        self.assertTrue((await self.events("/status"))[0]["connected"])


@unittest.skipUnless(unix_available(), "UNIX sockets unavailable")
class UnixDeviceTests(DeviceTests):
    use_unix = True


@unittest.skipUnless(unix_available(), "UNIX sockets unavailable")
class LeaseTests(unittest.TestCase):
    def test_lock_stale_and_non_socket(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "device.sock"
            with socket.socket(socket.AF_UNIX) as sock:
                sock.bind(str(path))
            with SocketLease(path):
                self.assertFalse(path.exists())
                with socket.socket(socket.AF_UNIX) as sock:
                    sock.bind(str(path))
                    with self.assertRaisesRegex(RuntimeError, "already running"):
                        with SocketLease(path):
                            pass
                    self.assertTrue(path.exists())
            self.assertFalse(path.exists())
            path.write_text("do not remove")
            with self.assertRaisesRegex(RuntimeError, "non-socket"):
                with SocketLease(path):
                    pass
            self.assertEqual(path.read_text(), "do not remove")
