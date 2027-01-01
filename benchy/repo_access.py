"""GitHub links and private-repository access.

A public repository is fetched anonymously and never prompts. When GitHub refuses
an anonymous request, Benchy raises :class:`RepoAccessRequired`; the user grants
access once per repository (the GitHub CLI sign-in, or a fine-grained token) and
the same request then succeeds.

Token rules:

* stored only behind a secret reference (``secret-file://`` or ``env://``); the
  GitHub CLI token is never stored, it is asked for at the moment of use;
* handed to git through a child-process environment variable and an inline
  credential helper that answers only for ``https://github.com`` -- never in a
  URL, an argument, ``.git/config`` or an error message;
* redirects are not followed while a token is in play;
* git runs without the user's own config, ``.netrc`` or credential helpers, so
  "anonymous" really is anonymous.
"""

from __future__ import annotations

import ipaddress
import json
import os
import re
import shutil
import signal
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Optional
from urllib.parse import unquote, urlsplit

from benchy.errors import BenchyError, NotFound, ValidationError
from benchy.hashing import hash_tree, now, sha256_json
from benchy.secrets import resolve_secret_ref, validate_secret_ref, write_secret_file

GIT_BASE = "https://github.com"
API_BASE = "https://api.github.com"
TOKEN_URL = "https://github.com/settings/personal-access-tokens/new"

_OWNER = r"[A-Za-z0-9](?:[A-Za-z0-9_-]*)"
_REPO = r"[A-Za-z0-9._-]+"
_SHORTHAND_RE = re.compile(rf"^({_OWNER})/({_REPO}?)(?:\.git)?/?$")
_SCP_RE = re.compile(r"^git@(?:ssh\.)?github\.com:(.+)$", re.IGNORECASE)
_HEX_RE = re.compile(r"^[0-9a-fA-F]{7,40}$")
_FULL_SHA_RE = re.compile(r"^[0-9a-f]{40}$")
_GITHUB_HOSTS = {"github.com", "www.github.com", "ssh.github.com"}

_STORE_NAME = "repo_access.json"
_MANIFEST = "benchy_source.json"  # inside the clone's .git directory
MAX_SUBMODULE_DEPTH = 5
MAX_SUBMODULES = 50
_LFS_POINTER = "^version https://git-lfs.github.com/spec/v1$"
_STORE_LOCK = threading.Lock()

# git runs this through `sh`. `printf` is a builtin, so the token never becomes
# a process argument.
_CREDENTIAL_HELPER = (
    '!f() { test "$1" = get || return 0; p=; h=; '
    'while IFS= read -r l && test -n "$l"; do case "$l" in '
    'protocol=*) p=${l#protocol=};; host=*) h=${l#host=};; esac; done; '
    'if test "$p" = "$BENCHY_GIT_PROTOCOL" && test "$h" = "$BENCHY_GIT_HOST"; then '
    "printf 'username=x-access-token\\npassword=%s\\n' \"$BENCHY_GIT_TOKEN\"; fi; }; f"
)


# -- errors ------------------------------------------------------------------


class RepoAccessRequired(BenchyError):
    """Machine-readable "needs repo access"; retry after access is granted."""

    status = 403
    code = "REPO_ACCESS_REQUIRED"
    title = "Repository access needed"

    REASONS = {
        "needs_access": "{repo} is private or doesn't exist. Benchy needs read access to it.",
        "token_rejected": "The saved access for {repo} was rejected: it has expired or was revoked.",
        "sso_required": (
            "The saved access for {repo} is not authorised for the organisation's single "
            "sign-on. Authorise it at https://github.com/orgs/{owner}/sso or grant a new one."
        ),
        "no_access": (
            "The supplied access cannot read {repo}: the repository doesn't exist, the "
            "credential does not include it, or an organisation approval is pending."
        ),
        "gh_unavailable": (
            "Access for {repo} uses the GitHub CLI sign-in, but `gh` did not return one."
        ),
        "secret_missing": "The saved token for {repo} is missing or its variable is unset.",
    }

    def __init__(
        self,
        repo: str,
        reason: str = "needs_access",
        *,
        submodules: Optional[list[tuple[str, str]]] = None,
    ):
        """``submodules`` lists every missing ``(path, owner/repo)`` at once."""
        repos = list(dict.fromkeys(name for _, name in submodules or [])) or [repo]
        repo = repos[0]
        fields = {"repo": repo, "repos": ",".join(repos), "reason": reason}
        if submodules:
            fields["submodules"] = "; ".join(f"{path}={name}" for path, name in submodules)
            detail = (
                "Benchy needs read access to submodules that are private or don't exist: "
                + ", ".join(f"{name} (at {path})" for path, name in submodules)
                + "."
            )
        else:
            detail = self.REASONS[reason].format(repo=repo, owner=repo.split("/", 1)[0])
        commands = "; ".join(f"benchy repo-access grant {name}" for name in repos)
        fields["repo_url"] = "private or doesn't exist"
        super().__init__(f"{detail} To grant it, run: {commands}", fields=fields)
        self.repo = repo
        self.repos = repos
        self.reason = reason


