import datetime as dt
import json
import math
from zoneinfo import ZoneInfo

import pytest

from conftest import FakeEc2
from spotxpand import autoscale as au
from spotxpand import ledger

TZ = ZoneInfo("America/New_York")
REPO = "example-org/example-app"
# a lab: one always-on build box, and a workstation that takes PR jobs 06:00-17:45 and goes offline at 20:45
CLASSES = {"spot": {"match": ["spot-*"]}, "build-box": {"match": ["build-box*"]},
           "workstation": {"match": ["workstation*"], "hours": ["06:00", "17:45"], "offline_after": "20:45"}}
LAB = {"repo": REPO, "tz": "America/New_York", "night_start": "17:45", "classes": CLASSES}


def local(y, mo, d, h, mi=0):
    return dt.datetime(y, mo, d, h, mi, tzinfo=TZ)


def iso(t):
    return t.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class FakeGH:
    """gh api for the paths autoscale reads. history: {runner_name: [minutes, ...]}."""

    def __init__(self, now, queued=0, running=(), runners=(), history=None, fork_queued=0, other_label=0):
        self.now = now
        self.runs = {"queued": [], "in_progress": [], "completed": []}
        self.jobs = {}
        rid = 100
        for k in range(queued + fork_queued + other_label):
            rid += 1
            fork = k >= queued and k < queued + fork_queued
            label = "build-box" if k >= queued + fork_queued else "pr"
            self.runs["queued"].append({"id": rid, "head_repository": {"full_name": "someone/fork" if fork else REPO}})
            self.jobs[rid] = [{"id": rid * 10, "status": "queued", "labels": ["self-hosted", label],
                               "created_at": iso(now - dt.timedelta(minutes=60 - k)), "runner_name": None}]
        for name, started in running:
            rid += 1
            self.runs["in_progress"].append({"id": rid, "head_repository": {"full_name": REPO}})
            self.jobs[rid] = [{"id": rid * 10, "status": "in_progress", "labels": ["self-hosted", "pr"],
                               "created_at": iso(started), "started_at": iso(started), "runner_name": name}]
        for name, mins in (history or {}).items():
            for m in mins:
                rid += 1
                self.runs["completed"].append({"id": rid, "head_repository": {"full_name": REPO}})
                end = now - dt.timedelta(hours=1)
                self.jobs[rid] = [{"id": rid * 10, "status": "completed", "conclusion": "success",
                                   "started_at": iso(end - dt.timedelta(minutes=m)), "completed_at": iso(end),
                                   "runner_name": name, "labels": ["self-hosted", "pr"]}]
        self.runners = [{"name": n, "status": st, "busy": b, "labels": [{"name": l} for l in labels]}
                        for n, st, b, labels in runners]
        self.calls = []

    def __call__(self, path):
        self.calls.append(path)
        base = path.split("?")[0]
        if base.endswith("/actions/runners"):
            return {"runners": self.runners}
        if base.endswith("/jobs"):
            return {"jobs": self.jobs[int(base.split("/")[-2])]}
        status = path.split("status=")[1].split("&")[0]
        return {"workflow_runs": self.runs[status]}


BUILD_BOX = ("build-box", "online", False, ["self-hosted", "build-box", "pr"])
WORKSTATION = ("workstation-1", "offline", False, ["self-hosted", "wsl-1080ti"])


def cfg(**kw):
    """Roomy caps (3 alive, $12) so the prediction tests can launch more than one; lab() keeps the defaults."""
    return {**au.DEFAULTS, **LAB, "enabled": True, "max_alive": 3, "night_usd": 12.0, "day_usd": 12.0, **kw}


def lab(**kw):
    return {**au.DEFAULTS, **LAB, "enabled": True, **kw}


def ec2_ci(instances=()):
    e = FakeEc2(prices={"us-west-2d": 0.61}, instances=list(instances))
    return e


