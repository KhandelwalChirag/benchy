"""Conservative request reservations for the shared run budget.

Text-only byte bounds assume a conventional tokenizer with at most one token
per UTF-8 byte plus bounded chat framing. Providers must honor the output cap
and report usage faithfully. A provider violating those assumptions blocks
further requests when detected. Unknown usage retains the full reservation.
"""

from __future__ import annotations

import json
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR
from typing import Any, TYPE_CHECKING

if TYPE_CHECKING:
    from benchy.domain import ModelRef
    from benchy.store import Store

NANO = Decimal(1_000_000_000)


class BudgetDenied(RuntimeError):
    """A request cannot safely be admitted."""


def prompt_bound(body: dict[str, Any]) -> int:
    messages = body.get("messages")
    if not isinstance(messages, list) or not messages:
        raise BudgetDenied("a text-only messages list is required")
    allowed = {"model", "messages", "max_tokens", "max_completion_tokens", "temperature",
               "top_p", "stream", "stream_options", "n", "stop", "frequency_penalty",
               "presence_penalty", "seed", "tools", "tool_choice", "parallel_tool_calls",
               "response_format", "reasoning_effort", "logprobs", "top_logprobs"}
    if set(body) - allowed or body.get("n", 1) != 1:
        raise BudgetDenied("unsupported request fields or multiple completions")
    tools = body.get("tools") or []
    if not isinstance(tools, list) or any(
        not isinstance(tool, dict) or tool.get("type") != "function" for tool in tools
    ):
        raise BudgetDenied("only function tools have bounded token pricing")
    for message in messages:
        if not isinstance(message, dict):
            raise BudgetDenied("invalid message")
        content = message.get("content")
        if content is not None and not isinstance(content, str):
            if not isinstance(content, list) or any(
                not isinstance(part, dict) or part.get("type") != "text"
                or not isinstance(part.get("text"), str) for part in content
            ):
                raise BudgetDenied("multimodal requests cannot be bounded")
    # Include tool schemas, names, and framing. This is deliberately larger
    # than the usual token count and can reject requests near the cap.
    size = len(json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
    return size + 256 + 64 * len(messages)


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

    def reserve(self, model: ModelRef, body: dict[str, Any], output: int) -> tuple[str, int]:
        bound = prompt_bound(body)
        return self.store.reserve_budget_request(
            self.run_id, self.trial_id, self.fence, bound, output,
            model.endpoint_id, model.model_id,
        )

    def settle(self, request_id: str, usage: dict[str, int] | None) -> None:
        self.store.settle_budget_request(request_id, usage)
