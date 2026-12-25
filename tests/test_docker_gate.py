"""The real-container gate, decided with fakes (offline). tests/test_docker_real.py runs it against the real daemon."""
from __future__ import annotations

import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest

from airos.agents.real.cli import CliResult
from tests import docker_gate
from tests.test_docker_config import GOOD
from tests.test_docker_endpoint import URL, fs, ids, sock

ROOT = Path(__file__).resolve().parent.parent
REQUIRE, OPT_IN = {"AIROS_REQUIRE_DOCKER": "1"}, {"AIROS_TEST_DOCKER": "1"}


class FakeDocker:
    def __init__(self, daemon=True, image=True, options='["name=seccomp,profile=builtin","name=rootless"]'):
        self.daemon, self.image, self.options, self.calls = daemon, image, options, []

    def __call__(self, endpoint, *args):
        assert endpoint == URL
        self.calls.append(args)
        if not self.daemon:
            return CliResult(1, "", "Cannot connect to the Docker daemon")
        if args[0] == "info":
            return CliResult(0, self.options, "")
        return CliResult(0 if self.image else 1, "[]", "")


def gate(environ, fake, tmp_path, stat_result=None, image=None):
    return docker_gate.evaluate(image, environ=environ, source=GOOD, desktop_root=tmp_path / "docker-desktop", ids=ids(),
                                lstat=fs(stat_result or sock(0o600)), run=fake)


@pytest.mark.parametrize(("fake", "why"), [(dict(daemon=False), "daemon is missing"), (dict(image=False), "image is missing")])
def test_missing_daemon_or_image_fails_when_required_and_skips_when_only_opted_in(tmp_path, fake, why):
    required, opted = gate(REQUIRE, FakeDocker(**fake), tmp_path), gate(OPT_IN, FakeDocker(**fake), tmp_path)
    assert required.action == "fail" and why in required.reason
    assert opted.action == "skip" and why in opted.reason
    assert gate({**REQUIRE, **OPT_IN}, FakeDocker(**fake), tmp_path).action == "fail"


def test_a_missing_socket_is_a_missing_daemon(tmp_path):
    def none(path):
        raise FileNotFoundError(path)

    for environ, action in ((REQUIRE, "fail"), (OPT_IN, "skip")):
        v = docker_gate.evaluate(environ=environ, source=GOOD, desktop_root=tmp_path / "x", ids=ids(), lstat=none, run=FakeDocker())
        assert v.action == action and "daemon is missing" in v.reason


@pytest.mark.parametrize("environ", [REQUIRE, OPT_IN])
def test_daemon_and_image_both_present_runs(tmp_path, environ):
    fake = FakeDocker()
    assert gate(environ, fake, tmp_path).action == "run"
    assert [c[0] for c in fake.calls] == ["info", "image"] and fake.calls[1][2].startswith("alpine@sha256:")


@pytest.mark.parametrize("environ", [{}, {"AIROS_REQUIRE_DOCKER": "0"}, {"AIROS_REQUIRE_DOCKER": ""}])
def test_not_selected_skips_without_touching_docker_or_the_desktop_directory(environ):
    boom = lambda *a: pytest.fail("the offline suite looked at Docker")  # noqa: E731
    v = docker_gate.evaluate(environ=environ, source=Path("/nonexistent"), desktop_root=None, ids=None, lstat=boom, run=boom)
    assert v.action == "skip" and "AIROS_REQUIRE_DOCKER" in v.reason


def test_a_mistyped_switch_is_an_error_not_off(tmp_path):
    with pytest.raises(ValueError, match="AIROS_REQUIRE_DOCKER"):
        gate({"AIROS_REQUIRE_DOCKER": "true"}, FakeDocker(), tmp_path)


@pytest.mark.parametrize("environ", [REQUIRE, OPT_IN])
def test_desktop_sockets_a_refused_endpoint_or_a_non_rootless_daemon_fail_and_never_skip(tmp_path, environ):
    fake = FakeDocker()
    v = gate(environ, fake, tmp_path, stat_result=sock(0o666))
    assert v.action == "fail" and "'other'" in v.reason and fake.calls == []
    for options in ('["name=seccomp,profile=builtin"]', "null", "garbage"):
        v = gate(environ, FakeDocker(options=options), tmp_path)
        assert v.action == "fail" and "rootless" in v.reason
    d = tmp_path / "docker-desktop" / "shared-sockets"
    d.mkdir(parents=True)
    assert gate(environ, fake, tmp_path).action == "run"                                      # directory without sockets: absent
    fake.calls.clear()
    os.mknod(d / "docker.proxy.sock", stat.S_IFSOCK | 0o600)
    v = gate(environ, fake, tmp_path)
    assert v.action == "fail" and "quit Docker Desktop, then run wsl --shutdown" in v.reason and fake.calls == []


def _pytest(tmp_path, body: str, **env: str) -> str:
    (tmp_path / "test_child.py").write_text(body)
    out = subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "-c", os.devnull, "--rootdir", str(tmp_path),  # noqa: S603
                          str(tmp_path / "test_child.py")], cwd=tmp_path, capture_output=True, text=True, check=False, timeout=60,
                         env={"PATH": os.environ["PATH"], "PYTHONPATH": f"{ROOT}:{ROOT / 'src'}", "PYTHONDONTWRITEBYTECODE": "1", **env})
    return f"exit={out.returncode} {out.stdout}{out.stderr}"


def test_a_real_pytest_run_with_no_daemon_goes_red_when_required_and_skips_otherwise(tmp_path):
    """End to end through pytest itself, with the real lstat on a socket path that does not exist. Needs no Docker."""
    config = GOOD.replace("/run/user/1000/docker.sock", f"/run/user/{os.getuid()}/airos-no-such-daemon.sock")
    body = (f"from pathlib import Path\nfrom tests import docker_gate\n\ndef test_x():\n"
            f"    docker_gate.enforce(source={config!r}, desktop_root=Path({str(tmp_path / 'none')!r}))\n")
    red = _pytest(tmp_path, body, AIROS_REQUIRE_DOCKER="1")
    assert red.startswith("exit=1 ") and "1 failed" in red and "daemon is missing" in red and "skipped" not in red
    for env in ({}, OPT_IN):
        off = _pytest(tmp_path, body, **env)
        assert off.startswith("exit=0 ") and "1 skipped" in off
