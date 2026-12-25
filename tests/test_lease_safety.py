"""Lease safety (M4b slice 2). FakeClock for the wall clock; no test here waits for real time beyond a few 10 ms joins."""
from __future__ import annotations

import threading
import time

import pytest

from airos.agents.adapters import MockAdapter, all_mock_adapters
from airos.agents.registry import AgentRegistry, AgentSpec
from airos.agents.runner import FreshDirRunner
from airos.agents.worker import AdapterTimeout, Worker
from airos.artifacts import ArtifactService, ArtifactStore
from airos.domain.limits import Limits
from airos.domain.schemas import (
    ApprovalRequirement,
    ApprovalType,
    ExpectedOutput,
    ResourceLimits,
    Role,
    SideEffectClass,
)
from airos.domain.states import BlockReason, Event, RunState, TaskState
from airos.errors import LeaseLost, NotAuthorized
from tests.conftest import AGENT_ACTORS, HUMAN, approve_fully, make_contract, to_running

TTL = Limits().lease_ttl_ms
WALL_S = 300
OUT = [ExpectedOutput(logical_name="o.txt", media_type="text/plain", artifact_class="work_product")]


class JumpingAdapter(MockAdapter):
    """On its first execution moves the wall clock by `jump_ms`, then keeps working until released. Later executions return at once."""

    def __init__(self, clock, jump_ms: int) -> None:
        super().__init__(Role.EXECUTOR)
        self.clock, self.jump_ms, self.release, self.started = clock, jump_ms, threading.Event(), 0
        self.threads: list[threading.Thread] = []

    def execute(self, request, workdir):
        self.started += 1
        self.threads.append(threading.current_thread())
        if self.started == 1:
            self.clock.advance(self.jump_ms)
            assert self.release.wait(30)
        return super().execute(request, workdir)

    def finish(self) -> None:
        self.release.set()
        self.threads[0].join(10)
        assert not self.threads[0].is_alive()


def make_worker(repo, tmp_path, adapter, **kw):
    adapters = all_mock_adapters()
    adapters[Role.EXECUTOR] = adapter
    reg = AgentRegistry([AgentSpec(role=r.value) for r in Role], adapters, {})
    return Worker(repo, reg, FreshDirRunner(tmp_path / "ws"), ArtifactService(repo, ArtifactStore(tmp_path / "c", tmp_path / "e")), "w1", **kw)


def approved(repo, side_effectful: bool):
    over: dict[str, object] = {}
    if side_effectful:
        over = dict(side_effect_class=SideEffectClass.EXTERNAL_WRITE, approval_requirements=[
            ApprovalRequirement(type=x, reason="x") for x in (ApprovalType.EXECUTE, ApprovalType.COST, ApprovalType.EXTERNAL_HANDOFF)])
    return approve_fully(repo, repo.create_task(make_contract(
        expected_output=OUT, resource_limits=ResourceLimits(max_usd_micro=1_000_000, max_retries=2, wall_clock_s=WALL_S), **over), HUMAN).task)


@pytest.fixture
def jumping(clock):
    a = JumpingAdapter(clock, TTL + 1)
    yield a
    a.release.set()


# ---- finding A
def test_the_default_lease_is_at_least_ten_heartbeats(repo, tmp_path):
    w = make_worker(repo, tmp_path, MockAdapter(Role.EXECUTOR))
    assert repo.limits.lease_ttl_ms >= 10 * 1000 * w.heartbeat_interval_s


# ---- finding B
def test_a_forward_jump_during_a_side_effectful_run_blocks_it_for_a_human_and_never_reruns_it(repo, clock, tmp_path, jumping):
    w = make_worker(repo, tmp_path, jumping)
    w.heartbeat_interval_s = 0.01                              # how often the real join wakes up; the lease itself is on the fake clock
    t = approved(repo, side_effectful=True)
    started = clock.now_ms()
    w.tick()

    def check():
        cur = repo.get_task(t.task_id)
        assert (cur.state, cur.blocked_reason) == (TaskState.BLOCKED, BlockReason.CRASH_RECOVERY_DECISION)
        assert [r.state for r in repo.list_runs(t.task_id)] == [RunState.ABANDONED]
        assert jumping.started == 1 and cur.timeout_retries == 0
        assert [e.error_class for e in cur.error_history] == ["crash_recovery"]

    check()                                                    # promptly: in the same tick, while the adapter thread is still alive
    assert jumping.threads[0].is_alive()
    for _ in range(3):
        clock.advance(1_000)
        w.tick()
        check()
    clock.advance(started + WALL_S * 1000 + 1_000 - clock.now_ms())      # past the ORIGINAL deadline
    w.tick()
    check()
    jumping.finish()                                            # the late result of the lost run changes nothing either
    w.tick()
    check()
    assert repo.verify_chain().ok


