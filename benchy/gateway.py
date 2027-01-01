"""Per-trial OpenAI-compatible gateway.

Every model call made by an evaluated harness passes through one gateway
instance for one trial. It:

- owns the upstream credential (the sandbox only ever sees a placeholder),
- records request/response metadata and a full transcript artifact,
- costs the call from the frozen price table for this run,
- enforces prompt/completion token caps and the remaining USD budget,
- classifies upstream 429/5xx for the Guardian,
- never mutates the response body.

Logging failure is non-fatal: a broken log must not break a measurement.
"""

from __future__ import annotations

import errno
import json
import socket
import ssl
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable, Optional, TYPE_CHECKING

from benchy.costing import CostStatus, observed_cost_status, price_status
from benchy.domain import ModelRef
from benchy.hashing import canonical_json, sha256_text
from benchy.budget import BudgetDenied, UnsupportedRequest

if TYPE_CHECKING:
    from benchy.budget import BudgetLedger

_HOP_BY_HOP = {
    "connection",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "te",
    "trailers",
    "transfer-encoding",
    "upgrade",
    "host",
    "content-length",
}

_NOT_SENT = "X-Benchy-Not-Sent"
_APIS = {"/chat/completions": "chat", "/responses": "responses", "/messages": "messages"}


def _api_for(path: str) -> str:
    clean = path.split("?", 1)[0].rstrip("/")
    return _APIS.get(clean[3:] if clean.startswith("/v1/") else clean, "")


def _never_sent(reason: Any) -> bool:
    """True only for failures that happen before the request leaves the host."""
    if isinstance(reason, (ConnectionRefusedError, socket.gaierror, ssl.SSLCertVerificationError)):
        return True
    return isinstance(reason, OSError) and reason.errno in {errno.ENETUNREACH, errno.EHOSTUNREACH}


def _not_processed(status: int) -> bool:
    """Rejections the provider did not bill. Timeouts stay uncertain."""
    return status in {503, 529} or (400 <= status < 500 and status not in {408, 499})