def ci_inst(iid, launched, state="running"):
    return {"InstanceId": iid, "InstanceType": "c7a.8xlarge", "State": {"Name": state},
            "Tags": [{"Key": "project", "Value": "spotxpand-ci"}], "LaunchTime": launched,
            "Placement": {"AvailabilityZone": "us-west-2d"}}


def run_tick(tmp_path, c, gh, ec2, now, launched=None, dry_run=False, reconcile=None):
    calls, caps = [], []

    def launch(n, max_usd, max_hours):
        calls.append(n)
        caps.append((max_usd, max_hours))
        ids = []
        for i in range(n):
            iid = f"i-auto{len(ec2.instances)}{i}"
            ec2.instances[iid] = ci_inst(iid, now.astimezone(dt.timezone.utc), state="pending")
            ledger.record(tmp_path / "ledger.jsonl", event="launch", kind="ci-runner", instance=iid,
                          type="c7a.8xlarge", region="us-west-2", max_hours=3.25, spot_usd_per_hour=0.61,
                          max_usd=max_usd)
            ids.append(iid)
        return ids

    st = au.tick(c, ec2=ec2, get=gh, launch=launch, now=now, dry_run=dry_run, ledger_path=tmp_path / "ledger.jsonl",
                 log_path=tmp_path / "autoscale.log", state_path=tmp_path / "state.json", reconcile=reconcile)
    if launched is not None:
        launched.extend(calls)
    st["_caps"] = caps
    return st


# ---------------------------------------------------------------- time


@pytest.mark.parametrize("now,want", [
    (local(2026, 12, 18, 7, 30), local(2026, 12, 18, 8)),
    (local(2026, 12, 18, 8, 0), local(2026, 12, 19, 8)),
    (local(2026, 12, 17, 23, 0), local(2026, 12, 18, 8)),
    (local(2026, 12, 18, 0, 5), local(2026, 12, 18, 8)),
])
def test_next_deadline_wraps_at_0800(now, want):
    assert au.next_deadline(now, "08:00") == want


def test_spend_window_night_and_day():
    c = cfg()
    assert au.spend_window(local(2026, 12, 17, 23, 0), c) == (local(2026, 12, 17, 17, 45), "night")
    assert au.spend_window(local(2026, 12, 18, 3, 0), c) == (local(2026, 12, 17, 17, 45), "night")
    assert au.spend_window(local(2026, 12, 18, 9, 0), c) == (local(2026, 12, 18, 8, 0), "day")


# ---------------------------------------------------------------- prediction


def test_scheduled_class_only_inside_its_hours_and_before_offline():
    w = au.class_spec(cfg(), "workstation")
    hour = dt.timedelta(minutes=60)
    assert au.window_start(local(2026, 12, 17, 17, 0), hour, w) == local(2026, 12, 17, 17, 0)
    assert au.window_start(local(2026, 12, 17, 17, 50), hour, w) == local(2026, 12, 18, 6, 0)   # past 17:45
    assert au.window_start(local(2026, 12, 17, 17, 0), 4 * hour, w) == local(2026, 12, 18, 6, 0)  # ends past 20:45
    assert au.window_start(local(2026, 12, 17, 23, 0), hour, w) == local(2026, 12, 18, 6, 0)
    no_off = {"hours": ["06:00", "17:45"]}
    assert au.window_start(local(2026, 12, 17, 17, 0), 4 * hour, no_off) == local(2026, 12, 17, 17, 0)


def test_simulate_fifo_on_the_build_box():
    c = cfg()
    now = local(2026, 12, 17, 23, 0)
    med = au.medians({"build-box": [60]}, 45)
    f, plan = au.simulate([now] * 3, [au.Slot("build-box", now, name="build-box")], med, c)
    assert f == local(2026, 12, 18, 2, 0) and len(plan) == 3