def _events(repo, kind: str):
    return [e for e in repo.iter_events() if e.event_type == kind]


def test_the_lease_loss_is_audited_as_itself_and_not_as_a_timeout(repo, clock, tmp_path, jumping):
    w = make_worker(repo, tmp_path, jumping, heartbeat_interval_s=0.01)
    t = approved(repo, side_effectful=True)
    w.tick()
    [ev] = _events(repo, "run.lease_lost")
    [run] = repo.list_runs(t.task_id)
    assert (ev.task_id, ev.run_id) == (t.task_id, run.run_id)
    assert ev.payload["worker_id"] == "w1" and ev.payload["run_state"] == "running" and ev.payload["result"] == "discarded"
    assert not [e for e in repo.iter_events() if "timeout" in e.event_type or "timed_out" in str(e.to_state)]


def test_a_forward_jump_during_a_plain_run_requeues_but_never_overlaps_the_live_thread(repo, clock, tmp_path, jumping):
    w = make_worker(repo, tmp_path, jumping, heartbeat_interval_s=0.01)
    other = make_worker(repo, tmp_path / "other", jumping)                                    # a second Worker in the SAME process
    t = approved(repo, side_effectful=False)
    started = clock.now_ms()
    w.tick()

    def waiting():
        cur = repo.get_task(t.task_id)
        assert cur.state is TaskState.QUEUED and cur.attempt_count == 1 and cur.timeout_retries == 0
        assert [r.state for r in repo.list_runs(t.task_id)] == [RunState.ABANDONED] and jumping.started == 1
        assert [e.error_class for e in cur.error_history] == ["crash_recovery"]
        return cur

    assert waiting().not_before_ms == clock.now_ms() + Limits().backoff_ms(1)                 # normal recovery rules, in the same tick
    clock.advance(Limits().backoff_ms(1))                                                     # from here on only the live thread holds it back
    for _ in range(3):
        clock.advance(1_000)
        w.tick()
        other.tick()
        waiting()
    clock.advance(started + WALL_S * 1000 + 1_000 - clock.now_ms())                           # past the ORIGINAL deadline
    w.tick()
    waiting()
    assert jumping.threads[0].is_alive()
    assert [e.payload["worker_id"] for e in _events(repo, "run.start_deferred")] == ["w1", "w1"]     # once per Worker object, not per tick
    jumping.finish()
    w.tick()                                                                                  # positive control: now the second attempt runs
    assert jumping.started == 2 and repo.get_task(t.task_id).state is TaskState.REVIEW
    assert [r.state for r in repo.list_runs(t.task_id)] == [RunState.ABANDONED, RunState.SUCCEEDED]
    assert repo.verify_chain().ok


@pytest.mark.parametrize("side_effectful", [True, False])
@pytest.mark.parametrize("jump_ms", [TTL, WALL_S * 1000 + 1])
def test_an_adapter_that_returns_after_the_lease_was_lost_has_its_result_discarded(repo, clock, tmp_path, jumping, side_effectful, jump_ms):
    """The loss is found when the adapter returns, not in a heartbeat. A jump past the deadline as well is still a lost lease, not a timeout."""
    jumping.jump_ms = jump_ms
    jumping.release.set()
    w = make_worker(repo, tmp_path, jumping)
    t = approved(repo, side_effectful)
    w.tick()
    cur = repo.get_task(t.task_id)
    assert cur.state is (TaskState.BLOCKED if side_effectful else TaskState.QUEUED)
    assert [e.error_class for e in cur.error_history] == ["crash_recovery"] and len(_events(repo, "run.lease_lost")) == 1
    assert repo.list_artifacts() == []


