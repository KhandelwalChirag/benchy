"""Private-repository access: link forms, consent, resume, and token secrecy.

Everything runs against a local git-over-HTTP server that requires
authentication, a stub ``gh``, dummy tokens and a temporary HOME. No test
talks to GitHub or reads the host's credentials.
"""

from __future__ import annotations

import base64
import gzip
import json
import logging
import os
import shutil
import stat
import subprocess
import threading
import zlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

import pytest

from benchy import repo_access as ra
from benchy.benchmarks import ensure_fixture_repo
from benchy.errors import ValidationError
from benchy.hashing import hash_tree
from benchy.onboarding import scanner

TOKEN = "github_pat_DUMMYtoken0000000000000000leakcheck"
GH_TOKEN = "gho_DUMMYghcli000000000000000000leakcheck"
STALE = "github_pat_DUMMYrevoked000000000000000000"


# -- local git server ---------------------------------------------------------


def _git(*args: str, cwd: Path) -> str:
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "t",
        "GIT_AUTHOR_EMAIL": "t@example.invalid",
        "GIT_COMMITTER_NAME": "t",
        "GIT_COMMITTER_EMAIL": "t@example.invalid",
    }
    return subprocess.run(
        ["git", *args], cwd=cwd, env=env, check=True, capture_output=True, text=True
    ).stdout.strip()


