"""NVIDIA reasoning controls are opt-in and scoped to the official endpoint."""

import pytest

from benchy.onboarding.assistant import AssistantLimits, AssistantRequest, BuiltinSetupAssistant


def _request_payload(monkeypatch, url, budget):
    if budget is None:
        monkeypatch.delenv("BENCHY_SETUP_NIM_REASONING_BUDGET", raising=False)
    else:
        monkeypatch.setenv("BENCHY_SETUP_NIM_REASONING_BUDGET", budget)
    assistant = BuiltinSetupAssistant(base_url=url, model="test", limits=AssistantLimits(max_completion_tokens=8000))
    captured = []

    def post(target, payload, headers):
        captured.append(payload)
        return {"choices": [{"message": {"content": '{"unsupported": true}'}}]}, False

    monkeypatch.setattr(assistant, "_post", post)
    response = assistant.propose(AssistantRequest(prompt="test"))
    return captured, response


def test_nim_budget_is_opt_in_and_preserves_completion_limit(monkeypatch):
    url = "https://integrate.api.nvidia.com/v1"
    captured, _ = _request_payload(monkeypatch, url, None)
    assert "reasoning_budget" not in captured[0]
    assert "chat_template_kwargs" not in captured[0]
    captured, _ = _request_payload(monkeypatch, url, "1024")
    assert captured[0]["reasoning_budget"] == 1024
    assert captured[0]["chat_template_kwargs"] == {"enable_thinking": True}
    assert captured[0]["max_tokens"] == 8000


@pytest.mark.parametrize("url", [
    "https://integrate.api.nvidia.com.evil.example/v1",
    "https://integrate.api.nvidia.com/v1/other",
    "http://integrate.api.nvidia.com/v1",
    "https://integrate.api.nvidia.com:443/v1",
    "https://other.example/v1",
])
def test_other_endpoints_never_receive_nvidia_options(monkeypatch, url):
    captured, _ = _request_payload(monkeypatch, url, "1024")
    assert "reasoning_budget" not in captured[0]
    assert "chat_template_kwargs" not in captured[0]


@pytest.mark.parametrize("budget", ["0", "-1", "4001", "999999999", "invalid"])
def test_invalid_nim_budget_does_not_send_request(monkeypatch, budget):
    captured, response = _request_payload(monkeypatch, "https://integrate.api.nvidia.com/v1", budget)
    assert captured == []
    assert response.status == "unavailable"