def test_a_jump_one_ms_short_of_the_ttl_is_survived(repo, clock, tmp_path, jumping):
    jumping.jump_ms = TTL - 1
    jumping.release.set()
    t = approved(repo, side_effectful=True)
    make_worker(repo, tmp_path, jumping).tick()
    assert repo.get_task(t.task_id).state is TaskState.REVIEW and _events(repo, "run.lease_lost") == []


def test_a_spike_forward_and_back_still_hands_the_run_to_recovery(repo, clock, tmp_path, jumping):
    """By the time recovery runs the lease looks valid again; the worker has given the run up all the same."""
    w = make_worker(repo, tmp_path, jumping, heartbeat_interval_s=0.01)
    t = approved(repo, side_effectful=True)
    real = w._heartbeat

    def heartbeat(run_id):
        ok = real(run_id)
        if not ok:
            clock.jump(-(TTL + 1))
        return ok

    w._heartbeat = heartbeat
    w.tick()
    assert repo.list_runs(t.task_id)[0].lease_expires_at_ms > clock.now_ms()                  # the premise
    assert repo.get_task(t.task_id).blocked_reason is BlockReason.CRASH_RECOVERY_DECISION


def test_if_recovery_itself_fails_the_next_tick_retries_it_before_the_deadline_sweep(repo, clock, tmp_path, jumping, monkeypatch):
    w = make_worker(repo, tmp_path, jumping, heartbeat_interval_s=0.01)
    t = approved(repo, side_effectful=True)
    with monkeypatch.context() as m:
        m.setattr(repo, "recover_lost_run", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("database is locked")))
        with pytest.raises(RuntimeError, match="locked"):
            w.tick()
    assert repo.get_task(t.task_id).state is TaskState.RUNNING
    clock.advance(WALL_S * 1000)
    w.tick()
    assert repo.get_task(t.task_id).blocked_reason is BlockReason.CRASH_RECOVERY_DECISION
    w.tick()
    assert len(_events(repo, "run.lease_lost")) == 1


def test_a_run_cancelled_meanwhile_stays_cancelled(repo, clock, tmp_path):
    class Cancelled(MockAdapter):
        def execute(self, request, workdir):
            cur = repo.get_task(request.task_id)
            repo.transition(cur.task_id, Event.CANCEL, HUMAN, cur.version)
            return super().execute(request, workdir)

    t = approved(repo, side_effectful=False)
    make_worker(repo, tmp_path, Cancelled(Role.EXECUTOR)).tick()
    assert repo.get_task(t.task_id).state is TaskState.CANCELLED
    [ev] = _events(repo, "run.lease_lost")
    assert ev.payload["run_state"] != "running" and repo.list_artifacts() == []


@pytest.mark.parametrize("exc", [LeaseLost("forged"), AdapterTimeout("forged")])
def test_an_adapter_cannot_forge_the_workers_own_signals(repo, tmp_path, exc):
    class Forger(MockAdapter):
        def execute(self, request, workdir):
            raise exc

    t = approved(repo, side_effectful=True)
    make_worker(repo, tmp_path, Forger(Role.EXECUTOR)).tick()
    cur = repo.get_task(t.task_id)
    assert cur.state is TaskState.FAILED and cur.error_history[-1].error_class == "adapter_error" and _events(repo, "run.lease_lost") == []


def test_only_the_system_may_hand_over_a_lost_run(repo):
    t = repo.create_task(make_contract(), HUMAN).task
    t, rid = to_running(repo, t)
    for a in (*AGENT_ACTORS, HUMAN):
        with pytest.raises(NotAuthorized):
            repo.recover_lost_run(rid, "w1", "x", actor=a)
    assert repo.recover_lost_run(rid, "someone-else", "x") is None                            # not the owner: nothing is recovered
    assert repo.list_runs(t.task_id)[0].state is RunState.RUNNING
    assert repo.recover_lost_run(rid, "w1", "x").action == "requeued"


def test_a_retry_after_a_timeout_also_waits_for_the_hung_thread(repo, clock, tmp_path, jumping):
    jumping.jump_ms = 0
    w = make_worker(repo, tmp_path, jumping)
    w._join = lambda th, timeout_s, run_id: clock.advance(timeout_s * 1000)
    t = approved(repo, side_effectful=False)
    w.tick()
    assert repo.get_task(t.task_id).timeout_retries == 1
    del w._join
    clock.advance(Limits().backoff_ms(1))
    w.tick()
    assert jumping.started == 1 and repo.get_task(t.task_id).state is TaskState.QUEUED
    jumping.finish()
    w.tick()
    assert jumping.started == 2 and repo.get_task(t.task_id).state is TaskState.REVIEW


