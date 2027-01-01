"""Trust fixes that need Docker: the image PATH and the restricted engine build.

The build test also needs the network (to prove what is and is not reachable).
"""

from __future__ import annotations

import subprocess
import uuid

import pytest

from benchy.execution import harness_image
from benchy.execution.factory import docker_available
from benchy.kernel.core.recipe import Recipe
from benchy.kernel.exec.local_docker import DockerProvider

pytestmark = pytest.mark.skipif(not docker_available(), reason="docker daemon not available")


def _docker(*args: str, check: bool = True, **kwargs) -> str:
    proc = subprocess.run(["docker", *args], capture_output=True, text=True, timeout=600, **kwargs)
    if check:
        assert proc.returncode == 0, proc.stderr
    return proc.stdout.strip()


@pytest.fixture
def image(tmp_path):
    """A base with its own PATH entry, a non-root user, and a start command."""
    tag = f"benchy-test-base:{uuid.uuid4().hex[:8]}"
    (tmp_path / "Dockerfile").write_text(
        "FROM python:3.12-slim\n"
        "RUN mkdir -p /opt/tools/bin && printf '#!/bin/sh\\necho from-image\\n' "
        "> /opt/tools/bin/imagetool && chmod 755 /opt/tools/bin/imagetool "
        "&& echo 'export PATH=$PATH:/opt/from-profile' > /etc/profile.d/x.sh\n"
        "ENV PATH=/opt/tools/bin:$PATH\n"
        "RUN useradd -m -u 1000 bench\n"
        "USER 1000\n"
        "WORKDIR /srv\n"
        'CMD ["python3"]\n')
    _docker("build", "-q", "-t", tag, str(tmp_path))
    yield tag
    _docker("rmi", "-f", tag, check=False)


def test_commands_see_the_images_path_and_keep_profile_additions(image):
    sandbox = DockerProvider().create(
        Recipe(recipe_id="path", base_image=image, workdir="/tmp/w", manage_git=False),
        purpose="path-test")
    try:
        result = sandbox.exec('imagetool; echo "$PATH"')
    finally:
        sandbox.destroy()
    assert result.ok, result.combined_output()
    tool, path = result.stdout.strip().splitlines()
    assert tool == "from-image"
    assert path.startswith("/opt/tools/bin:") and "/opt/from-profile" in path


# Fails the build unless the only way out is the proxy and the proxy allows only
# the listed hosts.
PROBE = """
import os, socket, sys, urllib.request
try:
    socket.create_connection(("1.1.1.1", 443), timeout=5)
    sys.exit("direct route exists")
except OSError:
    pass
try:
    urllib.request.urlopen("https://example.com", timeout=20)
    sys.exit("unlisted host reachable")
except Exception:
    pass
urllib.request.urlopen("https://pypi.org/simple/pip/", timeout=60).read(10)
assert not [k for k in os.environ if "KEY" in k and k != "GPG_KEY"]
open("built.txt", "w").write(open("source.txt").read())
"""


def test_agent_setup_build_is_restricted_and_keeps_the_image_contract(image, tmp_path, monkeypatch):
    source = tmp_path / "harness"
    source.mkdir()
    (source / "source.txt").write_text("from the checkout")
    (source / "probe.py").write_text(PROBE)
    monkeypatch.setenv("BENCHY_TEST_API_KEY", "sk-test-not-a-real-key")
    manifest = {
        "name": f"restricted-{uuid.uuid4().hex[:6]}", "version": "1",
        "install": {"kind": "script", "command": "test -d . && python3 probe.py"},
        "metadata": {"agent_setup": {"network": "restricted"}},
    }
    built = []

    def build(plan, context):
        built.append(plan.tag)
        harness_image.build_docker_harness_image(plan, context, timeout_s=300)

    try:
        prepared = harness_image.prepare_harness_image(
            base_image=image, manifest=manifest, content_hash="h", source_path=source,
            image_id=harness_image.docker_image_id, image_user=harness_image.docker_image_user,
            image_exists=harness_image.docker_image_exists, build=build)
        # The session's cleanup ran and left the image behind.
        assert harness_image.docker_image_exists(prepared.tag)
        config = _docker(
            "image", "inspect", "--format",
            "{{.Config.User}}|{{.Config.Entrypoint}}|{{.Config.Cmd}}|{{.Config.WorkingDir}}",
            prepared.tag)
        assert config == "1000|[]|[python3]|/opt/benchy-harness"
        # Started the way the engine starts a trial sandbox.
        out = _docker("run", "--rm", "--network", "none", prepared.tag,
                      "cat", "/opt/benchy-harness/built.txt")
        assert out == "from the checkout"
        assert not _docker("network", "ls", "-q", "--filter", "name=benchy-setup-build-")
    finally:
        for tag in built:
            _docker("rmi", "-f", tag, check=False)
