"""Conservative static discovery of Python single-task CLI contracts.

This module never imports or executes the checkout. Unsupported parser shapes
remain undiscovered and must be handled by the normal onboarding gates.
"""

from __future__ import annotations

import ast
import importlib.util
import re
import shlex
import tomllib
from pathlib import Path
from typing import Any

_SCRIPT = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*\Z")
_TARGET = re.compile(r"([A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*):([A-Za-z_]\w*)\Z")
_REQUIRED = ("--once", "--workspace", "--model", "--base-url", "--mode",
             "--max-steps", "--provider", "--json", "--env-file", "--skills-dir")

_MODULE = re.compile(r"[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*\Z", re.ASCII)
_PYTHON = re.compile(r"python(?:3(?:\.\d+)?)?\Z")
_TASK_FLAGS = {"--task", "--prompt", "--instruction"}
_WORKSPACE_FLAGS = {"--workspace", "--workdir", "--repo"}
# Only expose known option names. Values may contain credentials or instructions.
_DOCUMENTED_FLAGS = _TASK_FLAGS | _WORKSPACE_FLAGS | {
    "--provider", "--model", "--base-url", "--max-steps", "--max-tool-iterations",
    "--timeout", "--no-trace", "--json", "--non-interactive", "--yes",
}


def _tree(path: Path) -> ast.Module | None:
    try:
        if path.stat().st_size > 256_000:
            return None
        return ast.parse(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, SyntaxError, ValueError):
        return None


def _call_name(node: ast.AST) -> str:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    return ""


def _calls(node: ast.AST, name: str) -> list[ast.Call]:
    return [n for n in ast.walk(node) if isinstance(n, ast.Call) and _call_name(n.func) == name]


def _string(node: ast.AST) -> str:
    return node.value if isinstance(node, ast.Constant) and isinstance(node.value, str) else ""


def _within(root: Path, path: Path) -> Path | None:
    try:
        resolved = path.resolve()
        resolved.relative_to(root.resolve())
        return resolved
    except (OSError, ValueError, RuntimeError):
        return None


def _module_file(root: Path, module: str) -> Path | None:
    relative = Path(*module.split("."))
    for base in (root, root / "src"):
        for candidate in (base / relative.with_suffix(".py"), base / relative / "__init__.py"):
            path = _within(root, candidate)
            if path and path.is_file():
                return path
    return None


def _parser_contract(tree: ast.Module, entry: str) -> dict[str, list[str]] | None:
    functions = {n.name: n for n in tree.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}
    main = functions.get(entry)
    if not main:
        return None
    # Require the entry function to call the parser factory and parse its result.
    factories = []
    for call in _calls(main, "parse_args"):
        if isinstance(call.func, ast.Attribute) and isinstance(call.func.value, ast.Call):
            factories.append(_call_name(call.func.value.func))
    for factory in factories:
        parser = functions.get(factory)
        if not parser or not _calls(parser, "ArgumentParser"):
            continue
        flags: dict[str, list[str]] = {}
        for call in _calls(parser, "add_argument"):
            choices: list[str] = []
            for keyword in call.keywords:
                if keyword.arg == "choices" and isinstance(keyword.value, (ast.List, ast.Tuple, ast.Set)):
                    choices = [_string(v) for v in keyword.value.elts]
            for arg in call.args:
                flag = _string(arg)
                if flag.startswith("--"):
                    flags[flag] = choices
        if not all(flag in flags for flag in _REQUIRED):
            continue
        if "auto" not in flags["--mode"] or "chat" not in flags["--provider"]:
            continue
        return flags
    return None


