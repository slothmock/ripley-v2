"""Ripley Pi client: console chat and an animated, gateway-driven TFT face."""

import argparse
import asyncio
import json
import os
import threading
import time
from contextlib import suppress

from websockets.asyncio.client import connect
from websockets.exceptions import InvalidURI, WebSocketException
from core.speech_stream import STREAM_VERSION


STATUSES = {
    "Connecting": "thinking",
    "Ready": "neutral",
    "Reset": "neutral",
    "Thinking": "thinking",
    "Listening": "neutral",
    "Speaking": "replying",
    "Confirming": "thinking",
    "Replying": "replying",
    "Offline": "error",
    "Error": "error",
}


class FaceScreen:
    """Map client status to local expressions; never display conversation text."""

    def __init__(self, display, *, fps=15, clock=time.monotonic):
        from face import Face

        self.display = display
        self.clock = clock
        self.fps = fps
        self.face = Face("thinking", clock=clock)
        self._status = "Connecting"
        self._neutral_at = None
        self._notification_count = 0
        self._notification_glance_until = None
        self._notification_looking_at_dot = False
        self._reset_until = 0
        self._wake_armed = False

    def set_wake_armed(self, armed):
        self._wake_armed = bool(armed)

    def set_notifications(self, count):
        self._notification_count = count
        if not count:
            self._notification_glance_until = None

    def _notification_gaze(self, now, attention):
        """Alternate a short glance with a longer, forward-facing pause."""
        if not attention:
            self._notification_glance_until = None
            self._notification_looking_at_dot = False
            return None
        if self._notification_glance_until is None:
            self._notification_looking_at_dot = True
        elif now >= self._notification_glance_until:
            self._notification_looking_at_dot = not self._notification_looking_at_dot
        else:
            return (10.0, -16.0) if self._notification_looking_at_dot else (0.0, 0.0)
        # Jitter the pauses, rather than moving like a fixed metronome.
        pause = (self.face.rng.uniform(0.9, 1.4) if self._notification_looking_at_dot
                 else self.face.rng.uniform(3.0, 6.0))
        self._notification_glance_until = now + pause
        return (10.0, -16.0) if self._notification_looking_at_dot else (0.0, 0.0)

    def set_status(self, status):
        expression = STATUSES[status]
        if status != "Ready":
            self._notification_glance_until = None
        if status == "Reset":
            from face import RESET_DURATION
            self._reset_until = self.clock() + RESET_DURATION
            self._neutral_at = None
            self.face.set_expression("neutral")
            self.face.play_effect("reset")
            self._status = status
            return
        if status != "Ready" or self._status != "Reset":
            self.face.cancel_effect()
        # Give even a very fast streamed reply time to be visible.
        if status == "Ready" and self._status in ("Replying", "Speaking"):
            self._neutral_at = self.clock() + 0.6
        else:
            self._neutral_at = None
            self.face.set_expression(expression)
        self._status = status

    def frame(self):
        now = self.clock()
        if self._neutral_at is not None and now >= self._neutral_at:
            self._neutral_at = None
            self.face.set_expression("neutral")
        attention = bool(self._notification_count and self._status in ("Ready", "Reset")
                         and now >= self._reset_until and self._neutral_at is None)
        self.face.set_gaze_target(self._notification_gaze(now, attention))
        frame = self.face.render(now)
        if self._notification_count and self._status in ("Ready", "Reset") and now >= self._reset_until:
            from PIL import ImageDraw
            ImageDraw.Draw(frame).ellipse((112, 8, 120, 16), fill=(255, 183, 65))
        if self._wake_armed or self._status in ("Listening", "Confirming"):
            from PIL import ImageDraw
            color = (154, 175, 255) if self._wake_armed else (84, 230, 186) if self._status == "Listening" else (255, 183, 65)
            ImageDraw.Draw(frame).ellipse((8, 8, 16, 16), fill=color)
        return frame

    async def finish_exit(self):
        from face import EXIT_DURATION

        self._neutral_at = None
        self.set_notifications(0)
        self.face.set_gaze_target(None)
        self.face.play_effect("exit")
        await asyncio.sleep(EXIT_DURATION)
        # Send the final black frame even if the animation loop missed it.
        try:
            self.display.image(self.frame())
        except Exception as exc:
            print(f"\n[Display shutdown failed: {exc}]", flush=True)

    async def animate(self, *, raise_on_error=False):
        # Separate task: blinking and gaze continue during inference and input.
        try:
            while True:
                start = self.clock()
                self.display.image(self.frame())
                await asyncio.sleep(max(0, 1 / self.fps - (self.clock() - start)))
        except Exception as exc:
            # A display fault should not stop text chat.
            print(f"\n[Display stopped: {exc}]", flush=True)
            if raise_on_error:
                raise


