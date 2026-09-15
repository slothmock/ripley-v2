"""Runnable application composition."""

import os
from collections.abc import Mapping
from pathlib import Path

from fastapi import FastAPI

from ripley.api import create_app
from ripley.configuration import create_provider_from_environment, load_local_environment


def create_configured_app(environment: Mapping[str, str]) -> FastAPI:
    """Create the API using the explicitly selected environment provider."""
    return create_app(provider=create_provider_from_environment(environment))


load_local_environment(Path(__file__).resolve().parents[2] / ".env")
app = create_configured_app(os.environ)