def test_simulate_workstation_help_only_from_0600():
    c = cfg()
    now = local(2026, 12, 17, 23, 0)
    med = au.medians({"build-box": [120], "workstation": [60]}, 45)
    slots = [au.Slot("build-box", now, name="build-box"), au.Slot("workstation", now, name="workstation")]
    f, plan = au.simulate([now] * 6, slots, med, c)
    # build-box 23-01, 01-03, 03-05, 05-07, then the workstation 06-07, 07-08: the last ends 08:00
    assert f == local(2026, 12, 18, 8, 0)
    assert [p[0] for p in plan].count("workstation") == 2


def test_no_capacity_at_all_is_never():
    f, _ = au.simulate([local(2026, 12, 17, 23)], [], au.medians({}, 45), cfg())
    assert f is None


def test_busy_workstation_past_offline_requeues_its_job():
    c = cfg()
    now = local(2026, 12, 17, 20, 0)
    started = local(2026, 12, 17, 19, 30)
    desk = ("workstation-1", "online", True, ["self-hosted", "pr"])
    gh = FakeGH(now, queued=0, running=[("workstation-1", started)], runners=[desk],
                history={"workstation-1": [120]})
    q, r = au.read_queue(gh, REPO, "pr")
    p = au.build(au.Picture(now, q, r, au.read_runners(gh, REPO, c["classes"]),
                            au.medians({"workstation": [120]}, 45), []), c)
    assert p.jobs == [local(2026, 12, 17, 20, 45)]          # it dies at 20:45 and goes back in the queue


def test_read_queue_skips_forks_and_other_labels():
    now = local(2026, 12, 17, 23)
    gh = FakeGH(now, queued=2, fork_queued=1, other_label=3)
    q, r = au.read_queue(gh, REPO, "pr")
    assert len(q) == 2 and r == []
    assert q[0].created < q[1].created


def test_medians_per_class_with_spot_falling_back_to_all():
    med = au.medians({"build-box": [10, 30, 50], "workstation": [100]}, 45)
    assert med["build-box"] == 30 and med["workstation"] == 100 and med["spot"] == 40
    assert au.medians({}, 45)["spot"] == 45


# ---------------------------------------------------------------- decisions


def late_gh(now, queued=6, extra_runners=()):
    return FakeGH(now, queued=queued, runners=[BUILD_BOX, *extra_runners], history={"build-box": [120] * 10})


def test_launches_the_fewest_runners_that_make_0800(tmp_path):
    now = local(2026, 12, 17, 23, 0)
    launched = []
    st = run_tick(tmp_path, cfg(), late_gh(now), ec2_ci(), now, launched)
    # 6 x 2 h on build-box alone ends 11:00; with 2 spot runners 4 stay on build-box: 23-07
    assert launched == [2] and len(st["launched"]) == 2
    assert "launched" in st["line"] and "queued=6" in st["line"]


def test_on_time_queue_launches_nothing(tmp_path):
    now = local(2026, 12, 17, 23, 0)
    launched = []
    st = run_tick(tmp_path, cfg(), late_gh(now, queued=3), ec2_ci(), now, launched)
    assert launched == [] and st["reason"] == "on time"


def test_empty_queue(tmp_path):
    now = local(2026, 12, 17, 23, 0)
    st = run_tick(tmp_path, cfg(), late_gh(now, queued=0), ec2_ci(), now, [])
    assert st["reason"] == "no queued PR jobs" and st["launched"] == []


def test_cap_alive(tmp_path):
    now = local(2026, 12, 17, 23, 0)
    utc = now.astimezone(dt.timezone.utc)
    busy = [(f"spot-i-b{k}", "online", True, ["self-hosted", "pr", "spot"]) for k in range(3)]
    gh = late_gh(now, queued=9, extra_runners=busy)
    ec2 = ec2_ci([ci_inst(f"i-b{k}", utc - dt.timedelta(minutes=30)) for k in range(3)])
    launched = []
    st = run_tick(tmp_path, cfg(), gh, ec2, now, launched)
    assert launched == [] and "3 spot runners alive" in st["reason"]