class TerminalOnly:
    """Test networking without importing Pillow or claiming GPIO."""

    def set_status(self, status):
        pass


def parse_command(prompt):
    """Only literal console commands become memory operations."""
    command, _, argument = prompt.partition(" ")
    command = command.lower()
    argument = argument.strip()
    if command == "/runtime":
        section = argument.lower() or "status"
        if section not in ("status", "capabilities", "tasks", "notifications", "permissions", "metrics"):
            raise ValueError("Usage: /runtime [status|capabilities|tasks|notifications|permissions|metrics]")
        return {"type": "runtime.inspect", "section": section}
    if command == "/task":
        parts = [part.strip() for part in argument.split("|", 2)]
        if len(parts) != 3 or not all(parts):
            raise ValueError("Usage: /task schedule | tool | argument")
        return {"type": "task.propose", "schedule": parts[0], "tool": parts[1], "argument": parts[2]}
    if command in ("/approve-task", "/reject-task", "/revoke-task", "/task-run"):
        if not argument:
            raise ValueError(f"Usage: {command} ID")
        kind = {"/approve-task": "task.approve", "/reject-task": "task.reject",
                "/revoke-task": "task.revoke", "/task-run": "task.runs"}[command]
        return {"type": kind, "id": argument}
    if command in ("/tasks", "/task-runs"):
        if argument:
            raise ValueError(f"Usage: {command}")
        return {"type": "task.list" if command == "/tasks" else "task.runs"}
    if command == "/remind":
        spec, sep, message = argument.partition("|")
        if not sep or not spec.strip() or not message.strip():
            raise ValueError("Usage: /remind schedule | message")
        return {"type": "reminder.create", "schedule": spec.strip(), "message": message.strip()}
    if command in ("/reminders", "/notifications"):
        if argument:
            raise ValueError(f"Usage: {command}")
        return {"type": "reminder.list" if command == "/reminders" else "reminder.inbox"}
    if command in ("/cancel-reminder", "/ack"):
        if not argument:
            raise ValueError(f"Usage: {command} ID")
        return {"type": "reminder.cancel" if command == "/cancel-reminder" else "reminder.ack",
                "id": argument}
    if command == "/remember":
        key, separator, value = argument.partition("=")
        if not separator or not key.strip() or not value.strip():
            raise ValueError("Usage: /remember key = value")
        return {"type": "memory.remember", "key": key.strip(), "value": value.strip()}
    if command == "/memories":
        if argument:
            raise ValueError("Usage: /memories")
        return {"type": "memory.list"}
    if command == "/forget":
        if not argument:
            raise ValueError("Usage: /forget key")
        return {"type": "memory.forget", "key": argument}
    if command in ("/approve", "/reject"):
        if not argument:
            raise ValueError(f"Usage: {command} proposal_id")
        return {"type": "memory." + command[1:], "id": argument}
    if command == "/proposals":
        if argument:
            raise ValueError("Usage: /proposals")
        return {"type": "memory.proposals"}
    if command == "/verify":
        key, separator, remainder = argument.partition("=")
        statement, divider, reference = remainder.rpartition("|")
        if not separator or not divider or not all(part.strip() for part in (key, statement, reference)):
            raise ValueError("Usage: /verify key = statement | source reference")
        return {"type": "knowledge.verify", "key": key.strip(),
                "statement": statement.strip(), "reference": reference.strip()}
    if command == "/knowledge":
        if argument:
            raise ValueError("Usage: /knowledge")
        return {"type": "knowledge.list"}
    if command == "/unverify":
        if not argument:
            raise ValueError("Usage: /unverify key")
        return {"type": "knowledge.remove", "key": argument}
    if command == "/research":
        if not argument:
            raise ValueError("Usage: /research public question")
        return {"type": "research", "query": argument}
    if command == "/researches":
        if argument:
            raise ValueError("Usage: /researches")
        return {"type": "research.list"}
    if command in ("/approve-knowledge", "/reject-knowledge"):
        if not argument:
            raise ValueError(f"Usage: {command} research_id")
        return {"type": "research.approve" if command == "/approve-knowledge" else "research.reject",
                "id": argument}
    if command == "/reset" and not argument:
        return {"type": "reset"}
    return {"type": "chat", "text": prompt}