def _environment_names(root: Path, module_path: Path) -> set[str]:
    # Limit inspection to the entrypoint's package and bounded source files.
    package = module_path.parent
    if package == root or package == root / "src":
        return set()
    names: set[str] = set()
    for path in sorted(package.glob("*.py"))[:80]:
        safe = _within(root, path)
        tree = _tree(safe) if safe else None
        if not tree:
            continue
        for call in [*_calls(tree, "getenv"), *_calls(tree, "get")]:
            environ_get = (
                isinstance(call.func, ast.Attribute)
                and isinstance(call.func.value, ast.Attribute)
                and call.func.value.attr == "environ"
            )
            if call.args and (_call_name(call.func) == "getenv" or environ_get):
                names.add(_string(call.args[0]))
    return names


def discover_documented_module_examples(root: Path) -> list[dict[str, Any]]:
    """Find documented Python task invocations without executing the checkout.

    Return only module names, source locations and recognized option names.
    Example argument values are deliberately never included in the inventory.
    """
    examples: list[dict[str, Any]] = []
    seen: set[str] = set()
    for name in ("README.md", "README.rst", "README"):
        path = _within(root, root / name)
        if not path or not path.is_file():
            continue
        try:
            with path.open("rb") as readme:
                lines = readme.read(128_000).decode("utf-8", errors="replace").splitlines()
        except OSError:
            continue
        in_shell = False
        in_fence = False
        index = 0
        while index < len(lines) and len(examples) < 8:
            line = lines[index].strip()
            if line.startswith("```"):
                if in_fence:
                    in_fence = False
                    in_shell = False
                else:
                    in_fence = True
                    in_shell = line[3:].strip().lower() in {"", "bash", "sh", "shell", "console"}
                index += 1
                continue
            # Ignore all fenced non-shell blocks as well as prose. A closing
            # fence after a non-shell block must not open a shell block.
            if not in_shell:
                index += 1
                continue
            start = index
            parts = []
            while line.endswith("\\") and index + 1 < len(lines) and len(parts) < 12:
                parts.append(line[:-1])
                index += 1
                line = lines[index].strip()
            parts.append(line)
            index += 1
            command = " ".join(parts).removeprefix("$ ")
            try:
                words = shlex.split(command)
            except ValueError:
                continue
            if len(words) < 4 or not _PYTHON.fullmatch(words[0]) or words[1] != "-m":
                continue
            module = words[2]
            if not _MODULE.fullmatch(module) or module in seen:
                continue
            source = _module_file(root, module)
            tree = _tree(source) if source else None
            if not tree or not source:
                continue
            declared = {
                _string(arg) for call in _calls(tree, "add_argument") for arg in call.args
            }
            flags = sorted({word.split("=", 1)[0] for word in words[3:]}
                           & _DOCUMENTED_FLAGS & declared)
            if not (_TASK_FLAGS.intersection(flags) and _WORKSPACE_FLAGS.intersection(flags)):
                continue
            seen.add(module)
            examples.append({
                "module": module,
                "source": source.relative_to(root.resolve()).as_posix(),
                "readme": name,
                "line": start + 1,
                "flags": flags,
            })
    return examples


def _attribute(node: ast.AST, base: str, attr: str) -> bool:
    return (isinstance(node, ast.Attribute) and node.attr == attr
            and isinstance(node.value, ast.Name) and node.value.id == base)


def _provider_statements(body: list[ast.stmt], provider: str) -> list[ast.stmt] | None:
    """Follow only simple provider equality branches without executing code."""
    for statement in body:
        if isinstance(statement, ast.If):
            test = statement.test
            if not (isinstance(test, ast.Compare) and isinstance(test.left, ast.Name)
                    and test.left.id == "provider" and len(test.ops) == 1
                    and isinstance(test.ops[0], ast.Eq) and len(test.comparators) == 1):
                return None
            value = _string(test.comparators[0])
            if not value:
                return None
            return _provider_statements(statement.body if value == provider else statement.orelse, provider)
    return body


