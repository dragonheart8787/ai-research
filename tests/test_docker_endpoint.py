"""Docker endpoint policy with FAKE stat results and fake id data: one test per accept and refuse case. No daemon is involved."""
from __future__ import annotations

import os
import stat

import pytest

from airos.agents.real.cli import CliError
from airos.sandbox import endpoint as ep
from airos.sandbox import runner as runner_mod
from airos.sandbox.endpoint import (
    DESKTOP_MESSAGE,
    DesktopPresent,
    EndpointError,
    EndpointMissing,
    HostIds,
    check_endpoint,
    check_no_desktop,
    desktop_sockets,
)

UID, PRIMARY, SUBGID = 1000, 1000, 100988           # the numbers observed on the M4b machine
SOCK = "/run/user/1000/docker.sock"
URL = "unix://" + SOCK


def st(kind: int, mode: int, uid: int = UID, gid: int = PRIMARY) -> os.stat_result:
    return os.stat_result((kind | mode, 1, 1, 1, uid, gid, 0, 0, 0, 0))


def fs(sock: os.stat_result | None, **extra: os.stat_result):
    table = {"/run/user/1000": st(stat.S_IFDIR, 0o700), **extra}
    if sock is not None:
        table[SOCK] = sock

    def lstat(path: str) -> os.stat_result:
        if path not in table:
            raise FileNotFoundError(path)
        return table[path]

    return lstat


def ids(subgid: str = "drago:100000:65536\n", used: tuple[int, ...] = (), uid: int = UID) -> HostIds:
    return HostIds(uid, "drago", PRIMARY, subgid, lambda n: n in used)


def sock(mode: int, gid: int = PRIMARY, uid: int = UID) -> os.stat_result:
    return st(stat.S_IFSOCK, mode, uid, gid)


# ---- accepted
def test_accepts_an_owner_only_socket_whatever_its_group():
    got = check_endpoint(URL, ids(subgid=""), fs(sock(0o600, gid=4242)))
    assert (got.docker_host, got.group_basis, got.sticky) == (URL, "none", False)


def test_accepts_group_bits_for_the_primary_gid():
    assert check_endpoint(URL, ids(subgid=""), fs(sock(0o660))).group_basis == "primary"


def test_accepts_group_bits_for_an_unused_gid_in_the_users_subgid_range():
    got = check_endpoint(URL, ids(), fs(sock(0o660, gid=SUBGID)))
    assert (got.group_basis, got.gid) == ("subgid", SUBGID)


def test_accepts_a_subgid_range_written_with_the_numeric_uid():
    assert check_endpoint(URL, ids("1000:100000:65536"), fs(sock(0o660, gid=SUBGID))).group_basis == "subgid"


@pytest.mark.parametrize("gid", [100000, 165535])
def test_accepts_both_ends_of_the_subgid_range(gid):
    assert check_endpoint(URL, ids(), fs(sock(0o660, gid=gid))).group_basis == "subgid"


def test_the_sticky_bit_is_recorded_and_ignored():
    with_bit, without = (check_endpoint(URL, ids(), fs(sock(m, gid=SUBGID))) for m in (0o1660, 0o660))
    assert with_bit.sticky and not without.sticky and with_bit.mode == 0o1660
    with pytest.raises(EndpointError, match="other"):
        check_endpoint(URL, ids(), fs(sock(0o1666, gid=SUBGID)))           # and it does not excuse anything


# ---- refused by the address alone (lstat must not even be reached)
@pytest.mark.parametrize(("url", "why"), [
    ("tcp://127.0.0.1:2375", "only unix"),
    ("ssh://drago@localhost", "only unix"),
    ("http://localhost", "only unix"),
    ("npipe:////./pipe/docker_engine", "only unix"),
    (SOCK, "only unix"),
    ("", "only unix"),
    ("unix://", "clean absolute"),
    ("unix://run/user/1000/docker.sock", "clean absolute"),
    ("unix:////run/user/1000/docker.sock", "clean absolute"),
    ("unix:///run/user/1000/../../docker.sock", "clean absolute"),
    ("unix:///var/run/docker.sock", "root daemon"),
    ("unix:///run/docker.sock", "root daemon"),
    ("unix:///mnt/wsl/docker-desktop/shared-sockets/guest-services/docker.proxy.sock", "/mnt/wsl is shared"),
    ("unix:///mnt/wsl/docker.sock", "/mnt/wsl is shared"),
    ("unix:///run/user/1001/docker.sock", "not under /run/user/1000/"),
    ("unix:///run/user/10001/docker.sock", "not under /run/user/1000/"),
    ("unix:///run/user/1000", "not under /run/user/1000/"),
    ("unix:///run/WSL/2_interop", "not under /run/user/1000/"),
    ("unix:///tmp/docker.sock", "not under /run/user/1000/"),
])
def test_refuses_the_address(url, why):
    with pytest.raises(EndpointError, match=why):
        check_endpoint(url, ids(), lambda p: pytest.fail(f"looked at {p}"))


