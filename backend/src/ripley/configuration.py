"""Environment-based model-provider selection."""

from collections.abc import Mapping
from pathlib import Path

from dotenv import load_dotenv

from ripley.personality import RIPLEY_SYSTEM_PROMPT
from ripley.providers import ModelProvider, OllamaProvider, OpenAIProvider


class InvalidProviderConfiguration(ValueError):
    """Raised when selected model-provider settings are incomplete or invalid."""


def load_local_environment(dotenv_path: Path) -> None:
    """Load one explicit local environment file without overriding process values."""
    load_dotenv(dotenv_path=dotenv_path, override=False)


def create_provider_from_environment(environment: Mapping[str, str]) -> ModelProvider | None:
    """Create the explicitly selected provider, or none when no provider is selected."""
    selected_provider = environment.get("RIPLEY_MODEL_PROVIDER", "").strip().lower()
    if not selected_provider:
        return None

    if selected_provider == "ollama":
        return OllamaProvider(
            model=_required(environment, "OLLAMA_MODEL"),
            base_url=environment.get("OLLAMA_BASE_URL", "http://127.0.0.1:11434"),
            system_prompt=RIPLEY_SYSTEM_PROMPT,
        )

    if selected_provider == "openai":
        return OpenAIProvider(
            api_key=_required(environment, "OPENAI_API_KEY"),
            model=_required(environment, "OPENAI_MODEL"),
            base_url=environment.get("OPENAI_BASE_URL", "https://api.openai.com/v1"),
            system_prompt=RIPLEY_SYSTEM_PROMPT,
        )

    raise InvalidProviderConfiguration(f"Unsupported model provider: {selected_provider}")


def _required(environment: Mapping[str, str], name: str) -> str:
    value = environment.get(name, "").strip()
    if not value:
        raise InvalidProviderConfiguration(f"{name} is required for the selected model provider.")
    return value
