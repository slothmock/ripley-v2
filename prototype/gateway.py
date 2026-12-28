"""Authenticated local WebSocket gateway with a durable companion transcript."""

import asyncio
import hmac
import logging
import os
import sqlite3
from dataclasses import asdict
from contextlib import aclosing, asynccontextmanager
from json import JSONDecodeError
from pathlib import Path

from fastapi import FastAPI, WebSocket, WebSocketDisconnect

from core.conversation import ContextBudgetError, Conversation
from core.history import SQLiteHistory
from core.memory import SQLiteMemory, normalize_key
from core.knowledge import SQLiteKnowledge
from core.proposals import PendingProposals
from core.research import TavilySearch, ResearchError, PendingResearch, draft_payload
from core.intent import route_intent
from core.tools import build_registry, ToolError
from core.reminders import ReminderStore
from core.automation import AutomationStore
from core.runtime import RuntimeState, SystemSampler, SAMPLE_INTERVAL
from core.audio import SpeechService, configured_speech, decode_input, send_audio
from core.voice_policy import requires_confirmation
from core.speech_stream import SentenceSpeech, STREAM_VERSION


logger = logging.getLogger(__name__)
ROOT = Path(__file__).resolve().parent
DEFAULT_HISTORY = ROOT / "data" / "history.sqlite3"


