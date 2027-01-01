"""A saved endpoint's credentials and prices stay bound to its destination."""

import pytest
from types import SimpleNamespace

from benchy.domain import AgentStep, ModelEndpoint, ModelInfo
from benchy.errors import ValidationError
from benchy.provider_check import ConnectionInput, ProviderCheckService


def _saved_endpoint(context):
    endpoint = ModelEndpoint(
        endpoint_id="mep_route_a",
        project_id=context.project.project_id,
        provider="openai-compatible",
        base_url="https://a.example.invalid/v1",
        api_key_ref="env://SYNTHETIC_A_KEY",
        label="A",
        models=[ModelInfo(model_id="model", label="model",
                          pricing={"input_per_1m": 2, "output_per_1m": 3})],
        pricing={"input_per_1m": 2, "output_per_1m": 3},
    )
    context.store.save_endpoint(endpoint)
    return endpoint


def test_setup_does_not_transfer_saved_key_or_price_to_another_url(context, monkeypatch):
    endpoint = _saved_endpoint(context)
    lookups = []
    monkeypatch.setattr(type(context.settings), "api_key_for",
                        lambda self, ref: lookups.append(ref) or "")
    service = context.setup()
    common = {"model_ref": f"{endpoint.endpoint_id}::model", "provider": endpoint.provider}
    other = service._resolve_model(
        {**common, "base_url": "https://b.example.invalid/v1"},
        project_id=context.project.project_id, session_id="test", created_secrets=[],
    )
    saved = context.store.get_endpoint(other["endpoint_id"])
    assert saved.api_key_ref == ""
    assert saved.pricing == {}
    assert saved.models[0].pricing == {}
    assert other["cost_status"] == "UNKNOWN"
    assert endpoint.api_key_ref not in lookups

    same = service._resolve_model(
        {**common, "base_url": "https://A.example.invalid/v1/"},
        project_id=context.project.project_id, session_id="test", created_secrets=[],
    )
    saved_same = context.store.get_endpoint(same["endpoint_id"])
    assert saved_same.api_key_ref == endpoint.api_key_ref
    assert saved_same.pricing == endpoint.pricing
    assert saved_same.models[0].pricing == endpoint.models[0].pricing


def test_connection_probe_rejects_endpoint_url_mismatch_before_key_lookup(context, monkeypatch):
    endpoint = _saved_endpoint(context)

    def no_lookup(self, ref):
        pytest.fail("a mismatched destination must not resolve any saved credential")

    monkeypatch.setattr(type(context.settings), "api_key_for", no_lookup)
    with pytest.raises(ValidationError, match="base_url does not match"):
        ProviderCheckService(context)._resolve_target(ConnectionInput(
            endpoint_id=endpoint.endpoint_id, provider=endpoint.provider,
            model_id="model", base_url="https://b.example.invalid/v1",
        ))


def test_guided_setup_binds_the_builtin_to_the_selected_endpoint_and_keeps_caps(context, monkeypatch):
    from benchy.benchmarks import ensure_builtins
    from benchy.onboarding.assistant import resolve_setup_assistant

    endpoint = _saved_endpoint(context)
    context.store.save_endpoint(ModelEndpoint(
        "mep_route_b", context.project.project_id, "openai-compatible",
        "https://b.example.invalid/v1", "", "B",
        models=[ModelInfo("different", "different", pricing={"free": True})],
    ))
    monkeypatch.setenv("BENCHY_SETUP_API_KEY_REF", endpoint.api_key_ref)
    monkeypatch.setenv("SYNTHETIC_A_KEY", "synthetic-test-value")
    benchmark = ensure_builtins(context.store, context.settings, context.project.project_id)["terminal_bench"]
    setup = context.setup()
    session = setup.create_session({
        "repo_url": "fixture://demo-harness", "benchmark_version_ids": [benchmark.benchmark_version_id],
        "model_ref": "mep_route_b::different", "max_usd": 0,
        "max_prompt_tokens": 18000, "max_completion_tokens": 3500,
    }, project_id=context.project.project_id)
    assert session["budget"]["max_prompt_tokens"] == 18000
    assert session["budget"]["max_completion_tokens"] == 3500
    record = context.store.get_setup_session(session["session_id"])

    def scan(**kwargs):
        chosen, _ = resolve_setup_assistant(
            settings=context.settings, store=context.store,
            project_id=context.project.project_id, selection=kwargs["assistant"],
            options=kwargs["assistant_options"],
        )
        assert chosen.base_url == "https://b.example.invalid/v1"
        assert chosen.model == "different"
        assert not chosen.api_key
        steps = [AgentStep(0, "assistant", "builtin.propose", output={"status": "invalid_output"}),
                 AgentStep(1, "decision", "assistant.fallback", output={"reason": "sensitive value"})]
        return SimpleNamespace(agent_run_id="agent_synthetic", steps=steps), SimpleNamespace(gate_report={})

    monkeypatch.setattr(context.onboarding, "start_scan", scan)
    setup._harness_for(record, SimpleNamespace(source_id="src_synthetic"))
    assert record["selection"]["assistant_diagnostic"] == {"fallback": True, "status": "invalid_output"}