# ---- refused by what is there
def test_refuses_a_symlink_even_one_named_like_the_socket():
    with pytest.raises(EndpointError, match="symlink"):
        check_endpoint(URL, ids(), fs(st(stat.S_IFLNK, 0o777)))


@pytest.mark.parametrize("kind", [stat.S_IFREG, stat.S_IFDIR, stat.S_IFIFO, stat.S_IFCHR])
def test_refuses_anything_that_is_not_a_socket(kind):
    with pytest.raises(EndpointError, match="not a unix socket"):
        check_endpoint(URL, ids(), fs(st(kind, 0o600)))


@pytest.mark.parametrize("uid", [0, 1001])
def test_refuses_a_socket_owned_by_someone_else(uid):
    with pytest.raises(EndpointError, match=f"owned by uid {uid}"):
        check_endpoint(URL, ids(), fs(sock(0o600, uid=uid)))


@pytest.mark.parametrize("bit", [0o001, 0o002, 0o004])
def test_refuses_every_single_other_bit(bit):
    with pytest.raises(EndpointError, match="'other'"):
        check_endpoint(URL, ids(), fs(sock(0o660 | bit)))


@pytest.mark.parametrize("bit", [0o010, 0o020, 0o040])
def test_refuses_every_single_group_bit_for_an_unrelated_gid(bit):
    with pytest.raises(EndpointError, match="neither the user's primary gid nor"):
        check_endpoint(URL, ids(), fs(sock(0o600 | bit, gid=989)))


@pytest.mark.parametrize("gid", [99999, 165536])
def test_refuses_a_gid_just_outside_the_subgid_range(gid):
    with pytest.raises(EndpointError, match="neither the user's primary gid nor"):
        check_endpoint(URL, ids(), fs(sock(0o660, gid=gid)))


def test_refuses_a_gid_in_only_another_users_subgid_range():
    with pytest.raises(EndpointError, match="neither the user's primary gid nor"):
        check_endpoint(URL, ids("other:100000:65536"), fs(sock(0o660, gid=SUBGID)))


def test_refuses_a_subgid_shared_with_another_users_range():
    with pytest.raises(EndpointError, match="another user's"):
        check_endpoint(URL, ids("drago:100000:65536\nother:100900:200"), fs(sock(0o660, gid=SUBGID)))


def test_refuses_a_subgid_that_a_host_user_or_group_is_mapped_to():
    with pytest.raises(EndpointError, match="mapped to a host user or group"):
        check_endpoint(URL, ids(used=(SUBGID,)), fs(sock(0o660, gid=SUBGID)))


@pytest.mark.parametrize("text", ["drago:100000", "drago:x:65536", ":100000:65536", "drago:100000:-1"])
def test_refuses_a_malformed_subgid_file(text):
    with pytest.raises(EndpointError, match="malformed"):
        check_endpoint(URL, ids(text), fs(sock(0o660, gid=SUBGID)))


def test_refuses_a_runtime_directory_that_is_a_symlink_or_someone_elses():
    nested, d = "unix:///run/user/1000/x/docker.sock", "/run/user/1000/x"
    target = {d + "/docker.sock": sock(0o600)}
    assert check_endpoint(nested, ids(), fs(None, **target, **{d: st(stat.S_IFDIR, 0o700)}))            # positive control
    for bad in (st(stat.S_IFLNK, 0o777), st(stat.S_IFDIR, 0o755, uid=0)):
        with pytest.raises(EndpointError, match="not a real directory"):
            check_endpoint(nested, ids(), fs(None, **target, **{d: bad}))


