from __future__ import annotations

import os
from pathlib import Path

import pytest

from benchy.onboarding.agent import OnboardingAgent
from benchy.onboarding.assistant import AssistantResponse
from benchy.onboarding.cli_discovery import discover_documented_task_cli
from benchy.onboarding.scanner import documented_task_candidate, propose_manifest, scan


TASK = '''\
import argparse
from .provider import OpenAICompatibleClient

def parser():
    p = argparse.ArgumentParser()
    p.add_argument("--provider", choices=["openai", "other"])
    p.add_argument("--model")
    p.add_argument("--workspace")
    p.add_argument("--task")
    p.add_argument("--timeout", type=int)
    p.add_argument("--max-tool-iterations", type=int)
    return p

def build(provider, model, timeout):
    if provider == "other":
        return None
    else:
        return OpenAICompatibleClient(model=model, timeout=timeout)

def main():
    args = parser().parse_args()
    workspace = args.workspace
    client = build(args.provider, args.model, args.timeout)
    task = args.task
    return client, workspace, task

if __name__ == "__main__":
    main()
'''
PROVIDER = '''\
import os
class OpenAICompatibleClient:
    def __init__(self, model=None, timeout=None, api_key=None, base_url=None):
        self.api_key = api_key or os.environ.get("OPENAI_API_KEY")
        self.base_url = (base_url or os.environ.get("OPENAI_BASE_URL", "default")).rstrip("/")
'''
SOURCE = {"repo_url": "https://example.com/sample", "commit": "a" * 40}


def project(root: Path) -> Path:
    pkg = root / "sample"
    pkg.mkdir(parents=True)
    (pkg / "__init__.py").write_text("")
    (pkg / "task.py").write_text(TASK)
    (pkg / "provider.py").write_text(PROVIDER)
    (root / "README.md").write_text(
        "```bash\npython -m sample.task --provider other --model SECRET_MODEL "
        "--workspace /private --task 'SECRET PROMPT' --timeout 999\n```\n"
    )
    (root / "pyproject.toml").write_text(
        '[project]\nname = "sample"\nversion = "1.0.0"\n'
        '[project.scripts]\nsample = "sample.task:main"\n'
    )
    return root


def test_static_candidate_uses_only_proven_flags_and_gateway(tmp_path):
    root = project(tmp_path / "project")
    # Importing the module would fail. Discovery must read ASTs only.
    task = root / "sample/task.py"
    task.write_text("raise RuntimeError('must not execute')\n" + TASK)
    cli = discover_documented_task_cli(root)
    assert cli and cli["module"] == "sample.task"
    inv = scan(root)
    baseline = propose_manifest(inv, SOURCE)["manifest"]
    candidate = documented_task_candidate(inv, baseline)
    assert candidate
    command = candidate["entrypoint"]["command_template"]
    assert command == ("python -m sample.task --provider openai --model {model} "
                       "--workspace {workdir} --task {instruction} --timeout 60 "
                       "--max-tool-iterations {max_steps}")
    assert candidate["entrypoint"]["env"]["OPENAI_BASE_URL"] == "{base_url}"
    assert candidate["health"]["version_command"] == "python -m sample.task --help"
    assert "SECRET" not in command and "/private" not in command
    assert candidate["manifest_id"] != baseline["manifest_id"]


@pytest.mark.parametrize("file,old,new", [
    ("task.py", 'choices=["openai", "other"]', 'choices=["other"]'),
    ("task.py", '"--workspace"', '"--folder"'),
    ("task.py", 'build(args.provider, args.model, args.timeout)', 'build(args.provider, "fixed", args.timeout)'),
    ("task.py", 'return OpenAICompatibleClient(model=model, timeout=timeout)',
     'return OpenAICompatibleClient(model=model, base_url="https://wrong.example")'),
    ("task.py", 'if provider == "other"', 'if provider == "openai"'),
    ("provider.py", '"OPENAI_BASE_URL"', '"OTHER_URL"'),
    ("provider.py", '"OPENAI_API_KEY"', '"OTHER_KEY"'),
])
def test_wrong_source_clues_fail_closed(tmp_path, file, old, new):
    root = project(tmp_path / "project")
    path = root / "sample" / file
    path.write_text(path.read_text().replace(old, new))
    assert discover_documented_task_cli(root) is None


def test_two_documented_valid_modules_are_ambiguous(tmp_path):
    root = project(tmp_path / "project")
    (root / "sample/second.py").write_text(TASK)
    with (root / "README.md").open("a") as readme:
        readme.write("```sh\npython -m sample.second --provider openai --model x --workspace x --task x\n```\n")
    assert discover_documented_task_cli(root) is None


