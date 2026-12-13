"""Claude client, usage/cost accounting and the retry-once policy for LLM steps."""
import anthropic

from . import db
from .prompts import PROMPT_VERSION

# $ per million tokens: input, output, cache read, cache write (5 min).
PRICES = {
    "claude-opus-5-5": (4.0, 20.0, 0.20, 5.0),
    "claude-sonnet-5-5": (2.0, 10.0, 0.10, 2.5),
    "claude-haiku-5-5": (0.10, 0.50, 0.01, 0.125),
}
# Server-side refusal fallback (beta); "default" lets the API pick the fallback model by refusal category.
COMMON = {"betas": ["server-side-fallback-2026-07-01"], "fallbacks": "default"}

_client: anthropic.AsyncAnthropic | None = None


class LLMError(Exception):
    pass


def client() -> anthropic.AsyncAnthropic:
    global _client
    if _client is None:
        _client = anthropic.AsyncAnthropic()   # resolves ANTHROPIC_API_KEY / `ant auth login` profile
    return _client


def set_client(c: anthropic.AsyncAnthropic | None) -> None:
    global _client
    _client = c


def cost_usd(model: str, usage) -> float:
    pin, pout, pread, pwrite = PRICES.get(model, PRICES["claude-opus-5-5"])
    return ((usage.input_tokens or 0) * pin + (usage.output_tokens or 0) * pout
            + (usage.cache_read_input_tokens or 0) * pread
            + (usage.cache_creation_input_tokens or 0) * pwrite) / 1e6


def record(ctx, step: str, resp) -> None:
    u = resp.usage
    cost = cost_usd(resp.model, u)
    sp = ctx.budget.spent
    sp["llm_calls"] += 1
    sp["input_tokens"] += (u.input_tokens or 0) + (u.cache_read_input_tokens or 0) + (u.cache_creation_input_tokens or 0)
    sp["output_tokens"] += u.output_tokens or 0
    sp["cost_usd"] = round(sp["cost_usd"] + cost, 6)
    db.add_event(ctx.run_id, "llm_call", {"step": step, "model": resp.model, "stop_reason": resp.stop_reason,
                                          "input_tokens": u.input_tokens, "output_tokens": u.output_tokens,
                                          "cost_usd": round(cost, 6), "prompt_version": PROMPT_VERSION})


async def call(ctx, step: str, make):
    """Run one LLM request; on API failure, refusal or truncation retry the step once, then raise LLMError."""
    problem = ""
    for _ in range(2):
        try:
            resp = await make()
        except (anthropic.APIStatusError, anthropic.APIConnectionError) as e:
            problem = f"{type(e).__name__}: {e}"
            continue
        record(ctx, step, resp)
        if resp.stop_reason == "refusal":
            problem = "the model declined (refusal)"
            continue
        if resp.stop_reason == "max_tokens":
            problem = "the output was truncated (max_tokens)"
            continue
        return resp
    raise LLMError(f"{step} failed twice: {problem}")

