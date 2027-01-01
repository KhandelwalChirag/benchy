import json

import pytest

from benchy.fake_model import FakeModel


@pytest.mark.parametrize(
    ("tool", "expected_arguments"),
    [
        ("write_file", {"path": "/workspace/greeting.txt", "content": "hello, benchy\n"}),
        ("write", {"filePath": "/workspace/greeting.txt", "content": "hello, benchy\n"}),
    ],
)
def test_fake_model_writes_using_declared_tool_contract(tool, expected_arguments):
    model = FakeModel()
    body = {
        "messages": [{"role": "user", "content": "BENCHY_TASK_ID=write-greeting"}],
        "tools": [{"type": "function", "function": {"name": tool}}],
    }
    response, *_ = model.complete(body)
    choice = response["choices"][0]
    call = choice["message"]["tool_calls"][0]["function"]
    assert choice["finish_reason"] == "tool_calls"
    assert call["name"] == tool
    assert json.loads(call["arguments"]) == expected_arguments

    body["messages"].extend([choice["message"], {"role": "tool", "content": "written"}])
    response, *_ = model.complete(body)
    assert response["choices"][0]["finish_reason"] == "stop"


def test_fake_model_does_not_claim_success_for_unknown_tool():
    response, *_ = FakeModel().complete({
        "messages": [{"role": "user", "content": "BENCHY_TASK_ID=write-greeting"}],
        "tools": [{"type": "function", "function": {"name": "unknown_writer"}}],
    })
    message = response["choices"][0]["message"]
    assert "tool_calls" not in message
    assert message["content"] == "no deterministic tool protocol for this harness"
