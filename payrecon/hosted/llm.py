"""The LLM layer, network part (roadmap 6.5, Linear LEA-72): one call to Claude per run, on demand.

Configured by `ANTHROPIC_API_KEY` (Render environment, never the repo). `PAYRECON_LLM_MODEL` overrides the model;
`PAYRECON_LLM_GEO` pins inference geography (data residency) once the account's value is confirmed. The call
asks for JSON in a fixed schema; `payrecon.llm.check` then drops every sentence whose amounts are not the
engine's own figures before anything is shown. Thinking stays on at the model's default effort; the request
opts into Anthropic's default refusal fallback so a declined request is retried server-side.
"""
from __future__ import annotations

import json
import os

from .. import llm as core

DEFAULT_MODEL = "claude-opus-5-5"


class LLMError(RuntimeError):
    pass


def configured() -> bool:
    return bool(os.environ.get("ANTHROPIC_API_KEY"))


def complete(system: str, user: str, schema: dict) -> tuple[dict, dict]:
    """(parsed JSON, usage) from the Messages API. Imported lazily: the SDK is an optional dependency."""
    try:
        import anthropic
    except ImportError:
        raise LLMError("the anthropic package is not installed (pip install '.[hosted]')") from None
    client = anthropic.Anthropic()
    kwargs = {"model": os.environ.get("PAYRECON_LLM_MODEL") or DEFAULT_MODEL, "max_tokens": 8000,
              "system": system, "messages": [{"role": "user", "content": user}],
              "output_config": {"format": {"type": "json_schema", "schema": schema}},
              "betas": ["server-side-fallback-2026-07-01"], "fallbacks": "default"}
    if os.environ.get("PAYRECON_LLM_GEO"):
        kwargs["inference_geo"] = os.environ["PAYRECON_LLM_GEO"]
    try:
        with client.beta.messages.stream(**kwargs) as stream:
            response = stream.get_final_message()
    except anthropic.RateLimitError:
        raise LLMError("the model is rate limited; try again in a minute") from None
    except anthropic.APIStatusError as e:
        raise LLMError(f"model request failed: HTTP {e.status_code}: {e.message}") from None
    except anthropic.APIConnectionError as e:
        raise LLMError(f"cannot reach the model endpoint: {e}") from None
    if response.stop_reason == "refusal":
        raise LLMError("the model declined this request")
    if response.stop_reason == "max_tokens":
        raise LLMError("the model's answer was cut off; try again")
    text = next((b.text for b in response.content if b.type == "text"), "")
    try:
        data = json.loads(text)
    except ValueError:
        raise LLMError("the model did not return the expected JSON") from None
    usage = {"model": response.model, "input_tokens": response.usage.input_tokens, "output_tokens": response.usage.output_tokens}
    return data, usage


def explain(run: dict, decisions: dict, labels: dict, call=None) -> dict:
    """Digest -> model -> checked prose. `call` is injectable for tests; returns what the run page stores."""
    d = core.digest(run, decisions, labels)
    data, usage = (call or complete)(core.SYSTEM, core.prompt(d), core.SCHEMA)
    out = core.check(data, d)
    out["usage"] = usage
    out["unexplained"] = len(d["unexplained"])
    return out
