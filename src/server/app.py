"""FastAPI application factory: the same LangGraph agent behind an HTTP API.

Run it with:  uvicorn src.server:app --port 8000

The app is intentionally thin — request shapes live in models.py, the agent
lifecycle and streaming in runtime.py, and the endpoints in routes.py. This
module just wires them together and manages startup/shutdown.
"""
import logging
import warnings

warnings.filterwarnings("ignore", message=".*BigQuery Storage module not found.*")

from contextlib import asynccontextmanager

from fastapi import FastAPI

from src.agent.observability import langfuse_enabled
from src.server.routes import router


@asynccontextmanager
async def lifespan(app: FastAPI):
    yield
    # Graceful shutdown: close the connection pools and flush any buffered traces.
    try:
        from src.agent import pg
        pg.close()
    except Exception as exc:
        logging.warning(f"pg pool close failed: {exc}")
    try:
        from src.agent import redis_client
        redis_client.close()
    except Exception as exc:
        logging.warning(f"redis pool close failed: {exc}")
    if langfuse_enabled():
        try:
            from langfuse import Langfuse
            Langfuse().flush()
        except Exception:
            pass


def create_app() -> FastAPI:
    """Build and wire the FastAPI app (factory, so tests can make fresh instances)."""
    app = FastAPI(title="Retail Data Analysis Agent — Test Server", lifespan=lifespan)
    app.include_router(router)
    return app


app = create_app()