def _openai_client_environment(root: Path, module: str, tree: ast.Module) -> bool:
    imports = []
    for node in tree.body:
        if isinstance(node, ast.ImportFrom):
            for alias in node.names:
                if alias.name == "OpenAICompatibleClient" and not alias.asname:
                    name = "." * node.level + (node.module or "")
                    try:
                        imports.append(importlib.util.resolve_name(name, module.rpartition(".")[0]))
                    except (ImportError, ValueError):
                        return False
    if len(imports) != 1 or not _MODULE.fullmatch(imports[0]):
        return False
    path = _module_file(root, imports[0])
    provider_tree = _tree(path) if path else None
    if not provider_tree:
        return False
    classes = [n for n in provider_tree.body if isinstance(n, ast.ClassDef)
               and n.name == "OpenAICompatibleClient"]
    if len(classes) != 1:
        return False
    init = next((n for n in classes[0].body if isinstance(n, ast.FunctionDef)
                 and n.name == "__init__"), None)
    if not init:
        return False
    found = set()
    for node in ast.walk(init):
        if not isinstance(node, ast.Assign):
            continue
        for attr, env in (("api_key", "OPENAI_API_KEY"), ("base_url", "OPENAI_BASE_URL")):
            if not any(_attribute(target, "self", attr) for target in node.targets):
                continue
            for call in _calls(node.value, "get") + _calls(node.value, "getenv"):
                fn = call.func
                if (isinstance(fn, ast.Attribute) and isinstance(fn.value, ast.Attribute)
                        and fn.value.attr == "environ" and call.args and _string(call.args[0]) == env):
                    found.add(attr)
    return found == {"api_key", "base_url"}


def discover_documented_task_cli(root: Path) -> dict[str, Any] | None:
    """Prove one documented task module accepts OpenAI gateway parameters.

    Only source structure and option names are used. README argument values are
    never copied into the resulting candidate.
    """
    candidates = []
    for example in discover_documented_module_examples(root):
        module = example["module"]
        if not {"--task", "--workspace", "--model", "--provider"} <= set(example["flags"]):
            continue
        path = _module_file(root, module)
        tree = _tree(path) if path else None
        if not tree or not _openai_client_environment(root, module, tree):
            continue
        functions = {n.name: n for n in tree.body if isinstance(n, ast.FunctionDef)}
        mains = []
        for guard in tree.body:
            if not (isinstance(guard, ast.If) and isinstance(guard.test, ast.Compare)
                    and isinstance(guard.test.left, ast.Name) and guard.test.left.id == "__name__"
                    and len(guard.test.ops) == 1 and isinstance(guard.test.ops[0], ast.Eq)
                    and len(guard.test.comparators) == 1 and _string(guard.test.comparators[0]) == "__main__"):
                continue
            mains.extend(_call_name(n.func) for n in ast.walk(guard) if isinstance(n, ast.Call))
        if len(mains) != 1 or mains[0] not in functions:
            continue
        main = functions[mains[0]]
        parsers = [n.func.value.func.id for n in _calls(main, "parse_args")
                   if isinstance(n.func, ast.Attribute) and isinstance(n.func.value, ast.Call)
                   and isinstance(n.func.value.func, ast.Name)]
        if len(parsers) != 1 or parsers[0] not in functions:
            continue
        parser = functions[parsers[0]]
        if not _calls(parser, "ArgumentParser"):
            continue
        flags: dict[str, tuple[list[str], str]] = {}
        integer_flags: set[str] = set()
        for call in _calls(parser, "add_argument"):
            choices: list[str] = []
            dest = ""
            for keyword in call.keywords:
                if keyword.arg == "choices" and isinstance(keyword.value, (ast.List, ast.Tuple, ast.Set)):
                    choices = [_string(v) for v in keyword.value.elts]
                if keyword.arg == "dest":
                    dest = _string(keyword.value)
            for arg in call.args:
                flag = _string(arg)
                if flag.startswith("--"):
                    flags[flag] = (choices, dest or flag[2:].replace("-", "_"))
                    if any(k.arg == "type" and isinstance(k.value, ast.Name) and k.value.id == "int"
                           for k in call.keywords) and not choices:
                        integer_flags.add(flag)
        if not {"--task", "--workspace", "--model", "--provider"} <= flags.keys():
            continue
        if "openai" not in flags["--provider"][0]:
            continue
        if not all(flags[flag][1] == flag[2:] for flag in ("--task", "--workspace", "--model", "--provider")):
            continue
        # Require the parsed provider/model to reach the same factory and the
        # task and workspace to be used by the executable entry point.
        if not all(any(_attribute(n, "args", attr) for n in ast.walk(main))
                   for attr in ("task", "workspace", "provider", "model")):
            continue
        factories = [n for n in ast.walk(main) if isinstance(n, ast.Call) and isinstance(n.func, ast.Name)
                     and len(n.args) >= 2 and _attribute(n.args[0], "args", "provider")
                     and _attribute(n.args[1], "args", "model") and n.func.id in functions]
        if len(factories) != 1:
            continue
        factory = functions[factories[0].func.id]
        if len(factory.args.args) < 2 or factory.args.args[0].arg != "provider":
            continue
        selected = _provider_statements(factory.body, "openai")
        if selected is None:
            continue
        calls = [c for statement in selected for c in _calls(statement, "OpenAICompatibleClient")]
        if len(calls) != 1 or any(k.arg in {"api_key", "base_url"} for k in calls[0].keywords):
            continue
        model_arg = factory.args.args[1].arg
        if not any(k.arg == "model" and isinstance(k.value, ast.Name) and k.value.id == model_arg
                   for k in calls[0].keywords):
            continue
        optional = []
        for flag in ("--timeout", "--max-tool-iterations"):
            if flag in integer_flags:
                optional.append(flag)
        candidates.append({"module": module, "source": example["source"], "readme": example["readme"],
                           "line": example["line"], "optional": optional})
    return candidates[0] if len(candidates) == 1 else None


