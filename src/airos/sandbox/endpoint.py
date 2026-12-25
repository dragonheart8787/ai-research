"""Which Docker daemon a real-container run may talk to (M4b slice 1). Everything here only LOOKS (config, lstat, directory listing, id
databases); nothing connects to a socket or starts a process.

  * `load_docker_config`  - the endpoint and the digest-pinned base image come from config/sandbox.toml, never from the shell.
  * `check_endpoint`      - accepts only a real unix socket, owned by the current uid, under /run/user/<uid>/, closed to "other", and open to
                            its group only when that group is the user's own or an otherwise unused subordinate gid of the user.
  * `check_no_desktop`    - refuses while Docker Desktop's shared sockets are visible: a second daemon may then be running.
  * `preflight`           - both, for the real docker client (airos.sandbox.runner.SubprocessDockerClient).
"""
from __future__ import annotations

import grp
import os
import posixpath
import pwd
import re
import stat
import tomllib
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from airos.errors import AirosError
from airos.sandbox.spec import DIGEST_RE

DESKTOP_ROOT = Path("/mnt/wsl/docker-desktop")
DESKTOP_MESSAGE = "quit Docker Desktop, then run wsl --shutdown"
ROOT_SOCKETS = ("/var/run/docker.sock", "/run/docker.sock")
_ID = re.compile(r"[0-9]{1,10}")


class EndpointError(AirosError):
    """The Docker endpoint (or its configuration) is refused. Never downgraded to a skip."""


class EndpointMissing(EndpointError):
    """The configured socket does not exist: the daemon is not running."""


class DesktopPresent(EndpointError):
    """Docker Desktop's shared sockets are visible in this distribution."""


@dataclass(frozen=True)
class DockerConfig:
    endpoint: str
    base_image: str


def load_docker_config(source: str | Path) -> DockerConfig:
    try:
        text = source.read_text(encoding="utf-8") if isinstance(source, Path) else source
        data = tomllib.loads(text)
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        raise EndpointError(f"cannot read the sandbox config: {exc}") from exc
    if set(data) != {"docker", "images"}:
        raise EndpointError("the sandbox config must have exactly [docker] and [images]")
    docker, images = data["docker"], data["images"]
    if not isinstance(docker, dict) or set(docker) != {"endpoint"} or not isinstance(images, dict) or set(images) != {"base"}:
        raise EndpointError("the sandbox config needs exactly docker.endpoint and images.base")
    endpoint, base = docker["endpoint"], images["base"]
    if not isinstance(endpoint, str) or not isinstance(base, str):
        raise EndpointError("docker.endpoint and images.base must be strings")
    if not DIGEST_RE.fullmatch(base):
        raise EndpointError(f"images.base {base!r} is not pinned by digest (name@sha256:<64 hex>)")
    return DockerConfig(endpoint, base)


@dataclass(frozen=True)
class HostIds:
    """What the host knows about the current user's ids. `gid_in_use(n)` is true if any host user or group is mapped to the number n."""

    uid: int
    user: str
    primary_gid: int
    subgid_text: str
    gid_in_use: Callable[[int], bool]


def _gid_in_use(n: int) -> bool:
    for lookup in (grp.getgrgid, pwd.getpwuid):
        try:
            lookup(n)
            return True
        except KeyError:
            continue
    return any(p.pw_gid == n for p in pwd.getpwall())


def current_host_ids(subgid: Path = Path("/etc/subgid")) -> HostIds:
    uid = os.getuid()
    try:
        me = pwd.getpwuid(uid)
    except KeyError as exc:
        raise EndpointError(f"uid {uid} has no passwd entry") from exc
    try:
        text = subgid.read_text(encoding="utf-8")
    except FileNotFoundError:
        text = ""                       # no subordinate gids: only the primary gid can be accepted
    except (OSError, UnicodeDecodeError) as exc:
        raise EndpointError(f"cannot read {subgid}: {exc}") from exc
    return HostIds(uid, me.pw_name, me.pw_gid, text, _gid_in_use)


def _subgid_owners(text: str, gid: int) -> set[str]:
    """Every /etc/subgid owner (name or numeric uid, as written) whose range contains `gid`."""
    owners: set[str] = set()
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split(":")
        if len(parts) != 3 or not parts[0] or not _ID.fullmatch(parts[1]) or not _ID.fullmatch(parts[2]):
            raise EndpointError(f"malformed /etc/subgid line {line!r}")
        start, count = int(parts[1]), int(parts[2])
        if start <= gid < start + count:
            owners.add(parts[0])
    return owners