class Server:
    def __init__(self, root: Path):
        self.root = root
        self.private: set[str] = set()
        self.valid = {TOKEN, GH_TOKEN}
        self.mode = ""  # "", "rate", "sso", "redirect"
        self.redirect_to = ""
        self.auth_seen: list[str] = []
        self.paths: list[str] = []
        self.scopes: str | None = None
        self.other_private: list[str] = []
        server = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def _send(self, status, body=b"", headers=()):
                self.send_response(status)
                for key, value in headers:
                    self.send_header(key, value)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def _token(self):
                header = self.headers.get("Authorization", "")
                if not header:
                    return ""
                server.auth_seen.append(header)
                kind, _, value = header.partition(" ")
                if kind.lower() == "basic":
                    return base64.b64decode(value).decode().partition(":")[2]
                return value

            def do_GET(self):
                self._serve()

            def do_POST(self):
                self._serve()

            def _serve(self):
                url = urlsplit(self.path)
                server.paths.append(self.path)
                token = self._token()
                if url.path.startswith("/api/"):
                    return self._api(url.path[4:], token)
                name = "/".join(url.path.split("/")[1:3]).removesuffix(".git")
                if server.mode == "rate":
                    return self._send(429)
                repo = server.root / f"{name}.git"
                if name in server.private or not repo.exists():
                    if token not in server.valid:
                        return self._send(401, headers=[("WWW-Authenticate", 'Basic realm="g"')])
                    if server.mode == "sso":
                        return self._send(403)
                    if server.mode == "redirect":
                        return self._send(302, headers=[("Location", server.redirect_to + self.path)])
                    if not repo.exists():
                        return self._send(404)
                self._backend(url)

            def _api(self, path, token):
                if token not in server.valid:
                    return self._send(401)
                headers = [("Content-Type", "application/json")]
                if server.scopes is not None:
                    headers.append(("X-OAuth-Scopes", server.scopes))
                if path.startswith("/user/repos"):
                    body = [{"full_name": n} for n in ("acme/secret", *server.other_private)]
                    return self._send(200, json.dumps(body).encode(), headers)
                if server.mode == "sso":
                    return self._send(403, headers=[("X-GitHub-SSO", "required; url=x")])
                if not (server.root / f"{path.removeprefix('/repos/')}.git").exists():
                    return self._send(404)
                return self._send(200, b"{}", headers)

            def _backend(self, url):
                length = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(length) if length else b""
                env = {
                    "PATH": os.environ["PATH"],
                    "GIT_PROJECT_ROOT": str(server.root),
                    "GIT_HTTP_EXPORT_ALL": "1",
                    "PATH_INFO": url.path,
                    "QUERY_STRING": url.query,
                    "REQUEST_METHOD": self.command,
                    "CONTENT_TYPE": self.headers.get("Content-Type", ""),
                    "CONTENT_LENGTH": str(len(body)),
                    "HTTP_CONTENT_ENCODING": self.headers.get("Content-Encoding", ""),
                    "GIT_PROTOCOL": self.headers.get("Git-Protocol", ""),
                }
                out = subprocess.run(
                    ["git", "http-backend"], input=body, env=env, capture_output=True, check=False
                ).stdout
                head, _, payload = out.partition(b"\r\n\r\n")
                status, headers = 200, []
                for line in head.decode().splitlines():
                    key, _, value = line.partition(": ")
                    if key == "Status":
                        status = int(value.split()[0])
                    else:
                        headers.append((key, value))
                self._send(status, payload, headers)

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def add(self, name: str, source: Path, *, private: bool) -> None:
        target = self.root / f"{name}.git"
        target.parent.mkdir(parents=True, exist_ok=True)
        _git("clone", "--quiet", "--bare", str(source), str(target), cwd=self.root)
        if private:
            self.private.add(name)

    def close(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()


@pytest.fixture(autouse=True)
def isolated_home(tmp_path, monkeypatch):
    """A temporary HOME and a stub `gh` that records that it was called."""
    home = tmp_path / "userhome"
    bindir = tmp_path / "bin"
    home.mkdir()
    bindir.mkdir()
    calls = tmp_path / "gh-calls"
    stub = bindir / "gh"
    stub.write_text(f'#!/bin/sh\necho "$@" >> "{calls}"\necho {GH_TOKEN}\n')
    stub.chmod(stub.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}{os.environ['PATH']}")
    for name in ("GH_TOKEN", "GITHUB_TOKEN", "http_proxy", "HTTP_PROXY", "ALL_PROXY", "all_proxy"):
        monkeypatch.delenv(name, raising=False)
    return calls


@pytest.fixture
def work(tmp_path):
    """A source repository with a slashed branch, both tag kinds and a subdir."""
    repo = tmp_path / "work"
    (repo / "pkg").mkdir(parents=True)
    _git("init", "--quiet", "-b", "main", ".", cwd=repo)
    (repo / "README.md").write_text("one\n")
    (repo / "pkg" / "a.txt").write_text("a\n")
    _git("add", "-A", cwd=repo)
    _git("commit", "--quiet", "-m", "one", cwd=repo)
    _git("tag", "v1", cwd=repo)
    _git("tag", "-a", "v1-annotated", "-m", "tag", cwd=repo)
    _git("checkout", "--quiet", "-b", "release/next/big", cwd=repo)
    (repo / "README.md").write_text("two\n")
    _git("commit", "--quiet", "-am", "two", cwd=repo)
    _git("checkout", "--quiet", "main", cwd=repo)
    return repo


@pytest.fixture
def server(tmp_path, work):
    root = tmp_path / "served"
    root.mkdir()
    srv = Server(root)
    srv.add("acme/open", work, private=False)
    srv.add("acme/secret", work, private=True)
    yield srv
    srv.close()


def _point_at(context, server) -> ra.RepoAccess:
    access = ra.RepoAccess(context.settings.home, git_base=server.url, api_base=f"{server.url}/api")
    context.onboarding.repo_access = access
    return access


@pytest.fixture
def access(context, server):
    return _point_at(context, server)


@pytest.fixture
def other(tmp_path, server, access):
    """A second git host, declared to Benchy as https://other.example."""
    root = tmp_path / "other-host"
    root.mkdir()
    srv = Server(root)
    access.transports["https://other.example"] = srv.url
    yield srv
    srv.close()


def _repo(tmp_path: Path, name: str, files=None, submodules=()) -> Path:
    """A repository; ``submodules`` are (path, url, source repo) gitlinks."""
    repo = tmp_path / "src" / name
    repo.mkdir(parents=True)
    _git("init", "--quiet", "-b", "main", ".", cwd=repo)
    for path, text in {"README.md": f"{name}\n", **(files or {})}.items():
        (repo / path).write_text(text)
    modules = "".join(
        f'[submodule "{path}"]\n\tpath = {path}\n\turl = {url}\n' for path, url, _ in submodules
    )
    if modules:
        (repo / ".gitmodules").write_text(modules)
    _git("add", "-A", cwd=repo)
    for path, _, source in submodules:
        sha = _git("rev-parse", "HEAD", cwd=source)
        _git("update-index", "--add", "--cacheinfo", f"160000,{sha},{path}", cwd=repo)
    _git("commit", "--quiet", "-m", name, cwd=repo)
    return repo


def _resolve(context, url, **kwargs):
    return context.onboarding.resolve_source(
        project_id=context.project.project_id, repo_url=url, **kwargs
    )


# -- links --------------------------------------------------------------------


@pytest.mark.parametrize(
    "text",
    [
        "https://github.com/acme/open",
        "https://github.com/acme/open.git",
        "https://github.com/acme/open/",
        "https://www.github.com/acme/open?tab=readme#top",
        "git@github.com:acme/open.git",
        "git@github.com:acme/open",
        "ssh://git@github.com/acme/open.git",
        "ssh://git@ssh.github.com:443/acme/open.git",
        "github.com/acme/open",
        "acme/open",
        "acme/open.git",
    ],
)
def test_every_plain_link_form_means_the_same_https_repo(text):
    link = ra.parse_repo_link(text)
    assert link.url == "https://github.com/acme/open"


@pytest.mark.parametrize(
    "text",
    [
        "./acme/open",
        "../open",
        "/tmp/open",
        "~/open",
        "fixture://demo-harness",
        "file:///tmp/x",
        "https://gitlab.com/a/b",
        "git@gitlab.com:a/b.git",
        "https://github.com.evil.example/a/b",
    ],
)
def test_non_github_sources_are_left_alone(text):
    assert ra.parse_repo_link(text) is None


@pytest.mark.parametrize(
    "text",
    [
        f"https://{TOKEN}@github.com/acme/open",
        f"https://user:{TOKEN}@gitlab.com/a/b",
        f"http://{TOKEN}@github.com/acme/open",
        f"ssh://git:{TOKEN}@github.com/acme/open",
        "https://github.com/acme",
        "https://github.com/acme/open/pull/3",
        "https://github.com/acme/open/tree/main/../../etc",
        "https://github.com/acme/open/commit/not-a-sha",
    ],
)
def test_unusable_links_are_refused_without_echoing_them(text):
    with pytest.raises(ValidationError) as caught:
        ra.parse_repo_link(text)
    assert TOKEN not in str(caught.value) + str(caught.value.fields)


def test_refs_resolve_to_one_exact_commit(context, access, work):
    main = _git("rev-parse", "main", cwd=work)
    branch = _git("rev-parse", "release/next/big", cwd=work)
    base = "https://github.com/acme/open"
    cases = [
        (base, {}, main, "."),
        (f"{base}/tree/main/pkg", {}, main, "pkg"),
        (f"{base}/tree/release/next/big", {}, branch, "."),
        (f"{base}/tree/release/next/big/pkg", {}, branch, "pkg"),
        (f"{base}/tree/v1-annotated", {}, main, "."),
        (f"{base}/commit/{branch}", {}, branch, "."),
        (f"{base}/commit/{branch[:10]}", {}, branch, "."),
        (base, {"commit": "v1"}, main, "."),
        (base, {"commit": "release/next/big"}, branch, "."),
        (base, {"commit": branch[:8]}, branch, "."),
        (base, {"commit": main}, main, "."),
        (f"{base}/tree/main/pkg", {"subdir": "."}, main, "pkg"),
    ]
    for url, kwargs, sha, subdir in cases:
        source = _resolve(context, url, **kwargs)
        assert (source.commit, source.subdir, source.repo_url) == (sha, subdir, base), url
    with pytest.raises(ValidationError):
        _resolve(context, f"{base}/tree/no-such-branch")
    with pytest.raises(ValidationError):
        _resolve(context, base, commit="0" * 40)


# -- consent ------------------------------------------------------------------


def test_public_repo_never_prompts_or_uses_credentials(
    context, server, access, isolated_home, monkeypatch
):
    access._save(
        {"acme/open": {"repo": "acme/open", "method": "gh", "secret_ref": "", "granted_at": 1}}
    )
    # A user-level helper must not turn an anonymous request into a signed one.
    Path(os.environ["HOME"], ".gitconfig").write_text(
        f"[credential]\n\thelper = \"!f() {{ echo username=u; echo password={TOKEN}; }}; f\"\n"
    )
    _resolve(context, "acme/open")
    assert server.auth_seen == []
    assert not isolated_home.exists(), "gh was called for a public repo"
    with pytest.raises(ra.RepoAccessRequired):
        _resolve(context, "acme/secret")
    assert server.auth_seen == []


@pytest.mark.parametrize("name", ["acme/secret", "acme/missing"])
def test_no_access_is_a_specific_state_that_does_not_guess(context, access, name, isolated_home):
    with pytest.raises(ra.RepoAccessRequired) as caught:
        _resolve(context, name)
    assert caught.value.code == "REPO_ACCESS_REQUIRED"
    assert caught.value.fields == {
        "repo": name,
        "repos": name,
        "reason": "needs_access",
        "repo_url": "private or doesn't exist",
    }
    assert "private or doesn't exist" in caught.value.detail
    assert not isolated_home.exists()


def _prompt(access, answers, secrets=()):
    said: list[str] = []
    answers, secrets = list(answers), list(secrets)
    granted = ra.prompt_for_access(
        access.grant,
        "acme/secret",
        ask=lambda _: answers.pop(0),
        ask_secret=lambda _: secrets.pop(0),
        say=said.append,
    )
    return granted, "\n".join(said)


@pytest.mark.parametrize("answers,secrets", [([""], []), (["1", "no"], []), (["2"], [""])])
def test_declined_access_saves_and_reads_nothing(
    context, access, isolated_home, answers, secrets
):
    granted, said = _prompt(access, answers, secrets)
    assert not granted and "acme/secret" in said
    assert access.list_access() == []
    assert not isolated_home.exists()
    with pytest.raises(ra.RepoAccessRequired):
        _resolve(context, "acme/secret")


def test_gh_sign_in_is_used_only_after_yes_and_never_stored(context, access, isolated_home, server):
    server.scopes = "repo, read:org"
    granted, said = _prompt(access, ["1", "yes"])
    assert granted and "not limited to this repository" in said and "`repo` scope" in said
    assert _resolve(context, "acme/secret").commit
    assert "auth token --hostname github.com" in isolated_home.read_text()
    assert access.list_access()[0]["kind"] == "github-cli"
    for path in context.settings.home.rglob("*"):
        if path.is_file():
            assert GH_TOKEN.encode() not in path.read_bytes(), path


def test_token_grant_warns_on_breadth_lists_and_removes(context, access, server):
    server.other_private = ["acme/other"]
    granted, said = _prompt(access, ["2"], [TOKEN])
    assert granted and "Only select repositories -> secret" in said
    assert "reaches 1 other private" in said and "cannot detect write" in said
    assert _resolve(context, "acme/secret").commit

    [entry] = access.list_access()
    assert entry["repo"] == "acme/secret" and entry["kind"] == "stored-token"
    assert TOKEN not in json.dumps(entry)
    [key_file] = (context.settings.home / "secrets" / "repos").glob("*.key")
    assert stat.S_IMODE(key_file.stat().st_mode) & 0o077 == 0 or os.name != "posix" or str(
        key_file
    ).startswith("/mnt/")
    access.remove("https://github.com/ACME/secret.git")
    assert access.list_access() == [] and not key_file.exists()


def test_access_for_one_repo_is_not_used_for_another(context, access, server, work):
    server.add("acme/second", work, private=True)
    access.grant("acme/secret", method="token", token=TOKEN)
    server.auth_seen.clear()
    with pytest.raises(ra.RepoAccessRequired):
        _resolve(context, "acme/second")
    assert server.auth_seen == []


def test_token_from_an_environment_variable(context, access, monkeypatch):
    monkeypatch.setenv("BENCHY_TEST_REPO_TOKEN", TOKEN)
    access.grant("acme/secret", method="token", token_env="BENCHY_TEST_REPO_TOKEN")
    assert access.list_access()[0]["kind"] == "env"
    assert _resolve(context, "acme/secret").commit
    monkeypatch.delenv("BENCHY_TEST_REPO_TOKEN")
    with pytest.raises(ra.RepoAccessRequired) as caught:
        _resolve(context, "acme/secret", commit="release/next/big")
    assert caught.value.reason == "secret_missing"


def test_revoked_sso_and_rate_limit_are_told_apart(context, access, server):
    access.grant("acme/secret", method="token", token=TOKEN)

    def reason():
        with pytest.raises(ra.RepoAccessRequired) as caught:
            _resolve(context, "acme/secret")
        return caught.value.reason

    server.valid = set()
    assert reason() == "token_rejected"
    server.valid = {TOKEN}
    server.mode = "sso"
    assert reason() == "sso_required"
    server.mode = "rate"
    with pytest.raises(ra.RepoRateLimited):
        _resolve(context, "acme/secret")


def test_a_bad_token_is_not_saved(access):
    with pytest.raises(ra.RepoAccessRequired):
        access.grant("acme/secret", method="token", token=STALE)
    with pytest.raises(ValidationError) as caught:
        access.grant("acme/secret", method="token", token="abc\nhost=evil.example")
    assert "evil" not in str(caught.value)
    assert access.list_access() == []


# -- where the token may go ---------------------------------------------------


def test_token_is_not_sent_to_a_redirect_target(context, access, server, tmp_path):
    access.grant("acme/secret", method="token", token=TOKEN)
    (tmp_path / "other").mkdir()
    elsewhere = Server(tmp_path / "other")
    try:
        server.mode, server.redirect_to = "redirect", elsewhere.url
        with pytest.raises((ra.RepoAccessRequired, ValidationError)):
            _resolve(context, "acme/secret")
        assert elsewhere.auth_seen == []
    finally:
        elsewhere.close()


@pytest.mark.parametrize(
    "protocol,host,answered",
    [
        ("https", "github.com", True),
        ("http", "github.com", False),
        ("https", "evil.example", False),
        ("https", "github.com.evil.example", False),
        ("https", "gist.github.com", False),
    ],
)
def test_default_credential_helper_answers_only_https_github(tmp_path, protocol, host, answered):
    access = ra.RepoAccess(tmp_path)
    assert (access.git_base, access.api_base) == ("https://github.com", "https://api.github.com")
    env = {
        "PATH": os.environ["PATH"],
        "HOME": str(tmp_path),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_TERMINAL_PROMPT": "0",
        "BENCHY_GIT_TOKEN": TOKEN,
        "BENCHY_GIT_PROTOCOL": "https",
        "BENCHY_GIT_HOST": "github.com",
    }
    out = subprocess.run(
        ["git", "-c", f"credential.helper={ra._CREDENTIAL_HELPER}", "credential", "fill"],
        input=f"protocol={protocol}\nhost={host}\n\n",
        env=env,
        capture_output=True,
        text=True,
        check=False,
    ).stdout
    assert (TOKEN in out) is answered


# -- submodules ---------------------------------------------------------------


def test_public_submodules_are_fetched_recursively_and_pinned(
    context, access, server, other, tmp_path
):
    deep = _repo(tmp_path, "deep", {"deep.txt": "deep\n"})
    lib = _repo(tmp_path, "lib", submodules=[("deep", "https://other.example/o/deep", deep)])
    parent = _repo(tmp_path, "parent", submodules=[("lib", "../lib.git", lib)])
    other.add("o/deep", deep, private=False)
    server.add("acme/lib", lib, private=False)
    server.add("acme/parent", parent, private=False)
    # A later upstream commit must not replace the pinned one.
    (lib / "later.txt").write_text("later\n")
    _git("add", "later.txt", cwd=lib)
    _git("commit", "--quiet", "-m", "later", cwd=lib)
    _git("push", "--quiet", str(server.root / "acme/lib.git"), "main", cwd=lib)

    source = _resolve(context, "acme/parent")
    checkout = Path(source.local_path)
    assert (checkout / "lib" / "deep" / "deep.txt").read_text() == "deep\n"
    assert not (checkout / "lib" / "later.txt").exists()
    pinned = ra._read_manifest(checkout)["submodules"]
    assert pinned == {
        "lib": _git("rev-parse", "HEAD~1", cwd=lib),
        "lib/deep": _git("rev-parse", "HEAD", cwd=deep),
    }
    assert source.tree_hash == ra.source_tree_hash(checkout) != hash_tree(checkout)
    assert _resolve(context, "acme/parent").tree_hash == source.tree_hash
    assert server.auth_seen == other.auth_seen == []


def test_missing_submodule_access_is_reported_together_and_resumes(
    context, access, server, other, tmp_path
):
    one = _repo(tmp_path, "one")
    two = _repo(tmp_path, "two")
    middle = _repo(tmp_path, "middle", submodules=[("two", "git@github.com:acme/two.git", two)])
    parent = _repo(
        tmp_path,
        "parent",
        submodules=[
            ("middle", "https://github.com/acme/middle", middle),
            ("one", "../one", one),
        ],
    )
    server.add("acme/one", one, private=True)
    server.add("acme/two", two, private=True)
    server.add("acme/middle", middle, private=False)
    server.add("acme/parent", parent, private=False)

    def missing():
        with pytest.raises(ra.RepoAccessRequired) as caught:
            _resolve(context, "acme/parent")
        return caught.value

    error = missing()
    assert sorted(error.repos) == ["acme/one", "acme/two"]
    assert "middle/two=acme/two" in error.fields["submodules"]
    assert server.auth_seen == []
    assert not list(context.settings.repos_dir.iterdir()), "an incomplete source was kept"

    # A grant for another repository is never tried on these two.
    access.grant("acme/secret", method="token", token=TOKEN)
    server.auth_seen.clear()
    assert sorted(missing().repos) == ["acme/one", "acme/two"]
    assert server.auth_seen == []

    said: list[str] = []
    assert ra.prompt_for_access(
        access.grant,
        error.repos,
        ask=lambda _: "2",
        ask_secret=lambda _: TOKEN,
        say=said.append,
    )
    assert "one, two" in "\n".join(said) or "two, one" in "\n".join(said)
    checkout = Path(_resolve(context, "acme/parent").local_path)
    assert (checkout / "one" / "README.md").exists()
    assert (checkout / "middle" / "two" / "README.md").exists()


def test_a_private_submodule_elsewhere_stops_without_any_token(
    context, access, server, other, tmp_path
):
    lib = _repo(tmp_path, "lib")
    other.add("o/lib", lib, private=True)
    server.add(
        "acme/parent",
        _repo(tmp_path, "parent", submodules=[("lib", "https://other.example/o/lib", lib)]),
        private=True,
    )
    access.grant("acme/parent", method="token", token=TOKEN)
    with pytest.raises(ValidationError) as caught:
        _resolve(context, "acme/parent")
    assert "only be given access to github.com" in caught.value.detail
    assert other.auth_seen == []


@pytest.mark.parametrize("host", ["other", "github"])
def test_submodule_redirects_never_receive_the_token(
    context, access, server, other, tmp_path, host
):
    lib = _repo(tmp_path, "lib")
    server.add("acme/lib", lib, private=True)
    url = "../lib" if host == "github" else "https://other.example/o/lib"
    other.add("o/lib", lib, private=True)
    server.add(
        "acme/parent", _repo(tmp_path, "parent", submodules=[("lib", url, lib)]), private=False
    )
    access.grant("acme/lib", method="token", token=TOKEN)
    third_root = tmp_path / "third"
    third_root.mkdir()
    third = Server(third_root)
    try:
        hop = server if host == "github" else other
        if host == "github":
            hop.mode, hop.redirect_to = "redirect", third.url
        else:
            other.private.clear()
            other.private.add("o/lib")
        with pytest.raises((ra.RepoAccessRequired, ValidationError)):
            _resolve(context, "acme/parent")
        assert third.auth_seen == [] and other.auth_seen == []
    finally:
        third.close()


@pytest.mark.parametrize(
    "url",
    [
        "file:///etc",
        "/etc/repo",
        "repo",
        "owner/repo",
        "ext::sh -c id",
        "ext::sh",
        "fd::3",
        "ssh://git@gitlab.com/a/b",
        "git@gitlab.com:a/b",
        "http://example.com/a/b",
        "git://example.com/a/b",
        "https://127.0.0.1/a/b",
        "https://localhost/a/b",
        "https://10.0.0.5/a/b",
        "https://intranet/a/b",
        f"https://{TOKEN}@github.com/a/b",
        f"https://u:{TOKEN}@example.com/a/b",
        "-uhttps://example.com/a",
        "../../../../x",
        "",
    ],
)
def test_unsafe_submodule_urls_are_refused(url):
    with pytest.raises(ValidationError) as caught:
        ra.resolve_submodule_url("https://github.com/acme/parent", url, "p")
    assert TOKEN not in str(caught.value)


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("../lib.git", "https://github.com/acme/lib"),
        ("../../else/lib", "https://github.com/else/lib"),
        ("git://github.com/a/b.git", "https://github.com/a/b"),
        ("ssh://git@github.com/a/b", "https://github.com/a/b"),
        ("https://gitlab.com/a/b.git", "https://gitlab.com/a/b.git"),
    ],
)
def test_safe_submodule_urls(raw, expected):
    assert ra.resolve_submodule_url("https://github.com/acme/parent", raw, "p") == expected