def test_cap_dollars_counts_running_estimates(tmp_path):
    now = local(2026, 12, 17, 23, 0)
    led = tmp_path / "ledger.jsonl"
    # launched at 19:00 tonight, still running, $3/h: 4 h x $3 = $12 = the cap
    row = ledger.record(led, event="launch", kind="ci-runner", instance="i-old", type="c7a.8xlarge",
                        region="us-west-2", max_hours=3.25, spot_usd_per_hour=3.0)
    rows = [json.loads(l) for l in led.read_text().splitlines()]
    rows[0]["ts"] = iso(local(2026, 12, 17, 19, 0))
    led.write_text("".join(json.dumps(r) + "\n" for r in rows))
    assert au.spent(ledger.read(led), local(2026, 12, 17, 17, 45), now) == pytest.approx(12.0)
    launched = []
    st = run_tick(tmp_path, cfg(), late_gh(now), ec2_ci(), now, launched)
    assert launched == [] and "left tonight" in st["reason"] and "$12.00/12 night" in st["line"]


def test_last_nights_spend_does_not_count_tonight(tmp_path):
    led = tmp_path / "ledger.jsonl"
    ledger.record(led, event="launch", kind="ci-runner", instance="i-y", spot_usd_per_hour=0.6)
    ledger.record(led, event="end", kind="ci-runner", instance="i-y", est_usd=11.0)
    rows = ledger.read(led)
    rows[0]["ts"] = iso(local(2026, 12, 16, 22, 0))
    assert au.spent(rows, local(2026, 12, 17, 17, 45), local(2026, 12, 17, 23)) == 0
    assert au.spent(rows, local(2026, 12, 16, 17, 45), local(2026, 12, 17, 2)) == 11.0


def test_never_more_runners_than_queued_jobs(tmp_path):
    now = local(2026, 12, 17, 23, 0)
    gh = FakeGH(now, queued=1, runners=[("build-box", "offline", False, ["self-hosted", "pr"])],
                history={"build-box": [60]})
    launched = []
    st = run_tick(tmp_path, cfg(), gh, ec2_ci(), now, launched)
    assert launched == [1]                                  # build-box offline: nothing else would take it
    st = run_tick(tmp_path, cfg(), gh, ec2_ci([ci_inst("i-x", now.astimezone(dt.timezone.utc))]), now, launched)
    assert launched == [1] and st["launched"] == []         # the booting one already covers the only job


def test_still_late_launches_up_to_the_cap(tmp_path):
    now = local(2026, 12, 18, 6, 0)
    launched = []
    st = run_tick(tmp_path, cfg(), late_gh(now, queued=10), ec2_ci(), now, launched)
    assert launched == [3] and "still late" in st["reason"]


# ---------------------------------------------------------------- kill switch, dry run


def test_kill_switch_launches_and_terminates_nothing(tmp_path):
    now = local(2026, 12, 17, 23, 0)
    launched = []
    st = run_tick(tmp_path, cfg(enabled=False), late_gh(now), ec2_ci(), now, launched)
    assert launched == [] and "would launch 2 at $4.00/3.25 h each (disabled)" in st["line"]


def test_dry_run_launches_nothing(tmp_path):
    now = local(2026, 12, 17, 23, 0)
    launched = []
    st = run_tick(tmp_path, cfg(), late_gh(now), ec2_ci(), now, launched, dry_run=True)
    assert launched == [] and "would launch 2 at $4.00/3.25 h each (dry run)" in st["line"]


def test_config_written_disabled(tmp_path):
    c = au.load_config(tmp_path / "autoscale.json")
    assert c["enabled"] is False and json.loads((tmp_path / "autoscale.json").read_text())["enabled"] is False
    (tmp_path / "autoscale.json").write_text(json.dumps({"enabled": "yes"}))
    assert au.load_config(tmp_path / "autoscale.json")["enabled"] is False   # only a literal true


