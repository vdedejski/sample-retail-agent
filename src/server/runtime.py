"""Agent lifecycle and turn streaming — the engine the routes call into.

Isolated from the HTTP routing so the streaming logic (which mirrors the CLI's
run loop) can be tested and reasoned about without FastAPI in the picture.
"""
import json
import threading

from langchain_core.messages import HumanMessage
from langgraph.types import Command

from src.agent.observability import with_tracing
from src.agent.tracing import FINAL_NODES, TRACE_FIELDS, new_turn_id, trace

_agent = None
_agent_lock = threading.Lock()


def get_agent():
    """Lazily build the agent, exactly once even under concurrent first requests."""
    global _agent
    if _agent is None:
        with _agent_lock:
            if _agent is None:
                from src.agent.graph import build_agent
                _agent = build_agent()
    return _agent


def thread_cfg(user: str, conversation: str = "default") -> dict:
    """LangGraph config selecting the thread for one user's *conversation*.

    A user can have many conversations; each is its own checkpointed thread
    `web-<user>-<conversation>`, so messages are grouped per conversation.
    """
    return {"configurable": {"thread_id": f"web-{user}-{conversation}"}}


def has_pending_interrupt(user: str, conversation: str = "default") -> bool:
    """True when this conversation's thread is paused on a confirmation.

    Raises if the checkpointer is unreachable — callers turn that into a clean
    in-band error rather than a bare 500.
    """
    return bool(get_agent().get_state(thread_cfg(user, conversation)).next)


def list_conversations(user: str) -> list[dict]:
    """List a user's conversations (from the Postgres checkpointer), newest first."""
    prefix = f"web-{user}-"
    try:
        from src.agent import pg
        with pg.pool().connection() as c:
            rows = c.execute(
                "SELECT DISTINCT thread_id FROM checkpoints WHERE thread_id LIKE %s",
                (prefix + "%",),
            ).fetchall()
    except Exception:
        return []                       # memory checkpointer / no table → none to list
    agent = get_agent()
    out = []
    for (tid,) in rows:
        conv = tid[len(prefix):]
        try:
            msgs = (agent.get_state({"configurable": {"thread_id": tid}}).values or {}).get("messages", [])
        except Exception:
            msgs = []
        title = next((m.content for m in msgs if getattr(m, "type", "") == "human"), "New conversation")
        out.append({"conversation": conv, "title": (title or "New conversation")[:60],
                    "message_count": len(msgs)})
    # conversation ids are base36 timestamps → lexicographic desc ≈ newest first
    return sorted(out, key=lambda c: c["conversation"], reverse=True)


def error_stream(message: str):
    """A one-line ndjson error stream (used when headers aren't sent yet)."""
    yield json.dumps({"type": "error", "message": message}) + "\n"


def stream_turn(payload_in, user: str, conversation: str = "default"):
    """Run the graph and yield ndjson events; stop at interrupt or final."""
    agent = get_agent()
    turn_id = new_turn_id(user)
    run_cfg = with_tracing(thread_cfg(user, conversation), user)  # Langfuse callback if configured
    final = None
    try:
        for update in agent.stream(payload_in, run_cfg, stream_mode="updates"):
            for node, payload in update.items():
                if node == "__interrupt__":
                    value = payload[0].value
                    yield json.dumps({**value, "type": "interrupt"}) + "\n"
                    return
                trace(turn_id, node, payload, channel="web")
                event = {"type": "node", "node": node,
                         **{k: payload[k] for k in TRACE_FIELDS if k in payload}}
                yield json.dumps(event, default=str) + "\n"
                if node in FINAL_NODES and payload.get("report"):
                    final = payload
    except Exception as exc:  # headers are already sent; report in-band
        yield from error_stream(f"{type(exc).__name__}: {exc}"[:300])
        return
    if final is not None:
        yield json.dumps({
            "type": "final",
            "report": final.get("report", ""),
            "saved_report_id": final.get("saved_report_id", ""),
            "pii_redactions": final.get("pii_redactions", 0),
        }) + "\n"


def new_turn_payload(message: str, user: str) -> dict:
    """Initial graph state for a fresh user turn."""
    return {"messages": [HumanMessage(message)], "user_id": user}


def resume_command(answer: str) -> Command:
    """Wrap a confirmation answer as the resume value for a paused graph."""
    return Command(resume=answer)