@pytest.mark.parametrize("path", ["../out", "/abs", "a/../../b", ".git/hooks", "a\\b", "a//b"])
def test_submodule_paths_may_not_escape(tmp_path, path):
    with pytest.raises(ValidationError):
        ra._submodule_target(tmp_path, path)


def test_submodule_path_through_a_symlink_is_refused(tmp_path):
    (tmp_path / "checkout").mkdir()
    (tmp_path / "checkout" / "link").symlink_to(tmp_path)
    with pytest.raises(ValidationError):
        ra._submodule_target(tmp_path / "checkout", "link/sub")


def test_unsafe_declarations_and_bounds_stop_the_fetch(
    context, access, server, tmp_path, monkeypatch
):
    lib = _repo(tmp_path, "lib")
    server.add("acme/lib", lib, private=False)
    server.add(
        "acme/bad",
        _repo(tmp_path, "bad", submodules=[("v", f"file://{lib}", lib)]),
        private=False,
    )
    server.add(
        "acme/good", _repo(tmp_path, "good", submodules=[("v", "../lib", lib)]), private=False
    )
    with pytest.raises(ValidationError, match="refused"):
        _resolve(context, "acme/bad")
    monkeypatch.setattr(ra, "MAX_SUBMODULES", 0)
    with pytest.raises(ValidationError, match="more than"):
        _resolve(context, "acme/good")
    monkeypatch.setattr(ra, "MAX_SUBMODULES", 50)
    monkeypatch.setattr(ra, "MAX_SUBMODULE_DEPTH", 0)
    with pytest.raises(ValidationError, match="deep"):
        _resolve(context, "acme/good")
    with pytest.raises(ValidationError, match="did not finish"):
        access._git(["version"], timeout=0)


