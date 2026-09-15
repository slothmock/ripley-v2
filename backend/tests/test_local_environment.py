import os

from ripley.configuration import load_local_environment


def test_local_environment_file_loads_missing_values_without_overriding_process_values(
    tmp_path, monkeypatch
) -> None:
    dotenv_path = tmp_path / ".env"
    dotenv_path.write_text("RIPLEY_MODEL_PROVIDER=ollama\nOLLAMA_MODEL=qwen3:4b\n")
    monkeypatch.delenv("RIPLEY_MODEL_PROVIDER", raising=False)
    monkeypatch.setenv("OLLAMA_MODEL", "process-model")

    load_local_environment(dotenv_path)

    assert "ollama" == os.environ["RIPLEY_MODEL_PROVIDER"]
    assert "process-model" == os.environ["OLLAMA_MODEL"]