def print_memory_result(event):
    action = event.get("action")
    if action == "remember":
        item = event["item"]
        verb = "Updated" if event.get("replaced") else "Saved"
        print(f"[{verb} approved memory: {item['key']} = {item['value']}]")
    elif action == "list":
        items = event.get("items", [])
        if not items:
            print("[No approved memories.]")
        else:
            print("Approved memories (user-reported):")
            for item in items:
                print(f"  {item['key']} = {item['value']}  ({item['approved_at']})")
    elif action == "forget":
        if event.get("removed"):
            print(f"[Removed approved memory: {event['key']}]")
        else:
            print(f"[No approved memory with key: {event['key']}]")
    elif action == "rejected":
        print(f"[Rejected memory proposal: {event['id']}]")
    elif action == "proposals":
        items = event.get("items", [])
        if not items:
            print("[No pending memory proposals.]")
        for item in items:
            print_proposal(item)
    elif action == "knowledge.verify":
        item = event["item"]
        print(f"[Saved user-reviewed knowledge: {item['key']} = {item['statement']}]")
        print(f"  Source reference: {item['reference']}")
        for evidence in item.get("evidence", []):
            print(f"  {evidence['url']} — {evidence['quote']}")
    elif action == "knowledge.list":
        items = event.get("items", [])
        if not items:
            print("[No reviewed knowledge.]")
        for item in items:
            print(f"  {item['key']} = {item['statement']} | {item['reference']} ({item['reviewed_at']})")
            for evidence in item.get("evidence", []):
                print(f"    {evidence['url']} — {evidence['quote']}")
    elif action == "knowledge.remove":
        print(f"[{'Removed' if event.get('removed') else 'Not found:'} reviewed knowledge: {event['key']}]")
    elif action == "research.list":
        items = event.get("items", [])
        if not items:
            print("[No pending research drafts.]")
        for item in items:
            print_research_draft(item)
    elif action == "research.rejected":
        print(f"[Rejected research draft: {event['id']}]")
    else:
        raise ValueError("Unexpected memory result")


def print_proposal(item):
    print(f"\n[Ripley requests permission to remember: {item['key']} = {item['value']}]")
    print(f"  /approve {item['id']}   or   /reject {item['id']}")


def print_research_draft(draft):
    print(f"\n[Research candidate — not yet approved: {draft['key']}]")
    print(draft["statement"])
    for evidence in draft["evidence"]:
        label = f"[{evidence['source_id']}] " if evidence.get("source_id") else ""
        print(f"  {label}{evidence['title']} | {evidence['url']}")
        print(f"  Excerpt: {evidence['quote']}")
    print("Check that the excerpts and original pages support the claim.")
    print(f"  /approve-knowledge {draft['id']}   or   /reject-knowledge {draft['id']}")