class RepoRateLimited(BenchyError):
    status = 429
    code = "REPO_RATE_LIMITED"
    title = "GitHub rate limit"

    def __init__(self, repo: str):
        super().__init__(
            f"GitHub rate-limited the request for {repo}. Wait a while, then retry.",
            fields={"repo": repo},
        )


# -- links -------------------------------------------------------------------


@dataclass(frozen=True)
class RepoLink:
    owner: str
    repo: str
    kind: str = ""  # "", "tree" or "commit"
    rest: tuple[str, ...] = ()  # ref (possibly with slashes) plus subdirectory

    @property
    def name(self) -> str:
        return f"{self.owner}/{self.repo}"

    @property
    def repo_url(self) -> str:
        return f"https://github.com/{self.name}"

    @property
    def url(self) -> str:
        """Canonical HTTPS link that keeps any /tree or /commit suffix."""
        if not self.kind:
            return self.repo_url
        return "/".join((self.repo_url, self.kind, *self.rest))


def parse_repo_link(text: str) -> Optional[RepoLink]:
    """Parse a GitHub link; ``None`` when the text is not a GitHub one.

    Errors never echo the input, which may carry a pasted credential.
    """
    raw = (text or "").strip()
    if not raw:
        return None

    def bad(message: str) -> ValidationError:
        return ValidationError(message, fields={"repo_url": "unsupported GitHub link"})

    scp = _SCP_RE.match(raw)
    if scp:
        path = scp.group(1)
    elif "://" in raw:
        try:
            parts = urlsplit(raw)
            host = (parts.hostname or "").lower()
            port = parts.port
        except ValueError:
            raise bad("the repository URL is malformed") from None
        scheme = parts.scheme.lower()
        if scheme in {"http", "https"} and "@" in parts.netloc:
            raise ValidationError(
                "remove the user name or token from the URL; Benchy asks for access separately",
                fields={"repo_url": "credentials in URL"},
            )
        if host not in _GITHUB_HOSTS or scheme not in {"https", "ssh"}:
            return None
        if scheme == "ssh" and parts.username not in {None, "git"}:
            raise bad("only the git@ SSH user is recognised")
        if scheme == "ssh" and parts.password:
            raise bad("remove the password from the SSH URL")
        if port not in {None, 22 if scheme == "ssh" else 443} and not (
            host == "ssh.github.com" and port == 443
        ):
            raise bad("GitHub links may not name a custom port")
        path = parts.path
    elif raw.lower().startswith(("github.com/", "www.github.com/")):
        path = re.split(r"[?#]", raw.split("/", 1)[1])[0]
    else:
        match = _SHORTHAND_RE.match(raw)
        if not match or match.group(2) in {"", ".", ".."}:
            return None
        return RepoLink(match.group(1), match.group(2))

    segments = [unquote(part) for part in path.split("/") if part]
    if len(segments) < 2:
        raise bad("a GitHub link must name an owner and a repository")
    owner, repo = segments[0], segments[1]
    if repo.lower().endswith(".git"):
        repo = repo[:-4]
    if not re.fullmatch(_OWNER, owner) or not re.fullmatch(_REPO, repo) or repo in {".", ".."}:
        raise bad("the owner or repository name is not a valid GitHub name")
    if len(segments) == 2:
        return RepoLink(owner, repo)
    kind, rest = segments[2], tuple(segments[3:])
    if kind not in {"tree", "commit"} or not rest:
        raise bad("use a repository, /tree/<ref>[/subdir] or /commit/<sha> link")
    if any(part in {".", ".."} or "\\" in part or "\x00" in part for part in rest):
        raise bad("the link path may not contain '.', '..' or backslashes")
    if kind == "commit" and (len(rest) != 1 or not _HEX_RE.match(rest[0])):
        raise bad("a /commit/ link must end in a commit SHA")
    return RepoLink(owner, repo, kind, rest)


def parse_ls_remote(output: str) -> dict[str, str]:
    """``ref name -> commit``; an annotated tag maps to the commit it points at."""
    refs: dict[str, str] = {}
    peeled: dict[str, str] = {}
    for line in output.splitlines():
        sha, _, name = line.partition("\t")
        if not _FULL_SHA_RE.match(sha):
            continue
        if name.endswith("^{}"):
            peeled[name[:-3]] = sha
        else:
            refs[name] = sha
    refs.update(peeled)
    return refs


def lookup_ref(refs: dict[str, str], name: str) -> str:
    """Commit for a branch, tag or full ref name; branches win over tags."""
    for candidate in (f"refs/heads/{name}", f"refs/tags/{name}"):
        if candidate in refs:
            return refs[candidate]
    return refs.get(name, "") if name.startswith("refs/") else ""


def _split_link_ref(refs: dict[str, str], link: RepoLink) -> tuple[str, str]:
    """(commit or abbreviated sha, subdirectory) named by a tree/commit link."""
    for length in range(len(link.rest), 0, -1):
        sha = lookup_ref(refs, "/".join(link.rest[:length]))
        if sha:
            return sha, "/".join(link.rest[length:])
    if _HEX_RE.match(link.rest[0]):
        return link.rest[0].lower(), "/".join(link.rest[1:])
    return "", ""


# -- submodules --------------------------------------------------------------


def _unsafe(path: str, why: str) -> ValidationError:
    # The URL is never echoed: it may carry a credential.
    return ValidationError(
        f"submodule {path!r} is refused: {why}", fields={"submodule": "unsafe"}
    )


