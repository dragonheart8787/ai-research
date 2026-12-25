"""config/sandbox.toml and the digest pins of every base image."""
from __future__ import annotations

import re
from pathlib import Path

import pytest

from airos.sandbox.endpoint import EndpointError, load_docker_config
from tests import docker_gate

ROOT = Path(__file__).resolve().parent.parent
ALPINE = "sha256:d9e853e87e55526f6b2917df91a2115c36dd7c696a35be12163d44e6e2a4b6bc"
GOOD = f'[docker]\nendpoint = "unix:///run/user/1000/docker.sock"\n[images]\nbase = "alpine@{ALPINE}"\n'


def test_the_checked_in_config_loads_and_pins_the_base_image():
    cfg = docker_gate.config()
    assert cfg.endpoint == "unix:///run/user/1000/docker.sock" and cfg.base_image == f"alpine@{ALPINE}"


@pytest.mark.parametrize("bad", [
    "", "not toml [", GOOD + "[extra]\n", GOOD.replace("endpoint", "endpiont"), GOOD.replace('"unix:///run/user/1000/docker.sock"', "1"),
    GOOD.replace(f"@{ALPINE}", ":3.20"), GOOD.replace(ALPINE, ALPINE[:-1]), GOOD + 'other = "x"\n', "docker = 1\nimages = 2\n",
])
def test_a_bad_config_is_refused(bad):
    assert load_docker_config(GOOD)
    with pytest.raises(EndpointError):
        load_docker_config(bad)


def test_a_missing_config_file_is_refused(tmp_path):
    with pytest.raises(EndpointError, match="cannot read"):
        load_docker_config(tmp_path / "none.toml")


def _unpinned(dockerfile: str) -> list[str]:
    """FROM images without a digest. Earlier build stages and `scratch` are not base images."""
    stages, bad = {"scratch"}, []
    for m in re.finditer(r"(?im)^\s*FROM\s+(?:--\S+\s+)*(\S+)(?:\s+AS\s+(\S+))?", dockerfile):
        if m[1].lower() not in stages and not re.search(r"@sha256:[0-9a-f]{64}$", m[1]):
            bad.append(m[1])
        if m[2]:
            stages.add(m[2].lower())
    return bad


def test_every_dockerfile_base_image_is_pinned_by_digest():
    files = sorted((ROOT / "docker").rglob("Dockerfile*"))
    assert files and all("FROM " in f.read_text() for f in files)
    assert {str(f): _unpinned(f.read_text()) for f in files if _unpinned(f.read_text())} == {}


def test_the_pin_check_itself_catches_unpinned_images():
    assert _unpinned("FROM busybox:1.36\n") == ["busybox:1.36"]
    assert _unpinned(f"FROM --platform=linux/amd64 alpine:3.20@{ALPINE} AS b\nFROM b\nFROM scratch\nfrom x\n") == ["x"]
