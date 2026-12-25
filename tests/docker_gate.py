"""Decides whether a REAL-container test runs, skips or FAILS.

  not selected (neither variable set)            -> skip, without looking at Docker at all: the offline suite never depends on it
  AIROS_TEST_DOCKER=1, daemon or image missing   -> skip
  AIROS_REQUIRE_DOCKER=1, daemon or image missing -> FAIL
  selected by either, Docker Desktop's sockets visible, or the endpoint/config refused, or the daemon not rootless -> FAIL, never a skip
"""
from __future__ import annotations

import json
import os
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Literal, NamedTuple

import pytest

from airos.agents.real.cli import CliError, CliResult
from airos.auth import BASE_ENV
from airos.sandbox.endpoint import (
    DESKTOP_ROOT,
    DockerConfig,
    EndpointError,
    EndpointMissing,
    HostIds,
    check_endpoint,
    check_no_desktop,
    current_host_ids,
    load_docker_config,
)
from airos.sandbox.runner import SubprocessDockerClient

CONFIG = Path(__file__).resolve().parent.parent / "config" / "sandbox.toml"
Docker = Callable[..., CliResult]


class Verdict(NamedTuple):
    action: Literal["run", "skip", "fail"]
    reason: str


def config() -> DockerConfig:
    return load_docker_config(CONFIG)


def docker(endpoint: str, *args: str, timeout_s: int = 60) -> CliResult:
    """The docker CLI through the production client: explicit endpoint, no ambient context, and HOME=/nonexistent so ~/.docker is never read."""
    return SubprocessDockerClient().run(["docker", *args], {"PATH": BASE_ENV["PATH"], "HOME": "/nonexistent", "DOCKER_HOST": endpoint}, None, timeout_s)


def flag(environ: Mapping[str, str], name: str) -> bool:
    v = environ.get(name, "")
    if v not in ("", "0", "1"):
        raise ValueError(f"{name} must be 1, 0 or unset, not {v!r}")     # a typo must not silently turn the gate off
    return v == "1"


def evaluate(image: str | None = None, *, environ: Mapping[str, str] = os.environ, source: str | Path = CONFIG,
             desktop_root: Path = DESKTOP_ROOT, ids: HostIds | None = None, lstat: Callable[[str], os.stat_result] = os.lstat,
             run: Docker = docker) -> Verdict:
    """`image` defaults to the pinned base image of the config."""
    require = flag(environ, "AIROS_REQUIRE_DOCKER")
    if not require and not flag(environ, "AIROS_TEST_DOCKER"):
        return Verdict("skip", "AIROS_REQUIRE_DOCKER=1 is not set (real-container tests are opt-in)")

    def missing(what: str) -> Verdict:
        return Verdict("fail", f"AIROS_REQUIRE_DOCKER=1 but {what}") if require else Verdict("skip", what)

    try:
        cfg = load_docker_config(source)
        check_no_desktop(desktop_root)
        check_endpoint(cfg.endpoint, ids or current_host_ids(), lstat)
    except EndpointMissing as exc:
        return missing(f"the Docker daemon is missing: {exc}")
    except EndpointError as exc:
        return Verdict("fail", str(exc))
    image = image or cfg.base_image
    try:
        info = run(cfg.endpoint, "info", "--format", "{{json .SecurityOptions}}")
        if info.returncode != 0:
            return missing(f"the Docker daemon is missing: it does not answer at {cfg.endpoint}: {info.stderr.strip()[:300]}")
        try:
            options = json.loads(info.stdout)
        except ValueError:
            options = None
        if not isinstance(options, list) or "name=rootless" not in options:
            return Verdict("fail", f"the daemon at {cfg.endpoint} does not report itself as rootless")
        if run(cfg.endpoint, "image", "inspect", image).returncode != 0:
            return missing(f"the image is missing: {image} (it is never pulled by a test)")
    except CliError as exc:
        return Verdict("fail", str(exc))
    return Verdict("run", "")


def enforce(image: str | None = None, **kw: object) -> None:
    v = evaluate(image, **kw)  # type: ignore[arg-type]
    if v.action == "skip":
        pytest.skip(f"SKIPPED: {v.reason}")
    if v.action == "fail":
        pytest.fail(v.reason, pytrace=False)
