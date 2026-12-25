"""REAL daemon tests, selected by AIROS_REQUIRE_DOCKER=1 (skipped otherwise). Every container: --user 10001:10001, pinned image, no mounts, no
network, no token. They prove only what they assert: the endpoint, the image pin, and that a container really starts through our client."""
from __future__ import annotations

import json
import uuid

import pytest

from tests import docker_gate

pytestmark = pytest.mark.docker_real
HARDENED = ("--rm", "--pull", "never", "--user", "10001:10001", "--network", "none", "--read-only", "--cap-drop", "ALL",
            "--security-opt", "no-new-privileges:true", "--pids-limit", "32", "--memory", "64m", "--memory-swap", "64m")


def test_the_gate_accepts_this_machine():
    docker_gate.enforce()


def test_the_real_socket_passes_the_endpoint_policy():
    docker_gate.enforce()
    from airos.sandbox.endpoint import check_endpoint, current_host_ids

    got = check_endpoint(docker_gate.config().endpoint, current_host_ids())
    assert got.mode & 0o007 == 0 and got.group_basis in ("none", "primary", "subgid")


def test_the_pinned_base_image_is_present_and_an_absent_one_is_reported_missing():
    docker_gate.enforce()
    cfg = docker_gate.config()
    r = docker_gate.docker(cfg.endpoint, "image", "inspect", cfg.base_image, "--format", "{{json .RepoDigests}}")
    assert r.returncode == 0 and cfg.base_image in json.loads(r.stdout)
    v = docker_gate.evaluate("alpine@sha256:" + "0" * 64, environ={"AIROS_REQUIRE_DOCKER": "1"})
    assert v.action == "fail" and "image is missing" in v.reason


def test_a_container_starts_as_the_unprivileged_user_without_mounted_host_paths():
    docker_gate.enforce()
    cfg, nonce = docker_gate.config(), uuid.uuid4().hex
    r = docker_gate.docker(cfg.endpoint, "run", *HARDENED, cfg.base_image, "sh", "-c", f"echo {nonce}; id -u; id -g; cat /etc/alpine-release")
    assert r.returncode == 0, r.stderr
    got_nonce, uid, gid, release = r.stdout.split()
    assert (got_nonce, uid, gid) == (nonce, "10001", "10001") and release.startswith("3.20.")
