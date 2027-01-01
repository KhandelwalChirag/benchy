"""Conservative request reservations for the shared run budget.

Text-only byte bounds assume a conventional tokenizer with at most one token
per UTF-8 byte plus bounded chat framing. Providers must honor the output cap
and report usage faithfully. A provider violating those assumptions blocks
further requests when detected. Unknown usage retains the full reservation.
"""

from __future__ import annotations

import json
import threading
import time
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR
from typing import Any, TYPE_CHECKING

if TYPE_CHECKING:
    from benchy.domain import ModelRef
    from benchy.store import Store

NANO = Decimal(1_000_000_000)


class BudgetDenied(RuntimeError):
    """A request cannot safely be admitted."""


class BudgetPending(BudgetDenied):
    """Denied only by reservations still in flight; settlement may free room."""

    def __init__(self, reason: str, deadline: float):
        super().__init__(reason)
        self.deadline = deadline


class UnsupportedRequest(BudgetDenied):
    """The request's cost has no safe bound; retrying it cannot help."""


# Every field here either cannot change what is billed or is counted by the
# byte bound and the output cap. Anything else is refused by name: a field
# nobody reviewed could buy a second model, tool or modality past a hard cap.
_NEUTRAL = {"model", "stream", "temperature", "top_p", "top_k", "tools", "tool_choice",
            "metadata", "service_tier", "thinking"}
_OPENAI = {"parallel_tool_calls", "reasoning", "stream_options", "store", "user",
           "safety_identifier", "prompt_cache_key", "prompt_cache_retention", "top_logprobs",
           "client_metadata"}
_FIELDS = {
    "chat": _NEUTRAL | _OPENAI | {
        "messages", "max_tokens", "max_completion_tokens", "n", "stop", "frequency_penalty",
        "presence_penalty", "seed", "response_format", "reasoning_effort", "logprobs",
        "verbosity", "logit_bias", "modalities", "functions", "function_call", "usage",
        "include_reasoning", "enable_thinking", "chat_template_kwargs", "min_p", "top_a",
        "typical_p", "repetition_penalty", "min_tokens", "stop_token_ids",
        "include_stop_str_in_output", "skip_special_tokens", "spaces_between_special_tokens",
        "guided_json", "guided_regex", "guided_choice", "guided_grammar",
    },
    # previous_response_id, conversation, prompt and background are left out:
    # they bill input the gateway never sees, or outlive the request.
    "responses": _NEUTRAL | _OPENAI | {
        "input", "instructions", "max_output_tokens", "text", "include", "truncation",
        "max_tool_calls",
    },
    "messages": _NEUTRAL | {
        "messages", "max_tokens", "system", "stop_sequences", "cache_control",
        "output_config", "output_format", "context_management",
    },
}
_TIERS = (None, "auto", "default", "standard", "standard_only", "flex")
_TEXT_PARTS = {"chat": {"text"}, "messages": {"text"},
               "responses": {"text", "input_text", "output_text", "refusal"}}


def _refuse(reason: str) -> None:
    raise UnsupportedRequest(f"unsupported request: {reason}")


def _dicts(value: Any, what: str) -> list[dict[str, Any]]:
    if not isinstance(value, list) or any(not isinstance(item, dict) for item in value):
        _refuse(f"{what} must be a list of objects")
    return value


def _text_only(content: Any, parts: set[str]) -> None:
    if content is None or isinstance(content, str):
        return
    for part in _dicts(content, "content"):
        if part.get("type") not in parts:
            _refuse("multimodal or server-side content cannot be bounded")


def _check_messages(body: dict[str, Any], api: str) -> int:
    """Validate conversation content and return the number of framed items."""
    if api == "responses":
        items = body.get("input")
        if isinstance(items, str):
            return 1
        for item in _dicts(items, "input"):
            kind = item.get("type", "message")
            if kind == "message":
                _text_only(item.get("content"), _TEXT_PARTS[api])
            elif kind in {"function_call_output", "custom_tool_call_output"}:
                _text_only(item.get("output"), _TEXT_PARTS[api])
            elif kind == "reasoning" and item.get("encrypted_content"):
                continue
            elif kind not in {"function_call", "custom_tool_call"}:
                _refuse(f"input item {kind!r} refers to content the gateway cannot see")
        return len(items)
    messages = body.get("messages")
    if not isinstance(messages, list) or not messages:
        _refuse("a text-only messages list is required")
    for message in _dicts(messages, "messages"):
        if "audio" in message:
            _refuse("audio cannot be bounded")
        if api == "chat":
            _text_only(message.get("content"), _TEXT_PARTS[api])
            continue
        content = message.get("content")
        if isinstance(content, str):
            continue
        for block in _dicts(content, "content"):
            if block.get("type") == "tool_result":
                _text_only(block.get("content"), _TEXT_PARTS[api])
            elif block.get("type") not in {"text", "tool_use", "thinking", "redacted_thinking"}:
                _refuse("multimodal or server-side content cannot be bounded")
    if api == "messages":
        _text_only(body.get("system"), _TEXT_PARTS[api])
    return len(messages)


