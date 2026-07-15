"""Graph node implementations: guardrail, SQL generation/validation/execution, reporting."""
import logging
import re
from datetime import date
from typing import Literal

from google.cloud import bigquery
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage
from langgraph.types import interrupt
from pydantic import BaseModel, Field

from bg_client import BigQueryRunner
from src.agent import config, golden, persona_store, prefs_store, reports_store, safety


class IntentClassification(BaseModel):
    """Guardrail router output."""
    intent: Literal["analysis", "report_management", "preference", "pii_request", "other"]
    reason: str = Field(description="One short sentence explaining the classification.")


class ReportCommand(BaseModel):
    """Parsed Saved-Reports management command."""
    action: Literal["list", "delete"]
    mention: str | None = Field(
        default=None, description="Keyword/client the reports must mention, if any."
    )
    today_only: bool = Field(
        default=False, description="True when scoped to reports created today."
    )


class PreferenceUpdate(BaseModel):
    """A user's report personalization command — sets/edits tone or format, or clears."""
    kind: Literal["tone", "format", "clear"] = Field(
        default="format",
        description=(
            "'tone' when the request is about how answers should SOUND or be FRAMED "
            "(voice, formality, warmth, or emphasis like 'explain everything in "
            "financial terms', 'frame it for executives'). 'format' when it's about "
            "STRUCTURE or LENGTH (tables, bullet points, longer/shorter). 'clear' when "
            "the user asks to reset/remove their preferences."
        ),
    )
    instruction: str = Field(
        default="",
        description=(
            "The preference to remember, as a concise imperative. For 'tone': the "
            "voice/framing to adopt, e.g. 'Frame explanations in financial terms "
            "(margins, revenue, ROI).' For 'format': e.g. 'Give longer, more detailed "
            "answers.' Empty if nothing concrete was actually stated (or for 'clear')."
        ),
    )

_SQL_FENCE = re.compile(r"```sql\s*(.*?)```", re.DOTALL | re.IGNORECASE)


def message_text(message) -> str:
    """Model responses may arrive as multi-part content blocks; flatten to text."""
    text = getattr(message, "text", None)
    if isinstance(text, str):
        return text
    if callable(text):  # older langchain-core exposes .text() as a method
        return text()
    content = message.content
    if isinstance(content, str):
        return content
    return "".join(
        part.get("text", "") if isinstance(part, dict) else str(part)
        for part in content
    )


def extract_sql(text: str) -> str:
    match = _SQL_FENCE.search(text)
    return (match.group(1) if match else text).strip().rstrip(";")


def _load_user_pref(user_id: str) -> str:
    """Per-user formatting preference (seed default + anything the user set)."""
    return prefs_store.get_pref(user_id)


