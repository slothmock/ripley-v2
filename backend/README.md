# Ripley agent backend

Python package for Ripley's agent API and domain logic.

## Local development

From this directory:

```bash
uv sync --all-groups
uv run uvicorn ripley.api:app --reload
```

The service health endpoint is available at `GET /health` and returns `{"status":"ok"}`. Run the local quality gate with:

```bash
uv run ruff format --check .
uv run ruff check .
uv run pytest -q
```