def estimate_prompt_tokens(messages: Any) -> int:
    if isinstance(messages, str):
        return max(1, len(messages) // 4)
    if not isinstance(messages, list):
        return 1
    chars = 0
    for message in messages:
        if isinstance(message, dict):
            content = message.get("content")
            if isinstance(content, str):
                chars += len(content)
            elif isinstance(content, list):
                for part in content:
                    if isinstance(part, dict):
                        chars += len(str(part.get("text", "")))
    return max(1, chars // 4)


def usage_from_sse(payload: bytes) -> Optional[dict[str, int]]:
    """Return the provider's ``usage`` from an OpenAI-compatible SSE stream.

    A streamed call carries no JSON body; the accounting (when the upstream is
    asked with ``stream_options.include_usage``) arrives in the final ``data:``
    chunk. Return ``None`` when the stream contains no usage at all — the caller
    must then record unknown usage rather than estimate a completion count from
    bytes that are protocol framing, not model output.
    """
    usage: Optional[dict[str, Any]] = None
    for line in payload.decode("utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line.startswith("data:"):
            continue
        data = line[len("data:"):].strip()
        if not data or data == "[DONE]":
            continue
        try:
            chunk = json.loads(data)
        except json.JSONDecodeError:
            continue
        if isinstance(chunk, dict) and isinstance(chunk.get("usage"), dict):
            usage = chunk["usage"]
    return _complete_usage(usage)


def _complete_usage(usage: Any) -> Optional[dict[str, int]]:
    if not isinstance(usage, dict):
        return None
    counts = {key: usage.get(key) for key in ("prompt_tokens", "completion_tokens")}
    if any(type(value) is not int or value < 0 for value in counts.values()):
        return None
    return counts


def response_usage(payload: bytes) -> Optional[dict[str, int]]:
    """Return only complete provider usage, including streamed responses."""
    try:
        value = json.loads(payload)
    except (ValueError, UnicodeDecodeError):
        return usage_from_sse(payload)
    return _complete_usage(value.get("usage")) if isinstance(value, dict) else None


def _events(payload: bytes) -> list[dict[str, Any]]:
    """The JSON objects in a body: one document, or an SSE stream."""
    text = payload.decode("utf-8", errors="replace")
    chunks = [text] if text.lstrip().startswith("{") else [
        line.strip()[5:] for line in text.splitlines() if line.strip().startswith("data:")
    ]
    events = []
    for chunk in chunks:
        try:
            value = json.loads(chunk)
        except json.JSONDecodeError:
            continue
        if isinstance(value, dict):
            events.append(value)
    return events


def api_usage(
    api: str, payload: bytes
) -> tuple[Optional[dict[str, int]], Optional[dict[str, int]], int]:
    """Return (reported usage, ledger charge, cache-write tokens) for one API.

    The ledger charges a cache write twice: providers bill it above the input
    rate, and the charge must never be below the bill.
    """
    if api not in {"responses", "messages"}:
        usage = response_usage(payload)
        return usage, usage, 0
    events = _events(payload)
    raw: dict[str, Any] = {}
    if len(events) == 1 and events[0].get("type") in (None, "message", "response"):
        raw = events[0].get("usage") or {}
    elif api == "responses":
        for event in events:
            if event.get("type") in {"response.completed", "response.incomplete", "response.failed"}:
                raw = (event.get("response") or {}).get("usage") or {}
    else:
        # Only a finished stream states the final output count.
        start: dict[str, Any] = {}
        delta: dict[str, Any] = {}
        for event in events:
            if event.get("type") == "message_start":
                start = (event.get("message") or {}).get("usage") or {}
            elif event.get("type") == "message_delta":
                delta = event.get("usage") or {}
        if start and "output_tokens" in delta and any(e.get("type") == "message_stop" for e in events):
            raw = {**start, **{k: v for k, v in delta.items() if v is not None}}
    counts = [raw.get("input_tokens"), raw.get("output_tokens")]
    written, read = 0, 0
    if api == "messages":
        written = raw.get("cache_creation_input_tokens") or 0
        read = raw.get("cache_read_input_tokens") or 0
    if any(type(v) is not int or v < 0 for v in [*counts, written, read]):
        return None, None, 0
    usage = {"prompt_tokens": counts[0] + read + written, "completion_tokens": counts[1]}
    return usage, {**usage, "prompt_tokens": usage["prompt_tokens"] + written}, written


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


@dataclass
class GatewayConfig:
    run_id: str
    trial_id: str
    model: ModelRef
    upstream_base_url: str
    upstream_api_key: str = ""
    log_path: str | Path = ""
    transcript_path: str | Path = ""
    max_prompt_tokens: int = 0
    max_completion_tokens: int = 0
    # A per-call output ceiling. The run budget is a *total*, not a request
    # size: sending it verbatim as `max_tokens` asks providers for millions of
    # tokens and is rejected (HTTP 400/402) before the model answers.
    max_tokens_per_call: int = 32768
    max_usd: Optional[float] = None
    advertise_host: str = "127.0.0.1"
    bind_host: str = "127.0.0.1"
    timeout_s: float = 600.0
    # How long a request may wait for other trials' reservations to settle.
    budget_wait_s: float = 0.0
    on_call: Optional[Callable[[dict[str, Any]], None]] = None
    budget_ledger: Optional[BudgetLedger] = None


@dataclass
class CallRecord:
    ts: float
    run_id: str
    trial_id: str
    model: str
    prompt_tokens: int
    completion_tokens: int
    cost_usd: float
    price_known: bool
    status: int
    duration_s: float
    path: str
    streamed: bool = False
    request_sha: str = ""
    response_sha: str = ""
    error: str = ""
    budget_exceeded: str = ""
    cost_status: str = CostStatus.UNKNOWN.value
    # False when a streamed call carried no usable ``usage`` object. The token
    # counts are then genuinely unknown, not a measured zero.
    usage_known: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {
            "ts": self.ts,
            "run_id": self.run_id,
            "trial_id": self.trial_id,
            "model": self.model,
            "prompt_tokens": self.prompt_tokens,
            "completion_tokens": self.completion_tokens,
            "cost_usd": self.cost_usd,
            "price_known": self.price_known,
            "cost_status": self.cost_status,
            "usage_known": self.usage_known,
            "status": self.status,
            "duration_s": round(self.duration_s, 4),
            "path": self.path,
            "streamed": self.streamed,
            "request_sha": self.request_sha,
            "response_sha": self.response_sha,
            "error": self.error,
            "budget_exceeded": self.budget_exceeded,
        }


@dataclass
class GatewayStats:
    calls: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    cost_usd: float = 0.0
    unknown_price_calls: int = 0
    unknown_usage_calls: int = 0
    cost_status: str = CostStatus.UNKNOWN.value
    errors: int = 0
    budget_exceeded: bool = False
    budget_reason: str = ""
    # Set by a refused API shape and cleared by any later successful call, so a
    # harness that probes and falls back is not excluded.
    unsupported_reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "calls": self.calls,
            "prompt_tokens": self.prompt_tokens,
            "completion_tokens": self.completion_tokens,
            "cost_usd": round(self.cost_usd, 6),
            "unknown_price_calls": self.unknown_price_calls,
            "unknown_usage_calls": self.unknown_usage_calls,
            "cost_status": self.cost_status,
            "usd_cap_enforceable": (
                self.unknown_price_calls == 0 and self.unknown_usage_calls == 0
            ),
            "errors": self.errors,
            "budget_exceeded": self.budget_exceeded,
            "budget_reason": self.budget_reason,
        }


class Gateway:
    def __init__(self, config: GatewayConfig):
        self.config = config
        self.stats = GatewayStats()
        self._lock = threading.RLock()
        self._forward_lock = threading.Lock()
        self._stopping = threading.Event()
        self._server: Optional[ThreadingHTTPServer] = None
        self._thread: Optional[threading.Thread] = None
        self.port: Optional[int] = None
        self._log_path = Path(config.log_path) if config.log_path else None
        self._transcript_path = (
            Path(config.transcript_path) if config.transcript_path else None
        )
        for path in (self._log_path, self._transcript_path):
            if path is not None:
                path.parent.mkdir(parents=True, exist_ok=True)

    # -- lifecycle --------------------------------------------------------

    @property
    def base_url(self) -> str:
        if self.port is None:
            raise RuntimeError("gateway is not running")
        return f"http://{self.config.advertise_host}:{self.port}/v1"

    def start(self) -> str:
        self._server = ThreadingHTTPServer(
            (self.config.bind_host or "127.0.0.1", 0), _handler(self)
        )
        self.port = self._server.server_address[1]
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        return self.base_url

    def stop(self) -> None:
        self._stopping.set()
        if self._server:
            self._server.shutdown()
            self._server.server_close()
            self._server = None

    def __enter__(self) -> "Gateway":
        self.start()
        return self

    def __exit__(self, *exc: object) -> None:
        self.stop()

    # -- forwarding -------------------------------------------------------

    def target_url(self, path: str) -> str:
        base = self.config.upstream_base_url.rstrip("/")
        if base.endswith("/v1") and path.startswith("/v1"):
            path = path[3:] or "/"
        return base + path

    def _budget_check(self, body: dict[str, Any]) -> tuple[bool, str, int]:
        prompt_estimate = estimate_prompt_tokens(body.get("messages") or body.get("prompt") or "")
        with self._lock:
            if (
                self.config.max_prompt_tokens
                and self.stats.prompt_tokens + prompt_estimate > self.config.max_prompt_tokens
            ):
                return (
                    False,
                    f"prompt-token cap reached ({self.stats.prompt_tokens} + "
                    f"{prompt_estimate} > {self.config.max_prompt_tokens})",
                    0,
                )
            if (
                self.config.max_completion_tokens
                and self.stats.completion_tokens >= self.config.max_completion_tokens
            ):
                return (
                    False,
                    f"completion-token cap reached ({self.stats.completion_tokens} >= "
                    f"{self.config.max_completion_tokens})",
                    0,
                )
            if (
                self.config.max_usd is not None
                and self.config.model.cost_status != CostStatus.KNOWN_FREE.value
                and self.stats.cost_usd >= self.config.max_usd
            ):
                return (
                    False,
                    f"USD cap reached ({self.stats.cost_usd:.4f} >= {self.config.max_usd:.4f})",
                    0,
                )
            remaining_prompt = (
                self.config.max_prompt_tokens - self.stats.prompt_tokens
                if self.config.max_prompt_tokens
                else 0
            )
            remaining_completion = (
                self.config.max_completion_tokens - self.stats.completion_tokens
                if self.config.max_completion_tokens
                else 0
            )
        return True, "", remaining_completion

    def _upstream_request(
        self, method: str, url: str, headers: dict[str, str], body: bytes
    ) -> urllib.request.Request:
        request = urllib.request.Request(url=url, data=body or None, method=method)
        anthropic = False
        for key, value in headers.items():
            if key.lower() in _HOP_BY_HOP:
                continue
            if key.lower() == "authorization" and self.config.upstream_api_key:
                continue
            if key.lower() == "x-api-key" and self.config.upstream_api_key:
                anthropic = True
                continue
            request.add_header(key, value)
        if anthropic:
            request.add_header("x-api-key", self.config.upstream_api_key)
        elif self.config.upstream_api_key:
            request.add_header("Authorization", f"Bearer {self.config.upstream_api_key}")
        if body:
            request.add_header("Content-Type", "application/json")
        return request

    def _send(
        self, request: urllib.request.Request
    ) -> tuple[int, dict[str, str], bytes]:
        """Send one upstream attempt and return (status, headers, body)."""
        try:
            response = urllib.request.urlopen(request, timeout=self.config.timeout_s)
            payload = response.read()
            headers = {
                k: v
                for k, v in response.headers.items()
                if k.lower() not in _HOP_BY_HOP and k.lower() != _NOT_SENT.lower()
            }
            return response.status, headers, payload
        except urllib.error.HTTPError as exc:
            return (
                exc.code,
                {"Content-Type": exc.headers.get("Content-Type", "application/json")},
                exc.read(),
            )
        except urllib.error.URLError as exc:
            payload = json.dumps(
                {
                    "error": {
                        "message": f"benchy gateway: upstream unreachable: {exc.reason}",
                        "type": "upstream_unreachable",
                    }
                }
            ).encode()
            failed = {"Content-Type": "application/json"}
            if _never_sent(exc.reason):
                failed[_NOT_SENT] = "1"
            return 502, failed, payload

    def forward(
        self, method: str, path: str, headers: dict[str, str], body: bytes
    ) -> tuple[int, dict[str, str], bytes, dict[str, Any], bool]:
        """Return (status, headers, body, parsed_request, streamed)."""
        # Keep admission and accounting atomic for requests sharing a trial
        # gateway. Requests on other trial gateways remain concurrent.
        with self._forward_lock:
            return self._forward(method, path, headers, body)

    def _forward(
        self, method: str, path: str, headers: dict[str, str], body: bytes
    ) -> tuple[int, dict[str, str], bytes, dict[str, Any], bool]:
        try:
            request_body = json.loads(body.decode("utf-8")) if body else {}
        except (json.JSONDecodeError, UnicodeDecodeError):
            request_body = {}
        if not isinstance(request_body, dict):
            request_body = {}

        usage_option_injected = False
        client_stream_options: Any = None

        # A harness that appends /v1 to a base URL already ending in it.
        if path.startswith("/v1/v1/"):
            path = path[3:]
        api = _api_for(path)
        is_chat = api == "chat"
        ledgered = self.config.budget_ledger is not None
        if ledgered and path.split("?", 1)[0].endswith("/messages/count_tokens"):
            # Optional and not billed: harnesses carry on without it.
            return self._unsupported(path, "token counting is not offered", request_body, status=404)
        if ledgered and (method != "POST" or not api):
            return self._unsupported(
                path, f"unsupported API {method} {path.split('?', 1)[0]}: the run budget cannot bound it",
                request_body,
            )
        if self.config.max_usd == 0 and not is_chat:
            return self._budget_response("a zero-dollar budget requires the frozen chat model", request_body)
        if is_chat:
            mutated = request_body.get("model") != self.config.model.model_id
            request_body["model"] = self.config.model.model_id
            allowed, reason, remaining = (
                (True, "", 0) if self.config.budget_ledger is not None
                else self._budget_check(request_body)
            )
            if not allowed:
                return self._budget_response(reason, request_body)

            # Clamp the completion budget without altering provider semantics:
            # the client's own max_tokens is a request, the cap is policy. When
            # the client sends none, inject the per-call ceiling (or what is
            # left of the run budget, if smaller) — never the whole run budget,
            # which providers reject as an impossible output request.
            token_key = "max_completion_tokens" if "max_completion_tokens" in request_body else "max_tokens"
            if self.config.budget_ledger is not None and all(
                key in request_body for key in ("max_tokens", "max_completion_tokens")
            ):
                return self._unsupported(path, "specify only one output token limit", request_body)
            max_tokens = request_body.get(token_key)
            per_call_cap = int(self.config.max_tokens_per_call or 0)
            limit = per_call_cap or remaining
            if remaining and per_call_cap:
                limit = min(remaining, per_call_cap)
            if limit and (
                not isinstance(max_tokens, int) or max_tokens <= 0 or max_tokens > limit
            ):
                request_body[token_key] = limit
                mutated = True

            # Streaming responses only carry token accounting when the request
            # asks for it (OpenAI-compatible ``stream_options``). Without this
            # the gateway has no usage to record and must fall back to unknown.
            # Remember what the client sent: an upstream that predates the
            # parameter rejects it with a 400, and that must not fail the call.
            client_stream_options = request_body.get("stream_options")
            if request_body.get("stream") and not (
                isinstance(client_stream_options, dict)
                and "include_usage" in client_stream_options
            ):
                options = (
                    dict(client_stream_options)
                    if isinstance(client_stream_options, dict)
                    else {}
                )
                options["include_usage"] = True
                request_body["stream_options"] = options
                mutated = True
                usage_option_injected = True

            if mutated:
                body = json.dumps(request_body).encode("utf-8")
        elif ledgered:
            request_body["model"] = self.config.model.model_id
            token_key = "max_output_tokens" if api == "responses" else "max_tokens"

        reservation = None
        granted_by_budget = 0
        if self.config.budget_ledger is not None:
            requested = request_body.get(token_key)
            ceiling = int(self.config.max_tokens_per_call or 32768)
            if type(requested) is int and requested > 0:
                ceiling = min(ceiling, requested)
            wanted = ceiling
            try:
                reservation, ceiling = self.config.budget_ledger.reserve(
                    self.config.model, request_body, ceiling, api,
                    wait_s=self.config.budget_wait_s, stop=self._stopping,
                )
            except UnsupportedRequest as exc:
                return self._unsupported(path, str(exc), request_body)
            except BudgetDenied as exc:
                return self._budget_response(str(exc), request_body)
            if ceiling < wanted:
                granted_by_budget = ceiling
            request_body[token_key] = ceiling
            body = json.dumps(request_body).encode("utf-8")
            thinking = request_body.get("thinking")
            budgeted = thinking.get("budget_tokens") if isinstance(thinking, dict) else None
            if api == "messages" and granted_by_budget and type(budgeted) is int and budgeted >= ceiling:
                self.config.budget_ledger.settle(reservation, {"prompt_tokens": 0, "completion_tokens": 0})
                return self._budget_response(
                    "run budget leaves less output than the thinking budget", request_body)

        url = self.target_url(path)
        request = self._upstream_request(method, url, headers, body)

        started = time.time()
        streamed = bool(request_body.get("stream"))
        try:
            status, resp_headers, payload = self._send(request)
            if (
                usage_option_injected
                and status == 400
                and b"stream_options" in payload
            ):
                # The upstream does not accept stream_options. Retry exactly once
                # without it, under the same reservation (the 400 spent nothing);
                # accounting then falls back to unknown usage instead of turning
                # a measurement into an HTTP 400.
                retry_body = dict(request_body)
                if isinstance(client_stream_options, dict):
                    retry_body["stream_options"] = client_stream_options
                else:
                    retry_body.pop("stream_options", None)
                body = json.dumps(retry_body).encode("utf-8")
                request = self._upstream_request(method, url, headers, body)
                status, resp_headers, payload = self._send(request)
                request_body = retry_body
        except Exception:
            if reservation is not None:
                self.config.budget_ledger.settle(reservation, None)
            raise
        not_sent = resp_headers.pop(_NOT_SENT, None) is not None
        used, charge, cache_written = api_usage(api, payload)
        if reservation is not None:
            if charge is None and (not_sent or _not_processed(status)):
                charge = {"prompt_tokens": 0, "completion_tokens": 0}
            self.config.budget_ledger.settle(reservation, charge)

        if "text/event-stream" in str(resp_headers.get("Content-Type") or "").lower():
            streamed = True

        truncated = (
            "run budget truncated the model response"
            if granted_by_budget and used and used["completion_tokens"] >= granted_by_budget
            else ""
        )
        self.record(
            path=path,
            request_body=request_body,
            response_payload=payload,
            status=status,
            duration_s=time.time() - started,
            streamed=streamed,
            budget_truncated=truncated,
            usage=used,
            cache_written=cache_written,
        )
        return status, resp_headers, payload, request_body, streamed

    def _budget_response(
        self, reason: str, request_body: dict[str, Any]
    ) -> tuple[int, dict[str, str], bytes, dict[str, Any], bool]:
        payload = json.dumps(
            {
                "error": {
                    "message": f"benchy budget: {reason}",
                    "type": "benchy_budget_exceeded",
                    "code": "budget_exceeded",
                }
            }
        ).encode()
        self.record(
            path="/v1/chat/completions",
            request_body=request_body,
            response_payload=payload,
            status=429,
            duration_s=0.0,
            streamed=False,
            budget_reason=reason,
        )
        return 429, {"Content-Type": "application/json"}, payload, request_body, False

    def _unsupported(
        self, path: str, reason: str, request_body: dict[str, Any], *, status: int = 400,
    ) -> tuple[int, dict[str, str], bytes, dict[str, Any], bool]:
        """Refuse locally, non-retryably: this is not a rate limit or a spent budget."""
        payload = json.dumps(
            {
                "type": "error",
                "error": {
                    "message": f"benchy gateway: {reason}",
                    "type": "benchy_unsupported_request",
                    "code": "unsupported_request",
                },
            }
        ).encode()
        self.record(
            path=path,
            request_body=request_body,
            response_payload=payload,
            status=status,
            duration_s=0.0,
            streamed=False,
            unsupported=reason,
        )
        return status, {"Content-Type": "application/json"}, payload, request_body, False

    # -- accounting -------------------------------------------------------

    def record(
        self,
        *,
        path: str,
        request_body: dict[str, Any],
        response_payload: bytes,
        status: int,
        duration_s: float,
        streamed: bool,
        budget_reason: str = "",
        budget_truncated: str = "",
        unsupported: str = "",
        usage: Optional[dict[str, int]] = None,
        cache_written: int = 0,
    ) -> CallRecord:
        prompt_tokens = 0
        completion_tokens = 0
        response_json: dict[str, Any] = {}
        try:
            response_json = json.loads(response_payload.decode("utf-8"))
        except (json.JSONDecodeError, UnicodeDecodeError):
            response_json = {}
        if usage is None and isinstance(response_json, dict):
            usage = _complete_usage(response_json.get("usage"))
        if usage is None and streamed:
            # SSE body: the final data chunk carries provider usage when the
            # upstream honoured ``stream_options.include_usage``.
            usage = usage_from_sse(response_payload)
        # A local budget rejection never reaches the provider. Otherwise an
        # incomplete usage response is unknown, even with a known tariff.
        local = bool(budget_reason or unsupported)
        usage_known = usage is not None or local
        if usage is not None:
            prompt_tokens = usage["prompt_tokens"]
            completion_tokens = usage["completion_tokens"]
        elif not local and not streamed:
            # Keep token estimates for admission while marking them as unknown
            # usage in the ledger and report.
            prompt_tokens = estimate_prompt_tokens(
                request_body.get("messages") or request_body.get("prompt") or ""
            )
            content = ""
            if isinstance(response_json, dict):
                choices = response_json.get("choices") or []
                if choices and isinstance(choices[0], dict):
                    message = choices[0].get("message") or {}
                    content = str(message.get("content") or "")
            if content:
                completion_tokens = max(1, len(content) // 4)

        model = str(request_body.get("model") or self.config.model.model_id)
        model_ref = self.config.model
        status_value = price_status(
            model_ref.price_known,
            model_ref.input_per_1m,
            model_ref.output_per_1m,
        )
        # The frozen table has no cache-write rate, so such a call has no price.
        if cache_written and status_value != CostStatus.KNOWN_FREE.value:
            status_value = CostStatus.UNKNOWN.value
        price_known = status_value != CostStatus.UNKNOWN.value
        cost = 0.0
        if price_known:
            cost = round(
                prompt_tokens / 1_000_000 * model_ref.input_per_1m
                + completion_tokens / 1_000_000 * model_ref.output_per_1m,
                6,
            )
        record_status = status_value
        if not usage_known:
            # The price may be known, but the token counts are not: pricing an
            # unknown usage at zero would claim a measured cost of $0.00.
            record_status = CostStatus.UNKNOWN.value
        if status >= 500 or status == 429:
            # A rejected call still has a real (usually empty) usage record; the
            # Guardian uses the status, not an invented token count.
            pass

        record = CallRecord(
            ts=time.time(),
            run_id=self.config.run_id,
            trial_id=self.config.trial_id,
            model=model,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            cost_usd=cost,
            price_known=price_known,
            status=status,
            duration_s=duration_s,
            path=path,
            streamed=streamed,
            request_sha=sha256_text(canonical_json(request_body)),
            response_sha=sha256_text(response_payload.decode("utf-8", errors="replace")),
            error=(
                str(response_json.get("error", {}).get("message", ""))[:500]
                if isinstance(response_json, dict) and status >= 400
                else ""
            ),
            budget_exceeded=budget_reason or budget_truncated,
            cost_status=record_status,
            usage_known=usage_known,
        )
        self._append(record, request_body, response_payload)
        with self._lock:
            self.stats.calls += 1
            self.stats.prompt_tokens += prompt_tokens
            self.stats.completion_tokens += completion_tokens
            self.stats.cost_usd = round(self.stats.cost_usd + cost, 6)
            if not price_known:
                self.stats.unknown_price_calls += 1
            if not usage_known:
                self.stats.unknown_usage_calls += 1
            self.stats.cost_status = observed_cost_status(
                calls=self.stats.calls,
                unknown_price_calls=self.stats.unknown_price_calls,
                unknown_usage_calls=self.stats.unknown_usage_calls,
                cost_usd=self.stats.cost_usd,
                fallback=status_value,
            )
            if status >= 400:
                self.stats.errors += 1
            if unsupported and status == 400:
                self.stats.unsupported_reason = unsupported
            elif 200 <= status < 300:
                self.stats.unsupported_reason = ""
            if budget_reason or budget_truncated:
                self.stats.budget_exceeded = True
                self.stats.budget_reason = budget_reason or budget_truncated
        if self.config.on_call is not None:
            try:
                self.config.on_call(record.to_dict())
            except Exception:  # noqa: BLE001 - observability must not break calls
                pass
        return record

    def _append(
        self, record: CallRecord, request_body: dict[str, Any], response_payload: bytes
    ) -> None:
        try:
            if self._log_path is not None:
                with open(self._log_path, "a", encoding="utf-8") as f:
                    f.write(canonical_json(record.to_dict()) + "\n")
            if self._transcript_path is not None:
                line = {
                    "ts": record.ts,
                    "trial_id": self.config.trial_id,
                    "model": record.model,
                    "request": {
                        "messages": request_body.get("messages", request_body.get("input", [])),
                        "max_tokens": request_body.get("max_tokens"),
                        "stream": bool(request_body.get("stream")),
                    },
                    "response": response_payload.decode("utf-8", errors="replace")[:200_000],
                    "usage": {
                        "prompt_tokens": record.prompt_tokens,
                        "completion_tokens": record.completion_tokens,
                    },
                    "cost_usd": record.cost_usd,
                    "price_known": record.price_known,
                    "usage_known": record.usage_known,
                    "status": record.status,
                }
                with open(self._transcript_path, "a", encoding="utf-8") as f:
                    f.write(canonical_json(line) + "\n")
        except OSError:
            pass


def _handler(gateway: Gateway):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        server_version = "benchy-gateway/1.0"

        def log_message(self, *args: object) -> None:
            return

        def _read(self) -> bytes:
            length = int(self.headers.get("Content-Length") or 0)
            return self.rfile.read(length) if length else b""

        def _send(self, status: int, headers: dict[str, str], payload: bytes) -> None:
            self.send_response(status)
            for key, value in headers.items():
                if key.lower() in {"transfer-encoding", "content-length"}:
                    continue
                self.send_header(key, value)
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def do_GET(self) -> None:  # noqa: N802
            if self.path.rstrip("/").endswith("/models"):
                payload = json.dumps(
                    {
                        "object": "list",
                        "data": [
                            {
                                "id": gateway.config.model.model_id,
                                "object": "model",
                                "owned_by": "benchy",
                            }
                        ],
                    }
                ).encode()
                self._send(200, {"Content-Type": "application/json"}, payload)
                return
            if self.path.rstrip("/").endswith("/healthz"):
                self._send(200, {"Content-Type": "application/json"}, b'{"ok":true}')
                return
            self._send(404, {"Content-Type": "application/json"}, b'{"error":"not found"}')

        def do_POST(self) -> None:  # noqa: N802
            body = self._read()
            try:
                status, headers, payload, _, _ = gateway.forward(
                    "POST", self.path, {k: v for k, v in self.headers.items()}, body
                )
            except Exception as exc:  # noqa: BLE001 - gateway must answer
                payload = json.dumps(
                    {"error": {"message": f"benchy gateway error: {exc}", "type": "gateway_error"}}
                ).encode()
                status, headers = 502, {"Content-Type": "application/json"}
            self._send(status, headers, payload)

    return Handler


@dataclass
class RunBudget:
    """Run-level accounting shared by trials (thread-safe)."""

    max_usd: Optional[float]
    max_prompt_tokens: int
    max_completion_tokens: int
    spent_usd: float = 0.0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    calls: int = 0
    unknown_price_calls: int = 0
    unknown_usage_calls: int = 0
    cost_status: str = CostStatus.UNKNOWN.value
    _lock: threading.RLock = field(default_factory=threading.RLock)

    def add(self, call: dict[str, Any]) -> None:
        with self._lock:
            self.calls += 1
            self.spent_usd = round(self.spent_usd + float(call.get("cost_usd", 0.0)), 6)
            self.prompt_tokens += int(call.get("prompt_tokens", 0))
            self.completion_tokens += int(call.get("completion_tokens", 0))
            if not call.get("price_known", True):
                self.unknown_price_calls += 1
            if not call.get("usage_known", True):
                self.unknown_usage_calls += 1
            self.cost_status = observed_cost_status(
                calls=self.calls,
                unknown_price_calls=self.unknown_price_calls,
                unknown_usage_calls=self.unknown_usage_calls,
                cost_usd=self.spent_usd,
                fallback=str(call.get("cost_status") or CostStatus.UNKNOWN.value),
            )

    def remaining(self) -> dict[str, Any]:
        with self._lock:
            return {
                "max_usd": None if self.max_usd is None else max(0.0, self.max_usd - self.spent_usd),
                "max_prompt_tokens": max(0, self.max_prompt_tokens - self.prompt_tokens),
                "max_completion_tokens": max(
                    0, self.max_completion_tokens - self.completion_tokens
                ),
                "spent_usd": self.spent_usd,
                "prompt_tokens": self.prompt_tokens,
                "completion_tokens": self.completion_tokens,
                "calls": self.calls,
                "unknown_price_calls": self.unknown_price_calls,
                "unknown_usage_calls": self.unknown_usage_calls,
                "cost_status": self.cost_status,
                "usd_cap_enforceable": (
                    self.unknown_price_calls == 0 and self.unknown_usage_calls == 0
                ),
            }
