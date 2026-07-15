"""CLI chat interface for the retail data analysis agent."""
import argparse
import logging
import warnings

warnings.filterwarnings("ignore", message=".*BigQuery Storage module not found.*")

from langchain_core.messages import HumanMessage
from langgraph.types import Command

from src.agent.observability import with_tracing
from src.agent.tracing import FINAL_NODES, new_turn_id, trace

DIM = "\033[2m"
BOLD = "\033[1m"
RESET = "\033[0m"


def status(text: str) -> None:
    print(f"{DIM}  → {text}{RESET}")


def _handle_update(node: str, payload: dict) -> dict | None:
    """Print progress for one node update; return payload if it's the final one."""
    if node == "guardrail":
        status(f"Intent: {payload['intent']}")
    elif node == "generate_sql":
        attempt = payload.get("attempts", 1)
        label = "Generated SQL" if attempt == 1 else f"Regenerated SQL (attempt {attempt})"
        status(f"{label}:")
        for line in payload["sql"].splitlines():
            print(f"{DIM}      {line}{RESET}")
    elif node == "validate_sql":
        if payload.get("error"):
            status(f"Validation failed: {payload['error'][:200]}")
        else:
            status("Validation passed (safety checks + dry-run)")
    elif node == "execute_sql":
        if payload.get("error"):
            status(f"Execution issue: {payload['error'][:200]}")
        else:
            status(f"Query returned {payload['row_count']} rows")
    elif node == "scrub_output":
        if payload.get("pii_redactions"):
            status(f"PII scrubber redacted {payload['pii_redactions']} item(s) from the output")
        if payload.get("saved_report_id"):
            status(f"Report saved to your library as {payload['saved_report_id']}")
    if node in FINAL_NODES and payload.get("report"):
        return payload
    return None


def run_question(agent, cfg: dict, question: str, user: str) -> None:
    """Run one question through the graph, pausing for any confirmation interrupt."""
    turn_id = new_turn_id(user)
    run_cfg = with_tracing(cfg, user)  # attaches Langfuse callback if configured
    payload_in = {"messages": [HumanMessage(question)], "user_id": user}
    final = None
    while True:
        interrupted = None
        for update in agent.stream(payload_in, run_cfg, stream_mode="updates"):
            for node, payload in update.items():
                if node == "__interrupt__":
                    interrupted = payload[0].value
                    continue
                trace(turn_id, node, payload)
                result = _handle_update(node, payload)
                if result is not None:
                    final = result
        if interrupted is None:
            break
        print(f"\n{BOLD}⚠ Confirmation required:{RESET} {interrupted['prompt']}")
        for line in interrupted.get("reports", []):
            print(f"    • {line}")
        answer = input(f"{BOLD}Type 'yes' to confirm, anything else to cancel:{RESET} ").strip()
        payload_in = Command(resume=answer)
    print(f"\n{BOLD}Agent:{RESET}\n{final['report']}\n")


def main() -> None:
    parser = argparse.ArgumentParser(description="Retail data analysis chat agent")
    parser.add_argument("-q", "--question", help="Ask a single question and exit")
    parser.add_argument("--user", default="default",
                        help="User identity (report ownership and preferences)")
    args = parser.parse_args()

    logging.basicConfig(level=logging.ERROR)

    status("Connecting to BigQuery and loading schemas...")
    from src.agent.graph import build_agent

    agent = build_agent()
    cfg = {"configurable": {"thread_id": f"cli-{args.user}"}}
    status("Ready.\n")

    if args.question:
        run_question(agent, cfg, args.question, args.user)
        return

    print("Ask me about sales, customers, products, or revenue. Type 'quit' to exit.\n")
    while True:
        try:
            question = input(f"{BOLD}You:{RESET} ").strip()
        except (EOFError, KeyboardInterrupt):
            print()
            break
        if not question:
            continue
        if question.lower() in {"quit", "exit"}:
            break
        run_question(agent, cfg, question, args.user)


if __name__ == "__main__":
    main()