# ---------------------------------------------------------------- idempotence


def test_two_ticks_do_not_double_launch_while_booting(tmp_path):
    now = local(2026, 12, 17, 23, 0)
    ec2 = ec2_ci()
    launched = []
    run_tick(tmp_path, cfg(), late_gh(now), ec2, now, launched)
    assert launched == [2]
    # ten minutes on: both still booting (not yet registered), the queue the same
    later = now + dt.timedelta(minutes=10)
    st = run_tick(tmp_path, cfg(), late_gh(later), ec2, later, launched)
    assert launched == [2] and st["launched"] == [] and len(st["spot_alive"]) == 2


def test_bake_builders_are_not_runners(tmp_path):
    led = tmp_path / "ledger.jsonl"
    now = dt.datetime.now(dt.timezone.utc)
    ec2 = ec2_ci([ci_inst("i-bake", now), ci_inst("i-run", now)])
    ledger.record(led, event="launch", kind="bake", instance="i-bake")
    ledger.record(led, event="launch", kind="ci-runner", instance="i-run")
    assert [i["InstanceId"] for i in au.live_runner_instances(ec2, ledger.read(led))] == ["i-run"]


# ---------------------------------------------------------------- backstop, lock


def test_idle_backstop_after_20_min(tmp_path):
    c = cfg()
    t0 = local(2026, 12, 17, 23, 0)
    utc = t0.astimezone(dt.timezone.utc)
    ec2 = ec2_ci([ci_inst("i-idle", utc - dt.timedelta(minutes=30))])
    idle = [au.Runner("spot-i-idle", "spot", True, False, ["pr", "spot"])]
    state, removed = {}, []
    gh_runner = lambda argv, **kw: removed.append(argv) or type("R", (), {"returncode": 0, "stdout": b"", "stderr": b""})()
    insts = list(ec2.instances.values())
    assert au.backstop(ec2, insts, idle, state, t0, c, True, gh_runner) == []
    assert au.backstop(ec2, insts, idle, state, t0 + dt.timedelta(minutes=10), c, True, gh_runner) == []
    assert au.backstop(ec2, insts, idle, state, t0 + dt.timedelta(minutes=20), c, False, gh_runner) == []  # disabled
    assert au.backstop(ec2, insts, idle, state, t0 + dt.timedelta(minutes=20), c, True, gh_runner) == ["i-idle"]
    assert ec2.instances["i-idle"]["State"]["Name"] == "shutting-down"


def test_busy_runner_is_never_idle(tmp_path):
    c = cfg()
    t0 = local(2026, 12, 17, 23, 0)
    ec2 = ec2_ci([ci_inst("i-busy", t0.astimezone(dt.timezone.utc) - dt.timedelta(hours=2))])
    busy = [au.Runner("spot-i-busy", "spot", True, True, ["pr", "spot"])]
    state = {"idle_since": {"i-busy": (t0 - dt.timedelta(hours=1)).isoformat()}}
    assert au.backstop(ec2, list(ec2.instances.values()), busy, state, t0, c, True) == []
    assert state["idle_since"] == {}


def test_lock_lets_one_tick_run(tmp_path):
    with au.single(tmp_path / "l") as a:
        with au.single(tmp_path / "l") as b:
            assert a is True and b is False


def test_gh_error_logs_one_line_and_launches_nothing(tmp_path):
    now = local(2026, 12, 17, 23, 0)

    def broken(path):
        raise RuntimeError("gh api: HTTP 502")
    launched = []
    st = run_tick(tmp_path, cfg(), broken, ec2_ci(), now, launched)
    assert launched == [] and "error" in st and (tmp_path / "autoscale.log").read_text().count("\n") == 1


# ---------------------------------------------------------------- the default caps: 1 alive, $4 a night