def _local_host(host: str) -> bool:
    try:
        return not ipaddress.ip_address(host).is_global
    except ValueError:
        return "." not in host or host.endswith((".localhost", ".local", ".internal"))


def resolve_submodule_url(parent: str, raw: str, path: str) -> str:
    """The ``https://`` URL a ``.gitmodules`` entry means, or refuse it.

    ``parent`` is the https URL of the repository that declares the submodule.
    """
    if not raw or raw.startswith("-") or "\\" in raw or any(c <= " " or c == "\x7f" for c in raw):
        raise _unsafe(path, "malformed URL")
    if raw.startswith(("./", "../")):
        base = urlsplit(parent)
        segments = [part for part in base.path.split("/") if part]
        for part in raw.split("/"):
            if part == "..":
                if not segments:
                    raise _unsafe(path, "relative URL climbs above the host")
                segments.pop()
            elif part not in {"", "."}:
                segments.append(part)
        raw = "/".join((f"{base.scheme}://{base.netloc}", *segments))
    if "://" in raw:
        try:
            parts = urlsplit(raw)
            host = (parts.hostname or "").lower().rstrip(".")
            parts.port  # noqa: B018 - raises on a bad port
        except ValueError:
            raise _unsafe(path, "malformed URL") from None
        scheme = parts.scheme.lower()
        if host in _GITHUB_HOSTS and scheme in {"https", "http", "git", "ssh"}:
            if scheme in {"http", "git"}:
                raw = "https://" + raw.split("://", 1)[1]
        elif scheme != "https":
            raise _unsafe(path, "only https URLs (or GitHub SSH) are fetched")
        else:
            if "@" in parts.netloc or parts.query or parts.fragment:
                raise _unsafe(path, "URL carries credentials or a query")
            if not host or _local_host(host):
                raise _unsafe(path, "URL points at a local or private host")
            return raw.rstrip("/")
    elif not _SCP_RE.match(raw):
        # Absolute paths, bare names, ext::, other transports and SSH hosts.
        raise _unsafe(path, "not an https or GitHub URL")
    link = parse_repo_link(raw)
    if link is None or link.kind:
        raise _unsafe(path, "not a GitHub repository URL")
    return link.repo_url


def _check_submodule_path(path: str) -> None:
    parts = path.split("/")
    if "\\" in path or any(part in {"", ".", ".."} or part.lower() == ".git" for part in parts):
        raise _unsafe(path, "path escapes the checkout")


def _submodule_target(checkout: Path, path: str) -> Path:
    _check_submodule_path(path)
    target = checkout
    for part in path.split("/"):
        target = target / part
        if target.is_symlink():
            raise _unsafe(path, "path goes through a symlink")
    if target.exists() and (not target.is_dir() or any(target.iterdir())):
        raise _unsafe(path, "path is not an empty directory")
    return target


def source_tree_hash(directory: Path) -> str:
    """Tree hash of a checkout; submodule commits are part of the identity."""
    tree = hash_tree(directory)
    submodules = _read_manifest(directory).get("submodules")
    return sha256_json({"tree": tree, "submodules": submodules}) if submodules else tree