def print_research_result(event):
    print(f"\nResearch: {event['query']}")
    answer = event.get("answer")
    if answer:
        print(f"Ripley: {answer}")
    if event.get("draft"):
        print_research_draft(event["draft"])
    else:
        print(f"[{event.get('reason', 'No evidence-backed candidate.')}]")
        for source in event.get("sources", []):
            label = f"[{source['id']}] " if source.get("id") else ""
            print(f"  {label}{source['title']} | {source['url']}")
            print(f"  Excerpt: {source['excerpt'][:220]}")


def print_reminder_item(item, *, notification=False):
    if notification:
        count = item.get("occurrences", 1)
        suffix = f" ({count} due occurrences)" if count > 1 else ""
        print(f"\n[Reminder] {item['message']} — due {item['due']}{suffix}")
        print(f"  /ack {item['id']}")
    else:
        repeat = f" | repeats: {item['rule']}" if item.get("rule") else ""
        print(f"  {item['id']} | {item['due']} | {item['message']}{repeat}")


def print_reminders(event):
    notification = event["type"] == "reminder.inbox"
    if event.get("cached"):
        print("[Cached notifications; mainframe connection unavailable or refresh pending.]")
    items = event.get("items", [])
    if not items:
        print("[No unread notifications.]" if notification else "[No scheduled reminders.]")
    for item in items:
        print_reminder_item(item, notification=notification)


def print_task(item):
    args = ", ".join(f"{key}={value}" for key, value in item["args"].items())
    print(f"  {item['id']} | {item['status']} | {item['tool']} ({args}) | {item['schedule']}")
    if item["status"] == "pending":
        print(f"    Up to {item['remaining']} run(s) within 30 days of approval; proposal expires {item['proposal_expires']}.")
        if item["tool"] == "research":
            print("    The exact query above will be sent to the external Tavily search provider on each run.")
        print(f"    /approve-task {item['id']} or /reject-task {item['id']}")
    elif item["status"] == "active":
        print(f"    Next: {item['due']} | Remaining: {item['remaining']} | Expires: {item['expires']}")
        print(f"    /revoke-task {item['id']}")


def print_task_event(event):
    kind = event["type"]
    if kind in ("task.proposal", "task.approved"):
        print("\n[Task proposal — not approved]" if kind == "task.proposal" else "\n[Task permission approved]")
        print_task(event["item"])
    elif kind == "task.list":
        print("[No task permissions.]" if not event["items"] else "Task permissions:")
        for item in event["items"]:
            print_task(item)
    elif kind == "task.runs":
        if not event["items"]:
            print("[No matching task runs.]")
        for item in event["items"]:
            print(f"  {item['id']} | {item['status']} | {item['tool']} | {item['started']}")
            if event.get("detail"):
                print(f"    Task: {item['task_id']} | Due: {item['due']} | Finished: {item['finished']}")
                for key, value in item["args"].items():
                    print(f"    {key}: {value}")
            if event.get("detail") and item["result"]:
                result = item["result"]
                reports = [e for e in result["events"] if e["type"] == "research.result"]
                if reports:
                    for report in reports:
                        print_research_result(report)
                    print("[Research approval IDs may expire or be lost on gateway restart; rerun manually if needed.]")
                else:
                    print(result["answer"])
            elif not event.get("detail"):
                print(f"    /task-run {item['id']}")


