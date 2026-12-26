"""Local Ripley gateway: authenticated, sequential WebSocket conversations."""

import hmac
import logging
import os
from contextlib import aclosing
from json import JSONDecodeError

from fastapi import FastAPI, WebSocket, WebSocketDisconnect

from core.conversation import Conversation


logger = logging.getLogger(__name__)
app = FastAPI(title="Ripley Gateway")
DEVICE_KEY = os.environ.get("RIPLEY_DEVICE_KEY", "").strip()

if not DEVICE_KEY:
    raise RuntimeError("Set RIPLEY_DEVICE_KEY before starting the gateway.")


@app.get("/health")
async def health() -> dict[str, str]:
    return {"status": "ok"}


@app.websocket("/ws")
async def websocket_session(websocket: WebSocket) -> None:
    supplied = websocket.headers.get("authorization", "")
    expected = f"Bearer {DEVICE_KEY}"
    if not hmac.compare_digest(supplied.encode(), expected.encode()):
        await websocket.close(code=1008)
        return

    await websocket.accept()

    try:
        conversation = Conversation()
        await websocket.send_json({"type": "state", "state": "idle"})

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

            if message.get("type") == "reset":
                conversation.reset()
                await websocket.send_json({"type": "state", "state": "idle"})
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
            except Exception:
                logger.exception("Ripley conversation failed")
                await websocket.send_json({
                    "type": "error",
                    "message": "Inference failed. Check the mainframe logs.",
                })

            await websocket.send_json({"type": "state", "state": "idle"})

    except WebSocketDisconnect:
        logger.info("Ripley client disconnected")
