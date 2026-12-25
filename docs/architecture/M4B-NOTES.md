# M4b notes (branch `claude/m4b-rebuild`)

A rebuild of M4b Part 1, started 2026-12-25 on the human's instruction. The earlier work is lost (ADR-0014) and `M4B-DESIGN-RECORD.md` is used only as a list
of leads. ADR-0014 itself still reads "deferred"; it has not been amended. The live contract check, real tokens, real provider CLIs and the executor image are
**not** part of this work. So far only **slice 1** exists: the Docker gate and the endpoint policy.

## Verified / not verified
"Verified" means a test in this repository exercises it. *Real* rows ran against the rootless daemon described below, only with `AIROS_REQUIRE_DOCKER=1`.

| Statement | Status | Where |
|---|---|---|
| Missing daemon or missing image: FAIL with `AIROS_REQUIRE_DOCKER=1`, skip when only opted in; both present: run | verified (fakes; missing daemon also through a child pytest run; missing image also *real*) | `test_docker_gate.py`, `test_docker_real.py` |
| Endpoint accept and refuse rules | verified (fake stat results; the actual socket also *real*) | `test_docker_endpoint.py`, `test_docker_real.py` |
| Real-container runs are refused while unix sockets exist under `/mnt/wsl/docker-desktop` | verified with a temporary directory; **not** tried with Docker Desktop running | `test_docker_endpoint.py`, `test_docker_gate.py` |
| No generated run spec has a mount source under `/run/WSL` or `/mnt/wsl`; such specs are refused even if `run_root` points there | verified (spec level) | `test_sandbox_spec.py` |
| Every base image in `docker/` and `config/sandbox.toml` is pinned by digest | verified | `test_docker_config.py` |
| A container from the pinned image starts through `SubprocessDockerClient` as 10001:10001 | verified (*real*) | `test_docker_real.py` |
| Read-only rootfs, dropped capabilities, no-new-privileges, memory/pids limits, no network | **not verified**: the flags are passed, their effect is not asserted | later slices |
| Run specs from `sandbox/spec.py` working on this daemon (they still use host bind mounts), per-run volumes | **not verified** | later slices |
| Egress proxy, container check runner, hostile workloads, token delivery, OOM detection, clock guard | **not verified**, not built | later slices |
| WSL interop socket `/run/WSL/2_interop` cannot be abused | **not verified** (residual risk, below) | - |
| Docker Desktop's engine is unreachable from this distribution | **not verified** (below) | - |

## Machine (read-only inspection, 2026-12-25)
WSL2 Ubuntu 24.04.5 `airos`; Docker client and server 29.10.2, rootless, context `rootless`; cgroup v2 with the systemd driver. `docker.socket`, `docker.service` and
`containerd.service` are masked and inactive; there is no `/var/run/docker.sock`; no `WSLInterop` binfmt entry; `/mnt/c` is empty; the user is not in the `docker`
group. Over a 10 s sleep the wall and monotonic clocks agreed to within 0.01 ms (one probe; it says nothing about longer periods).

## Endpoint rules
The endpoint is `docker.endpoint` in `config/sandbox.toml`, never the shell or a docker context. `airos.sandbox.endpoint` accepts only `unix://` paths under
`/run/user/<uid>/`; the path must be (by `lstat`) a socket owned by the current uid with no permission bits for "other", and the directories from `/run/user/<uid>` down
must be real directories of that uid. Group bits are accepted only if the gid is the user's primary gid, or is in the user's `/etc/subgid` range, in nobody else's
range, and mapped to no host user or group. The sticky bit is recorded and ignored. `SubprocessDockerClient` applies the rules before every call.

### Why the socket's group is gid 100988
Observed: `/run/user/1000/docker.sock` is `uid=1000 gid=100988 mode=1660`.

| Evidence | Value |
|---|---|
| `/etc/subgid` | `drago:100000:65536` |
| `gid_map` of `dockerd` and of rootlesskit's child | `0 1000 1` and `1 100000 65536` |
| group `docker` in `/etc/group`, on the host and in `dockerd`'s own view | gid 989, no members |

Inside the namespace gid *n* >= 1 is host gid 100000 + (n - 1), so host gid 100988 is gid 989 inside: the `docker` group. No host user or group has 100988. That
`dockerd` picks the group by the name `docker` is an inference from the match (it runs without `--group`); its choice was not traced. The sticky bit's origin was not investigated.

## Finding: Docker Desktop on the same Windows host
At the first inspection `/mnt/wsl/docker-desktop/shared-sockets` held **33** root-owned unix sockets, although the rootless daemon was believed to be the only one.
**Five** were checked (`docker.proxy.sock` in both directories, `cri-dockerd-proxy.sock`, `docker-api-proxy-control.sock`, `backend.sock`) and were **not writable by uid 1000**.
**No connection was attempted; whether an engine answers there is unknown.** The human quit Docker Desktop, disabled its autostart and restarted WSL; afterwards the
directory was gone and `/mnt` held no sockets. It is still installed and could be started again, so:
- the gate and the docker client look for sockets there (listing and `stat` only) and refuse with "quit Docker Desktop, then run wsl --shutdown";
- `docker kill` is exempt, so a timed-out container can still be stopped; it is still bound to the endpoint rules;
- the check is made before each docker call. Desktop starting *during* a run is not detected until the next call.

## Residual risk: WSL interop socket (untested)
`/run/WSL/2_interop` exists (mode 0777, owned by root) although interop is disabled in `/etc/wsl.conf` and no binfmt entry is registered. Whether it still accepts requests to
start Windows programs was **not tested**, and nothing here uses it. The only control is that no run spec may mount anything from `/run/WSL`. Processes on the host side are not covered.

## Base image
`alpine:3.20@sha256:d9e853e87e55526f6b2917df91a2115c36dd7c696a35be12163d44e6e2a4b6bc`. Checked 2026-12-25: the index bytes Docker Hub serves for that digest hash to it, the tag
`3.20` resolved to it, and the local image has it (it reports 3.20.10). This shows the image is what Docker Hub serves; no signature was checked. The old test image was on the
unpinned `busybox:1.36`; it now uses this base too and has not been built.

## Switches and skips
| Run | Real tests | Skips |
|---|---|---|
| default | none selected | the 4 tests of `test_docker_real.py` and the 6 of `test_container_real.py` |
| `AIROS_REQUIRE_DOCKER=1` | `test_docker_real.py` | the 6 of `test_container_real.py` |

`test_container_real.py` (M4a) keeps its own opt-in `AIROS_TEST_DOCKER=1`: its tests bind-mount host directories into containers, which M4b does not allow, and need the locally built
`airos-local/test:dev`. They have **never been executed**. Their assertions are unchanged; per-run volumes have to replace the mounts first.
