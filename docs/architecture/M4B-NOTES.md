# M4b notes (branch `claude/m4b-rebuild`)

A rebuild of M4b Part 1, started 2026-12-25 on the human's instruction. The earlier work is lost (ADR-0014) and `M4B-DESIGN-RECORD.md` is used only as a list
of leads. ADR-0014 itself still reads "deferred"; it has not been amended. The live contract check, real tokens, real provider CLIs and the executor image are
**not** part of this work. Done so far: **slice 1** (Docker gate, endpoint policy) and **slice 2** (lease safety).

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
| Egress proxy, container check runner, hostile workloads, token delivery, OOM detection | **not verified**, not built | later slices |
| Lease >= 2 s and >= 10 heartbeat intervals; bad values refused at construction, on change and before each tick starts anything | verified | `test_lease_safety.py` |
| Heartbeat schedule and in-process run limit ignore wall-clock jumps | verified (fake clocks) | `test_lease_safety.py` |
| A lost lease is audited, its result discarded and the run recovered in the same tick; side-effectful: `blocked(crash_recovery_decision)`, never re-run | verified (fake wall clock, real threads) | `test_lease_safety.py` |
| No second attempt in the same process while the first adapter thread lives | verified, also for two `Worker` objects | `test_lease_safety.py` |
| No second attempt in **another** process while the first adapter thread lives | **not prevented** (below) | - |
| A 2 s lease survives 5 s of real work with 0.2 s heartbeats, and is lost without them | verified on the real clock, on a machine whose clock steps back about 0.5 s every 32 s (below); one of 20 gate runs was refused by the probe | `test_heartbeat_realclock.py` |
| Behaviour during a real **forward** jump, or a backward one other than the steps above, a suspend/resume of the machine, or a heavily loaded host | **not verified** | - |
| Detection of a wall-clock jump (divergence guard) | **not built**; the effects of a backward jump are tested, not prevented | `test_lease_safety.py` |
| Heartbeats while a real container is running | **not verified** | later slices |
| WSL interop socket `/run/WSL/2_interop` cannot be abused | **not verified** (residual risk, below) | - |
| Docker Desktop's engine is unreachable from this distribution | **not verified** (below) | - |

## Machine (read-only inspection, 2026-12-25)
WSL2 Ubuntu 24.04.5 `airos`; Docker client and server 29.10.2, rootless, context `rootless`; cgroup v2 with the systemd driver. `docker.socket`, `docker.service` and
`containerd.service` are masked and inactive; there is no `/var/run/docker.sock`; no `WSLInterop` binfmt entry; `/mnt/c` is empty; the user is not in the `docker`
group. Over a 10 s sleep the wall and monotonic clocks agreed to within 0.01 ms, but that was too short to show the problem: **the wall clock is not steady**, see "Finding: the wall clock steps back".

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

## Lease safety (slice 2)

### Which clock does what
| Clock | Used for | Why |
|---|---|---|
| monotonic (`time.monotonic`, `Worker` only) | when the next heartbeat is due; how long this process waits for an adapter | a wall-clock jump must not delay a heartbeat or stretch a run |
| wall (`repo.clock`, stored in the database) | lease expiry, run deadline, back-off, approval/review/blocked TTLs, audit timestamps | other processes and later restarts must be able to read them |

If the monotonic limit is reached while the stored deadline is not (the wall clock was set back), the worker ends the run as `timed_out` using the lease it still holds.
A wall-clock jump forward past the stored deadline but shorter than the lease still ends a run early as a timeout.

### Limits
`lease_ttl_ms` is an integer >= 2000 and >= 10 heartbeat intervals; the interval is finite and > 0. Defaults: 60 s and 5 s (before: 15 s, a ratio of 4). Violations raise
`ValueError` when `Limits` or `Worker` is created and when the interval is changed; `tick()` checks the pair again before it does anything, in case the limits were replaced.