def _ledger_launch(led, at, usd_per_h, est_usd, iid="i-old", end_usd=None, max_usd=None):
    extra = {"max_usd": max_usd} if max_usd is not None else {}
    ledger.record(led, event="launch", kind="ci-runner", instance=iid, type="c7a.8xlarge", region="us-west-2",
                  max_hours=3.25, spot_usd_per_hour=usd_per_h, est_usd=est_usd, **extra)
    if end_usd is not None:
        ledger.record(led, event="end", kind="ci-runner", instance=iid, est_usd=end_usd)
    rows = [json.loads(l) for l in led.read_text().splitlines()]
    for r in rows:
        if r["instance"] == iid:
            r["ts"] = iso(at)
    led.write_text("".join(json.dumps(r) + "\n" for r in rows))


def test_defaults():
    assert au.DEFAULTS["max_alive"] == 1 and au.DEFAULTS["night_usd"] == 4.0 and au.DEFAULTS["enabled"] is False


def test_one_alive_at_most(tmp_path):
    now = local(2026, 12, 17, 23, 0)
    launched = []
    st = run_tick(tmp_path, lab(), late_gh(now), ec2_ci(), now, launched)
    assert launched == [1]
    later = now + dt.timedelta(minutes=10)
    st = run_tick(tmp_path, lab(), late_gh(later), ec2_ci([ci_inst("i-a", now.astimezone(dt.timezone.utc))]),
                  later, launched)
    assert launched == [1] and "1 spot runners alive" in st["reason"]


def test_a_runner_gets_no_more_than_the_night_has_left(tmp_path):
    now = local(2026, 12, 17, 23, 0)
    # $2.50 spent earlier tonight by a runner that has ended: $1.50 left
    _ledger_launch(tmp_path / "ledger.jsonl", local(2026, 12, 17, 19, 0), 0.61, 1.98, end_usd=2.50)
    gh = FakeGH(now, queued=6, runners=[BUILD_BOX], history={"build-box": [120] * 10, "spot-i-x": [60] * 3})
    launched = []
    st = run_tick(tmp_path, lab(), gh, ec2_ci(), now, launched)
    assert launched == [1]
    usd, hours = st["_caps"][0]
    assert usd == 1.5 and 0.61 * 1.02 * hours <= 1.5 and hours > 1.0 + 3 / 60
    assert "at $1.50/" in st["line"] and "$2.50/4 night" in st["line"]


def test_a_running_runners_cap_is_held(tmp_path):
    now = local(2026, 12, 17, 23, 0)
    # launched 22:00 with a $3 cap (estimate $1.98), $0.61 spent: up to $2.39 more may go, whatever the estimate
    _ledger_launch(tmp_path / "ledger.jsonl", local(2026, 12, 17, 22, 0), 0.61, 1.98, max_usd=3.0)
    led = au.ledger.read(tmp_path / "ledger.jsonl")
    assert au.committed(led, local(2026, 12, 17, 17, 45), now, 4.0) == pytest.approx(2.39)
    assert au.spent(led, local(2026, 12, 17, 17, 45), now) == pytest.approx(0.61)


def test_a_launch_row_without_max_usd_is_held_at_the_config_cap(tmp_path):
    now = local(2026, 12, 17, 23, 0)
    _ledger_launch(tmp_path / "ledger.jsonl", local(2026, 12, 17, 22, 0), 0.61, 1.98)     # a pre-fix row
    led = au.ledger.read(tmp_path / "ledger.jsonl")
    assert au.committed(led, local(2026, 12, 17, 17, 45), now, 4.0) == pytest.approx(4.0 - 0.61)


