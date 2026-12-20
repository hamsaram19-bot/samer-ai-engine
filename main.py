"""ASGI compatibility entrypoint for Railway's FastAPI dev launcher.

Production Docker deployments use ``app.main:app`` directly.
"""
from app.main import app

__all__ = ["app"]
