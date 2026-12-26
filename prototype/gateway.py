"""Authenticated local WebSocket gateway with a durable companion transcript."""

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


logger = logging.getLogger(__name__)
ROOT = Path(__file__).resolve().parent
DEFAULT_HISTORY = ROOT / "data" / "history.sqlite3"


def create_app(device_key: str, history_path: Path = DEFAULT_HISTORY, *, brain=None):
    if not device_key:
        raise RuntimeError("Set RIPLEY_DEVICE_KEY before starting the gateway.")

    @asynccontextmanager
    async def lifespan(api):
        # One companion, one durable history and one shared serialization lock.
        # Fail at startup if we cannot open the history; never silently forget.
        history = SQLiteHistory(history_path)
        api.state.memory = SQLiteMemory(history_path)
        api.state.conversation = Conversation(
            brain=brain, history=history, memory_reader=api.state.memory.list,
        )
        yield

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
        conversation = api.state.conversation

        try:
            await websocket.send_json({
                "type": "state", "state": "idle", "history": "persistent", "memory": "explicit",
            })

            while True:
                try:
                    message = await websocket.receive_json()
                except (JSONDecodeError, UnicodeError, KeyError, TypeError):
                    await websocket.send_json({
                        "type": "error",
                        "message": "Expected a JSON object.",
                    })
                    continue

                if not isinstance(message, dict):
                    await websocket.send_json({
                        "type": "error",
                        "message": "Expected a JSON object.",
                    })
                    continue

                kind = message.get("type")
                # Only authenticated, explicit protocol commands enter this
                # branch. Chat and streamed model output cannot write here.
                if kind in ("memory.remember", "memory.list", "memory.forget"):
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
                        else:
                            key = normalize_key(message.get("key"))
                            result = {"action": "forget", "key": key,
                                      "removed": api.state.memory.forget(key)}
                        await websocket.send_json({"type": "memory.result", **result})
                        await websocket.send_json({"type": "state", "state": "idle"})
                    except ValueError as exc:
                        await websocket.send_json({"type": "error", "message": str(exc)})
                    except sqlite3.Error:
                        logger.exception("Ripley approved memory operation failed")
                        await websocket.send_json({
                            "type": "error", "message": "Approved memory operation failed.",
                        })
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

                await websocket.send_json({"type": "state", "state": "thinking"})

                try:
                    async with aclosing(conversation.reply(prompt)) as stream:
                        async for chunk in stream:
                            await websocket.send_json({
                                "type": "text.delta",
                                "text": chunk,
                            })

                    await websocket.send_json({"type": "text.done"})

                except WebSocketDisconnect:
                    raise
                except ContextBudgetError as exc:
                    await websocket.send_json({"type": "error", "message": str(exc)})
                except sqlite3.Error:
                    logger.exception("Ripley history operation failed")
                    await websocket.send_json({
                        "type": "error",
                        "message": "Saved history is unavailable or could not be updated. "
                                   "Check the mainframe logs.",
                    })
                except Exception:
                    logger.exception("Ripley conversation failed")
                    await websocket.send_json({
                        "type": "error",
                        "message": "Inference failed. Check the mainframe logs.",
                    })

                await websocket.send_json({"type": "state", "state": "idle"})

        except WebSocketDisconnect:
            logger.info("Ripley client disconnected")

    return api


DEVICE_KEY = os.environ.get("RIPLEY_DEVICE_KEY", "").strip()
history_path = Path(os.getenv("RIPLEY_HISTORY_DB", str(DEFAULT_HISTORY))).expanduser()
if not history_path.is_absolute():
    history_path = ROOT / history_path
app = create_app(DEVICE_KEY, history_path)