def test_a_third_box_gets_only_what_is_left_of_the_night(tmp_path):
    """Two alive, $8 a night, $4 each. A ended at $0.31; B (cap $4) is busy. Held at its estimate, B left
    room for a $4 C, and a price rise to MaxPrice could spend 0.31 + 4 + 4 = $8.31. Held at its cap, C gets only
    what is left, so even then the night stays within $8."""
    c = lab(max_alive=2, night_usd=8.0, runner_max_usd=4.0)
    led = tmp_path / "ledger.jsonl"
    _ledger_launch(led, local(2026, 12, 17, 23, 0), 0.61, 1.98, iid="i-A", end_usd=0.31, max_usd=4.0)
    _ledger_launch(led, local(2026, 12, 17, 23, 10), 0.61, 1.98, iid="i-B", max_usd=4.0)
    now = local(2026, 12, 17, 23, 30)
    b_so_far = 20 / 60 * 0.61
    busy_b = ("spot-i-B", "online", True, ["self-hosted", "pr", "spot"])
    ec2 = ec2_ci([ci_inst("i-B", local(2026, 12, 17, 23, 10).astimezone(dt.timezone.utc))])
    launched = []
    st = run_tick(tmp_path, c, late_gh(now, extra_runners=[busy_b]), ec2, now, launched)
    left = 8.0 - (0.31 + b_so_far) - (4.0 - b_so_far)                 # = 3.69
    assert launched == [1] and st["usd_left"] == pytest.approx(left, abs=0.005)
    usd, hours = st["_caps"][0]
    assert usd == pytest.approx(math.floor(left * 100) / 100) and usd < 4.0
    assert 0.31 + 4.0 + usd <= 8.0                                    # every box at its MaxPrice ceiling
    assert 0.61 * 1.02 * hours <= usd


def test_two_launched_together_then_nothing_while_both_run(tmp_path):
    c = lab(max_alive=2, night_usd=8.0, runner_max_usd=4.0)
    now = local(2026, 12, 17, 23, 0)
    ec2 = ec2_ci()
    launched = []
    st = run_tick(tmp_path, c, late_gh(now, queued=9), ec2, now, launched)
    assert launched == [2] and [u for u, _ in st["_caps"]] == [4.0]          # one call: 2 runners at $4 each
    for r in au.ledger.read(tmp_path / "ledger.jsonl"):
        assert r["max_usd"] == 4.0
    later = now + dt.timedelta(minutes=10)
    st = run_tick(tmp_path, c, late_gh(later, queued=9), ec2, later, launched)
    assert launched == [2] and st["usd_spent"] + st["usd_held"] == pytest.approx(8.0, abs=0.01)


def test_too_little_left_to_finish_a_job_launches_nothing(tmp_path):
    now = local(2026, 12, 17, 23, 0)
    _ledger_launch(tmp_path / "ledger.jsonl", local(2026, 12, 17, 19, 0), 0.61, 1.98, end_usd=3.60)
    launched = []
    st = run_tick(tmp_path, lab(), late_gh(now), ec2_ci(), now, launched)   # a 2 h job needs ~$1.40; $0.40 left
    assert launched == [] and "left tonight" in st["reason"]


def test_runner_caps_split_and_round_down():
    usd, hours = au.runner_caps(2, 3.0, 0.61, lab())
    assert usd == 1.5 and hours == 2.41
    usd, hours = au.runner_caps(1, 9.0, 0.61, lab())
    assert usd == 4.0 and hours == 3.25                     # the per-runner ceiling still holds


# ---------------------------------------------------------------- a runner that ended without a job


def ended(*iids):
    """A reconcile() that reports these runners' end rows (once)."""
    rows = [{"event": "end", "kind": "ci-runner", "instance": i} for i in iids]
    return lambda: [rows.pop() for _ in range(len(rows))]


def test_a_runner_that_ended_without_a_job_skips_one_tick(tmp_path):
    now = local(2026, 12, 18, 6, 13)
    launched = []
    rec = ended("i-gone")
    st = run_tick(tmp_path, lab(), late_gh(now), ec2_ci(), now, launched, reconcile=rec)
    assert launched == [] and st["ended_without_job"] == ["i-gone"]
    assert "skip a tick: i-gone ended without a job" in st["line"] and "ended-without-job=i-gone" in st["line"]
    later = now + dt.timedelta(minutes=10)
    st = run_tick(tmp_path, lab(), late_gh(later), ec2_ci(), later, launched, reconcile=rec)
    assert launched == [1] and st["ended_without_job"] == []