# ---- requirement 1: the limits
@pytest.mark.parametrize("ttl", [1_999, 0, -1, 2_000.0, True, "60000"])
def test_a_lease_below_two_seconds_or_not_an_integer_is_refused(ttl):
    assert Limits(lease_ttl_ms=2_000).lease_ttl_ms == 2_000                                    # the boundary itself is fine
    with pytest.raises(ValueError, match="lease_ttl_ms must be an integer of at least 2000"):
        Limits(lease_ttl_ms=ttl)


@pytest.mark.parametrize(("ttl", "ok", "too_slow"), [(2_000, 0.2, 0.2001), (60_000, 6.0, 6.0001), (60_000, 6, 7), (11_000, 1.1, 1.1000001), (2_001, 0.2001, 0.20011)])
def test_the_interval_boundary_is_exactly_a_tenth_of_the_lease(open_repo, tmp_path, ttl, ok, too_slow):
    repo, adapter = open_repo(limits=Limits(lease_ttl_ms=ttl)), MockAdapter(Role.EXECUTOR)
    assert make_worker(repo, tmp_path, adapter, heartbeat_interval_s=ok).heartbeat_interval_s == ok
    with pytest.raises(ValueError, match="at least 10 intervals"):
        make_worker(repo, tmp_path, adapter, heartbeat_interval_s=too_slow)


BAD_INTERVALS = [0, 0.0, -1, -0.1, float("nan"), float("inf"), float("-inf"), True, "5", None]


@pytest.mark.parametrize("bad", BAD_INTERVALS)
def test_a_non_finite_or_non_positive_interval_is_refused_at_construction_and_afterwards(repo, tmp_path, bad):
    adapter = MockAdapter(Role.EXECUTOR)
    with pytest.raises(ValueError, match="finite number of seconds above 0"):
        make_worker(repo, tmp_path, adapter, heartbeat_interval_s=bad)
    w = make_worker(repo, tmp_path, adapter)
    with pytest.raises(ValueError, match="finite number of seconds above 0"):
        w.heartbeat_interval_s = bad
    assert w.heartbeat_interval_s == 5.0                                                       # unchanged


def test_a_combination_made_invalid_after_construction_is_refused_before_any_run_starts(repo, tmp_path):
    w = make_worker(repo, tmp_path, MockAdapter(Role.EXECUTOR))
    t = approved(repo, side_effectful=False)
    with pytest.raises(ValueError, match="at least 10 intervals"):
        w.heartbeat_interval_s = 6.5
    repo.limits = Limits(lease_ttl_ms=49_999)                                                  # 5 s needs 50 s
    with pytest.raises(ValueError, match="at least 10 intervals"):
        w.tick()
    assert repo.list_runs(t.task_id) == [] and repo.get_task(t.task_id).state is TaskState.APPROVED
    repo.limits = Limits(lease_ttl_ms=50_000)
    w.tick()
    assert repo.get_task(t.task_id).state is TaskState.REVIEW


# ---- requirement 2: monotonic scheduling, wall-clock persistence
class FakeThread:
    """Stands in for the adapter thread: joining it just moves the fake monotonic clock."""

    def __init__(self, ends_at: float) -> None:
        self.now, self.ends_at = 1_000.0, 1_000.0 + ends_at

    def is_alive(self) -> bool:
        return self.now < self.ends_at

    def join(self, timeout: float) -> None:
        assert timeout >= 0
        self.now = min(self.now + timeout, self.ends_at)


@pytest.mark.parametrize("wall_step", [0, 3_600_000, -3_600_000])
def test_heartbeats_and_the_run_limit_follow_the_monotonic_clock_whatever_the_wall_clock_does(repo, clock, tmp_path, wall_step):
    w, beats = make_worker(repo, tmp_path, MockAdapter(Role.EXECUTOR)), []

    def run(ends_at: float, limit: float) -> tuple[list[float], float]:
        th = FakeThread(ends_at)
        beats.clear()
        w._monotonic = lambda: th.now
        w._heartbeat = lambda run_id: (beats.append(th.now - 1_000), clock.jump(wall_step))[0] is None
        w._join(th, limit, "r")
        return list(beats), th.now - 1_000

    assert run(ends_at=17, limit=300) == ([5, 10, 15], 17)                                     # ends with the adapter
    assert run(ends_at=1e9, limit=22) == ([5, 10, 15, 20], 22)                                 # ends at the limit


