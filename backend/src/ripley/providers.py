"""Contracts and implementations for model-provider integrations."""

from typing import Protocol

import httpx

ConversationMessages = list[tuple[str, str]]


class ProviderUnavailableError(RuntimeError):
    """Raised when a configured model provider cannot serve a reply."""


class ModelProvider(Protocol):
    """Supplies a text reply for one conversation turn."""

    async def reply(self, messages: ConversationMessages) -> str:
        """Return the provider's reply to ordered conversation messages."""


class OpenAIProvider:
    """Call an OpenAI model through the Responses API."""

    def __init__(
        self,
        *,
        api_key: str,
        model: str,
        base_url: str = "https://api.openai.com/v1",
        system_prompt: str = "",
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._api_key = api_key
        self._model = model
        self._base_url = base_url.rstrip("/")
        self._system_prompt = system_prompt
        self._transport = transport

    async def reply(self, messages: ConversationMessages) -> str:
        """Return text output from the configured OpenAI model."""
        try:
            async with httpx.AsyncClient(
                base_url=self._base_url,
                transport=self._transport,
                timeout=60.0,
            ) as client:
                response = await client.post(
                    "/responses",
                    headers={"Authorization": f"Bearer {self._api_key}"},
                    json=self._request_body(messages),
                )
                response.raise_for_status()
        except httpx.HTTPError as error:
            raise ProviderUnavailableError("OpenAI is unavailable.") from error

        return response.json()["output"][0]["content"][0]["text"]

    def _request_body(self, messages: ConversationMessages) -> dict[str, object]:
        request_body: dict[str, object] = {
            "model": self._model,
            "input": [{"role": role, "content": content} for role, content in messages],
        }
        if self._system_prompt:
            request_body["instructions"] = self._system_prompt
        return request_body


class OllamaProvider:
    """Call an Ollama model through its local chat API."""

    def __init__(
        self,
        *,
        model: str,
        base_url: str,
        system_prompt: str = "",
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._model = model
        self._base_url = base_url.rstrip("/")
        self._system_prompt = system_prompt
        self._transport = transport

    async def reply(self, messages: ConversationMessages) -> str:
        """Return a non-streaming reply from the configured Ollama model."""
        try:
            async with httpx.AsyncClient(
                base_url=self._base_url,
                transport=self._transport,
                timeout=60.0,
            ) as client:
                response = await client.post(
                    "/api/chat",
                    json={
                        "model": self._model,
                        "messages": self._messages_for(messages),
                        "stream": False,
                    },
                )
                response.raise_for_status()
        except httpx.HTTPError as error:
            raise ProviderUnavailableError("Ollama is unavailable.") from error

        return response.json()["message"]["content"]

    def _messages_for(self, messages: ConversationMessages) -> list[dict[str, str]]:
        formatted_messages: list[dict[str, str]] = []
        if self._system_prompt:
            formatted_messages.append({"role": "system", "content": self._system_prompt})
        formatted_messages.extend({"role": role, "content": content} for role, content in messages)
        return formatted_messages