### Lost lease is not a timeout
Before, a refused heartbeat was reported as an adapter timeout. As the deadline had not passed, that was refused and the refusal suppressed: the run stayed `running` until its
deadline and then became `timed_out`, also for side-effectful tasks (reproduced before the fix). Now:
1. The loss is recognised in a heartbeat, when the adapter returns (before anything is stored, and before the deadline is looked at), or when the result is written.
2. `recover_lost_run` writes `run.lease_lost` and applies the normal recovery rules in the same transaction. It does not look at the expiry again: after a jump forward and back
   the lease would look valid although nobody is working under it. If that call fails, the next tick repeats it before its deadline sweep.
3. Side-effectful: `blocked(crash_recovery_decision)`. Otherwise: re-queued with back-off, blocked on budget, or failed when retries are used up.
4. An adapter thread cannot be killed. While it lives, this process does not start the task again, also not after a timeout or a human `unblock`; `run.start_deferred` is audited once.

What remains:
- **An adapter that never returns keeps its task `queued` in this process without a time limit** (`queued` has no TTL). A human can cancel it, or restart the worker.
- The old thread may still cause side effects after the task was blocked or re-queued. Another process is not stopped from starting the second attempt; each run has its own directory.
- A tick checks expired deadlines of *other* workers' runs but not their expired leases. A side-effectful run of a dead worker therefore still ends as `timed_out` if another
  worker's tick meets it after its deadline and nobody called recovery (a worker start does) before.

### Wall clock set back by J (documented gap)
| What | Effect |
|---|---|
| Live worker | the lease is J too long until the next heartbeat (5 s), which sets it to now + TTL again |
| Dead worker | recovery by expiry comes J late; a restarted worker recovers it at once, because it goes by owner |
| Stored deadline | J late; a live worker is still stopped by its monotonic limit |
| Back-off, approval, review and blocked TTLs | J late (not tested) |

Nothing detects the jump: the **clock-divergence guard is not built**.

### Clock-health probe
`tests/clock_health.py` runs before the real-clock tests: 6 s of wall and monotonic readings every 20 ms. More than **100 ms** of step or total drift means unstable: the tests skip and
name the measured jumps, or fail with `AIROS_REQUIRE_STABLE_CLOCK=1`. The lease under test breaks only at a jump of about 1.8 s, so 100 ms cannot change the result; a healthy clock being
slewed by NTP moves about 3 ms in that time, so anything larger is a step, and the size of the next one is unknown. 6 s covers the reported pattern (a spike of 0.2 s about every 5 s). The probe
cannot foresee a jump during the test itself; a failing test prints what the clock did meanwhile, but still fails.

### Existing tests changed because of the new limits
Only the two in `test_heartbeat_realclock.py`. Their 600 ms lease is below the 2 s minimum, so: lease 2 s, work 5 s (was 1.5 s), heartbeat 0.2 s (was 0.1 s). The control used a 30 s
interval, which is now refused; it switches heartbeats off through `Worker._heartbeat` instead. All assertions are the same; some now print the clock report on failure.

### Finding: the wall clock steps back (2026-12-25)
In the slice 2 gate the real-clock test passed 19 of 20 runs. Run 1 was failed by the probe: one step of -529 ms at 5.54 s. No lease assertion failed.
A separate 60 s measurement showed steps of -525 ms and -513 ms, 32.5 s apart. At the same time `systemd-timesyncd` had a poll interval of 32 s and reported an offset of -519 ms,
and the journal shows "Clock change detected" about every 32 s. This fits a system clock that runs about 1.6 % fast and is stepped back at every poll; why it runs fast was **not established**.

Consequences:
- **The 6 s probe is shorter than the 32 s between steps, so it misses most of them.** A pass of the probe does not mean the clock is steady; steps also fell into runs that passed.
- A step of -0.5 s makes a lease longer, never shorter, so it cannot cause the lease loss tested here. The size of future steps is not known.
- Monotonic time would run fast as well, so waits and run limits would be about 1.6 % short on this machine. Nothing here corrects for that.

## Carried to slice 3 (not implemented)
- A failed `docker kill` after a timeout is suppressed silently (`ContainerCliRunner.run`) and may leave a container running: it must be verified and audited.
- The "daemon is rootless" check exists only in the test gate (`tests/docker_gate.py`), not in the production client.