def test_builtin_uses_full_gate_before_calling_assistant(tmp_path):
    root = project(tmp_path / "project")
    inv = scan(root)
    calls = []

    def gates(manifest):
        calls.append(manifest)
        return {"passed": True, "verdict": "pass", "checks": []}

    class Builtin:
        kind = "builtin"

        def propose(self, request):
            raise AssertionError("static candidate should be gated first")

    outcome = OnboardingAgent(inventory=inv, source=SOURCE,
                              assistant=Builtin(), gate_runner=gates,
                              probe_root=tmp_path / "probe").run()
    assert len(calls) == 1
    assert calls[0]["metadata"]["documented_task_cli"]["module"] == "sample.task"
    assert outcome.report["assistant"]["used"] is False
    assert outcome.report["gate_attempts"][0]["passed"] is True


def test_external_assistant_is_attempted_before_static_fallback(tmp_path):
    root = project(tmp_path / "project")
    calls = []

    class External:
        kind = "codex"

        def propose(self, request):
            calls.append("assistant")
            return AssistantResponse(status="unavailable", error="offline")

    def gates(manifest):
        calls.append("gate")
        return {"passed": True, "verdict": "pass", "checks": []}

    OnboardingAgent(inventory=scan(root), source=SOURCE, assistant=External(),
                    gate_runner=gates, probe_root=tmp_path / "probe").run()
    assert calls == ["assistant", "gate"]


@pytest.mark.skipif(os.environ.get("BENCHY_TEST_DOCUMENTED_DOCKER") != "1",
                    reason="explicit local Docker integration")
def test_documented_candidate_passes_real_docker_gates(tmp_path, context):
    from benchy.domain import SourceRepo
    from benchy.hashing import hash_tree
    from benchy.onboarding.gates import HarnessGateRunner

    root = project(tmp_path / "project")
    # A dependency-free wheel backend keeps this integration test offline.
    (root / "pyproject.toml").write_text(
        '[build-system]\nrequires = []\nbuild-backend = "backend"\nbackend-path = ["."]\n'
        '[project]\nname = "sample"\nversion = "1.0.0"\n'
        '[project.scripts]\nsample = "sample.task:main"\n'
    )
    (root / "backend.py").write_text('''\
from pathlib import Path
from zipfile import ZipFile, ZipInfo

def build_wheel(wheel_directory, config_settings=None, metadata_directory=None):
    filename = "sample-1.0.0-py3-none-any.whl"
    files = {str(p): p.read_bytes() for p in Path("sample").glob("*.py")}
    info = "sample-1.0.0.dist-info/"
    files[info + "METADATA"] = b"Metadata-Version: 2.1\\nName: sample\\nVersion: 1.0.0\\n"
    files[info + "WHEEL"] = b"Wheel-Version: 1.0\\nGenerator: fixture\\nRoot-Is-Purelib: true\\nTag: py3-none-any\\n"
    files[info + "RECORD"] = "".join(name + ",,\\n" for name in [*files, info + "RECORD"]).encode()
    with ZipFile(Path(wheel_directory) / filename, "w") as wheel:
        for name, data in files.items():
            wheel.writestr(ZipInfo(name), data)
    return filename
''')
    runtime = TASK.replace('    return client, workspace, task', '''\
    import json
    import urllib.request
    body = {"model": args.model, "messages": [{"role": "user", "content": task}],
            "tools": [{"type": "function", "function": {"name": "write_file"}}]}
    req = urllib.request.Request(client.base_url + "/chat/completions", data=json.dumps(body).encode(),
                                 headers={"Authorization": "Bearer " + client.api_key,
                                          "Content-Type": "application/json"})
    with urllib.request.urlopen(req) as response:
        result = json.load(response)
    call = result["choices"][0]["message"]["tool_calls"][0]
    arguments = json.loads(call["function"]["arguments"])
    from pathlib import Path
    Path(arguments["path"]).write_text(arguments["content"])
''')
    (root / "sample/task.py").write_text(runtime)
    source = SourceRepo(source_id="src_fixture", project_id=context.project.project_id,
                        repo_url=SOURCE["repo_url"], commit=SOURCE["commit"],
                        local_path=str(root), tree_hash=hash_tree(root))
    inv = scan(root)
    baseline = propose_manifest(inv, SOURCE)["manifest"]
    candidate = documented_task_candidate(inv, baseline)
    assert candidate
    runner = HarnessGateRunner(settings=context.settings, groups=context.groups,
                               artifacts=context.artifacts, fake_model=context.fake_model, runtime="docker")
    outcome = runner.run(source, candidate)
    assert outcome.passed, outcome.to_report(candidate["manifest_id"])
