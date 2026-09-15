import pytest

from ripley.configuration import InvalidProviderConfiguration, create_provider_from_environment
from ripley.personality import RIPLEY_SYSTEM_PROMPT
from ripley.providers import OllamaProvider, OpenAIProvider


def test_provider_factory_returns_none_when_no_provider_is_selected() -> None:
    assert create_provider_from_environment({}) is None


def test_provider_factory_builds_ollama_provider_from_explicit_configuration() -> None:
    provider = create_provider_from_environment(
        {
            "RIPLEY_MODEL_PROVIDER": "ollama",
            "OLLAMA_MODEL": "llama3.2",
            "OLLAMA_BASE_URL": "http://127.0.0.1:11434",
        }
    )

    assert isinstance(provider, OllamaProvider)
    assert provider._system_prompt == RIPLEY_SYSTEM_PROMPT


def test_provider_factory_builds_openai_provider_from_explicit_configuration() -> None:
    provider = create_provider_from_environment(
        {
            "RIPLEY_MODEL_PROVIDER": "openai",
            "OPENAI_API_KEY": "test-api-key",
            "OPENAI_MODEL": "gpt-test",
        }
    )

    assert isinstance(provider, OpenAIProvider)
    assert provider._system_prompt == RIPLEY_SYSTEM_PROMPT


def test_provider_factory_rejects_an_unknown_provider_name() -> None:
    with pytest.raises(InvalidProviderConfiguration, match="Unsupported model provider"):
        create_provider_from_environment({"RIPLEY_MODEL_PROVIDER": "unknown"})
