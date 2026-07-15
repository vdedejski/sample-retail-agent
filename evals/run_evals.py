"""Golden-set eval harness: does the agent answer held-out questions correctly?

For each case:
1. Run the agent end-to-end on the question.
2. Run the human-written reference SQL.
3. Score numeric agreement: the reference's key figures should appear among
   the agent's result values, within a ±5% tolerance (definitional/rounding
   drift across analysts is expected; exact equality is too brittle).
4. LLM-as-judge: is the report faithful to the question and the data
   (no scope substitution, no invented numbers)?

Exit code 0 iff all cases pass completion + agreement; judge verdicts are
reported (advisory in the prototype, gating in CI in production).

Usage: .venv/bin/python evals/run_evals.py
"""
import json
import sys
import uuid
import warnings
from pathlib import Path

warnings.filterwarnings("ignore")
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pandas as pd
from langchain_core.messages import HumanMessage, SystemMessage
from pydantic import BaseModel, Field

from bg_client import BigQueryRunner
from src.agent import config
from src.agent.graph import build_agent, resilient_llm


class JudgeVerdict(BaseModel):
    faithful: bool
    reason: str = Field(description="One short sentence.")


def numeric_values(df) -> set:
    values = set()
    for value in df.select_dtypes("number").to_numpy().flatten():
        if pd.isna(value):
            continue
        values.add(round(float(value), 2))
    return values


def main() -> int:
    cases = json.loads((Path(__file__).parent / "cases.json").read_text())
    agent = build_agent()
    judge = resilient_llm(JudgeVerdict)
    runner = BigQueryRunner(project_id=config.GOOGLE_CLOUD_PROJECT)

    failures = 0
    for case in cases:
        cfg = {"configurable": {"thread_id": f"eval-{case['id']}-{uuid.uuid4().hex[:6]}"}}
        state = agent.invoke(
            {"messages": [HumanMessage(case["question"])], "user_id": "eval"}, cfg
        )
        completed = not state.get("error") and state.get("row_count", 0) > 0

        agreement = None
        verdict = JudgeVerdict(faithful=False, reason="not judged")
        if completed:
            ref_vals = numeric_values(runner.execute_query(case["reference_sql"]))
            agent_vals = numeric_values(runner.execute_query(state["sql"]))

            def matched(ref):
                tolerance = max(0.05 * abs(ref), 0.01)
                return any(abs(ref - a) <= tolerance for a in agent_vals)
            agreement = (sum(matched(v) for v in ref_vals) / len(ref_vals)) if ref_vals else 1.0

            try:
                verdict = judge.invoke([
                    SystemMessage("You are a strict QA judge for analyst reports."),
                    (f"Question asked: {case['question']}\n\n"
                     f"Report produced:\n{state['report']}\n\n"
                     "Judge ONLY: does the report faithfully answer the question asked "
                     "(same scope, no invented figures, honest about limitations)?"),
                ])
            except Exception as exc:
                verdict = JudgeVerdict(faithful=False, reason=f"judge unavailable: {exc}")

        ok = completed and (agreement or 0) >= 0.5
        failures += 0 if ok else 1
        print(f"[{'PASS' if ok else 'FAIL'}] {case['id']}: completed={completed} "
              f"agreement={agreement if agreement is None else f'{agreement:.0%}'} "
              f"judge_faithful={verdict.faithful} ({verdict.reason[:70]})")

    print(f"\n{len(cases) - failures}/{len(cases)} cases passed")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