def create_app(device_key: str, history_path: Path = DEFAULT_HISTORY, *, brain=None, search_provider=None, clock=None, metrics_sampler=None, speech_backend=None):
    if not device_key:
        raise RuntimeError("Set RIPLEY_DEVICE_KEY before starting the gateway.")

    @asynccontextmanager
    async def lifespan(api):
        # One companion, one durable history and one shared serialization lock.
        # Fail at startup if we cannot open the history; never silently forget.
        backend = speech_backend if speech_backend is not None else configured_speech()
        api.state.speech = SpeechService(backend) if backend is not None else None
        history = SQLiteHistory(history_path)
        api.state.memory = SQLiteMemory(history_path)
        api.state.knowledge = SQLiteKnowledge(history_path)
        api.state.proposals = PendingProposals()
        api.state.research = PendingResearch()
        api.state.search_provider = search_provider if search_provider is not None else TavilySearch(
            os.getenv("RIPLEY_TAVILY_API_KEY", "").strip()
        )
        api.state.conversation = Conversation(
            brain=brain, history=history, memory_reader=api.state.memory.list,
            knowledge_reader=api.state.knowledge.list,
            runtime_reader=lambda: api.state.runtime.compact(),
        )
        api.state.reminders = ReminderStore(history_path, **({"clock": lambda: clock().timestamp()} if clock else {}))
        api.state.automation = AutomationStore(history_path, **({"clock": lambda: clock().timestamp()} if clock else {}))
        api.state.automation.recover()
        api.state.runtime = RuntimeState(
            history_path, brain=api.state.conversation.brain,
            speech_configured=api.state.speech is not None,
            research_configured=(bool(api.state.search_provider.api_key.strip())
                                 if isinstance(api.state.search_provider, TavilySearch) else True),
            **({"now": clock} if clock is not None else {}),
        )
        api.state.tools = build_registry(
            brain=api.state.conversation.brain, memory=api.state.memory,
            knowledge=api.state.knowledge, proposals=api.state.proposals,
            research=api.state.research, search_provider=api.state.search_provider,
            reminders=api.state.reminders, automation=api.state.automation, runtime=api.state.runtime,
            **({"now": clock} if clock is not None else {}),
        )
        api.state.runtime.tools = api.state.tools.names
        sampler = metrics_sampler if metrics_sampler is not None else SystemSampler()

        async def sample_metrics():
            while True:
                try:
                    api.state.runtime.set_metrics(await asyncio.to_thread(sampler))
                except Exception:
                    # A failed sample must not leave old numbers looking fresh.
                    api.state.runtime.set_metrics(None)
                    logger.warning("Mainframe measurement failed")
                await asyncio.sleep(SAMPLE_INTERVAL)

        async def schedule():
            while True:
                try:
                    api.state.reminders.tick()
                    api.state.runtime.workers["reminders"] = "ready"
                except (sqlite3.Error, ValueError):
                    api.state.runtime.workers["reminders"] = "retrying"
                    logger.exception("Reminder scheduler failed; will retry")
                await asyncio.sleep(1)

        async def automate():
            recover = False
            while True:
                try:
                    if recover:
                        api.state.automation.recover()
                        recover = False
                    await api.state.conversation.execute_scheduled(api.state.tools, api.state.automation)
                    api.state.runtime.workers["automation"] = "ready"
                except (sqlite3.Error, ValueError):
                    # A claim may have survived an unsuccessful result commit;
                    # preserve the at-most-once policy even after DB recovery.
                    recover = True
                    api.state.runtime.workers["automation"] = "retrying"
                    logger.exception("Scheduled task storage failed; will check again")
                await asyncio.sleep(1)

        scheduler = asyncio.create_task(schedule())
        worker = asyncio.create_task(automate())
        monitor = asyncio.create_task(sample_metrics())
        def worker_done(name, task):
            api.state.runtime.workers[name] = "stopped" if task.cancelled() else "failed"
            if not task.cancelled():
                logger.error("%s worker stopped unexpectedly", name)
                task.exception()  # Retrieve the exception without exposing its contents.
        scheduler.add_done_callback(lambda task: worker_done("reminders", task))
        worker.add_done_callback(lambda task: worker_done("automation", task))
        try:
            yield
        finally:
            scheduler.cancel()
            worker.cancel()
            monitor.cancel()
            await asyncio.gather(scheduler, worker, monitor, return_exceptions=True)

    api = FastAPI(title="Ripley Gateway", lifespan=lifespan)

    @api.get("/health")
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    @api.websocket("/ws")
    async def websocket_session(websocket: WebSocket) -> None:
        supplied = websocket.headers.get("authorization", "")
        expected = f"Bearer {device_key}"
        if not hmac.compare_digest(supplied.encode(), expected.encode()):
            await websocket.close(code=1008)
            return

        await websocket.accept()
        api.state.runtime.connect(websocket, websocket.headers.get("x-ripley-client"),
                                  websocket.headers.get("x-ripley-display"),
                                  audio=websocket.headers.get("x-ripley-audio") == "wav-v1")
        conversation = api.state.conversation

        try:
            await websocket.send_json({
                "type": "state", "state": "idle", "history": "persistent", "memory": "explicit",
                "knowledge": "user_reviewed", "proposals": "explicit", "reminders": "inbox-v1",
            })

            # Advertise speech only to clients that explicitly opt in.
            voice_client = websocket.headers.get("x-ripley-audio") == "wav-v1"
            continuous = voice_client and websocket.headers.get("x-ripley-audio-mode") == "continuous-v1"
            sentence_stream = voice_client and websocket.headers.get("x-ripley-audio-stream") == STREAM_VERSION
            pending_transcript = None
            if voice_client:
                capabilities = {"type": "audio.capabilities", "enabled": api.state.speech is not None}
                if continuous:
                    capabilities["continuous"] = True
                if sentence_stream:
                    capabilities["stream"] = STREAM_VERSION
                await websocket.send_json(capabilities)

            while True:
                try:
                    message = await websocket.receive_json()
                except (JSONDecodeError, UnicodeError, KeyError, TypeError):
                    pending_transcript = None
                    await websocket.send_json({
                        "type": "error",
                        "message": "Expected a JSON object.",
                    })
                    continue

                if not isinstance(message, dict):
                    pending_transcript = None
                    await websocket.send_json({
                        "type": "error",
                        "message": "Expected a JSON object.",
                    })
                    continue

                kind = message.get("type")
                # A transcription is eligible for one immediately following
                # automatic turn on this connection, never for replay.
                draft = pending_transcript
                pending_transcript = None
                auto_voice = False
                if kind == "audio.discard" and continuous:
                    await websocket.send_json({"type": "state", "state": "idle"})
                    continue
                if kind == "audio.continue":
                    if (not continuous or not draft or api.state.speech is None
                            or asyncio.get_running_loop().time() > draft[1]
                            or requires_confirmation(draft[0])):
                        await websocket.send_json({"type": "audio.error",
                                                   "message": "No eligible unconfirmed transcript. Confirm actionable requests manually."})
                        await websocket.send_json({"type": "state", "state": "idle"})
                        continue
                    auto_voice = True
                    message = {"type": "chat", "text": draft[0], "audio": True}
                    kind = "chat"
                if kind == "audio.transcribe":
                    if not voice_client or api.state.speech is None:
                        await websocket.send_json({"type": "audio.error", "message": "Voice mode is unavailable."})
                        await websocket.send_json({"type": "state", "state": "idle"})
                        continue
                    try:
                        wav = decode_input(message.get("data"))
                        await websocket.send_json({"type": "state", "state": "transcribing"})
                        transcript = await api.state.speech.transcribe(wav)
                        # Transcription is a draft, not a command or a conversation turn.
                        event = {"type": "audio.transcript", "text": transcript}
                        if continuous:
                            pending_transcript = (transcript, asyncio.get_running_loop().time() + 60) if transcript else None
                            event["requires_confirmation"] = requires_confirmation(transcript)
                        await websocket.send_json(event)
                    except WebSocketDisconnect:
                        raise
                    except ValueError as exc:
                        await websocket.send_json({"type": "audio.error", "message": str(exc)})
                    except Exception:
                        logger.warning("Speech recognition failed")
                        await websocket.send_json({"type": "audio.error", "message": "Speech recognition failed."})
                    await websocket.send_json({"type": "state", "state": "idle"})
                    continue
                # Only authenticated, explicit protocol commands enter this
                # branch. Chat and streamed model output cannot write here.
                if kind in ("memory.remember", "memory.list", "memory.forget",
                            "memory.approve", "memory.reject", "memory.proposals",
                            "knowledge.verify", "knowledge.list", "knowledge.remove",
                            "research.list", "research.approve", "research.reject"):
                    try:
                        if kind == "memory.remember":
                            memory, replaced = api.state.memory.remember(
                                message.get("key"), message.get("value")
                            )
                            result = {"action": "remember", "item": asdict(memory),
                                      "replaced": replaced}
                        elif kind == "memory.list":
                            result = {"action": "list", "items": [
                                asdict(item) for item in api.state.memory.list()
                            ]}
                        elif kind == "memory.forget":
                            key = normalize_key(message.get("key"))
                            result = {"action": "forget", "key": key,
                                      "removed": api.state.memory.forget(key)}
                        elif kind == "memory.approve":
                            record = api.state.proposals.approve(message.get("id"), api.state.memory)
                            result = {"action": "remember", "item": asdict(record), "replaced": False}
                        elif kind == "memory.reject":
                            api.state.proposals.reject(message.get("id"))
                            result = {"action": "rejected", "id": message.get("id")}
                        elif kind == "memory.proposals":
                            result = {"action": "proposals", "items": [
                                {"id": item.id, "key": item.key, "value": item.value}
                                for item in api.state.proposals.list()
                            ]}
                        elif kind == "knowledge.verify":
                            record, replaced = api.state.knowledge.verify(
                                message.get("key"), message.get("statement"), message.get("reference")
                            )
                            result = {"action": "knowledge.verify", "item": asdict(record),
                                      "replaced": replaced}
                        elif kind == "knowledge.list":
                            result = {"action": "knowledge.list", "items": [
                                asdict(item) for item in api.state.knowledge.list()
                            ]}
                        elif kind == "knowledge.remove":
                            key = normalize_key(message.get("key"))
                            result = {"action": "knowledge.remove", "key": key,
                                      "removed": api.state.knowledge.remove(key)}
                        elif kind == "research.list":
                            result = {"action": "research.list", "items": [
                                draft_payload(item) for item in api.state.research.list()
                            ]}
                        elif kind == "research.approve":
                            record = api.state.research.approve(message.get("id"), api.state.knowledge)
                            result = {"action": "knowledge.verify", "item": asdict(record), "replaced": False}
                        else:
                            api.state.research.reject(message.get("id"))
                            result = {"action": "research.rejected", "id": message.get("id")}
                        await websocket.send_json({"type": "memory.result", **result})
                        await websocket.send_json({"type": "state", "state": "idle"})
                    except ValueError as exc:
                        await websocket.send_json({"type": "error", "message": str(exc)})
                    except sqlite3.Error:
                        logger.exception("Ripley memory or knowledge operation failed")
                        await websocket.send_json({
                            "type": "error", "message": "Memory or knowledge operation failed.",
                        })
                    continue

                if kind == "runtime.inspect":
                    try:
                        result = await api.state.tools.invoke(
                            kind, {"section": message.get("section")},
                            origin="explicit_command", prompt="",
                        )
                        await websocket.send_json({"type": "text.delta", "text": result.answer})
                        await websocket.send_json({"type": "text.done"})
                        await websocket.send_json({"type": "state", "state": "idle"})
                    except ValueError as exc:
                        await websocket.send_json({"type": "error", "message": str(exc)})
                    continue

                if kind in ("task.propose", "task.approve", "task.reject", "task.revoke",
                            "task.list", "task.runs"):
                    try:
                        store = api.state.automation
                        if kind == "task.propose":
                            result = await api.state.tools.invoke(
                                kind, {key: message.get(key) for key in ("tool", "argument", "schedule")},
                                origin="explicit_command", prompt="Explicit task proposal",
                            )
                            for event in result.events:
                                await websocket.send_json(event)
                        elif kind == "task.approve":
                            # Only the authenticated command enters this branch.
                            # All scope fields come from the stored proposal, not this message.
                            item = store.approve(message.get("id"))
                            await websocket.send_json({"type": "task.approved", "item": item})
                        elif kind in ("task.reject", "task.revoke"):
                            store.change(message.get("id"), reject=kind == "task.reject")
                            await websocket.send_json({"type": "text.delta", "text":
                                "Task proposal rejected." if kind == "task.reject" else
                                "Permission revoked. Future runs are blocked; an already-started action cannot be undone."})
                            await websocket.send_json({"type": "text.done"})
                        elif kind == "task.list":
                            await websocket.send_json({"type": "task.list", "items": store.tasks()})
                        else:
                            await websocket.send_json({"type": "task.runs", "items": store.runs(message.get("id")),
                                                       "detail": message.get("id") is not None})
                        await websocket.send_json({"type": "state", "state": "idle"})
                    except ValueError as exc:
                        await websocket.send_json({"type": "error", "message": str(exc)})
                    except sqlite3.Error:
                        logger.exception("Task permission operation failed")
                        await websocket.send_json({"type": "error", "message": "Task storage unavailable."})
                    continue

                if kind in ("reminder.create", "reminder.list", "reminder.cancel", "reminder.inbox", "reminder.ack"):
                    try:
                        store = api.state.reminders
                        store.tick()
                        if kind == "reminder.create":
                            result = await conversation.execute_tool(
                                api.state.tools, kind, {"schedule": message.get("schedule"), "message": message.get("message")},
                                origin="explicit_command", prompt="",
                            )
                            await websocket.send_json({"type": "text.delta", "text": result.answer})
                            await websocket.send_json({"type": "text.done"})
                        elif kind == "reminder.list":
                            await websocket.send_json({"type": "reminder.list", "items": store.tasks()})
                        elif kind == "reminder.inbox":
                            await websocket.send_json({"type": "reminder.inbox", "items": store.inbox()})
                        elif kind == "reminder.cancel":
                            if not store.cancel(message.get("id")):
                                raise ValueError("No active reminder with that ID.")
                            await websocket.send_json({"type": "text.delta", "text": "Reminder cancelled."})
                            await websocket.send_json({"type": "text.done"})
                        elif kind == "reminder.ack":
                            if not store.acknowledge(message.get("id")):
                                raise ValueError("No unread notification with that ID.")
                            await websocket.send_json({"type": "text.delta", "text": "Notification acknowledged."})
                            await websocket.send_json({"type": "text.done"})
                        await websocket.send_json({"type": "state", "state": "idle"})
                    except ValueError as exc:
                        await websocket.send_json({"type": "error", "message": str(exc)})
                    except sqlite3.Error:
                        logger.exception("Reminder operation failed")
                        await websocket.send_json({"type": "error", "message": "Reminder storage unavailable."})
                    continue

                if kind == "research":
                    await websocket.send_json({"type": "state", "state": "thinking"})
                    try:
                        result = await conversation.execute_tool(
                            api.state.tools, "research", {"query": message.get("query")},
                            origin="explicit_command", prompt="",
                        )
                        for event in result.events:
                            await websocket.send_json(event)
                    except WebSocketDisconnect:
                        raise
                    except (ResearchError, ValueError) as exc:
                        await websocket.send_json({"type": "error", "message": str(exc)})
                    except Exception:
                        logger.exception("Ripley research analysis failed")
                        await websocket.send_json({
                            "type": "error", "message": "Research analysis failed. No knowledge was saved.",
                        })
                    await websocket.send_json({"type": "state", "state": "idle"})
                    continue

                if kind == "reset":
                    try:
                        await conversation.reset()
                    except sqlite3.Error:
                        logger.exception("Ripley history reset failed")
                        await websocket.send_json({
                            "type": "error",
                            "message": "Could not reset saved history. Check the mainframe logs.",
                        })
                    else:
                        api.state.proposals.clear()
                        api.state.research.clear()
                        await websocket.send_json({
                            "type": "state", "state": "idle", "history_reset": True,
                        })
                    continue

                prompt = message.get("text")
                if (
                    message.get("type") != "chat"
                    or not isinstance(prompt, str)
                    or not prompt.strip()
                    or len(prompt) > 2000
                ):
                    await websocket.send_json({
                        "type": "error",
                        "message": "Expected chat text of 1 to 2000 characters.",
                    })
                    continue

                wants_audio = voice_client and message.get("audio") is True
                send_lock = asyncio.Lock()

                async def send(event):
                    # Text producer and speech worker share a single serialized writer.
                    async with send_lock:
                        await websocket.send_json(event)

                speech_stream = (SentenceSpeech(api.state.speech, send)
                                 if wants_audio and sentence_stream and api.state.speech is not None else None)
                reply_parts = []
                reply_complete = False
                try:
                    await send({"type": "state", "state": "thinking"})
                    if speech_stream is not None:
                        await speech_stream.start()

                    try:
                        intent = route_intent(prompt)
                        if intent is not None:
                            if intent.tool == "runtime.inspect":
                                # Read live state even during a scheduled model run.
                                # Do not persist volatile measurements as dialogue history.
                                result = await api.state.tools.invoke(
                                    intent.tool, intent.arguments, origin="user_intent", prompt=prompt,
                                )
                            else:
                                result = await conversation.execute_tool(
                                    api.state.tools, intent.tool, intent.arguments,
                                    origin="user_intent", prompt=prompt, save=True,
                                )
                            if not result.report_only:
                                # Same streaming protocol; no Pi/client changes.
                                await send({"type": "text.delta", "text": result.answer})
                                await send({"type": "text.done"})
                                if speech_stream is not None:
                                    await speech_stream.feed(result.answer)
                                elif wants_audio:
                                    reply_parts.append(result.answer)
                                reply_complete = True
                            for event in result.events:
                                await send(event)
                            if result.report_only and speech_stream is not None:
                                reply_complete = True
                        else:
                            suggestions = []

                            async def propose(key, original_prompt):
                                # Called inside the conversation lock, so a reset cannot
                                # interleave with a completed reply and its proposal.
                                try:
                                    result = await api.state.tools.invoke(
                                        "memory.suggest", {"key": key},
                                        origin="model_proposal", prompt=original_prompt,
                                    )
                                except ValueError:
                                    return
                                suggestions.extend(result.events)

                            async def propose_task(arguments):
                                try:
                                    result = await api.state.tools.invoke(
                                        "task.propose", arguments, origin="model_proposal", prompt="",
                                    )
                                except ValueError:
                                    return
                                suggestions.extend(result.events)

                            # Unconfirmed speech can converse, but cannot even
                            # create model-generated actionable proposals.
                            async with aclosing(conversation.reply(
                                prompt, on_proposal=None if auto_voice else propose,
                                on_task_proposal=None if auto_voice else propose_task,
                            )) as stream:
                                async for chunk in stream:
                                    await send({"type": "text.delta", "text": chunk})
                                    if speech_stream is not None:
                                        await speech_stream.feed(chunk)
                                    elif wants_audio:
                                        reply_parts.append(chunk)

                            await send({"type": "text.done"})
                            for event in suggestions:
                                await send(event)
                            reply_complete = True

                    except WebSocketDisconnect:
                        raise
                    except (ContextBudgetError, ResearchError, ToolError, ValueError) as exc:
                        await send({"type": "error", "message": str(exc)})
                    except sqlite3.Error:
                        logger.exception("Ripley history operation failed")
                        await send({
                            "type": "error",
                            "message": "Saved history is unavailable or could not be updated. "
                                       "Check the mainframe logs.",
                        })
                    except Exception:
                        logger.exception("Ripley conversation failed")
                        await send({
                            "type": "error",
                            "message": "Inference failed. Check the mainframe logs.",
                        })

                    if speech_stream is not None:
                        await speech_stream.finish(reply_complete)
                    elif wants_audio and reply_complete:
                        try:
                            if api.state.speech is None:
                                raise ValueError("Voice mode is unavailable.")
                            await send({"type": "state", "state": "synthesizing"})
                            wav = await api.state.speech.synthesize("".join(reply_parts))
                            await send_audio(websocket, wav)
                        except WebSocketDisconnect:
                            raise
                        except ValueError as exc:
                            await send({"type": "audio.error", "message": str(exc)})
                        except Exception:
                            logger.warning("Speech synthesis failed")
                            await send({"type": "audio.error", "message": "Speech synthesis failed."})
                    await send({"type": "state", "state": "idle"})
                finally:
                    if speech_stream is not None:
                        await speech_stream.close()

        except WebSocketDisconnect:
            logger.info("Ripley client disconnected")
        finally:
            api.state.runtime.disconnect(websocket)

    return api


DEVICE_KEY = os.environ.get("RIPLEY_DEVICE_KEY", "").strip()
history_path = Path(os.getenv("RIPLEY_HISTORY_DB", str(DEFAULT_HISTORY))).expanduser()
if not history_path.is_absolute():
    history_path = ROOT / history_path
app = create_app(DEVICE_KEY, history_path)
