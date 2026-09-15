"""HTTP interface for the Ripley agent service."""

from fastapi import FastAPI

app = FastAPI(title="Ripley Agent API", version="0.1.0")


@app.get("/health")
async def health() -> dict[str, str]:
    """Report whether the agent service is available."""
    return {"status": "ok"}