def test_a_slow_heartbeat_does_not_shift_later_ones_by_a_whole_interval(repo, tmp_path):
    w, th, beats = make_worker(repo, tmp_path, MockAdapter(Role.EXECUTOR)), FakeThread(1e9), []

    def slow(run_id):
        beats.append(th.now - 1_000)
        th.now += 2                                                                            # e.g. waiting for the database
        return True

    w._monotonic, w._heartbeat = (lambda: th.now), slow
    w._join(th, 21, "r")
    assert beats == [5, 10, 15, 20]


def test_a_wall_clock_set_back_cannot_stretch_the_run_past_the_monotonic_limit(repo, clock, tmp_path, jumping):
    """The persisted deadline is an hour away again, but this process has waited its full limit: the run ends as a timeout, not stuck in running."""
    mono = [0.0]
    jumping.jump_ms = 0
    w = make_worker(repo, tmp_path, jumping, heartbeat_interval_s=0.01)
    w._monotonic = lambda: mono[0]
    t = approved(repo, side_effectful=False)
    real = w._heartbeat

    def heartbeat(run_id):
        ok = real(run_id)
        if jumping.started:
            clock.jump(-3_600_000)
            mono[0] += WALL_S
        return ok

    w._heartbeat = heartbeat
    tick = threading.Thread(target=w.tick)
    tick.start()
    for _ in range(5_000):                                                                     # monotonic time creeps on, far below the limit,
        if not tick.is_alive():                                                                # until the first heartbeat is due
            break
        mono[0] += 0.001
        time.sleep(0.001)
    assert not tick.is_alive()
    cur = repo.get_task(t.task_id)
    assert repo.list_runs(t.task_id)[0].state is RunState.TIMED_OUT and cur.timeout_retries == 1
    assert "monotonic" in cur.error_history[-1].detail and _events(repo, "run.lease_lost") == []


# ---- requirement 5: the wall clock is set back
HOUR = 3_600_000


def test_after_a_backward_jump_the_next_heartbeat_puts_the_lease_back_to_one_ttl(repo, clock):
    t, rid = to_running(repo, repo.create_task(make_contract(), HUMAN).task)
    clock.jump(-HOUR)
    lease = repo.list_runs(t.task_id)[0].lease_expires_at_ms
    assert lease - clock.now_ms() == HOUR + TTL                                                # over-long until the owner renews it
    assert repo.heartbeat(rid, "w1")
    assert repo.list_runs(t.task_id)[0].lease_expires_at_ms - clock.now_ms() == TTL
    assert repo.complete_run(rid, "w1", RunState.SUCCEEDED, verifier_passed=True).state is TaskState.REVIEW
    assert repo.verify_chain().ok


def test_after_a_backward_jump_a_dead_workers_lease_is_recovered_late_by_the_size_of_the_jump(repo, clock):
    """The documented gap: nothing detects the jump, so recovery by expiry waits for the old wall time (a restart does not wait)."""
    t, rid = to_running(repo, repo.create_task(make_contract(), HUMAN).task)
    clock.jump(-HOUR)
    clock.advance(TTL)
    assert repo.recover_leases().actions == []                                                 # should have expired by now
    clock.advance(HOUR - 1)
    assert repo.recover_leases().actions == []
    clock.advance(1)
    assert [a.run_id for a in repo.recover_leases().actions] == [rid]


def test_after_a_backward_jump_the_persisted_deadline_is_late_too(repo, clock):
    _, rid = to_running(repo, repo.create_task(make_contract(resource_limits=ResourceLimits(
        max_usd_micro=1_000_000, max_retries=2, wall_clock_s=WALL_S)), HUMAN).task)
    clock.jump(-HOUR)
    clock.advance(WALL_S * 1000)
    assert repo.time_out_expired_runs() == []
    clock.advance(HOUR)
    assert repo.time_out_expired_runs() == [rid]
