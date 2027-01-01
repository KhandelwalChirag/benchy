"""Which destinations a setup sandbox may reach. Data only, no behaviour per project.

``public()`` is any public address. ``restricted()`` is for private source:
only package registries, distro mirrors, GitHub downloads and Docker registries.

Restricted does not mean no upload is possible. TLS passes through unread, so
anything an allowed host accepts from a client can be sent to it: publishing to a
package registry, pushing to a GitHub repository or gist, or pushing an image,
each with a credential the sender brings along. Request paths and lookups of
allowed hosts can also carry a few bytes. The model endpoint receives whatever
the agent reads, by design.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Optional

REGISTRIES = (
    "pypi.org", "files.pythonhosted.org",
    "registry.npmjs.org", "registry.yarnpkg.com", "repo.yarnpkg.com", "nodejs.org",
    "proxy.golang.org", "sum.golang.org", "go.dev", "dl.google.com",
    "index.crates.io", "crates.io", "static.crates.io", "static.rust-lang.org",
    "rubygems.org", "index.rubygems.org",
    "repo.maven.apache.org", "repo1.maven.org", "plugins.gradle.org", "services.gradle.org",
    "api.nuget.org", "repo.packagist.org",
)
DISTRO_MIRRORS = (
    "deb.debian.org", "security.debian.org", "archive.ubuntu.com", "security.ubuntu.com",
    "ports.ubuntu.com", "dl-cdn.alpinelinux.org",
)
GITHUB_DOWNLOADS = (
    "github.com", "codeload.github.com", "objects.githubusercontent.com",
    "release-assets.githubusercontent.com",
)
DOCKER_REGISTRIES = (
    "registry-1.docker.io", "auth.docker.io", "production.cloudflare.docker.com",
)


@dataclass(frozen=True)
class NetworkPolicy:
    name: str
    allowed_hosts: Optional[tuple[str, ...]]  # exact names; None means any public address

    @classmethod
    def public(cls) -> "NetworkPolicy":
        return cls("public", None)

    @classmethod
    def restricted(cls, extra: tuple[str, ...] = ()) -> "NetworkPolicy":
        hosts = REGISTRIES + DISTRO_MIRRORS + GITHUB_DOWNLOADS + DOCKER_REGISTRIES
        return cls("restricted", hosts + tuple(h.lower().rstrip(".") for h in extra))
