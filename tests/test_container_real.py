"""REAL container tests, written in M4a around host BIND MOUNTS and never executed so far. They stay a separate opt-in, AIROS_TEST_DOCKER=1, and
AIROS_REQUIRE_DOCKER=1 alone does not select them: they mount host directories into containers (not allowed in M4b, whose replacement is per-run
volumes) and need a local image that has to be built first (AIROS_TEST_IMAGE, default airos-local/test:dev, docker/test-image/Dockerfile).
Once selected they go through tests/docker_gate.py: a refused endpoint or Docker Desktop fails, and so does a missing daemon or image when
AIROS_REQUIRE_DOCKER=1. See docs/architecture/M4B-NOTES.md."""
from __future__ import annotations

import os
import uuid
from pathlib import Path

import pytest

from airos.agents.real.cli import CliInvocation
from airos.auth import build_adapter_env
from airos.sandbox.runner import ContainerCliRunner, SubprocessDockerClient
from airos.sandbox.spec import SandboxPolicy
from tests import docker_gate

_SKIP = "" if os.environ.get("AIROS_TEST_DOCKER") == "1" else (
    "SKIPPED: AIROS_TEST_DOCKER=1 is not set (M4a container tests: they bind-mount host directories and need a locally built image)")

pytestmark = [pytest.mark.docker_real, pytest.mark.skipif(bool(_SKIP), reason=_SKIP or "selected")]

IMAGE = os.environ.get("AIROS_TEST_IMAGE", "airos-local/test:dev")
ROLE = "planner"


def _docker(*args: str, check: bool = True):
    r = docker_gate.docker(docker_gate.config().endpoint, *args)
    assert not check or r.returncode == 0, r.stderr
    return r


@pytest.fixture(scope="module", autouse=True)
def _gate():
    docker_gate.enforce(IMAGE)


@pytest.fixture(scope="module")
def internal_network():
    name = f"airos-net-{ROLE}"
    _docker("network", "create", "--internal", name)
    yield name
    _docker("network", "rm", name, check=False)


@pytest.fixture
def runner(tmp_path: Path, internal_network):
    pol = SandboxPolicy(run_root=tmp_path / "ws", images={ROLE: IMAGE, "executor": IMAGE, "director": IMAGE}, require_image_digest=False,
                        docker_host=docker_gate.config().endpoint)
    return ContainerCliRunner(pol, SubprocessDockerClient(), {ROLE: "AIROS_CLAUDE_TOKEN_PLANNER"})


def _run(runner: ContainerCliRunner, *argv: str, token: str | None = None):
    env = build_adapter_env(ROLE, credential_value=token)
    return runner.run(CliInvocation(argv=argv, env=env, role=ROLE, run_id=uuid.uuid4().hex[:16], timeout_s=60))


def test_runs_as_the_unprivileged_uid(runner):
    r = _run(runner, "id", "-u")
    assert (r.returncode, r.stdout.strip()) == (0, "10001")


def test_root_filesystem_is_read_only_but_work_and_outputs_are_writable_and_inputs_are_not(runner):
    assert _run(runner, "touch", "/x").returncode != 0
    assert _run(runner, "touch", "/work/a").returncode == 0
    assert _run(runner, "touch", "/outputs/a").returncode == 0
    assert _run(runner, "touch", "/inputs/a").returncode != 0


def test_all_capabilities_are_dropped_and_no_new_privileges_is_set(runner):
    assert "0000000000000000" in _run(runner, "grep", "CapEff", "/proc/self/status").stdout
    assert _run(runner, "grep", "NoNewPrivs", "/proc/self/status").stdout.split()[-1] == "1"


def test_the_docker_socket_and_host_paths_are_not_visible(runner):
    assert _run(runner, "ls", "/var/run/docker.sock").returncode != 0
    assert _run(runner, "ls", "/home").stdout.strip() in ("", "ls: /home: No such file or directory")


def test_the_host_environment_does_not_leak_and_only_the_named_token_is_forwarded(runner, monkeypatch):
    monkeypatch.setenv("AIROS_HOST_ONLY_MARKER", "should-not-appear")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "should-not-appear")
    token = "sk-ant-" + "oat01-realcontainer-" + "Z" * 20
    out = _run(runner, "env", token=token).stdout
    assert "should-not-appear" not in out and "ANTHROPIC_API_KEY" not in out and "AIROS_HOST_ONLY_MARKER" not in out
    assert f"CLAUDE_CODE_OAUTH_TOKEN={token}" in out                                # forwarded into THIS container only
    argv_seen = _docker("ps", "-a", "--no-trunc", "--format", "{{.Command}}").stdout
    assert token not in argv_seen


def test_the_internal_network_has_no_route_out(runner):
    r = _run(runner, "wget", "-T", "3", "-q", "-O", "-", "http://1.1.1.1")
    assert r.returncode != 0