def _group_basis(gid: int, ids: HostIds) -> str:
    if gid == ids.primary_gid:
        return "primary"
    owners = _subgid_owners(ids.subgid_text, gid)
    if not owners & {ids.user, str(ids.uid)}:
        raise EndpointError(f"the socket is open to gid {gid}, which is neither the user's primary gid nor in the user's /etc/subgid range")
    if owners - {ids.user, str(ids.uid)}:
        raise EndpointError(f"the socket is open to gid {gid}, which is also in another user's /etc/subgid range")
    if ids.gid_in_use(gid):
        raise EndpointError(f"the socket is open to gid {gid}, which is mapped to a host user or group")
    return "subgid"


@dataclass(frozen=True)
class Endpoint:
    docker_host: str
    gid: int
    mode: int
    sticky: bool            # recorded only; it has no bearing on the decision
    group_basis: str        # "none" (no group access) | "primary" | "subgid"


def _is_under(path: str, root: str) -> bool:
    return path == root or path.startswith(root + "/")


def check_endpoint(endpoint: str, ids: HostIds, lstat: Callable[[str], os.stat_result] = os.lstat) -> Endpoint:
    if not endpoint.startswith("unix://"):
        raise EndpointError(f"docker endpoint {endpoint!r} is refused: only unix:// is allowed")
    path = endpoint[len("unix://"):]
    if not path.startswith("/") or "\0" in path or posixpath.normpath(path) != path or path.startswith("//"):
        raise EndpointError(f"docker endpoint path {path!r} is not a clean absolute path")
    if path in ROOT_SOCKETS:
        raise EndpointError(f"{path} is refused: it is the root daemon's socket")
    if _is_under(path, "/mnt/wsl"):
        raise EndpointError(f"{path} is refused: /mnt/wsl is shared between WSL distributions (Docker Desktop's sockets live there)")
    base = f"/run/user/{ids.uid}"
    if not path.startswith(base + "/"):
        raise EndpointError(f"docker endpoint {path!r} is refused: it is not under {base}/")
    try:
        parent = posixpath.dirname(path)
        while True:                     # a symlinked directory could lead anywhere, so check each one down from /run/user/<uid>
            d = lstat(parent)
            if not stat.S_ISDIR(d.st_mode) or d.st_uid != ids.uid:
                raise EndpointError(f"{parent} is not a real directory owned by uid {ids.uid}")
            if parent == base:
                break
            parent = posixpath.dirname(parent)
        st = lstat(path)
    except FileNotFoundError as exc:
        raise EndpointMissing(f"no Docker daemon socket at {path}") from exc
    except OSError as exc:
        raise EndpointError(f"cannot inspect {path}: {exc}") from exc
    if stat.S_ISLNK(st.st_mode):
        raise EndpointError(f"{path} is a symlink, not a socket")
    if not stat.S_ISSOCK(st.st_mode):
        raise EndpointError(f"{path} is not a unix socket")
    if st.st_uid != ids.uid:
        raise EndpointError(f"{path} is owned by uid {st.st_uid}, not by the current uid {ids.uid}")
    mode = stat.S_IMODE(st.st_mode)
    if mode & stat.S_IRWXO:
        raise EndpointError(f"{path} has permission bits for 'other' (mode {mode:04o})")
    basis = _group_basis(st.st_gid, ids) if mode & stat.S_IRWXG else "none"
    return Endpoint(endpoint, st.st_gid, mode, bool(mode & stat.S_ISVTX), basis)


def desktop_sockets(root: Path = DESKTOP_ROOT) -> list[str]:
    """Unix sockets below Docker Desktop's shared directory, found by listing and stat only. An unreadable directory is an error, not 'none'."""
    def fail(exc: OSError) -> None:
        if not isinstance(exc, FileNotFoundError):
            raise exc

    found: list[str] = []
    try:
        for d, _, files in os.walk(root, onerror=fail):
            for f in files:
                p = os.path.join(d, f)
                try:
                    if stat.S_ISSOCK(os.stat(p).st_mode):
                        found.append(p)
                except FileNotFoundError:
                    continue            # vanished, or a dangling symlink
    except OSError as exc:
        raise EndpointError(f"cannot list {root} to rule out Docker Desktop: {exc}; {DESKTOP_MESSAGE}") from exc
    return sorted(found)


def check_no_desktop(root: Path = DESKTOP_ROOT) -> None:
    n = len(desktop_sockets(root))
    if n:
        raise DesktopPresent(f"{n} unix socket(s) under {root}: {DESKTOP_MESSAGE}")


def preflight(docker_host: str | None, *, starts_container: bool = True) -> Endpoint:
    """What the real docker client checks before every call. The Desktop check is skipped only for calls that cannot start anything (cleanup)."""
    if not docker_host:
        raise EndpointError("DOCKER_HOST is not set: the docker client would fall back to its own default endpoint")
    if starts_container:
        check_no_desktop()
    return check_endpoint(docker_host, current_host_ids())
