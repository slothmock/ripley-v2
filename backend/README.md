# Ripley agent backend

Python package for Ripley's agent API and domain logic.

## Local development

From this directory:

```bash
uv sync --all-groups
uv run uvicorn ripley.api:app --reload
```

The service health endpoint is available at `GET /health` and returns `{"status":"ok"}`.

`POST /conversations` accepts `{"message":"..."}`. The application only serves a reply when constructed with a model-provider implementation; the default development application returns `503` with `{"detail":"No model provider is configured."}` rather than pretending to have a model.

Run the local quality gate with:

```bash
uv run ruff format --check .
uv run ruff check .
uv run pytest -q
```
