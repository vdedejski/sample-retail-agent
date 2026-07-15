"""Assemble the LangGraph agent."""
from langchain_google_genai import ChatGoogleGenerativeAI
from langgraph.graph import END, START, StateGraph

from bg_client import BigQueryRunner
from src.agent import config
from src.agent.golden import build_retriever
from src.agent.nodes import (
    IntentClassification,
    PreferenceUpdate,
    ReportCommand,
    make_nodes,
)
from src.agent.schema import get_schema_summary
from src.agent.state import AgentState


def resilient_llm(schema=None):
    """Primary model with transient-error retry, then fallback models in order.

    Free-tier Gemini quotas differ per model (some are 20 requests/day), and
    models intermittently 503 under load — the chain absorbs both. Pass a
    pydantic schema to get a structured-output chain with the same resilience.
    """
    models = [config.GEMINI_MODEL, *config.GEMINI_FALLBACK_MODELS]
    llms = [ChatGoogleGenerativeAI(model=m, temperature=0) for m in models]
    if schema is not None:
        llms = [m.with_structured_output(schema) for m in llms]
    head = llms[0].with_retry(stop_after_attempt=2)
    return head.with_fallbacks(llms[1:]) if len(llms) > 1 else head


def build_agent():
    llm = resilient_llm()
    router_llm = resilient_llm(IntentClassification)
    reports_llm = resilient_llm(ReportCommand)
    prefs_llm = resilient_llm(PreferenceUpdate)
    runner = BigQueryRunner(project_id=config.GOOGLE_CLOUD_PROJECT)
    schema_summary = get_schema_summary(runner)
    retriever = build_retriever()
    nodes = make_nodes(llm, router_llm, reports_llm, prefs_llm, runner,
                       schema_summary, retriever)

    graph = StateGraph(AgentState)
    for name, fn in nodes.items():
        graph.add_node(name, fn)

    def retry_or_report(state) -> str:
        """Self-healing: retry SQL generation on failure until attempts run out."""
        if not state.get("error"):
            return "ok"
        if state["attempts"] < config.MAX_SQL_ATTEMPTS:
            return "retry"
        return "give_up"

    def route_intent(state) -> str:
        if state["intent"] == "analysis":
            return "generate_sql"
        if state["intent"] == "report_management":
            return "resolve_reports"
        if state["intent"] == "preference":
            return "set_preference"
        return "decline"

    def route_reports(state) -> str:
        # A pending delete set means confirmation is required; otherwise
        # resolve_reports already produced the final answer (list / no match).
        return "confirm_delete" if state.get("pending_delete") else END

    graph.add_edge(START, "guardrail")
    graph.add_conditional_edges("guardrail", route_intent)
    graph.add_edge("decline", END)
    graph.add_edge("set_preference", END)
    graph.add_conditional_edges("resolve_reports", route_reports)
    graph.add_edge("confirm_delete", END)
    graph.add_edge("generate_sql", "validate_sql")
    graph.add_conditional_edges(
        "validate_sql", retry_or_report,
        {"ok": "execute_sql", "retry": "generate_sql", "give_up": "generate_report"},
    )
    graph.add_conditional_edges(
        "execute_sql", retry_or_report,
        {"ok": "generate_report", "retry": "generate_sql", "give_up": "generate_report"},
    )
    graph.add_edge("generate_report", "scrub_output")
    graph.add_edge("scrub_output", END)

    # The checkpointer holds conversation history + any pending interrupt.
    return graph.compile(checkpointer=_checkpointer())


def _checkpointer():
    """Conversation/interrupt state store, per config.CHECKPOINT_BACKEND.

    "memory" is in-process (fine for local; lost on restart). "postgres" uses
    the official durable saver — conversations and pending confirmations
    survive a restart and resume — and maps to RDS/Aurora in production.
    """
    if config.CHECKPOINT_BACKEND == "postgres":
        from langgraph.checkpoint.postgres import PostgresSaver
        from src.agent import pg
        saver = PostgresSaver(pg.pool())  # shares the app's connection pool
        saver.setup()  # idempotent — creates the checkpoint tables if absent
        return saver
    from langgraph.checkpoint.memory import MemorySaver
    return MemorySaver()