async def receive_turn(socket, screen, *, emit=None, local_output=True):
    """Receive a sequential turn; optionally relay events without logging content."""
    failed = False
    printed = False
    thinking = False
    try:
        while True:
            event = json.loads(await socket.recv())
            if not isinstance(event, dict):
                raise ValueError("Expected a JSON object from the gateway")
            kind = event.get("type")
            done = False
            if kind == "state":
                state = event.get("state")
                if state == "thinking":
                    thinking = True
                    screen.set_status("Thinking")
                elif state == "idle":
                    reset = event.get("history_reset") is True and not failed
                    screen.set_status("Error" if failed else "Reset" if reset else "Ready")
                    if reset and local_output:
                        print("[Saved conversation cleared.]", flush=True)
                    done = True
            elif kind == "text.delta":
                chunk = event.get("text", "")
                if chunk:
                    if not printed:
                        screen.set_status("Replying")
                        if local_output:
                            print("Ripley: ", end="", flush=True)
                        printed = True
                    if local_output:
                        print(chunk, end="", flush=True)
            elif kind == "memory.result" and local_output:
                print_memory_result(event)
            elif kind == "memory.proposal" and local_output:
                print_proposal(event)
            elif kind == "research.result":
                screen.set_status("Replying")
                if local_output:
                    print_research_result(event)
            elif kind in ("task.proposal", "task.approved", "task.list", "task.runs") and local_output:
                print_task_event(event)
            elif kind in ("reminder.list", "reminder.inbox") and local_output:
                print_reminders(event)
            elif kind == "device.audio" and local_output:
                print(f"[Audio: {event.get('state', 'unknown')}]")
                if event.get("error"):
                    print(f"[Audio error] {event['error']}")
                if event.get("draft"):
                    print(f"Transcript: {event['draft']}")
                    print("Use /voice-confirm to submit or /voice-cancel to discard.")
            elif kind == "device.status" and local_output:
                print(f"[Device: {'online' if event.get('connected') else 'offline'}; "
                      f"{'busy' if event.get('busy') else 'idle'}]")
            elif kind == "error":
                if printed and local_output:
                    print()
                printed = False
                failed = True
                if local_output:
                    print(f"[Error] {event.get('message', 'Request failed')}")
                screen.set_status("Error")
                # Validation errors have no trailing idle event.
                done = not thinking
            if emit is not None:
                await emit(event)
            if done:
                return
    finally:
        if printed and local_output:
            print()


async def read_prompt():
    """One cancellable console read; a blocked stdin must not keep the process alive."""
    loop = asyncio.get_running_loop()
    result = loop.create_future()

    def deliver(value, error):
        if not result.done():
            if error is not None:
                result.set_exception(error)
            else:
                result.set_result(value)

    def worker():
        try:
            value, error = input("\nYou: "), None
        except Exception as exc:
            value, error = None, exc
        try:
            loop.call_soon_threadsafe(deliver, value, error)
        except RuntimeError:
            # The application already exited while stdin was blocked.
            pass

    threading.Thread(target=worker, daemon=True).start()
    return await result


