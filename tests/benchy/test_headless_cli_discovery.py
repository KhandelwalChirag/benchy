"""Static CLI discovery must be source-backed and never execute a checkout."""

from pathlib import Path

from benchy.onboarding.cli_discovery import discover_headless_cli
from benchy.onboarding.scanner import headless_cli_candidate, propose_manifest, scan, source_dict


PARSER = """
import argparse
from pathlib import Path
Path('EXECUTED').write_text('unsafe')
def build_parser():
    parser = argparse.ArgumentParser()
    parser.add_argument('--once')
    parser.add_argument('--workspace')
    parser.add_argument('--model')
    parser.add_argument('--base-url')
    parser.add_argument('--mode', choices=['auto', 'ask'])
    parser.add_argument('--max-steps')
    parser.add_argument('--provider', choices=['auto', 'chat'])
    parser.add_argument('--json', action='store_true')
    parser.add_argument('--env-file')
    parser.add_argument('--skills-dir')
    parser.add_argument('--no-skill-evolution', action='store_true')
    parser.add_argument('--quiet', action='store_true')
    parser.add_argument('--version', action='version')
    return parser
def main():
    return build_parser().parse_args()
"""


def _repo(root: Path, parser: str = PARSER) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    package = root / "samplepilot"
    package.mkdir()
    (root / "pyproject.toml").write_text(
        '[project]\nname = "samplepilot"\nversion = "1.0.0"\n'
        '[project.scripts]\nsamplepilot = "samplepilot.cli:main"\n',
        encoding="utf-8",
    )
    (package / "cli.py").write_text(parser, encoding="utf-8")
    (package / "client.py").write_text(
        "import os\n"
        "key = os.getenv('SAMPLEPILOT_API_KEY')\n"
        "store = os.environ.get('SAMPLEPILOT_STORE')\n"
        "embedding = os.getenv('SAMPLEPILOT_EMBEDDINGS')\n"
        "local = os.getenv('SAMPLEPILOT_SEND_KEY_TO_LOCAL')\n",
        encoding="utf-8",
    )
    return root


def test_discovery_and_repair_are_static_and_content_addressed(tmp_path):
    repo = _repo(tmp_path / "checkout")
    inventory = scan(repo)
    assert not (repo / "EXECUTED").exists()
    cli = inventory.cli_candidates[0]
    assert cli["source"] == "samplepilot/cli.py"
    assert cli["env"] == {
        "SAMPLEPILOT_API_KEY": "{api_key}",
        "SAMPLEPILOT_STORE": "false",
        "SAMPLEPILOT_EMBEDDINGS": "false",
        "SAMPLEPILOT_SEND_KEY_TO_LOCAL": "true",
    }
    payload = propose_manifest(inventory, source_dict(repo_url="https://example.test/repo", commit="a" * 40))
    original = payload["manifest"]
    repaired = headless_cli_candidate(inventory, original)
    assert repaired is not None
    assert repaired["manifest_id"] != original["manifest_id"]
    assert "--once {instruction}" in repaired["entrypoint"]["command_template"]
    assert "--no-skill-evolution" in repaired["entrypoint"]["command_template"]
    assert repaired["entrypoint"]["env"]["SAMPLEPILOT_API_KEY"] == "{api_key}"
    assert original["entrypoint"]["command_template"] != repaired["entrypoint"]["command_template"]
    assert headless_cli_candidate(inventory, repaired) is None
    assert not (repo / "EXECUTED").exists()


def test_missing_flags_or_unlinked_parser_fail_closed(tmp_path):
    for name, parser in (
        ("missing", PARSER.replace("'--base-url'", "'--other-url'")),
        ("unlinked", PARSER.replace("build_parser().parse_args()", "other().parse_args()")),
        ("wrong_mode", PARSER.replace("['auto', 'ask']", "['ask']")),
        ("wrong_provider", PARSER.replace("['auto', 'chat']", "['auto']")),
    ):
        assert discover_headless_cli(_repo(tmp_path / name, parser)) == []


def test_unsafe_script_or_module_outside_checkout_is_ignored(tmp_path):
    repo = _repo(tmp_path / "checkout")
    project = repo / "pyproject.toml"
    project.write_text(
        '[project]\nname = "samplepilot"\n[project.scripts]\n'
        '"bad;command" = "samplepilot.cli:main"\n'
        'escape = "outside:main"\n',
        encoding="utf-8",
    )
    assert discover_headless_cli(repo) == []


def test_distinct_cli_targets_are_ambiguous(tmp_path):
    repo = _repo(tmp_path / "checkout")
    with (repo / "pyproject.toml").open("a", encoding="utf-8") as project:
        project.write('other = "samplepilot.cli:other"\n')
    cli = repo / "samplepilot" / "cli.py"
    with cli.open("a", encoding="utf-8") as source:
        source.write("\ndef other():\n    return build_parser().parse_args()\n")
    assert discover_headless_cli(repo) == []