def _read_manifest(directory: Path) -> dict[str, Any]:
    try:
        return json.loads((directory / ".git" / _MANIFEST).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


# -- git ---------------------------------------------------------------------


def _scrub(text: str, token: str) -> str:
    return text.replace(token, "***") if token else text


def _classify(stderr: str) -> str:
    text = stderr.lower()
    if "rate limit" in text or "returned error: 429" in text:
        return "rate"
    if "saml sso" in text or "single sign-on" in text:
        return "sso"
    if re.search(r"returned error: 30\d|unable to update url base", text):
        return "moved"
    if re.search(
        r"repository not found|repository '[^']*' not found|could not read (username|password)"
        r"|authentication failed|returned error: 40[134]|terminal prompts disabled"
        r"|access denied|invalid username or (password|token)",
        text,
    ):
        return "denied"
    return "other"


def _too_slow(seconds: float) -> ValidationError:
    return ValidationError(
        f"git did not finish within {seconds:.0f}s; the repository may be too large "
        "or the network too slow",
        fields={"repo_url": "timed out"},
    )


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        return None


class RepoAccess:
    """Fetch GitHub sources and keep the per-repository access grants.

    ``git_base``/``api_base`` exist for tests only; nothing reads them from the
    environment or from configuration.
    """

    def __init__(
        self,
        home: str | os.PathLike[str],
        *,
        git_base: str = GIT_BASE,
        api_base: str = API_BASE,
        clone_timeout: int = 1800,
        transports: Optional[dict[str, str]] = None,
    ):
        self.home = Path(home)
        self.git_base = git_base.rstrip("/")
        self.api_base = api_base.rstrip("/")
        self.clone_timeout = clone_timeout  # covers submodules and LFS too
        self.transports = dict(transports or {})  # tests only, like the bases

    # -- subprocess ------------------------------------------------------

    def _git(
        self,
        args: list[str],
        *,
        token: str = "",
        cwd: Optional[Path] = None,
        timeout: float = 120,
        smudge: bool = False,
    ) -> tuple[int, str, str]:
        isolated = self.home / "git-isolated"
        isolated.mkdir(parents=True, exist_ok=True)
        env = {
            key: value
            for key, value in os.environ.items()
            # GIT_TRACE*/GIT_CURL_VERBOSE would log headers; GIT_CONFIG_* and
            # GIT_ASKPASS would bring the user's own credentials back in.
            if not key.startswith("GIT_") or key == "GIT_SSL_CAINFO"
        }
        env.pop("SSH_ASKPASS", None)
        env.update(
            HOME=str(isolated),
            XDG_CONFIG_HOME=str(isolated),
            GIT_CONFIG_GLOBAL=os.devnull,
            GIT_CONFIG_NOSYSTEM="1",
            GIT_TERMINAL_PROMPT="0",
            GIT_LFS_SKIP_SMUDGE="1",
            LC_ALL="C",
        )
        if smudge:
            del env["GIT_LFS_SKIP_SMUDGE"]
        command = ["git", "-c", "credential.helper=", "-c", "protocol.allow=never"]
        bases = (self.git_base, *self.transports.values())
        for scheme in sorted({"https", *(urlsplit(base).scheme for base in bases)}):
            command += ["-c", f"protocol.{scheme}.allow=always"]
        if token:
            base = urlsplit(self.git_base)
            env.update(
                BENCHY_GIT_TOKEN=token,
                BENCHY_GIT_PROTOCOL=base.scheme,
                BENCHY_GIT_HOST=base.netloc,
            )
            command += [
                "-c",
                f"credential.helper={_CREDENTIAL_HELPER}",
                "-c",
                "http.followRedirects=false",
            ]
        if timeout <= 0:
            raise _too_slow(self.clone_timeout)
        process = subprocess.Popen(
            command + args,
            cwd=cwd,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            errors="replace",
            start_new_session=True,
        )
        try:
            out, err = process.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            # git-remote-https is a child of git and would keep the pipes open.
            if hasattr(os, "killpg"):
                os.killpg(process.pid, signal.SIGKILL)
            else:  # pragma: no cover - non-POSIX
                process.kill()
            process.communicate()
            raise _too_slow(timeout) from None
        return process.returncode, _scrub(out, token), _scrub(err, token)

    def _remote(self, link: RepoLink) -> str:
        return f"{self.git_base}/{link.name}.git"

    def _ls_remote(self, link: RepoLink, token: str = "") -> tuple[int, str, str]:
        return self._git(["ls-remote", self._remote(link)], token=token)

    def _unreachable(self, link: RepoLink, stderr: str) -> ValidationError:
        return ValidationError(
            f"could not reach {link.name}: {stderr.strip()[-500:]}",
            fields={"repo_url": "unreachable"},
        )

    # -- access ----------------------------------------------------------

    def open(self, link: RepoLink) -> tuple[dict[str, str], str]:
        """(refs, token). Anonymous first; saved access only when refused."""
        code, out, err = self._ls_remote(link)
        if code == 0:
            return parse_ls_remote(out), ""
        kind = _classify(err)
        if kind == "rate":
            raise RepoRateLimited(link.name)
        if kind not in {"denied", "sso"}:
            raise self._unreachable(link, err)
        grant = self._load().get(link.name.lower())
        if grant is None:
            raise RepoAccessRequired(link.name)
        token = self._token_for(link.name, grant)
        code, out, err = self._ls_remote(link, token)
        if code == 0:
            return parse_ls_remote(out), token
        raise self._diagnose(link, token, _scrub(err, token))

    def _token_for(self, repo: str, grant: dict[str, Any]) -> str:
        if grant.get("method") == "gh":
            token = _gh_token()
            if not token:
                raise RepoAccessRequired(repo, "gh_unavailable")
            return token
        try:
            token = resolve_secret_ref(str(grant.get("secret_ref") or ""), home=self.home)
        except BenchyError:
            token = ""
        if not _valid_token(token):
            raise RepoAccessRequired(repo, "secret_missing")
        return token

    def _api(self, path: str, token: str) -> tuple[int, dict[str, str], Any]:
        """One authenticated REST call; status 0 when the API is unreachable."""
        request = urllib.request.Request(
            self.api_base + path,
            headers={
                "Authorization": f"Bearer {token}",
                "Accept": "application/vnd.github+json",
                "User-Agent": "benchy",
            },
        )
        try:
            # A redirect would carry the Authorization header elsewhere.
            with urllib.request.build_opener(_NoRedirect).open(request, timeout=30) as reply:
                headers = {k.lower(): v for k, v in reply.headers.items()}
                return reply.status, headers, json.loads(reply.read() or b"null")
        except urllib.error.HTTPError as exc:
            return exc.code, {k.lower(): v for k, v in exc.headers.items()}, None
        except (OSError, ValueError):
            return 0, {}, None

    def _diagnose(self, link: RepoLink, token: str, stderr: str) -> BenchyError:
        status, headers, _ = self._api(f"/repos/{link.name}", token)
        kind = _classify(stderr)
        if status == 429 or kind == "rate" or (
            status == 403
            and (headers.get("x-ratelimit-remaining") == "0" or "retry-after" in headers)
        ):
            return RepoRateLimited(link.name)
        if status == 401:
            return RepoAccessRequired(link.name, "token_rejected")
        if "x-github-sso" in headers or kind == "sso":
            return RepoAccessRequired(link.name, "sso_required")
        if status in {200, 403, 404} or kind == "denied":
            return RepoAccessRequired(link.name, "no_access")
        if kind == "moved":
            return ValidationError(
                f"{link.name} has moved or been renamed; use its current link",
                fields={"repo_url": "moved"},
            )
        return self._unreachable(link, stderr)

    def _breadth_warnings(
        self, link: RepoLink, token: str, expected: set[str]
    ) -> list[str]:
        """Say when a credential reaches further than reading this repository."""
        _, headers, _ = self._api(f"/repos/{link.name}", token)
        if "x-oauth-scopes" in headers:  # classic PAT or OAuth token
            scopes = [s.strip() for s in headers["x-oauth-scopes"].split(",") if s.strip()]
            if "repo" in scopes:
                return [
                    "This credential is broader than needed: its `repo` scope can read and "
                    "write every repository your account can access."
                ]
            return [
                "This is a classic or OAuth token, not limited to one repository "
                f"(scopes: {', '.join(scopes) or 'none'})."
            ]
        status, _, body = self._api("/user/repos?visibility=private&per_page=100", token)
        if status != 200 or not isinstance(body, list):
            return ["Benchy could not check whether this credential is broader than needed."]
        others = [
            item
            for item in body
            if str(item.get("full_name", "")).lower()
            not in {link.name.lower(), *expected}
        ]
        warnings = []
        if others:
            count = f"{len(others)}{'+' if len(body) == 100 else ''}"
            warnings.append(
                f"This token is broader than needed: it also reaches {count} other private "
                "repositories."
            )
        warnings.append(
            "Benchy cannot detect write permissions on this kind of token; "
            "keep Contents set to Read-only."
        )
        return warnings

    def grant(
        self,
        repo: str,
        *,
        method: str,
        token: str = "",
        token_env: str = "",
        also: tuple[str, ...] = (),
    ) -> dict[str, Any]:
        """Verify and save access to one repository.

        ``method`` is ``"gh"`` (the caller has the user's explicit yes for this
        repository) or ``"token"``. ``also`` names repositories being granted in
        the same request, so they don't count as excess reach. Returns no secret.
        """
        link = _require_link(repo)
        if method not in {"gh", "token"}:
            raise ValidationError("method must be 'gh' or 'token'", fields={"method": "unknown"})
        code, _, err = self._ls_remote(link)
        if code == 0:
            return {"repo": link.name, "stored": False, "public": True, "warnings": []}
        kind = _classify(err)
        if kind == "rate":
            raise RepoRateLimited(link.name)
        if kind not in {"denied", "sso"}:
            raise self._unreachable(link, err)

        ref = ""
        if method == "gh":
            token = _gh_token()
            if not token:
                raise RepoAccessRequired(link.name, "gh_unavailable")
        elif token_env:
            ref = validate_secret_ref(f"env://{token_env}")
            token = resolve_secret_ref(ref)
            if not token:
                raise ValidationError(
                    "that environment variable is not set", fields={"token_env": "unset"}
                )
        else:
            token = token.strip()
        if not _valid_token(token):
            raise ValidationError(
                "that does not look like a GitHub token", fields={"token": "invalid"}
            )
        code, _, err = self._ls_remote(link, token)
        if code != 0:
            raise self._diagnose(link, token, err)

        warnings = self._breadth_warnings(link, token, {name.lower() for name in also})
        if method == "gh":
            warnings = [
                "The GitHub CLI sign-in is not limited to this repository; Benchy uses it "
                "only to read it.",
                *warnings[:1],
            ]
        key = link.name.lower()
        with _STORE_LOCK:
            grants = self._load()
            self._delete_secret(grants.get(key))
            if method == "token" and not ref:
                relative = f"secrets/repos/{sha256_json(key)[-24:]}.key"
                write_secret_file(relative, token, home=self.home)
                ref = f"secret-file://{relative}"
            grants[key] = {
                "repo": link.name,
                "method": method,
                "secret_ref": ref,
                "granted_at": now(),
            }
            self._save(grants)
        return {"repo": link.name, "stored": True, "public": False, "warnings": warnings}

    def list_access(self) -> list[dict[str, Any]]:
        return [
            {
                "repo": grant["repo"],
                "method": grant["method"],
                "kind": "env" if str(grant.get("secret_ref", "")).startswith("env://") else (
                    "stored-token" if grant.get("secret_ref") else "github-cli"
                ),
                "granted_at": grant.get("granted_at"),
            }
            for _, grant in sorted(self._load().items())
        ]

    def remove(self, repo: str) -> dict[str, Any]:
        link = _require_link(repo)
        with _STORE_LOCK:
            grants = self._load()
            grant = grants.pop(link.name.lower(), None)
            if grant is None:
                raise NotFound(f"no saved access for {link.name}")
            self._delete_secret(grant)
            self._save(grants)
        return {"repo": link.name, "removed": True}

    def _delete_secret(self, grant: Optional[dict[str, Any]]) -> None:
        ref = str((grant or {}).get("secret_ref") or "")
        if re.fullmatch(r"secret-file://secrets/repos/[0-9a-f]+\.key", ref):
            (self.home / ref[len("secret-file://") :]).unlink(missing_ok=True)

    def _load(self) -> dict[str, dict[str, Any]]:
        try:
            data = json.loads((self.home / _STORE_NAME).read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}
        return data if isinstance(data, dict) else {}

    def _save(self, grants: dict[str, Any]) -> None:
        write_secret_file(_STORE_NAME, json.dumps(grants, indent=2), home=self.home)

    # -- fetch -----------------------------------------------------------

    def fetch(
        self,
        link: RepoLink,
        *,
        commit: str,
        subdir: str,
        repos_dir: Path,
        phase: Callable[[str, str], None],
    ) -> tuple[Path, str, str]:
        """Check out one exact commit. Returns (directory, sha, subdir)."""
        commit = (commit or "").strip()
        explicit_subdir = subdir if subdir not in {"", "."} else ""

        def cached(sha: str) -> Path:
            key = {"url": link.repo_url, "commit": sha, "layout": 2, "lfs": has_lfs}
            return repos_dir / sha256_json(key)[:20]

        has_lfs = shutil.which("git-lfs") is not None

        def reuse(sha: str) -> Path:
            directory = cached(sha)
            phase("cloning", f"checking out cached clone at {sha}")
            self._verify_head(directory, sha)
            for note in _read_manifest(directory).get("notes", []):
                phase("cloning", note)
            return directory

        if _FULL_SHA_RE.match(commit) and not link.kind and cached(commit).exists():
            return reuse(commit), commit, explicit_subdir or "."

        refs, token = self.open(link)
        wanted, link_subdir = _split_link_ref(refs, link) if link.kind else ("", "")
        if commit:
            wanted = lookup_ref(refs, commit) or (
                commit.lower() if _HEX_RE.match(commit) else ""
            )
        elif not link.kind:
            wanted = refs.get("HEAD", "")
        if not wanted:
            asked = commit or ("/".join(link.rest) if link.kind else "HEAD")
            raise ValidationError(
                f"commit, branch or tag not found in {link.name}: {asked}",
                fields={"commit": "not found"},
            )
        subdir = explicit_subdir or link_subdir or "."

        if _FULL_SHA_RE.match(wanted) and cached(wanted).exists():
            return reuse(wanted), wanted, subdir

        phase("cloning", f"cloning {link.repo_url} at {wanted}")
        repos_dir.mkdir(parents=True, exist_ok=True)
        deadline = time.monotonic() + self.clone_timeout
        with tempfile.TemporaryDirectory(dir=repos_dir, prefix=".clone-") as scratch:
            work = Path(scratch) / "repo"
            code, _, err = self._git(
                ["clone", "--quiet", "--no-checkout", self._remote(link), str(work)],
                token=token,
                timeout=self.clone_timeout,
            )
            if code != 0:
                if "no space left" in err.lower():
                    raise ValidationError(
                        f"not enough disk space to clone {link.name}",
                        fields={"repo_url": "too large"},
                    )
                if _classify(err) == "rate":
                    raise RepoRateLimited(link.name)
                raise ValidationError(
                    f"repository clone failed: {err.strip()[-1000:]}",
                    fields={"repo_url": "clone failed"},
                )
            sha = self._rev_parse(work, wanted)
            if not sha and _FULL_SHA_RE.match(wanted):
                # Not reachable from any branch or tag (for example a PR head).
                self._git(
                    ["fetch", "--quiet", "origin", wanted],
                    token=token,
                    cwd=work,
                    timeout=self.clone_timeout,
                )
                sha = self._rev_parse(work, wanted)
            if sha:
                code, _, err = self._git(
                    ["checkout", "--quiet", "--detach", sha],
                    cwd=work,
                    timeout=self.clone_timeout,
                )
            if not sha or code != 0:
                raise ValidationError(
                    f"commit {wanted} is not present in {link.name}",
                    fields={"commit": "not found"},
                )
            # The stored clone names github.com even when a test base was used.
            self._git(["remote", "set-url", "origin", self._remote(link)], cwd=work)
            checkouts, submodules, notes = self._fetch_submodules(
                work, link.repo_url, deadline, phase
            )
            complete = True
            for directory, url, repo_token, prefix in [
                (work, self._remote(link), token, ""),
                *checkouts,
            ]:
                note, done = self._fetch_lfs(directory, url, repo_token, prefix, deadline)
                notes += note
                complete = complete and done
            for note in notes:
                phase("cloning", note)
            (work / ".git" / _MANIFEST).write_text(
                json.dumps({"submodules": submodules, "notes": notes}), encoding="utf-8"
            )
            destination = cached(sha)
            if not complete:
                # A failed LFS download is kept for this run but never reused.
                destination = destination.with_name(f"{destination.name}-partial-{time.time_ns()}")
            if not destination.exists():
                work.rename(destination)
        self._verify_head(destination, sha)
        return destination, sha, subdir

    def _rev_parse(self, work: Path, name: str) -> str:
        code, out, _ = self._git(["rev-parse", "--verify", "--quiet", f"{name}^{{commit}}"], cwd=work)
        return out.strip() if code == 0 else ""

    def _verify_head(self, directory: Path, sha: str) -> None:
        if self._rev_parse(directory, "HEAD") != sha:
            raise ValidationError(
                "the clone did not resolve to the requested commit", fields={"commit": sha}
            )

    def _gitlinks(self, checkout: Path) -> dict[str, str]:
        """``path -> pinned commit`` for every submodule entry in HEAD."""
        _, out, _ = self._git(["ls-tree", "-r", "-z", "--full-tree", "HEAD"], cwd=checkout)
        links = {}
        for entry in out.split("\0"):
            meta, _, path = entry.partition("\t")
            if meta.startswith("160000 "):
                links[path] = meta.split()[2]
        return links

    def _gitmodules(self, checkout: Path) -> dict[str, str]:
        """``path -> url`` as declared. Every declared path is checked."""
        source = checkout / ".gitmodules"
        if source.is_symlink():
            raise _unsafe(".gitmodules", "it is a symlink")
        if not source.is_file():
            return {}
        code, out, _ = self._git(
            ["config", "-f", ".gitmodules", "-z", "--get-regexp", r"^submodule\..*\.(path|url)$"],
            cwd=checkout,
        )
        entries: dict[str, dict[str, str]] = {}
        for item in out.split("\0"):
            key, _, value = item.partition("\n")
            if key:
                name, _, field = key[len("submodule.") :].rpartition(".")
                entries.setdefault(name, {})[field] = value
        declared = {}
        for entry in entries.values():
            if "path" in entry:
                _check_submodule_path(entry["path"])
                declared[entry["path"]] = entry.get("url", "")
        return declared

    def _fetch_submodules(
        self,
        work: Path,
        repo_url: str,
        deadline: float,
        phase: Callable[[str, str], None],
    ) -> tuple[list[tuple[Path, str, str, str]], dict[str, str], list[str]]:
        """Fetch every submodule at its pinned commit, breadth first.

        Returns (checkouts for LFS, ``path -> commit``, warnings). All missing
        GitHub access is collected and raised together.
        """
        queue = [(work, repo_url, "", 1)]
        checkouts: list[tuple[Path, str, str, str]] = []
        pinned: dict[str, str] = {}
        notes: list[str] = []
        missing: list[tuple[str, str]] = []
        reasons: list[str] = []
        count = 0
        while queue:
            checkout, parent, prefix, depth = queue.pop(0)
            links = self._gitlinks(checkout)
            declared = self._gitmodules(checkout)
            if links and depth > MAX_SUBMODULE_DEPTH:
                raise ValidationError(
                    f"submodules are nested more than {MAX_SUBMODULE_DEPTH} deep",
                    fields={"submodule": "too deep"},
                )
            for path, sha in sorted(links.items()):
                full = prefix + path
                if path not in declared:
                    notes.append(f"warning: submodule {full} has no .gitmodules entry; not fetched")
                    continue
                count += 1
                if count > MAX_SUBMODULES:
                    raise ValidationError(
                        f"more than {MAX_SUBMODULES} submodules", fields={"submodule": "too many"}
                    )
                if time.monotonic() > deadline:
                    raise _too_slow(self.clone_timeout)
                url = resolve_submodule_url(parent, declared[path], full)
                target = _submodule_target(checkout, path)
                github = parse_repo_link(url)
                token = ""
                if github is not None:
                    name = github.name.lower()
                    known = next((r for _, r in missing if r.lower() == name), "")
                    if known:
                        missing.append((full, known))
                        continue
                    try:
                        _, token = self.open(github)
                    except RepoAccessRequired as exc:
                        missing.append((full, github.name))
                        reasons.append(exc.reason)
                        continue
                    remote = self._remote(github)
                else:
                    remote = url
                    for declared_base, actual in self.transports.items():
                        if url.startswith(declared_base + "/"):
                            remote = actual + url[len(declared_base) :]
                phase("cloning", f"fetching submodule {full} at {sha}")
                self._fetch_commit(target, remote, sha, token, full, deadline)
                pinned[full] = sha
                checkouts.append((target, remote, token, full + "/"))
                queue.append((target, url, full + "/", depth + 1))
        if missing:
            raise RepoAccessRequired(missing[0][1], reasons[0], submodules=missing)
        return checkouts, pinned, notes

    def _fetch_commit(
        self, target: Path, remote: str, sha: str, token: str, path: str, deadline: float
    ) -> None:
        target.mkdir(parents=True, exist_ok=True)

        def run(*args: str, auth: str = "") -> tuple[int, str]:
            code, _, err = self._git(
                list(args), cwd=target, token=auth, timeout=deadline - time.monotonic()
            )
            return code, err

        run("init", "--quiet")
        run("remote", "add", "origin", remote)
        code, err = run("fetch", "--quiet", "--depth=1", "origin", sha, auth=token)
        if code != 0 and _classify(err) == "other":
            # A server that will not serve a bare commit: fetch everything.
            code, err = run(
                "fetch", "--quiet", "--tags", "origin",
                "+refs/heads/*:refs/remotes/origin/*", auth=token,
            )
        if code != 0:
            kind = _classify(err)
            if kind == "rate":
                raise RepoRateLimited(path)
            why = (
                "it is private or doesn't exist, and Benchy can only be given access "
                "to github.com repositories"
                if kind == "denied"
                else err.strip()[-500:]
            )
            raise ValidationError(
                f"could not fetch submodule {path}: {why}", fields={"submodule": "unreachable"}
            )
        if run("checkout", "--quiet", "--detach", sha)[0] != 0:
            raise ValidationError(
                f"submodule {path}: pinned commit {sha} is not available",
                fields={"submodule": "commit not found"},
            )

    def _pointers(self, checkout: Path) -> list[str]:
        _, out, _ = self._git(["grep", "-l", "-I", "-z", _LFS_POINTER], cwd=checkout)
        return [name for name in out.split("\0") if name]

    def _fetch_lfs(
        self, checkout: Path, remote: str, token: str, prefix: str, deadline: float
    ) -> tuple[list[str], bool]:
        """Download LFS files if git-lfs exists. Returns (warnings, complete)."""
        pointers = self._pointers(checkout)
        if not pointers:
            return [], True
        available = shutil.which("git-lfs") is not None
        if available:
            url = remote.rstrip("/")
            url += ("" if url.endswith(".git") else ".git") + "/info/lfs"
            # Fixed here so a repository's .lfsconfig cannot choose the server.
            settings = [
                f"lfs.url={url}",
                f"remote.origin.lfsurl={url}",
                "filter.lfs.smudge=git-lfs smudge -- %f",
                "filter.lfs.clean=git-lfs clean -- %f",
                "filter.lfs.process=git-lfs filter-process",
            ]
            self._git(
                [arg for item in settings for arg in ("-c", item)] + ["lfs", "pull"],
                cwd=checkout,
                token=token,
                timeout=deadline - time.monotonic(),
                smudge=True,
            )
            pointers = self._pointers(checkout)
            if not pointers:
                return [], True
        why = "the download failed" if available else "git-lfs is not installed"
        names = ", ".join(prefix + name for name in pointers[:5])
        return [
            f"warning: {len(pointers)} Git LFS file(s) were not downloaded ({why}) "
            f"and are pointer files: {names}"
        ], not available


def _require_link(repo: str) -> RepoLink:
    link = parse_repo_link(repo)
    if link is None:
        raise ValidationError(
            "name a GitHub repository, for example owner/repo", fields={"repo": "invalid"}
        )
    return link


def _valid_token(token: str) -> bool:
    return bool(re.fullmatch(r"[A-Za-z0-9_.\-]{10,512}", token or ""))


def _gh_token() -> str:
    """The signed-in GitHub CLI's token. Only call after the user said yes."""
    try:
        proc = subprocess.run(
            ["gh", "auth", "token", "--hostname", "github.com"],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
            stdin=subprocess.DEVNULL,
        )
    except (OSError, subprocess.TimeoutExpired):
        return ""
    token = proc.stdout.strip()
    return token if proc.returncode == 0 and _valid_token(token) else ""


def token_instructions(*repos: str) -> str:
    owner = repos[0].split("/", 1)[0]
    name = ", ".join(repo.split("/", 1)[1] for repo in repos)
    return (
        f"Create a fine-grained token at {TOKEN_URL}\n"
        f"  1. Resource owner: {owner}\n"
        f"  2. Repository access: Only select repositories -> {name}\n"
        "  3. Permissions -> Repository permissions -> Contents: Read-only\n"
        "     (Metadata: Read-only is added automatically; add nothing else)\n"
        "  4. Pick an expiry, generate, and copy the token.\n"
        "  An organisation may require an owner to approve it first."
    )


def prompt_for_access(
    grant: Callable[..., dict[str, Any]],
    repos: str | list[str],
    *,
    ask: Callable[[str], str],
    ask_secret: Callable[[str], str],
    say: Callable[[str], None],
) -> bool:
    """Ask once for everything missing. True when all of it was saved."""
    repos = [repos] if isinstance(repos, str) else list(repos)
    names = ", ".join(repos)
    say(f"Private or nonexistent: {names}. Benchy needs read access to continue.")
    has_gh = shutil.which("gh") is not None
    if has_gh:
        say("  1) Use your GitHub CLI (`gh`) sign-in for exactly these")
    say("  2) Paste a fine-grained token limited to these")
    choice = ask("Choose " + ("1, 2" if has_gh else "2") + " (anything else declines): ").strip()
    results = []
    if has_gh and choice == "1":
        if ask(f"Allow Benchy to read {names} with your gh sign-in? [yes/no]: ").strip().lower() != "yes":
            return False
        results = [grant(repo, method="gh") for repo in repos]
    elif choice == "2":
        # A fine-grained token has one resource owner.
        owners: dict[str, list[str]] = {}
        for repo in repos:
            owners.setdefault(repo.split("/", 1)[0].lower(), []).append(repo)
        tokens = []
        for group in owners.values():
            say(token_instructions(*group))
            token = ask_secret("Token (hidden; empty declines): ").strip()
            if not token:
                return False
            tokens.append((group, token))
        for group, token in tokens:
            for repo in group:
                extra = {"also": tuple(group)} if len(group) > 1 else {}
                results.append(grant(repo, method="token", token=token, **extra))
    else:
        return False
    for warning in dict.fromkeys(w for result in results for w in result["warnings"]):
        say(f"warning: {warning}")
    return True