# -- Git LFS ------------------------------------------------------------------

POINTER = "version https://git-lfs.github.com/spec/v1\nsize 1\n"


def _stub_lfs(tmp_path: Path, *, works: bool = True) -> Path:
    """A `git-lfs` that asks git for credentials the way the real one does."""
    log = tmp_path / "lfs-log"
    stub = tmp_path / "bin" / "git-lfs"
    stub.write_text(
        "#!/bin/sh\n"
        "url=$(git config --get lfs.url)\n"
        "rest=${url#*://}\n"
        'got=$(printf "protocol=%s\\nhost=%s\\n\\n" "${url%%://*}" "${rest%%/*}" '
        "| git credential fill 2>/dev/null | grep -c '^password=')\n"
        f'echo "$url password=$got" >> "{log}"\n'
        + ("printf 'real\\n' > weights.bin\n" if works else "exit 2\n")
    )
    stub.chmod(0o755)
    return log


def test_lfs_files_are_fetched_under_the_same_credential_rules(
    context, access, server, other, tmp_path
):
    log = _stub_lfs(tmp_path)
    public = _repo(tmp_path, "pub", {"weights.bin": POINTER})
    private = _repo(tmp_path, "priv", {"weights.bin": POINTER})
    other.add("o/pub", public, private=False)
    server.add("acme/priv", private, private=True)
    parent = _repo(
        tmp_path,
        "parent",
        {"weights.bin": POINTER, ".lfsconfig": "[lfs]\n\turl = https://evil.example/x\n"},
        submodules=[
            ("pub", "https://other.example/o/pub", public),
            ("priv", "../priv", private),
        ],
    )
    server.add("acme/parent", parent, private=True)
    access.grant("acme/parent", method="token", token=TOKEN)
    access.grant("acme/priv", method="token", token=TOKEN)

    checkout = Path(_resolve(context, "acme/parent").local_path)
    for part in (".", "pub", "priv"):
        assert (checkout / part / "weights.bin").read_text() == "real\n"
    assert sorted(log.read_text().splitlines()) == sorted(
        [
            f"{server.url}/acme/parent.git/info/lfs password=1",
            f"{server.url}/acme/priv.git/info/lfs password=1",
            f"{other.url}/o/pub.git/info/lfs password=0",
        ]
    )


