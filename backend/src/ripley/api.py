"""HTTP interface for the Ripley agent service."""

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, Field

from ripley.providers import ModelProvider, ProviderUnavailableError


class ConversationRequest(BaseModel):
    """A user message submitted for one conversation turn."""

    message: str = Field(min_length=1)


class ConversationResponse(BaseModel):
    """The model's reply to a user message."""

    reply: str


def create_app(provider: ModelProvider | None = None) -> FastAPI:
    """Create the Ripley API with an optional model-provider integration."""
    api = FastAPI(title="Ripley Agent API", version="0.1.0")

    @api.get("/health")
    async def health() -> dict[str, str]:
        """Report whether the agent service is available."""
        return {"status": "ok"}

    @api.post("/conversations", response_model=ConversationResponse)
    async def create_conversation_turn(request: ConversationRequest) -> ConversationResponse:
        """Return one provider-generated reply to a user message."""
        if provider is None:
            raise HTTPException(status_code=503, detail="No model provider is configured.")

        try:
            reply = await provider.reply(request.message)
        except ProviderUnavailableError as error:
            raise HTTPException(status_code=503, detail=str(error)) from error

        return ConversationResponse(reply=reply)

    return api


app = create_app()