def _has_cache_control(value: Any) -> bool:
    if isinstance(value, dict):
        return "cache_control" in value or any(map(_has_cache_control, value.values()))
    return isinstance(value, list) and any(map(_has_cache_control, value))


def prompt_bound(body: dict[str, Any], api: str = "chat") -> int:
    unknown = sorted(set(body) - _FIELDS[api])
    if unknown:
        _refuse(f"fields with no known cost bound: {', '.join(unknown)}")
    if body.get("n") not in (None, 1):
        _refuse("multiple completions")
    if body.get("modalities") not in (None, ["text"]):
        _refuse("only the text modality can be bounded")
    if body.get("service_tier") not in _TIERS:
        _refuse("paid service tiers are not in the frozen price table")
    tools = body.get("tools") or []
    # Anthropic client tools carry no type (or "custom"); typed ones are built in.
    kinds = {"chat": ("function",), "responses": ("function", "custom"),
             "messages": (None, "custom")}[api]
    if any(tool.get("type") not in kinds for tool in _dicts(tools, "tools")):
        _refuse("only client-side function tools have bounded token pricing")
    include = body.get("include") or []
    if any(item not in ("reasoning.encrypted_content", "message.output_text.logprobs")
           for item in include):
        _refuse("include may bill server-side results")
    edits = (body.get("context_management") or {}).get("edits") or []
    if any(not str(edit.get("type", "")).startswith("clear_") for edit in _dicts(edits, "edits")):
        _refuse("server-side compaction bills extra model calls")
    items = _check_messages(body, api)
    # Include tool schemas, names, and framing. This is deliberately larger
    # than the usual token count and can reject requests near the cap.
    size = len(json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
    bound = size + 256 + 64 * items
    if api == "messages":
        # Tool use adds a hidden system prompt; cache writes bill up to 2x input.
        bound += 1024 if tools else 0
        bound *= 2 if _has_cache_control(body) else 1
    return bound


def usd_nano(tokens_in: int, tokens_out: int, input_rate: str, output_rate: str) -> int:
    amount = (Decimal(tokens_in) * Decimal(input_rate) + Decimal(tokens_out) * Decimal(output_rate)) * 1000
    return int(amount.to_integral_value(rounding=ROUND_CEILING))


def usd_cap_nano(value: Any) -> int:
    return int((Decimal(str(value)) * NANO).to_integral_value(rounding=ROUND_FLOOR))


def output_within_usd(available: int, prompt: int, input_rate: str, output_rate: str) -> int:
    remaining = Decimal(available) - Decimal(prompt) * Decimal(input_rate) * 1000
    rate = Decimal(output_rate) * 1000
    if remaining < 0:
        return 0
    if rate == 0:
        return 2**31 - 1
    return max(0, int((remaining / rate).to_integral_value(rounding=ROUND_FLOOR)))


class BudgetLedger:
    def __init__(self, store: Store, run_id: str, trial_id: str = "", fence: int = 0):
        self.store, self.run_id, self.trial_id, self.fence = store, run_id, trial_id, fence

    def reserve(
        self, model: ModelRef, body: dict[str, Any], output: int, api: str = "chat",
        *, wait_s: float = 0.0, stop: threading.Event | None = None,
    ) -> tuple[str, int]:
        """Reserve, waiting up to ``wait_s`` for other requests to settle.

        A waiter holds no reservation, so waiters cannot deadlock each other.
        Cancel and lease loss deny on the next poll; ``stop`` and the run
        deadline end the wait too.
        """
        bound = prompt_bound(body, api)
        stop = stop or threading.Event()
        give_up = time.monotonic() + wait_s
        waiting = wait_s > 0
        while True:
            try:
                return self.store.reserve_budget_request(
                    self.run_id, self.trial_id, self.fence, bound, output,
                    model.endpoint_id, model.model_id, may_wait=waiting,
                )
            except BudgetPending as pending:
                if stop.wait(0.2) or time.time() >= pending.deadline:
                    raise
                # Out of patience: take what is free now, or be denied.
                waiting = time.monotonic() < give_up

    def settle(self, request_id: str, usage: dict[str, int] | None) -> None:
        self.store.settle_budget_request(request_id, usage)