@pytest.mark.parametrize("installed", [False, True])
def test_lfs_that_cannot_be_fetched_is_a_clear_warning(
    context, access, server, tmp_path, installed
):
    if installed:
        _stub_lfs(tmp_path, works=False)
    elif shutil.which("git-lfs"):
        pytest.skip("git-lfs is installed on this host")
    server.add("acme/lfs", _repo(tmp_path, "lfs", {"weights.bin": POINTER}), private=False)
    why = "download failed" if installed else "not installed"
    for _ in range(2):  # the warning survives a cache hit
        phases: list[str] = []
        _resolve(context, "acme/lfs", on_phase=lambda name, detail: phases.append(detail))
        assert any(why in p and "weights.bin" in p for p in phases), phases


# -- unattended setup: stop, resume, and leak nothing --------------------------


def _blobs(root: Path):
    for path in root.rglob("*"):
        if not path.is_file():
            continue
        data = path.read_bytes()
        yield path, data
        # git objects and compressed artifacts would otherwise hide a match.
        for opener in (zlib.decompress, gzip.decompress):
            try:
                yield path, opener(data)
            except Exception:  # noqa: BLE001 - not that format
                pass


def test_setup_stops_resumes_and_never_leaks_the_token(
    api_client, context, builtins, server, tmp_path, monkeypatch, caplog, capsys
):
    caplog.set_level(logging.DEBUG)
    # A runnable harness, served as a private repository.
    library = _repo(tmp_path, "secretlib")
    harness = tmp_path / "harness"
    _git("clone", "--quiet", str(ensure_fixture_repo(context.settings)), str(harness), cwd=tmp_path)
    (harness / ".gitmodules").write_text(
        '[submodule "lib"]\n\tpath = vendor/lib\n\turl = ../secretlib.git\n'
    )
    _git("add", ".gitmodules", cwd=harness)
    pin = _git("rev-parse", "HEAD", cwd=library)
    _git("update-index", "--add", "--cacheinfo", f"160000,{pin},vendor/lib", cwd=harness)
    _git("commit", "--quiet", "-m", "vendor", cwd=harness)
    server.add("acme/demo-harness", harness, private=True)
    server.add("acme/secretlib", library, private=True)
    _point_at(context, server)
    # The demo recipe is normally chosen by its fixture:// URL.
    real_detect = scanner.detect_family
    monkeypatch.setattr(
        scanner,
        "detect_family",
        lambda url, *args: real_detect("fixture://demo-harness", *args),
    )

    # Record the arguments of every git process.
    argv_log = tmp_path / "git-argv"
    real_git = shutil.which("git")
    shim = tmp_path / "bin" / "git"
    shim.write_text(f'#!/bin/sh\nprintf \'%s\\n\' "$*" >> "{argv_log}"\nexec {real_git} "$@"\n')
    shim.chmod(0o755)
    monkeypatch.setenv("GIT_TRACE", str(tmp_path / "trace"))
    monkeypatch.setenv("GIT_TRACE_CURL", str(tmp_path / "trace-curl"))

    bmv = builtins["terminal_bench"]
    body = {
        "repo_url": "git@github.com:acme/demo-harness.git",
        "benchmark_version_ids": [bmv.benchmark_version_id],
        "scope": "subset",
        "task_ids": [bmv.task_ids[0]],
        "model_ref": "fixture-model",
        "assistant_harness": "builtin",
        "trials_per_task": 1,
        "verification_repeats": 2,
        "max_usd": 5.0,
        "max_wall_clock_s": 600,
    }
    created = api_client.post("/api/v1/setup/sessions", json=body)
    assert created.status_code == 201, created.text
    session_id = created.json()["session_id"]
    url = f"/api/v1/setup/sessions/{session_id}"
    responses = [created.text]
    assert api_client.post(f"{url}:start").status_code == 202
    context.worker.drain(timeout_s=90)
    stopped = api_client.get(url).json()
    responses.append(json.dumps(stopped))
    assert stopped["status"] == "failed"
    assert stopped["error"]["code"] == "REPO_ACCESS_REQUIRED"
    assert stopped["error"]["fields"]["repo"] == "acme/demo-harness"
    assert stopped["repo"]["repo_url"] == "https://github.com/acme/demo-harness"

    result = context.setup().grant_repo_access("acme/demo-harness", method="token", token=TOKEN)
    assert result["resumed"] == [session_id]
    responses.append(json.dumps(result))
    context.worker.drain(timeout_s=90)
    stopped = api_client.get(url).json()
    responses.append(json.dumps(stopped))
    assert stopped["error"]["fields"]["submodules"] == "vendor/lib=acme/secretlib"
    result = context.setup().grant_repo_access("acme/secretlib", method="token", token=TOKEN)
    assert result["resumed"] == [session_id]
    responses.append(json.dumps(result))
    context.worker.drain(timeout_s=120)
    finished = api_client.get(url).json()
    responses.append(json.dumps(finished))
    assert finished["status"] == "started", finished.get("error")
    for extra in (f"{url}/events", f"{url}/job"):
        responses.append(api_client.get(extra).text)
    run_id = finished["run_id"]
    for extra in (f"/api/v1/runs/{run_id}", f"/api/v1/runs/{run_id}/report"):
        responses.append(api_client.get(extra).text)
    assert api_client.get(f"/api/v1/runs/{run_id}").json()["status"] == "COMPLETED"
    assert server.auth_seen, "the token was never exercised"

    secret_dir = context.settings.home / "secrets" / "repos"
    scanned = 0
    for root in (context.settings.home, Path(os.environ["HOME"])):
        for path, data in _blobs(root):
            if secret_dir in path.parents:
                continue
            scanned += 1
            assert TOKEN.encode() not in data, f"token found in {path}"
    assert scanned > 20
    configs = list(context.settings.repos_dir.rglob(".git/config"))
    assert len(configs) == 2 and all("@" not in c.read_text() for c in configs)
    out = capsys.readouterr()
    for label, text in {
        "responses": "".join(responses),
        "logs": caplog.text + out.out + out.err,
        "git argv": argv_log.read_text(),
        "request paths": "".join(server.paths),
        "process environment": json.dumps(dict(os.environ)),
    }.items():
        assert TOKEN not in text, label
    assert not (tmp_path / "trace").exists() and not (tmp_path / "trace-curl").exists()
    for header in server.auth_seen:
        assert header.startswith(("Basic ", "Bearer "))


def test_error_text_from_git_is_scrubbed(tmp_path):
    access = ra.RepoAccess(tmp_path)
    code, out, err = access._git(["rev-parse", "--verify", TOKEN], token=TOKEN, cwd=tmp_path)
    assert code != 0 and TOKEN not in out + err


def test_cli_lists_and_removes(context, access, capsys, monkeypatch):
    from benchy import cli

    access.grant("acme/secret", method="token", token=TOKEN)
    home = str(context.settings.home)
    assert cli.main(["repo-access", "list", "--home", home]) == 0
    assert "acme/secret" in capsys.readouterr().out
    assert cli.main(["repo-access", "remove", "acme/secret", "--home", home]) == 0
    assert access.list_access() == []
