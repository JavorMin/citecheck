"""Step 1: plan. Claude (structured output) or the offline stand-in."""
import functools
import json

from pydantic import BaseModel

from . import llm, prompts
from .config import S
from .textutil import keywords


class SubQuestion(BaseModel):
    text: str
    queries: list[str]


class Plan(BaseModel):
    restated_question: str
    subquestions: list[SubQuestion]
    must_contain: list[str]
    prefer_sources: list[str]
    distrust_sources: list[str]


def tidy(plan: Plan) -> Plan:
    """Clamp to the plan's shape: 1-6 sub-questions, 1-3 non-empty queries each."""
    subs = [SubQuestion(text=s.text.strip(), queries=[q.strip() for q in s.queries if q.strip()][:3] or [s.text])
            for s in plan.subquestions if s.text.strip()][:6]
    if not subs:
        raise llm.LLMError("plan has no sub-questions")
    return plan.model_copy(update={"subquestions": subs})


async def claude_plan(ctx, question: str) -> Plan:
    resp = await llm.call(ctx, "plan", lambda: llm.client().beta.messages.parse(
        model=S.model, max_tokens=16000, system=prompts.PLANNER,
        messages=[{"role": "user", "content": f"Research question: {question}"}],
        output_format=Plan, output_config={"effort": "medium"}, **llm.COMMON))
    if resp.parsed_output is None:
        raise llm.LLMError("plan: no parsed output")
    return tidy(resp.parsed_output)


@functools.cache
def standin_script() -> dict:
    path = S.fixture_dir / "standin.json"
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}


async def offline_plan(ctx, question: str) -> Plan:
    """Deterministic stand-in: a scripted plan from fixtures/web/standin.json when the question matches,
    otherwise one sub-question built from the question itself."""
    q = question.lower()
    for entry in standin_script().get("plans", []):
        if any(term in q for term in entry["match_any"]):
            return tidy(Plan(**{"restated_question": question, **entry["plan"]}))
    kw = " ".join(sorted(keywords(question)))
    return Plan(restated_question=question, subquestions=[SubQuestion(text=question, queries=[question, kw])],
                must_contain=[], prefer_sources=["primary", "independent"], distrust_sources=["vendor marketing"])
