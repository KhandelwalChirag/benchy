"""Documented module evidence is bounded, source-backed and value-free."""

from pathlib import Path

from benchy.onboarding.cli_discovery import discover_documented_module_examples
from benchy.onboarding.scanner import scan


def _source(root: Path) -> None:
    package = root / "sample_agent"
    package.mkdir()
    (package / "task.py").write_text(
        "raise RuntimeError('must never execute')\n"
        "parser.add_argument('--workspace')\n"
        "parser.add_argument('--task')\n"
        "parser.add_argument('--model')\n"
        "parser.add_argument('--no-trace')\n",
        encoding="utf-8",
    )


def test_documented_multiline_module_after_excerpt(tmp_path):
    _source(tmp_path)
    (tmp_path / "README.md").write_text(
        "Intro\n" * 1500
        + "```bash\npython3 -m sample_agent.task \\\n"
        + "  --workspace /tmp/private \\\n"
        + "  --task 'private instruction' --model secret-value --no-trace\n```\n",
        encoding="utf-8",
    )
    evidence = discover_documented_module_examples(tmp_path)
    assert evidence == [{
        "module": "sample_agent.task", "source": "sample_agent/task.py",
        "readme": "README.md", "line": 1502,
        "flags": ["--model", "--no-trace", "--task", "--workspace"],
    }]
    assert scan(tmp_path).to_dict()["documented_module_examples"] == evidence
    assert "secret-value" not in repr(evidence)


def test_examples_require_shell_fence_source_and_declared_flags(tmp_path):
    _source(tmp_path)
    (tmp_path / "README.md").write_text(
        "python -m sample_agent.task --workspace x --task y\n"
        "```text\npython -m sample_agent.task --workspace x --task y\n```\n"
        "```bash\npython -m missing.task --workspace x --task y\n"
        "python -m sample_agent.task --workspace x --prompt y\n"
        "python -m sample_agent.task --task y\n```\n",
        encoding="utf-8",
    )
    assert discover_documented_module_examples(tmp_path) == []


def test_readme_scan_is_bounded(tmp_path):
    _source(tmp_path)
    (tmp_path / "README.md").write_text(
        "x" * 128_001 + "\n```bash\npython -m sample_agent.task --workspace x --task y\n```\n",
        encoding="utf-8",
    )
    assert discover_documented_module_examples(tmp_path) == []
