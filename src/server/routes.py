"""HTTP endpoints.

Endpoints:
  GET  /                        dashboard (static/dashboard.html)
  POST /api/chat                {user, conversation, message} → ndjson turn events
  POST /api/resume              {user, conversation, answer}  → ndjson (continues an interrupt)
  GET  /api/conversations?user= a user's conversation threads (for the sidebar)
  GET  /api/state?user=&conversation=  one conversation's checkpoint (messages + graph state)
  GET  /api/reports?user=       saved reports for a user
  GET  /api/traces              recent structured trace events
  GET  /api/health              liveness + config summary

A user can have many conversations; each is its own checkpointed thread
`web-<user>-<conversation>`.

Events streamed by /api/chat and /api/resume (one JSON object per line):
  {"type": "node", "node": "...", ...trimmed fields...}
  {"type": "interrupt", "prompt": "...", "reports": [...]}
  {"type": "final", "report": "...", "saved_report_id": "...", "pii_redactions": 0}
"""
import json

from fastapi import APIRouter, Header
from fastapi.responses import FileResponse, StreamingResponse

from src.agent import config, limits, reports_store
from src.agent.observability import langfuse_enabled
from src.agent.tracing import recent_traces
from src.server import runtime
from src.server.models import ChatRequest, ResumeRequest

router = APIRouter()


def _ndjson(generator, status: int = 200) -> StreamingResponse:
    return StreamingResponse(generator, media_type="application/x-ndjson", status_code=status)


def _idem_capture(generator, key: str):
    """Pass the stream through, remembering the final event so a duplicate request
    can be replayed it instead of re-running the turn."""
    final_line = None
    try:
        for line in generator:
            try:
                if json.loads(line).get("type") == "final":
                    final_line = line
            except Exception:
                pass
            yield line
    except BaseException:
        limits.idem_fail(key)          # errored mid-stream — let a retry proceed
        raise
    if final_line is not None:
        limits.idem_complete(key, final_line)
    else:
        limits.idem_fail(key)          # interrupt / no final — don't pin the key


@router.post("/api/chat")
def chat(req: ChatRequest, idempotency_key: str | None = Header(default=None)):
    # Edge control 1 — per-user rate limit (bounds abuse + runaway cost).
    allowed, retry_after, _ = limits.rate_limit(req.user)
    if not allowed:
        return _ndjson(runtime.error_stream(
            f"Rate limit exceeded — try again in {retry_after:.0f}s."), status=429)

    # Edge control 2 — idempotency: claim the key up front, before any work, so a
    # retried/duplicated POST is deduped without touching the agent.
    use_idem = bool(idempotency_key and config.IDEMPOTENCY_ENABLED)
    if use_idem:
        state, stored = limits.idem_begin(idempotency_key)
        if state == "in_progress":
            return _ndjson(runtime.error_stream(
                "A request with this Idempotency-Key is already being processed."), status=409)
        if state == "done":
            return _ndjson(iter([stored]))         # replay the original result

    # Only one turn in flight per conversation: block a new question while a delete waits.
    try:
        pending = runtime.has_pending_interrupt(req.user, req.conversation)
    except Exception as exc:
        if use_idem:
            limits.idem_fail(idempotency_key)      # release the key we just claimed
        return _ndjson(runtime.error_stream(f"state store unavailable: {type(exc).__name__}"))
    if pending:
        if use_idem:
            limits.idem_fail(idempotency_key)
        return _ndjson(runtime.error_stream(
            "A delete confirmation is pending — confirm or cancel it before asking "
            "something new."))

    payload = runtime.new_turn_payload(req.message, req.user)
    stream = runtime.stream_turn(payload, req.user, req.conversation)
    return _ndjson(_idem_capture(stream, idempotency_key) if use_idem else stream)


@router.post("/api/resume")
def resume(req: ResumeRequest):
    allowed, retry_after, _ = limits.rate_limit(req.user)
    if not allowed:
        return _ndjson(runtime.error_stream(
            f"Rate limit exceeded — try again in {retry_after:.0f}s."), status=429)
    try:
        pending = runtime.has_pending_interrupt(req.user, req.conversation)
    except Exception as exc:
        return _ndjson(runtime.error_stream(f"state store unavailable: {type(exc).__name__}"))
    if not pending:
        return _ndjson(runtime.error_stream("Nothing is awaiting confirmation."))
    return _ndjson(runtime.stream_turn(runtime.resume_command(req.answer), req.user, req.conversation))


@router.get("/api/conversations")
def conversations(user: str = "default"):
    """List a user's conversations (newest first) for the sidebar."""
    return {"conversations": runtime.list_conversations(user)}


@router.get("/api/reports")
def reports(user: str = "default"):
    return {"reports": reports_store.find_reports(user)}


@router.get("/api/traces")
def traces(limit: int = 100):
    return {"traces": recent_traces(limit)}


@router.get("/api/state")
def state(user: str = "default", conversation: str = "default"):
    """One conversation's LangGraph checkpoint — persisted messages + graph state.

    Returns the message history (to replay past chats) and the raw checkpoint
    snapshot (thread id, checkpoint id, pending nodes, and the trimmed state
    values) for `web-<user>-<conversation>` from the Postgres `PostgresSaver`.
    """
    thread_id = f"web-{user}-{conversation}"
    try:
        snap = runtime.get_agent().get_state(runtime.thread_cfg(user, conversation))
    except Exception as exc:
        return {"thread_id": thread_id, "messages": [], "error": type(exc).__name__}
    values = snap.values or {}
    messages = []
    for m in values.get("messages", []):
        role = "user" if getattr(m, "type", "") == "human" else "assistant"
        content = m.content if isinstance(m.content, str) else str(m.content)
        messages.append({"role": role, "content": content})
    pending = values.get("pending_delete") or []
    return {
        "thread_id": thread_id,
        "checkpoint_id": (snap.config or {}).get("configurable", {}).get("checkpoint_id", ""),
        "next": list(snap.next or []),                       # non-empty ⇒ paused on an interrupt
        "message_count": len(messages),
        "messages": messages,
        "state": {k: values.get(k) for k in
                  ("intent", "sql", "attempts", "row_count", "error", "empty_result",
                   "pii_redactions", "saved_report_id", "pending_scope") if values.get(k) not in (None, "")},
        "pending_delete": [p.get("line") if isinstance(p, dict) else p for p in pending],
    }


@router.get("/api/health")
def health():
    return {
        "status": "ok",
        "model": config.GEMINI_MODEL,
        "fallbacks": config.GEMINI_FALLBACK_MODELS,
        "project": config.GOOGLE_CLOUD_PROJECT,
        "langfuse": langfuse_enabled(),
        "rate_limit": config.RATE_LIMIT_ENABLED,
        "idempotency": config.IDEMPOTENCY_ENABLED,
    }


@router.get("/")
def dashboard():
    return FileResponse(config.PROJECT_ROOT / "static" / "dashboard.html")
