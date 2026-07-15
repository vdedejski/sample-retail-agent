"""Optional Langfuse tracing: full LLM trace trees for the demo.

Entirely env-gated — with no LANGFUSE_* keys set, `langfuse_handler()` returns
None and the agent runs exactly as before. When keys are present, a LangChain
CallbackHandler is attached to every graph run, so Langfuse captures the whole
tree: guardrail → generate_sql → validate → execute → report, each LLM call
with its prompt, completion, token counts, and latency.
"""
import logging
import os

_handler = None
_checked = False


def langfuse_enabled() -> bool:
    # Evaluated lazily (not at import) so it doesn't depend on whether config's
    # load_dotenv has run yet — robust to module import order.
    return bool(os.getenv("LANGFUSE_PUBLIC_KEY") and os.getenv("LANGFUSE_SECRET_KEY"))


def langfuse_handler():
    """Return a cached LangChain CallbackHandler, or None if Langfuse is off/unavailable."""
    global _handler, _checked
    if not langfuse_enabled() or _checked and _handler is None:
        return _handler
    if _handler is None:
        try:
            from langfuse.langchain import CallbackHandler
            _handler = CallbackHandler()
        except Exception as exc:  # SDK missing or misconfigured — never block the agent
            logging.warning(f"Langfuse tracing disabled ({exc})")
            _handler = None
        _checked = True
    return _handler


def with_tracing(config: dict, user: str) -> dict:
    """Merge the Langfuse callback + session/user metadata into a run config.

    The conversation thread_id becomes the Langfuse session, so every turn in
    a chat groups under one session in the UI; `user` tags the trace so you can
    filter by manager. No-op when Langfuse is off.
    """
    handler = langfuse_handler()
    if handler is None:
        return config
    thread_id = config.get("configurable", {}).get("thread_id", "")
    merged = dict(config)
    merged["callbacks"] = [*merged.get("callbacks", []), handler]
    merged["metadata"] = {
        **merged.get("metadata", {}),
        "langfuse_user_id": user,
        "langfuse_session_id": thread_id,
    }
    return merged