def discover_headless_cli(root: Path) -> list[dict[str, Any]]:
    """Return source-backed, unambiguous Python CLI candidates in stable order."""
    project = _within(root, root / "pyproject.toml")
    try:
        if not project or project.stat().st_size > 256_000:
            return []
        config = tomllib.loads(project.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, tomllib.TOMLDecodeError):
        return []
    scripts = config.get("project", {}).get("scripts", {})
    if not isinstance(scripts, dict):
        return []
    candidates: list[dict[str, Any]] = []
    for script, target in sorted(scripts.items()):
        match = _TARGET.fullmatch(target) if isinstance(target, str) else None
        if not _SCRIPT.fullmatch(script) or not match:
            continue
        module, entry = match.groups()
        path = _module_file(root, module)
        tree = _tree(path) if path else None
        flags = _parser_contract(tree, entry) if tree else None
        if not flags or not path:
            continue
        names = _environment_names(root, path)
        prefix = re.sub(r"[^A-Z0-9]", "", script.upper())
        env: dict[str, str] = {}
        # Only use aliases actually present in source. Never read their values.
        if prefix + "_API_KEY" in names:
            env[prefix + "_API_KEY"] = "{api_key}"
        if prefix + "_STORE" in names:
            env[prefix + "_STORE"] = "false"
        if prefix + "_SEND_KEY_TO_LOCAL" in names:
            env[prefix + "_SEND_KEY_TO_LOCAL"] = "true"
        if prefix + "_EMBEDDINGS" in names:
            env[prefix + "_EMBEDDINGS"] = "false"
        candidates.append({
            "script": script,
            "target": target,
            "source": path.relative_to(root.resolve()).as_posix(),
            "flags": sorted(flags),
            "env": env,
        })
    # Multiple aliases of the same callable are equivalent. Prefer the name
    # matching the module, then lexical order. Distinct callables are ambiguous.
    if len({candidate["target"] for candidate in candidates}) > 1:
        return []
    return sorted(candidates, key=lambda c: (
        re.sub(r"[^a-z0-9]", "", c["script"].lower()) !=
        re.sub(r"[^a-z0-9]", "", c["target"].split(".")[0].lower()),
        c["script"],
    ))[:1]
