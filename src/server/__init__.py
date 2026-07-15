"""HTTP layer for the retail data-analysis agent.

A small FastAPI app that puts the same LangGraph agent behind an ndjson
streaming API, split into focused modules:

  - models.py   — request/response shapes (Pydantic).
  - runtime.py  — agent lifecycle + the turn-streaming logic.
  - routes.py   — the HTTP endpoints (an APIRouter).
  - app.py      — the FastAPI application factory + lifespan.

`app` is re-exported here so the server runs as `uvicorn src.server:app`.
"""
from src.server.app import app

__all__ = ["app"]
