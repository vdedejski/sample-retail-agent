"""Agent state shared across graph nodes."""
from langgraph.graph import MessagesState


class AgentState(MessagesState):
    user_id: str
    intent: str  # analysis | report_management | pii_request | other
    sql: str
    attempts: int
    result_preview: str  # compact CSV preview of results, capped at MAX_REPORT_ROWS
    row_count: int
    report: str
    error: str
    empty_result: bool  # query ran fine but returned 0 rows (distinct from an error)
    pii_redactions: int  # count of output-scrubber hits (canary metric)
    saved_report_id: str  # id of the auto-saved report for this turn, if any
    golden_examples: str  # formatted expert trios retrieved for this question
    pending_delete: list  # [{id, line}] resolved BEFORE confirmation — what is
                          # confirmed is exactly what gets deleted
    pending_scope: str    # human description of the delete scope