class GatewayConnection:
    """Own transport lifetime independently of console input and animation."""

    def __init__(self, url, key, screen, *, retry_initial=1, retry_max=30, background=False, audio=False):
        self.background = background
        self.audio_requested = audio
        self.audio_supported = False
        self.reminders_supported = False
        self.url = url
        self.key = key
        self.screen = screen
        self.socket = None
        self.retry_initial = retry_initial
        self.retry_max = retry_max

    def offline(self, socket):
        # An old connection must never overwrite a newly connected session.
        if self.socket is socket:
            self.socket = None
            self.reminders_supported = False
            self.audio_supported = False
            self.screen.set_status("Offline")

    async def maintain(self):
        delay = self.retry_initial
        connected_once = False
        self.screen.set_status("Connecting")
        while True:
            socket = None
            try:
                async with connect(
                    self.url,
                    additional_headers={
                        "Authorization": f"Bearer {self.key}",
                        **({"X-Ripley-Audio": "wav-v1", "X-Ripley-Audio-Mode": "continuous-v1",
                            "X-Ripley-Audio-Stream": STREAM_VERSION}
                           if self.audio_requested else {}),
                        "X-Ripley-Client": "pi-service" if self.background else "standalone",
                        "X-Ripley-Display": ("enabled" if isinstance(self.screen, FaceScreen) else
                                             "disabled" if isinstance(self.screen, TerminalOnly) else "unknown"),
                    },
                    proxy=None,
                    max_size=1_048_576,
                    open_timeout=10,
                    ping_interval=10,
                    ping_timeout=10,
                    close_timeout=2,
                ) as socket:
                    initial = json.loads(await asyncio.wait_for(socket.recv(), timeout=10))
                    if (not isinstance(initial, dict) or initial.get("type") != "state"
                            or initial.get("state") != "idle"):
                        raise ValueError("Unexpected handshake from Ripley gateway")
                    if self.audio_requested:
                        try:
                            capabilities = json.loads(await asyncio.wait_for(socket.recv(), timeout=3))
                            if not isinstance(capabilities, dict) or capabilities.get("type") != "audio.capabilities":
                                raise ValueError("Unexpected audio handshake")
                            self.audio_supported = (capabilities.get("enabled") is True
                                                    and capabilities.get("continuous") is True)
                        except (TimeoutError, ValueError):
                            # Older gateways do not advertise audio. Preserve text service
                            # by reconnecting without audio negotiation until restart.
                            self.audio_requested = False
                            self.audio_supported = False
                            raise ValueError("Audio negotiation unavailable; reconnecting in text mode")
                    self.socket = socket
                    self.reminders_supported = initial.get("reminders") == "inbox-v1"
                    self.screen.set_status("Ready")
                    if connected_once:
                        if initial.get("history") == "persistent":
                            print("\n[Ripley reconnected. Persistent history enabled.]", flush=True)
                        else:
                            print("\n[Ripley reconnected. Starting a new conversation.]", flush=True)
                    else:
                        print("\nRipley connected." if self.background else
                              "\nRipley connected. Use /help for commands.", flush=True)
                    connected_once = True
                    delay = self.retry_initial
                    await socket.wait_closed()
                    self.offline(socket)
                    print("\n[Mainframe connection lost.]", flush=True)
            except asyncio.CancelledError:
                # Intentional client shutdown is not a connection fault.
                if self.socket is socket:
                    self.socket = None
                raise
            except InvalidURI:
                # A malformed URL cannot be fixed by retrying.
                raise
            except (OSError, TimeoutError, WebSocketException, ValueError) as exc:
                print(f"\n[Mainframe unavailable: {exc}]", flush=True)
            finally:
                if socket is not None:
                    self.offline(socket)

            self.screen.set_status("Offline")
            suffix = "" if self.background else " /exit to quit."
            print(f"[Reconnecting in {delay:g}s.{suffix}]", flush=True)
            await asyncio.sleep(delay)
            delay = min(delay * 2, self.retry_max)


class SessionScreen:
    """Ignore late events from a socket that has already been replaced."""

    def __init__(self, connection, socket):
        self.connection = connection
        self.socket = socket

    def set_status(self, status):
        if self.connection.socket is self.socket:
            self.connection.screen.set_status(status)


def print_help():
    print("/remember key = value   Approve or replace a memory\n"
                  "/memories             List approved memories\n"
                  "/forget key           Remove an approved memory\n"
                  "/proposals            List pending memory requests\n"
                  "/approve ID           Save an exact proposed memory\n"
                  "/reject ID            Discard a memory request\n"
                  "/verify key = statement | reference   Add user-reviewed knowledge\n"
                  "/knowledge            List reviewed knowledge\n"
                  "/unverify key         Remove reviewed knowledge\n"
                  "/research question    Search public web sources and check evidence\n"
                  "/researches           List pending research drafts\n"
                  "/approve-knowledge ID Approve a research draft\n"
                  "/reject-knowledge ID  Reject a research draft\n"
                  "/runtime [section]    Inspect live runtime or mainframe metrics\n"
                  "/task schedule | tool | argument   Propose a scheduled tool\n"
                  "/tasks                List task permissions\n"
                  "/approve-task ID      Grant exact, bounded permission\n"
                  "/reject-task ID       Reject a proposal\n"
                  "/revoke-task ID       Stop future task runs\n"
                  "/task-runs            Recent execution audit\n"
                  "/task-run ID          Inspect one execution result\n"
                  "/remind schedule | message   Create a reminder\n"
                  "/reminders            List active reminders\n"
                  "/cancel-reminder ID   Cancel a future reminder\n"
                  "/notifications        List unread notifications\n"
                  "/ack ID               Acknowledge a notification\n"
                  "/reset                Clear chat (keep memory, knowledge and reminders)\n"
                  "/exit                 Disconnect")