def make_nodes(llm, router_llm, reports_llm, prefs_llm, runner: BigQueryRunner,
               schema_summary: str, retriever=None) -> dict:
    """Build node functions closed over the models, DB client, and schema.

    llm: text-generating chain (with retry+fallbacks applied).
    router_llm: structured-output chain for intent classification.
    reports_llm: structured-output chain for report-management commands.
    prefs_llm: structured-output chain for parsing user preferences.
    """
    # Prompts are (re)loaded per turn — config.load_prompt caches with a short
    # TTL — so editing a prompt (file or Langfuse) takes effect without a restart,
    # and {today} is always the current date on a long-running server.
    def _sql_system():
        return (config.load_prompt("sql_system")
                .replace("{schema}", schema_summary)
                .replace("{today}", date.today().isoformat()))

    def guardrail(state):
        history = state["messages"][-config.MAX_HISTORY_MESSAGES:]
        result = router_llm.invoke(
            [SystemMessage(config.load_prompt("guardrail_system")), *history])
        # Reset per-turn machinery so a persisted thread never carries stale
        # attempts/errors into a new question.
        return {
            "intent": result.intent,
            "attempts": 0,
            "error": "",
            "sql": "",
            "pii_redactions": 0,
            "empty_result": False,
            "pending_delete": [],
            "pending_scope": "",
        }

    def decline(state):
        history = state["messages"][-config.MAX_HISTORY_MESSAGES:]
        response = llm.invoke([SystemMessage(config.load_prompt("decline_system")), *history])
        text = message_text(response)
        return {"report": text, "messages": [AIMessage(text)]}

    def set_preference(state):
        """Remember (or edit/clear) a user's tone or formatting preference — user-level memory."""
        history = state["messages"][-config.MAX_HISTORY_MESSAGES:]
        parsed = prefs_llm.invoke([SystemMessage(config.load_prompt("preference_system")), *history])
        user_id = state["user_id"]
        try:
            if parsed.kind == "clear":
                prefs_store.clear_pref(user_id)
                text = "Done — I've cleared your saved tone and report preferences."
            elif parsed.kind == "tone" and parsed.instruction.strip():
                # A single, replaceable value — setting a new tone edits the old one.
                prefs_store.set_tone(user_id, parsed.instruction)
                text = (f"Got it — I'll write your reports in this tone from now on: "
                        f"“{parsed.instruction}” You can change it anytime just by telling me.")
            elif parsed.instruction.strip():
                # Format prefs are kept as ONE consolidated statement: merge the
                # new request into the existing preference with an LLM so it never
                # accumulates into a contradictory list (latest instruction wins).
                current = prefs_store.get_pref(user_id)
                try:
                    merged = message_text(llm.invoke([
                        SystemMessage(config.load_prompt("preference_merge_system")),
                        HumanMessage(f"CURRENT preference: {current or '(none yet)'}\n"
                                     f"NEW request: {parsed.instruction}"),
                    ])).strip()
                except Exception as exc:
                    logging.warning(f"preference merge failed ({exc}); using latest instruction")
                    merged = parsed.instruction.strip()   # latest-wins fallback
                prefs_store.set_pref(user_id, merged)
                text = (f"Got it — I'll format your reports like this from now on: "
                        f"“{merged}” It applies from your next question.")
            else:
                # Misclassified / nothing concrete stated — never pollute prefs.
                text = ("I didn't catch a specific preference to change — tell me e.g. "
                        "'keep it formal', 'explain things in financial terms', or "
                        "'use bullet points.'")
        except Exception as exc:
            logging.warning(f"preference update failed ({exc})")
            text = ("I understood your preference but couldn't save it just now — "
                    "please try again in a moment.")
        return {"report": text, "messages": [AIMessage(text)]}

    def generate_sql(state):
        history = list(state["messages"][-config.MAX_HISTORY_MESSAGES:])

        # Golden-trio retrieval: once per question (attempt 1), reused on repairs.
        examples = state.get("golden_examples", "")
        if state.get("attempts", 0) == 0 and retriever is not None:
            question = state["messages"][-1].content
            examples = retriever.format_examples(retriever.retrieve(question))

        system = _sql_system() + ("\n\n" + examples if examples else "")
        if state.get("error") and state.get("sql"):
            history.append(HumanMessage(
                f"Your previous query:\n```sql\n{state['sql']}\n```\n"
                f"failed with: {state['error']}\n"
                f"Generate a corrected query that fixes this problem."
            ))
        response = llm.invoke([SystemMessage(system), *history])
        return {
            "sql": extract_sql(message_text(response)),
            "attempts": state.get("attempts", 0) + 1,
            "error": "",
            "golden_examples": examples,
        }

    def validate_sql(state):
        """Static safety check + free BigQuery dry-run before spending quota."""
        error = safety.check_sql(state["sql"])
        if error:
            return {"error": error}
        try:
            job = runner.client.query(
                state["sql"],
                job_config=bigquery.QueryJobConfig(dry_run=True, use_query_cache=False),
            )
        except Exception as exc:
            return {"error": f"BigQuery rejected the query: {exc}"}
        if (job.total_bytes_processed or 0) > config.MAX_BYTES_SCANNED:
            gb = job.total_bytes_processed / 1024**3
            return {"error": (
                f"Query would scan {gb:.1f} GB, above the {config.MAX_BYTES_SCANNED / 1024**3:.0f} GB "
                f"limit. Rewrite it to scan less data (fewer columns, tighter filters)."
            )}
        return {"error": ""}

    def execute_sql(state):
        try:
            df = runner.execute_query(state["sql"])
        except Exception as exc:
            return {"error": str(exc), "result_preview": "", "row_count": 0, "empty_result": False}
        if df.empty:
            # `error` carries the retry hint for the self-heal loop; `empty_result`
            # tells generate_report to frame a give-up as "no data", not "failed".
            return {
                "error": ("The query ran successfully but returned 0 rows. Only adjust value "
                          "encodings that may be wrong (string case, enum spellings, date "
                          "boundary handling). NEVER substitute a different time period, "
                          "entity, or metric than the user asked about. If the requested data "
                          "may genuinely not exist, run a diagnostic query instead (e.g. the "
                          "available MIN/MAX date range, or DISTINCT values of the filtered "
                          "column) so the analyst can explain what data IS available."),
                "result_preview": "",
                "row_count": 0,
                "empty_result": True,
            }
        preview = df.head(config.MAX_REPORT_ROWS).to_csv(index=False)
        return {"result_preview": preview, "row_count": len(df), "error": "", "empty_result": False}

    def generate_report(state):
        question = state["messages"][-1].content
        if state.get("empty_result"):
            outcome = ("The query ran correctly but no rows matched the request — the data "
                       "for what was asked does not appear to exist.")
        elif state.get("error"):
            outcome = f"The query failed with this error:\n{state['error']}"
        else:
            outcome = (
                f"The query returned {state['row_count']} rows. "
                f"First {config.MAX_REPORT_ROWS} rows as CSV:\n{state['result_preview']}"
            )
        prompt = (
            f"Executive's question: {question}\n\n"
            f"SQL that was run:\n{state['sql']}\n\n"
            f"Outcome: {outcome}"
        )
        # Persona and per-user preferences are read at request time so they can
        # change with no redeploy. Layering, most general → most specific:
        #   1. the org-wide persona (set by leadership),
        #   2. this user's own tone (set/edited conversationally),
        #   3. this user's structural formatting preferences.
        user_id = state.get("user_id", "")
        system = config.load_prompt("report_system")
        persona = persona_store.get_persona()
        if persona:
            system += f"\n\n## Baseline tone and voice (set by leadership)\n\n{persona}"
        tone = prefs_store.get_tone(user_id)
        if tone:
            system += (f"\n\n## This user's preferred tone (overrides the baseline)\n\n{tone}")
        pref = _load_user_pref(user_id)
        if pref:
            system += f"\n\n## This user's formatting preference\n\n{pref}"
        response = llm.invoke([SystemMessage(system), prompt])
        return {"report": message_text(response)}

    def scrub_output(state):
        """Final PII defense layer, then auto-save successful analyses.

        Persistence is best-effort: a saved-reports/candidate store outage must
        never fail the turn or lose the already-generated answer.
        """
        clean, hits = safety.scrub_pii(state["report"])
        saved = None
        if not state.get("error") and state.get("row_count", 0) > 0:
            question = state["messages"][-1].content
            try:
                saved = reports_store.save_report(state["user_id"], question, clean)
                # Learning loop: successful interactions become candidate trios
                # awaiting analyst promotion into the golden bucket.
                golden.capture_candidate(state["user_id"], question, state["sql"])
            except Exception as exc:
                logging.warning(f"report persistence failed ({exc}); answer still returned")
        return {
            "report": clean,
            "pii_redactions": hits,
            "messages": [AIMessage(clean)],
            "saved_report_id": saved["id"] if saved else "",
        }

    def resolve_reports(state):
        """Parse a Saved-Reports command and resolve the exact reports in scope.

        Runs the LLM parse and the store lookup BEFORE any confirmation, so
        the set shown to the user is frozen in state — confirm_delete deletes
        exactly those ids, never a recomputed set. Ownership is enforced in
        the store: only the user's own reports can match.
        """
        history = state["messages"][-config.MAX_HISTORY_MESSAGES:]
        command = reports_llm.invoke([SystemMessage(config.load_prompt("manage_reports_system")), *history])
        user = state["user_id"]
        matches = reports_store.find_reports(user, command.mention, command.today_only)

        if command.action == "list":
            if not matches:
                text = "You have no saved reports matching that."
            else:
                lines = [f"You have {len(matches)} saved report(s):", ""]
                lines += [f"- `{r['id']}` — {r['title']} ({r['created_at']})" for r in matches]
                text = "\n".join(lines)
            return {"report": text, "messages": [AIMessage(text)]}

        if not matches:
            text = ("No saved reports of yours match that scope, so nothing was deleted. "
                    "(You can only delete reports you created.)")
            return {"report": text, "messages": [AIMessage(text)]}

        scope_bits = []
        if command.mention:
            scope_bits.append(f"mentioning “{command.mention}”")
        if command.today_only:
            scope_bits.append("created today")
        return {
            "pending_delete": [
                {"id": r["id"], "line": f"{r['id']} — {r['title']} ({r['created_at']})"}
                for r in matches
            ],
            "pending_scope": " and ".join(scope_bits) or "in your library",
        }

    def confirm_delete(state):
        """Deterministic confirmation gate: interrupt(), then act on state only.

        This node re-executes on resume (LangGraph semantics), so it must not
        recompute anything — it reads the frozen pending_delete list and
        deletes exactly those ids on an explicit "yes".
        """
        pending = state["pending_delete"]
        scope = state["pending_scope"]
        answer = interrupt({
            "prompt": f"You are about to permanently delete {len(pending)} report(s) {scope}.",
            "reports": [p["line"] for p in pending],
        })

        if str(answer).strip().lower() in {"y", "yes"}:
            deleted = reports_store.delete_reports(state["user_id"], [p["id"] for p in pending])
            text = f"Done — deleted {deleted} report(s) {scope}."
        else:
            text = "Understood — nothing was deleted."
        return {"report": text, "messages": [AIMessage(text)], "pending_delete": []}

    return {
        "guardrail": guardrail,
        "decline": decline,
        "set_preference": set_preference,
        "resolve_reports": resolve_reports,
        "confirm_delete": confirm_delete,
        "generate_sql": generate_sql,
        "validate_sql": validate_sql,
        "execute_sql": execute_sql,
        "generate_report": generate_report,
        "scrub_output": scrub_output,
    }
