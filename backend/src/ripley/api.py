"""HTTP interface for the Ripley agent service."""

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, Field

from ripley.conversations import (
    ConversationCapacityError,
    ConversationNotFoundError,
    ConversationService,
)
from ripley.providers import ModelProvider, ProviderUnavailableError


class ConversationRequest(BaseModel):
    """A user message submitted for one conversation turn."""

    message: str = Field(min_length=1, max_length=4000)
    conversation_id: str | None = None


class ConversationResponse(BaseModel):
    """The model's reply to a user message."""

    conversation_id: str
    reply: str


def create_app(
    provider: ModelProvider | None = None, conversation_service: ConversationService | None = None
) -> FastAPI:
    """Create the Ripley API with an optional model-provider integration."""
    if provider is not None and conversation_service is not None:
        raise ValueError("Provide either a model provider or a conversation service, not both.")

    api = FastAPI(title="Ripley Agent API", version="0.1.0")
    active_conversation_service = conversation_service or (
        ConversationService(provider=provider) if provider is not None else None
    )

    @api.get("/health")
    async def health() -> dict[str, str]:
        """Report whether the agent service is available."""
        return {"status": "ok"}

    @api.post("/conversations", response_model=ConversationResponse)
    async def create_conversation_turn(request: ConversationRequest) -> ConversationResponse:
        """Return one provider-generated reply to a user message."""
        if active_conversation_service is None:
            raise HTTPException(status_code=503, detail="No model provider is configured.")

        try:
            conversation_reply = await active_conversation_service.reply(
                message=request.message, conversation_id=request.conversation_id
            )
        except ConversationCapacityError as error:
            raise HTTPException(status_code=429, detail=str(error)) from error
        except ConversationNotFoundError as error:
            raise HTTPException(status_code=404, detail="Conversation was not found.") from error
        except ProviderUnavailableError as error:
            raise HTTPException(status_code=503, detail=str(error)) from error

        return ConversationResponse(
            conversation_id=conversation_reply.conversation_id, reply=conversation_reply.reply
        )

    return api


app = create_app()