async def console_loop(connection, prompt_reader=read_prompt):
    while True:
        try:
            prompt = (await prompt_reader()).strip()
        except EOFError:
            return
        if not prompt:
            continue
        if prompt.lower() == "/exit":
            return
        if prompt.lower() == "/help":
            print_help()
            continue
        socket = connection.socket
        if socket is None:
            print("[Offline: message not sent. Try again after reconnection.]", flush=True)
            continue
        try:
            if len(prompt) > 2000:
                raise ValueError("Message must be 2000 characters or fewer.")
            message = parse_command(prompt)
        except ValueError as exc:
            print(f"[Error] {exc}")
            connection.screen.set_status("Error")
            continue
        try:
            await socket.send(json.dumps(message))
            await receive_turn(socket, SessionScreen(connection, socket))
        except (OSError, TimeoutError, WebSocketException, ValueError) as exc:
            # Never replay a turn automatically: the server may have received it.
            print(f"[Turn interrupted: {exc}. Not resent.]", flush=True)
            connection.offline(socket)
            await socket.close()


async def run(url, key, screen, *, prompt_reader=read_prompt,
              retry_initial=1, retry_max=30):
    connection = GatewayConnection(
        url, key, screen, retry_initial=retry_initial, retry_max=retry_max
    )
    network = asyncio.create_task(connection.maintain())
    console = asyncio.create_task(console_loop(connection, prompt_reader))
    try:
        done, _ = await asyncio.wait(
            (network, console), return_when=asyncio.FIRST_COMPLETED
        )
        for task in done:
            task.result()
    finally:
        network.cancel()
        console.cancel()
        await asyncio.gather(network, console, return_exceptions=True)


async def run_with_display(url, key, fps):
    from tft import TFTDisplay

    with TFTDisplay() as display:
        screen = FaceScreen(display, fps=fps)
        animation = asyncio.create_task(screen.animate())
        try:
            await run(url, key, screen)
        except asyncio.CancelledError:
            await screen.finish_exit()
            raise
        except Exception:
            screen.set_status("Offline")
            # Leave the failure expression visible before releasing GPIO.
            await asyncio.sleep(0.45)
            raise
        else:
            await screen.finish_exit()
        finally:
            animation.cancel()
            with suppress(asyncio.CancelledError):
                await animation


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", default=os.environ.get("RIPLEY_GATEWAY_URL"))
    parser.add_argument("--no-display", action="store_true")
    parser.add_argument("--fps", type=int, choices=range(5, 31), default=15, metavar="5-30")
    args = parser.parse_args()
    key = os.environ.get("RIPLEY_DEVICE_KEY", "").strip()
    if not args.url or not key:
        parser.error("Set RIPLEY_GATEWAY_URL and RIPLEY_DEVICE_KEY.")
    try:
        if args.no_display:
            asyncio.run(run(args.url, key, TerminalOnly()))
        else:
            asyncio.run(run_with_display(args.url, key, args.fps))
    except (OSError, TimeoutError, WebSocketException, RuntimeError, ValueError) as exc:
        print(f"Ripley client failed: {exc}")
        raise SystemExit(1)
    except KeyboardInterrupt:
        print("\nDisconnected.")


if __name__ == "__main__":
    main()