def test_a_runner_whose_job_shows_in_history_does_not_skip(tmp_path):
    now = local(2026, 12, 18, 6, 46)
    gh = FakeGH(now, queued=6, runners=[BUILD_BOX], history={"build-box": [120] * 10, "spot-i-done": [23]})
    launched = []
    st = run_tick(tmp_path, lab(), gh, ec2_ci(), now, launched, reconcile=ended("i-done"))
    assert launched == [1] and st["ended_without_job"] == []


def test_a_runner_seen_busy_does_not_skip(tmp_path):
    now = local(2026, 12, 18, 6, 25)
    utc = now.astimezone(dt.timezone.utc)
    busy = ("spot-i-busy", "online", True, ["self-hosted", "pr", "spot"])
    st = run_tick(tmp_path, lab(), late_gh(now, extra_runners=[busy]), ec2_ci([ci_inst("i-busy", utc)]), now)
    assert st["took_job"] == ["i-busy"]
    # its job ran under 10 min and has not reached the newest finished runs yet; the box has halted itself
    later = now + dt.timedelta(minutes=10)
    launched = []
    st = run_tick(tmp_path, lab(), late_gh(later), ec2_ci(), later, launched, reconcile=ended("i-busy"))
    assert launched == [1] and st["ended_without_job"] == [] and st["took_job"] == []


def test_took_a_job_from_an_in_progress_job_name():
    insts = [{"InstanceId": "i-a"}, {"InstanceId": "i-b"}]
    running = [au.Job(1, dt.datetime.now(dt.timezone.utc), None, "spot-i-a")]
    assert au.took_a_job(insts, [], running, {"i-gone"}) == {"i-a"}


def test_skip_only_matters_when_late(tmp_path):
    now = local(2026, 12, 18, 6, 13)
    st = run_tick(tmp_path, lab(), FakeGH(now), ec2_ci(), now, reconcile=ended("i-gone"))
    assert st["reason"] == "no queued PR jobs" and st["ended_without_job"] == ["i-gone"]


def test_disabled_tick_does_not_reconcile(tmp_path):
    now = local(2026, 12, 18, 6, 13)
    called = []
    run_tick(tmp_path, lab(enabled=False), late_gh(now), ec2_ci(), now, reconcile=lambda: called.append(1))
    assert called == []


# ---------------------------------------------------------------- config


def test_spot_class_always_first_and_list_form_accepted(tmp_path):
    (tmp_path / "a.json").write_text(json.dumps({"classes": {"box": ["spot-but-mine*"], "spot": ["spot-*"]}}))
    c = au.load_config(tmp_path / "a.json")
    assert list(c["classes"]) == ["spot", "box"]
    assert au.classify("spot-i-1", c["classes"]) == "spot" and au.classify("spot-but-mine-2", c["classes"]) == "spot"
    assert au.classify("other-host", c["classes"]) == "other"


def test_missing_repo_is_one_error_line(tmp_path):
    now = local(2026, 12, 17, 23, 0)
    launched = []
    st = run_tick(tmp_path, lab(repo=""), late_gh(now), ec2_ci(), now, launched)
    assert launched == [] and "repo" in st["error"]


def test_runners_are_found_by_the_configured_tag(tmp_path):
    now = dt.datetime.now(dt.timezone.utc)
    mine = ci_inst("i-mine", now)
    mine["Tags"] = [{"Key": "team", "Value": "ci-overflow"}]
    ec2 = ec2_ci([mine, ci_inst("i-default", now)])
    assert [i["InstanceId"] for i in au.live_runner_instances(ec2, [], au.parse_tag("team=ci-overflow"))] == ["i-mine"]
    with pytest.raises(ValueError):
        au.parse_tag("no-equals")