def test_a_missing_socket_is_reported_as_missing_and_an_unreadable_one_as_refused():
    with pytest.raises(EndpointMissing):
        check_endpoint(URL, ids(), fs(None))

    def denied(path: str) -> os.stat_result:
        raise PermissionError(path)

    with pytest.raises(EndpointError) as e:
        check_endpoint(URL, ids(), denied)
    assert not isinstance(e.value, EndpointMissing)


def test_host_id_lookup_knows_mapped_and_unmapped_gids():
    assert ep._gid_in_use(0) and ep._gid_in_use(os.getgid())
    assert not ep._gid_in_use(3_999_999_999)


# ---- Docker Desktop: listing only
def _desktop(tmp_path, *socks: str):
    root = tmp_path / "docker-desktop"
    (root / "shared-sockets" / "guest-services").mkdir(parents=True)
    (root / "docker-desktop-user-distro").write_text("a plain file is not a socket")
    for s in socks:
        os.mknod(root / "shared-sockets" / "guest-services" / s, stat.S_IFSOCK | 0o600)
    return root


def test_desktop_sockets_present_are_refused_with_the_remedy(tmp_path):
    root = _desktop(tmp_path, "docker.proxy.sock", "backend.sock")
    assert len(desktop_sockets(root)) == 2
    with pytest.raises(DesktopPresent, match="quit Docker Desktop, then run wsl --shutdown"):
        check_no_desktop(root)


def test_desktop_absent_or_without_sockets_is_accepted(tmp_path):
    check_no_desktop(tmp_path / "does-not-exist")
    check_no_desktop(_desktop(tmp_path))


def test_a_symlink_to_a_socket_counts_and_a_dangling_one_does_not(tmp_path):
    root = _desktop(tmp_path)
    os.symlink(tmp_path / "gone", root / "dangling")
    check_no_desktop(root)
    os.mknod(tmp_path / "real.sock", stat.S_IFSOCK | 0o600)
    os.symlink(tmp_path / "real.sock", root / "link")
    with pytest.raises(DesktopPresent):
        check_no_desktop(root)


def test_an_unlistable_desktop_directory_fails_closed(tmp_path, monkeypatch):
    def denied(path, *a, **k):
        raise PermissionError(path)

    monkeypatch.setattr(os, "scandir", denied)
    with pytest.raises(EndpointError, match="cannot list"):
        check_no_desktop(tmp_path)


# ---- the production docker client
class Spawned(Exception):
    pass


@pytest.fixture
def client(monkeypatch, tmp_path):
    """The real client with the spawn replaced, a fake good endpoint, and a temporary Desktop directory."""
    def spawn(*_a, **_k):
        raise Spawned

    monkeypatch.setattr(runner_mod.subprocess, "run", spawn)
    monkeypatch.setattr(ep, "check_no_desktop", lambda: check_no_desktop(tmp_path / "docker-desktop"))
    monkeypatch.setattr(ep, "check_endpoint", lambda url, _ids: check_endpoint(url, ids(), fs(sock(0o600))))
    return lambda *argv, **env: runner_mod.SubprocessDockerClient().run(["docker", *argv], env, None, 5)


def test_the_client_spawns_only_for_an_accepted_explicit_endpoint(client):
    with pytest.raises(Spawned):
        client("run", "x", DOCKER_HOST=URL)                                 # positive control: this one gets through
    with pytest.raises(CliError, match="DOCKER_HOST is not set"):
        client("run", "x")
    with pytest.raises(CliError, match="root daemon"):
        client("run", "x", DOCKER_HOST="unix:///var/run/docker.sock")


def test_the_client_starts_nothing_while_desktop_is_present_but_can_still_kill(client, tmp_path):
    _desktop(tmp_path, "docker.proxy.sock")
    with pytest.raises(CliError, match=DESKTOP_MESSAGE):
        client("run", "x", DOCKER_HOST=URL)
    with pytest.raises(Spawned):
        client("kill", "x", DOCKER_HOST=URL)
    with pytest.raises(CliError, match="root daemon"):
        client("kill", "x", DOCKER_HOST="unix:///var/run/docker.sock")      # cleanup is still bound to the endpoint rule
