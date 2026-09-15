# Ripley agent backend

Python package for Ripley's agent API and domain logic.

## Local development

From this directory:

```bash
uv sync --all-groups
uv run uvicorn ripley.main:app --reload
```

The service health endpoint is available at `GET /health` and returns `{"status":"ok"}`.

`POST /conversations` accepts `{"message":"..."}` to create an in-memory conversation and returns `{"conversation_id":"...","reply":"..."}`. Include that `conversation_id` in the next request to preserve the active conversation context:

```json
{"conversation_id":"...","message":"What did I just say?"}
```

Context is process-local and short-lived: it is discarded when the service restarts or after one hour of inactivity; each active conversation retains only its 20 most recent messages; at most 100 conversations are active at once; and each API message is limited to 4,000 characters. It is not a long-term memory system and is never written to disk in this milestone. An unknown or expired conversation ID returns `404` rather than silently creating a new conversation; when the active-conversation limit is reached, new conversations receive `429`.

The runtime reads an explicit provider selection from the environment: `RIPLEY_MODEL_PROVIDER=ollama` needs `OLLAMA_MODEL` (and optionally `OLLAMA_BASE_URL`); `RIPLEY_MODEL_PROVIDER=openai` needs `OPENAI_API_KEY` and `OPENAI_MODEL` (and optionally `OPENAI_BASE_URL`). For local development, copy `.env.example` to `.env` in this `backend/` directory and fill in the values. The runtime loads that one explicit file without overriding values supplied by your shell, IDE launch configuration, or deployment environment. Do not commit a real API key.

There is no automatic provider fallback. When no provider is selected, the development application returns `503` with `{"detail":"No model provider is configured."}` rather than pretending to have a model.

Run the local quality gate with:

```bash
uv run ruff format --check .
uv run ruff check .
uv run pytest -q
```
