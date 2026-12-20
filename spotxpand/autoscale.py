"""spotxpand autoscale: one tick of "will the PR queue clear by the deadline? if not, add spot runners".

A scheduler (launchd, systemd, cron) runs it every 10 min. Each tick reads the queue from GitHub, predicts when the
last queued PR job finishes on the runners that will be there (your own runners, by class, some only inside their
hours; live spot runners), and launches the fewest ephemeral spot runners (labels pr,spot, one job each) that bring
that finish before the next deadline, inside the caps. Then it reconciles the ledger and terminates spot runners idle past the backstop. One log line per tick to
autoscale.log; the whole picture to autoscale-state.json.

The config file's `enabled` is the kill switch: off (the default it is written with) means read, predict and log
only; no launch, no terminate.
"""
from __future__ import annotations

import contextlib
import dataclasses
import datetime as dt
import fcntl
import fnmatch
import json
import math
import os
import statistics
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from zoneinfo import ZoneInfo

from . import aws, ci, ledger

HOME = aws.STATE_DIR
CONFIG_PATH = HOME / "autoscale.json"
LOG_PATH = HOME / "autoscale.log"
STATE_PATH = HOME / "autoscale-state.json"
LOCK_PATH = HOME / "autoscale.lock"

DEFAULTS = {
    "enabled": False,                 # the kill switch: only a literal true lets a tick launch or terminate
    "repo": "",                       # OWNER/REPO whose PR jobs to watch (required)
    "profile": "spotxpand",           # AWS profile
    "region": None,                   # default: the profile's region
    "tz": "UTC",                      # the deadline and the $ windows are in this time zone
    "deadline": "08:00",              # the queue should be clear by this time
    "night_start": "18:00",           # the $ windows: night_start -> deadline, and deadline -> night_start
    "night_usd": 4.0,                 # $ cap for the night window: ended runners + running estimates + held caps
    "day_usd": 0.0,                   # $ cap for the day window (0: no spot runners by day)
    "max_alive": 1,                   # spot runners alive at once (booting, idle or busy)
    "tag": "project=spotxpand-ci",    # KEY=VALUE every runner and image carries; kill and the backstop require it
    "runner_type": "c7a.8xlarge",
    "families": ["c7a", "c7i"],       # instance families a runner may be
    "runner_max_hours": 3.25,         # must exceed your PR jobs' timeout-minutes
    "runner_max_usd": 4.0,            # and never more than what is left of the window
    "runner_labels": "pr,spot",
    "pr_label": "pr",                 # the label the watched PR jobs ask for
    "idle_min": 20,                   # the box halts itself after this long with no job; the tick's backstop too
    "boot_min": 3,                    # launch -> registered and taking a job
    # Your runners, by name pattern, first match wins. A class without "hours" counts when its runner is online
    # and has pr_label; one with "hours" takes jobs only inside them (a job must also end by "offline_after", or
    # it dies there and goes back in the queue). "spot" is spotxpand's own and always comes first.
    "classes": {"spot": {"match": ["spot-*"]}, "self-hosted": {"match": ["*"]}},
    "history_runs": 20,               # finished PR runs read for the per-class medians
    "history_jobs": 10,
    "default_job_min": 45,            # before there is any history
    "image_version": None,            # if set, a runner refuses an image baked as any other version
    "image_version_cmd": None,        # or: a shell command that prints it (run in image_version_cwd)
    "image_version_cwd": None,
    "main_branch": "main",            # its waiting push job: logged (main-ahead), and due after main_wait_min
    "main_wait_min": None,            # a push job to main_branch waiting this long, with nothing of ours that has its
                                      # labels free within 10 min, gets one spot runner (None: never)
    "main_runner_max_usd": 1.5,       # that runner's cap (a PR runner's is runner_max_usd)
    "full_job_min": None,             # a non-PR job running past 2 x its class's PR median: a whole-suite run, this
                                      # long (None: the median of such jobs in the branch's push history)
}


def parse_tag(s: str) -> tuple[str, str]:
    k, sep, v = (s or "").partition("=")
    if not sep or not k or not v:
        raise ValueError(f"tag must be KEY=VALUE, not {s!r}")
    return k, v


def class_spec(cfg: dict, cls: str) -> dict:
    spec = cfg["classes"].get(cls, {})
    return {"match": spec} if isinstance(spec, list) else spec


def load_config(path: Path = CONFIG_PATH) -> dict:
    """The config, defaults filled in. A missing file is written with the defaults (enabled: false)."""
    path = Path(path).expanduser()
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(DEFAULTS, indent=1) + "\n")
    cfg = {**DEFAULTS, **json.loads(path.read_text())}
    cfg["enabled"] = cfg.get("enabled") is True        # only a literal true switches it on
    classes = dict(cfg["classes"])
    cfg["classes"] = {"spot": classes.pop("spot", DEFAULTS["classes"]["spot"]), **classes}
    return cfg


# ---------------------------------------------------------------- reading GitHub


def gh_json(path: str, runner=subprocess.run) -> dict:
    r = runner(["gh", "api", path], capture_output=True, text=True, timeout=60)
    if r.returncode != 0:
        raise RuntimeError(f"gh api {path.split('?')[0]}: {r.stderr.strip()[:200]}")
    return json.loads(r.stdout)


def _ts(s: str | None) -> dt.datetime | None:
    return dt.datetime.fromisoformat(s.replace("Z", "+00:00")) if s else None


@dataclass
class Job:
    id: int
    created: dt.datetime
    started: dt.datetime | None = None
    runner: str | None = None


@dataclass
class Runner:
    name: str
    cls: str
    online: bool
    busy: bool
    labels: list[str]


def classify(name: str | None, classes: dict) -> str:
    for cls, spec in classes.items():
        pats = spec if isinstance(spec, list) else spec.get("match", [])
        if name and any(fnmatch.fnmatch(name, p) for p in pats):
            return cls
    return "other"


def read_queue(get, repo: str, pr_label: str) -> tuple[list[Job], list[Job]]:
    """(queued PR jobs needing pr_label, oldest first; in-progress PR jobs needing it). Same-repo runs only."""
    queued, running, seen = [], [], set()
    for status in ("queued", "in_progress"):
        for run in get(f"repos/{repo}/actions/runs?event=pull_request&status={status}&per_page=100")["workflow_runs"]:
            if run["id"] in seen or (run.get("head_repository") or {}).get("full_name") != repo:
                continue
            seen.add(run["id"])
            for j in get(f"repos/{repo}/actions/runs/{run['id']}/jobs?per_page=100")["jobs"]:
                if pr_label not in (j.get("labels") or []):
                    continue
                job = Job(j["id"], _ts(j["created_at"]), _ts(j.get("started_at")), j.get("runner_name"))
                if j["status"] in ("queued", "waiting", "pending", "requested"):
                    queued.append(job)
                elif j["status"] == "in_progress":
                    running.append(job)
    queued.sort(key=lambda j: j.created)
    return queued, running


def read_runners(get, repo: str, classes: dict) -> list[Runner]:
    out = []
    for r in get(f"repos/{repo}/actions/runners?per_page=100")["runners"]:
        out.append(Runner(r["name"], classify(r["name"], classes), r["status"] == "online", bool(r["busy"]),
                          [l["name"] for l in r.get("labels", [])]))
    return out


def read_history(get, repo: str, classes: dict, n_runs: int, n_jobs: int,
                 names: set | None = None) -> dict[str, list[float]]:
    """Minutes of the newest finished PR jobs (success or failure), per runner class, newest first. `names` collects
    every runner that ran one of those jobs, whatever its conclusion."""
    hist: dict[str, list[float]] = {}
    runs = get(f"repos/{repo}/actions/runs?event=pull_request&status=completed&per_page={n_runs}")["workflow_runs"]
    for run in runs:
        if (run.get("head_repository") or {}).get("full_name") != repo:
            continue
        for j in get(f"repos/{repo}/actions/runs/{run['id']}/jobs?per_page=100")["jobs"]:
            if names is not None and j.get("runner_name"):
                names.add(j["runner_name"])
            s, c = _ts(j.get("started_at")), _ts(j.get("completed_at"))
            if j.get("conclusion") not in ("success", "failure") or not (s and c and j.get("runner_name")):
                continue
            lst = hist.setdefault(classify(j["runner_name"], classes), [])
            if len(lst) < n_jobs:
                lst.append((c - s).total_seconds() / 60)
    return hist


def read_other_work(get, repo: str, branch: str) -> tuple[dict[str, Job], list[tuple[dt.datetime, list[str]]]]:
    """Work on the runners that isn't a PR job: ({runner name: its in-progress job} from runs of any other event,
    [(when it was queued, its labels) for each waiting job of the newest queued push run to `branch`]). Pushes
    collapse to the newest run, so at most one run waits. A run held by its concurrency group has no jobs yet."""
    busy: dict[str, Job] = {}
    for run in get(f"repos/{repo}/actions/runs?status=in_progress&per_page=100")["workflow_runs"]:
        if run.get("event") == "pull_request":
            continue
        for j in get(f"repos/{repo}/actions/runs/{run['id']}/jobs?per_page=100")["jobs"]:
            if j["status"] == "in_progress" and j.get("runner_name"):
                busy[j["runner_name"]] = Job(j["id"], _ts(j["created_at"]), _ts(j.get("started_at")), j["runner_name"])
    waiting = []
    for status in ("queued", "pending", "waiting"):
        waiting += get(f"repos/{repo}/actions/runs?event=push&branch={branch}&status={status}&per_page=20")[
            "workflow_runs"]
    ahead = []
    if waiting:
        newest = max(waiting, key=lambda r: r.get("created_at") or "")
        for j in get(f"repos/{repo}/actions/runs/{newest['id']}/jobs?per_page=100")["jobs"]:
            if j["status"] in ("queued", "waiting", "pending", "requested"):
                ahead.append((_ts(j["created_at"]), list(j.get("labels") or [])))
    return busy, ahead


def read_push_history(get, repo: str, branch: str, classes: dict, n_runs: int) -> dict[str, list[float]]:
    """Minutes of the finished (success or failure) jobs of the newest push runs to `branch`, per runner class."""
    hist: dict[str, list[float]] = {}
    for run in get(f"repos/{repo}/actions/runs?event=push&branch={branch}&status=completed&per_page={n_runs}")[
            "workflow_runs"]:
        for j in get(f"repos/{repo}/actions/runs/{run['id']}/jobs?per_page=100")["jobs"]:
            s, c = _ts(j.get("started_at")), _ts(j.get("completed_at"))
            if j.get("conclusion") in ("success", "failure") and s and c and j.get("runner_name"):
                hist.setdefault(classify(j["runner_name"], classes), []).append((c - s).total_seconds() / 60)
    return hist


def other_minutes(push_hist: dict[str, list[float]], med: dict, full_job_min: float | None) -> dict:
    """{class: (a non-PR job's typical minutes there, a whole-suite one's)}. Typical: the median of the class's push
    jobs (else its PR median). Whole suite: `full_job_min`, else the median of its push jobs longer than 2 x its PR
    median, else None."""
    out = {}
    for cls, m in med.items():
        h = push_hist.get(cls) or []
        long = [x for x in h if x > 2 * m]
        out[cls] = (statistics.median(h) if h else m,
                    full_job_min or (statistics.median(long) if long else None))
    return out


def other_free(job: Job, now: dt.datetime, pr_min: float, typical: float, full: float | None) -> dt.datetime:
    """When a runner busy with a non-PR job is free: at least as long again as it has run, and no sooner than its
    start plus the typical minutes (a whole suite's once it has run past 2 x the class's PR median)."""
    ran = now - job.started
    expect = full if full and ran > dt.timedelta(minutes=2 * pr_min) else typical
    return max(now + dt.timedelta(minutes=1), job.started + dt.timedelta(minutes=expect), now + ran)


def medians(hist: dict[str, list[float]], default_min: float, classes=("spot",)) -> dict[str, float]:
    """Per-class median minutes; a class with no history (spot, at first) takes the median of all of them."""
    every = [m for lst in hist.values() for m in lst]
    overall = statistics.median(every) if every else default_min
    return {cls: (statistics.median(hist[cls]) if hist.get(cls) else overall)
            for cls in dict.fromkeys([*classes, *hist, "other"])}


# ---------------------------------------------------------------- local time


def _hm(s: str) -> dt.time:
    h, m = s.split(":")
    return dt.time(int(h), int(m))


def at(day: dt.date, hm: str, tz) -> dt.datetime:
    return dt.datetime.combine(day, _hm(hm), tzinfo=tz)


def next_deadline(now: dt.datetime, hm: str) -> dt.datetime:
    """The next `hm` (local) strictly after now: 07:30 -> today 08:00, 08:00 or 23:00 -> tomorrow 08:00."""
    d = at(now.date(), hm, now.tzinfo)
    return d if d > now else at(now.date() + dt.timedelta(days=1), hm, now.tzinfo)


def spend_window(now: dt.datetime, cfg: dict) -> tuple[dt.datetime, str]:
    """(start of the $ window now is in, 'night' or 'day'): night is night_start -> deadline, day the rest."""
    tz, today = now.tzinfo, now.date()
    morning, evening = at(today, cfg["deadline"], tz), at(today, cfg["night_start"], tz)
    if morning <= now < evening:
        return morning, "day"
    return (evening, "night") if now >= evening else (at(today - dt.timedelta(days=1), cfg["night_start"], tz),
                                                       "night")


# ---------------------------------------------------------------- prediction


@dataclass
class Slot:
    cls: str
    free: dt.datetime
    one_shot: bool = False        # an ephemeral spot runner takes one job, then halts
    used: bool = False
    name: str = ""


def window_start(t: dt.datetime, dur: dt.timedelta, spec: dict) -> dt.datetime | None:
    """Earliest start >= t inside a scheduled class's hours that also ends by that day's offline_after."""
    tz = t.tzinfo
    lo, hi = spec["hours"]
    for k in range(3):
        day = t.date() + dt.timedelta(days=k)
        start = max(t, at(day, lo, tz))
        off = spec.get("offline_after")
        if start < at(day, hi, tz) and (off is None or start + dur <= at(day, off, tz)):
            return start
    return None


def simulate(jobs: list[dt.datetime], slots: list[Slot], med: dict, cfg: dict) -> tuple[dt.datetime | None, list]:
    """FIFO: each job (given by when it is ready) goes to the slot where it would start first. Returns (when the
    last one ends, or None if some job finds no slot at all; [(slot name, start, end)])."""
    slots = [dataclasses.replace(s) for s in slots]
    finish, plan = None, []
    for ready in jobs:
        best = None
        for s in slots:
            if s.one_shot and s.used:
                continue
            dur = dt.timedelta(minutes=med[s.cls])
            t = max(ready, s.free)
            spec = class_spec(cfg, s.cls)
            start = window_start(t, dur, spec) if spec.get("hours") else t
            if start is not None and (best is None or (start, start + dur) < best[:2]):   # ties: ends first
                best = (start, start + dur, s)
        if best is None:
            return None, plan
        start, end, s = best
        s.free, s.used = end, True
        plan.append((s.name, start, end))
        finish = end if finish is None else max(finish, end)
    return finish, plan


@dataclass
class Picture:
    now: dt.datetime
    queued: list[Job]
    running: list[Job]
    runners: list[Runner]
    med: dict
    spot_live: list[dict]              # live tagged runner instances (not bake builders), from EC2
    runners_cached: bool = False       # the runners API failed: `runners` is the last list seen
    other_busy: dict = field(default_factory=dict)    # runner name -> its in-progress non-PR job
    ahead: list = field(default_factory=list)         # (queued at, labels) of each waiting push job to main
    other_min: dict = field(default_factory=dict)     # class -> (typical, whole-suite) minutes of a non-PR job
    slots: list[Slot] = field(default_factory=list)
    jobs: list[dt.datetime] = field(default_factory=list)


def build(p: Picture, cfg: dict) -> Picture:
    """The slots the queue can use and the jobs (ready times) it holds, from what GitHub and EC2 say now."""
    now, tz = p.now, p.now.tzinfo
    pr = cfg["pr_label"]
    by_runner = {j.runner: j for j in p.running if j.runner}
    jobs = [now for _ in p.queued]
    slots = []
    gh_spot = {r.name: r for r in p.runners if r.cls == "spot"}
    for r in p.runners:
        if r.cls == "spot":
            continue                                   # spot capacity comes from EC2 below
        spec = class_spec(cfg, r.cls)
        if p.runners_cached and spec.get("hours"):
            pass                                       # API down: by schedule, window_start keeps it to its hours
        elif not (r.online and pr in r.labels):
            continue                                   # a PR slot only while GitHub shows it online with pr now
        dur = dt.timedelta(minutes=p.med[r.cls])
        free = now
        if r.busy:
            j = by_runner.get(r.name)
            o = p.other_busy.get(r.name)
            if not j and o and o.started:              # a main push or other non-PR job: not a PR median
                free = other_free(o, now, p.med[r.cls], *p.other_min.get(r.cls, (p.med[r.cls], None)))
            else:
                free = max(now + dt.timedelta(minutes=1), (j.started + dur) if j and j.started else now + dur)
            off = spec.get("offline_after") if spec.get("hours") else None
            if off and j and free > at(free.astimezone(tz).date(), off, tz):
                curfew = at(free.astimezone(tz).date(), off, tz)
                jobs.insert(0, curfew)                 # dies at the curfew and goes back in the queue
                free = curfew
        slots.append(Slot(r.cls, free, name=r.name))
    for inst in p.spot_live:
        name = f"spot-{inst['InstanceId']}"
        g = gh_spot.get(name)
        if g and g.busy:
            continue                                   # its one job is under way: no more capacity
        launched = inst["LaunchTime"]
        free = max(now, launched + dt.timedelta(minutes=cfg["boot_min"])) if not g else now
        slots.append(Slot("spot", free, one_shot=True, name=name))
    p.slots, p.jobs = slots, sorted(jobs)
    return p


def spot_slot(now: dt.datetime, cfg: dict, i: int) -> Slot:
    return Slot("spot", now + dt.timedelta(minutes=cfg["boot_min"]), one_shot=True, name=f"new-{i}")


# ---------------------------------------------------------------- money


def spent(rows: list[dict], since: dt.datetime, now: dt.datetime) -> float:
    """$ of CI runners launched since `since`: the end row's estimate, or (still running) elapsed x spot price."""
    ends = {r["instance"]: r for r in rows if r.get("event") == "end"}
    total = 0.0
    for r in rows:
        if r.get("event") != "launch" or r.get("kind") != "ci-runner":
            continue
        t = _ts(r["ts"])
        if t < since:
            continue
        e = ends.get(r["instance"])
        if e and e.get("est_usd") is not None:
            total += e["est_usd"]
        else:
            total += max(0.0, (now - t).total_seconds() / 3600) * (r.get("spot_usd_per_hour") or 0)
    return total


def committed(rows: list[dict], since: dt.datetime, now: dt.datetime, fallback_usd: float) -> float:
    """What runners still up may yet spend: each one's --max-usd at launch less what it has spent so far.

    The cap, not the estimate: a box's spot MaxPrice is max_usd / max_hours, so if prices rise it can spend all of
    max_usd, and a later launch must leave room for that. A launch row with no max_usd (written before it was
    recorded) is held at `fallback_usd` (the config's runner_max_usd), so it fails closed."""
    ends = {r["instance"] for r in rows if r.get("event") == "end"}
    total = 0.0
    for r in rows:
        if r.get("event") != "launch" or r.get("kind") != "ci-runner" or r["instance"] in ends:
            continue
        t = _ts(r["ts"])
        if t < since:
            continue
        so_far = max(0.0, (now - t).total_seconds() / 3600) * (r.get("spot_usd_per_hour") or 0)
        cap = r.get("max_usd")
        total += max(0.0, (cap if cap is not None else fallback_usd) - so_far)
    return total


def runner_caps(n: int, usd_left: float, price: float, cfg: dict) -> tuple[float, float]:
    """(--max-usd, --max-hours) for each of n new runners: never more than the night has left, split between them;
    the hours follow from the dollars so `spotxpand runner`'s own price x hours check passes."""
    each = math.floor(min(cfg["runner_max_usd"], usd_left / n) * 100) / 100
    hours = math.floor(min(cfg["runner_max_hours"], each / (price * 1.02)) * 100) / 100
    return each, hours


# ---------------------------------------------------------------- one tick


@dataclass
class Decision:
    launch: int
    reason: str
    finish: dt.datetime | None
    deadline: dt.datetime
    finish_after: dt.datetime | None = None


def main_due(p: Picture, cfg: dict) -> str | None:
    """Why one spot runner should go to a waiting main push job, or None. GitHub doesn't hand a free runner the
    oldest job (a 6-min push to main once waited 6 h behind PR jobs on the build box), so the PR deadline alone
    lets it starve. Due once it has waited main_wait_min, a spot runner carries its labels, no runner of ours with them
    is free within 10 min, and no spot runner is up to take it."""
    if not cfg.get("main_wait_min"):
        return None
    now = p.now
    spot_has = {"self-hosted", "Linux", "X64", *cfg["runner_labels"].split(",")}
    soon = now + dt.timedelta(minutes=10)
    free_at = {s.name: s.free for s in p.slots}
    for queued, need in p.ahead:
        waited = now - queued
        if waited < dt.timedelta(minutes=cfg["main_wait_min"]) or not set(need) <= spot_has:
            continue
        if any(s.cls == "spot" for s in p.slots):
            return None                                # a spot runner is up and free: it can take it
        for r in p.runners:
            if r.cls == "spot" or not r.online or not set(need) <= set(r.labels):
                continue
            f = free_at.get(r.name, None if r.busy else now)
            if f is not None and f <= soon:
                return None                            # ours with its labels, free soon: GitHub can hand it over
        return f"main push waited {waited.total_seconds() / 60:.0f} min, nothing with its labels free by " \
               f"{soon.astimezone(now.tzinfo):%H:%M}: 1 for it"
    return None


def decide(p: Picture, cfg: dict, *, usd_left: float, per_runner_usd: float) -> Decision:
    deadline = next_deadline(p.now, cfg["deadline"])
    if not p.jobs:
        return Decision(0, "no queued PR jobs", None, deadline)
    finish, _ = simulate(p.jobs, p.slots, p.med, cfg)
    if finish is not None and finish <= deadline:
        return Decision(0, "on time", finish, deadline)
    free_spot = sum(1 for s in p.slots if s.one_shot and not s.used)
    room = {"alive": cfg["max_alive"] - len(p.spot_live),
            "jobs": len(p.jobs) - free_spot,
            "usd": math.floor(usd_left / per_runner_usd) if per_runner_usd > 0 else 0}
    n_max = max(0, min(room.values()))
    if n_max == 0:
        cap = min(room, key=room.get)
        why = {"alive": f"cap: {cfg['max_alive']} spot runners alive",
               "jobs": "every queued job already has a spot runner",
               "usd": f"cap: ${usd_left:.2f} left tonight, a runner needs ~${per_runner_usd:.2f} for a job"}[cap]
        return Decision(0, f"late, {why}", finish, deadline)
    for k in range(1, n_max + 1):
        f, _ = simulate(p.jobs, p.slots + [spot_slot(p.now, cfg, i) for i in range(k)], p.med, cfg)
        if f is not None and f <= deadline:
            return Decision(k, "late: fewest runners that make the deadline", finish, deadline, f)
    return Decision(n_max, "late: as many as the caps allow (still late)", finish, deadline, f)


def _log(path: Path, line: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a") as fh:
        fh.write(line + "\n")


def _write_state(path: Path, state: dict) -> None:
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=1, default=str) + "\n")
    os.replace(tmp, path)


def _hhmm(t: dt.datetime | None, tz) -> str:
    return t.astimezone(tz).strftime("%a %H:%M") if t else "never"


def live_runner_instances(ec2, rows: list[dict], tag: tuple[str, str] = ci.CI_TAG) -> list[dict]:
    """Live tagged instances that are runners, not bake builders (the ledger says which; unknown counts)."""
    kind = {r["instance"]: r.get("kind") for r in rows if r.get("event") == "launch"}
    return [i for i in aws.tagged_instances(ec2, *tag, states=("pending", "running"))
            if kind.get(i["InstanceId"], "ci-runner") == "ci-runner"]


def backstop(ec2, insts, runners, state: dict, now, cfg, act: bool, gh_runner=subprocess.run) -> list[str]:
    """Terminate spot runners seen idle (registered and not busy, or never registered past boot) for idle_min."""
    names = {r.name: r for r in runners}
    idle_since = state.setdefault("idle_since", {})
    gone = []
    for inst in insts:
        iid = inst["InstanceId"]
        g = names.get(f"spot-{iid}")
        idle = (g is not None and not g.busy) or (
            g is None and now - inst["LaunchTime"] > dt.timedelta(minutes=cfg["boot_min"] + 7))
        if not idle:
            idle_since.pop(iid, None)
            continue
        since = _ts(idle_since.setdefault(iid, now.isoformat()))
        if now - since >= dt.timedelta(minutes=cfg["idle_min"]) and act:
            aws.terminate(ec2, [iid], *parse_tag(cfg["tag"]))
            ci.remove_runner(cfg["repo"], f"spot-{iid}", gh_runner)
            gone.append(iid)
            idle_since.pop(iid, None)
    for iid in list(idle_since):
        if iid not in {i["InstanceId"] for i in insts}:
            idle_since.pop(iid)
    return gone


def took_a_job(insts, runners, running, prev: set, rows: list[dict] = ()) -> set:
    """Live spot runners seen with a job: busy in the runner list, or named on an in-progress job; plus those seen
    so before that are still alive or not yet ended in the ledger. An ephemeral runner halts right after its job and
    the ledger records its end a tick later: it must still count as having taken a job then."""
    alive = {i["InstanceId"] for i in insts}
    busy = {r.name for r in runners if r.busy} | {j.runner for j in running if j.runner}
    launched = {r["instance"] for r in rows if r.get("event") == "launch"}
    ended = {r["instance"] for r in rows if r.get("event") == "end"}
    return {iid for iid in alive if f"spot-{iid}" in busy} | (prev & (alive | (launched - ended)))


def tick(cfg: dict, *, ec2, get, launch, now: dt.datetime, dry_run: bool = False, ledger_path=None,
         log_path: Path = LOG_PATH, state_path: Path = STATE_PATH, reconcile=None,
         gh_runner=subprocess.run) -> dict:
    """One tick. `launch(n, max_usd=, max_hours=)` starts n runners and returns their instance ids. `reconcile()`
    returns the ledger end rows it added. A spot runner that ended without taking a job (one of your own runners
    got there first) means this tick launches none: the next one looks again. Returns the state it wrote."""
    tz = ZoneInfo(cfg["tz"])
    now = now.astimezone(tz)
    act = cfg["enabled"] and not dry_run
    prev = json.loads(state_path.read_text()) if state_path.exists() else {}
    state = {"ts": now.isoformat(), "enabled": cfg["enabled"], "dry_run": dry_run,
             "idle_since": prev.get("idle_since", {})}
    try:
        if not cfg.get("repo"):
            raise ValueError("set \"repo\": \"OWNER/REPO\" in the autoscale config")
        ended = [r["instance"] for r in ((reconcile() or []) if act and reconcile else [])
                 if r.get("kind") == "ci-runner"]
        rows = ledger.read(ledger_path)
        queued, running = read_queue(get, cfg["repo"], cfg["pr_label"])
        try:
            runners, cached = read_runners(get, cfg["repo"], cfg["classes"]), False
        except Exception:
            runners = [Runner(n, classify(n, cfg["classes"]), on, busy, labels)
                       for n, on, busy, labels in prev.get("runners") or []]
            if not runners:
                raise
            cached = True                              # last list seen; classes with hours by their hours
        state["runners"] = [[r.name, r.online, r.busy, r.labels] for r in runners]
        ran: set = set()
        med = medians(read_history(get, cfg["repo"], cfg["classes"], cfg["history_runs"], cfg["history_jobs"], ran),
                      cfg["default_job_min"], cfg["classes"])
        other_busy, ahead = read_other_work(get, cfg["repo"], cfg["main_branch"])
        other_min = other_minutes(read_push_history(get, cfg["repo"], cfg["main_branch"], cfg["classes"],
                                                    cfg["history_runs"]), med, cfg["full_job_min"])
        insts = live_runner_instances(ec2, rows, parse_tag(cfg["tag"]))
        prev_took = set(prev.get("took_job", []))
        no_job = [iid for iid in ended if iid not in prev_took and f"spot-{iid}" not in ran]
        state["took_job"] = sorted(took_a_job(insts, [] if cached else runners, running, prev_took, rows))
        p = build(Picture(now, queued, running, runners, med, insts, runners_cached=cached, other_busy=other_busy,
                          ahead=ahead, other_min=other_min), cfg)

        start, which = spend_window(now, cfg)
        cap = cfg["night_usd"] if which == "night" else cfg["day_usd"]
        usd = spent(rows, start, now)
        held = committed(rows, start, now, cfg["runner_max_usd"])
        left = cap - usd - held
        price = min(aws.spot_prices(ec2, cfg["runner_type"]).values() or [math.inf])
        job_h = med["spot"] / 60 + cfg["boot_min"] / 60
        per_runner = price * 1.02 * min(cfg["runner_max_hours"], job_h + 0.1)    # enough to finish a typical job
        if per_runner > cfg["runner_max_usd"]:
            per_runner = cfg["runner_max_usd"]
        d = decide(p, cfg, usd_left=left, per_runner_usd=per_runner)
        main_box = False
        if not d.launch and len(insts) < cfg["max_alive"]:
            why = main_due(p, cfg)
            if why and price * 1.02 * 0.5 <= min(left, cfg["main_runner_max_usd"]):    # room for half an hour
                d, main_box = Decision(1, why, d.finish, d.deadline, d.finish_after), True
            elif why:
                d = Decision(0, f"{why}, but ${left:.2f} left", d.finish, d.deadline, d.finish_after)
        if d.launch and no_job:
            d = Decision(0, f"late, skip a tick: {','.join(no_job)} ended without a job", d.finish, d.deadline)
        caps = (runner_caps(d.launch, left, price, {**cfg, "runner_max_usd": cfg["main_runner_max_usd"]} if main_box
                            else cfg) if d.launch else None)

        launched: list[str] = []
        if d.launch and act:
            launched = launch(d.launch, max_usd=caps[0], max_hours=caps[1])
        gone = [] if cached else backstop(ec2, insts, runners, state, now, cfg, act, gh_runner)  # not on stale data
        verb = ("launched " + ",".join(launched)) if launched else (
            f"would launch {d.launch}" if d.launch else "launch none")
        if d.launch:
            verb += f" at ${caps[0]:.2f}/{caps[1]:g} h each"
        if d.launch and not act:
            verb += " (disabled)" if not cfg["enabled"] else " (dry run)"
        line = (f"{now.strftime('%Y-%m-%d %H:%M %Z')} queued={len(p.jobs)} running={len(running)} "
                f"slots={','.join(s.cls for s in p.slots) or '-'} spot_alive={len(insts)} "
                f"finish={_hhmm(d.finish, tz) if p.jobs else '-'} deadline={_hhmm(d.deadline, tz)} "
                f"decision={verb}: {d.reason} ${usd:.2f}" + (f"+{held:.2f} held" if held else "") + f"/{cap:g} {which}"
                + (f" idle-terminated={','.join(gone)}" if gone else "")
                + (f" ended-without-job={','.join(no_job)}" if no_job else "")
                + (" runners=cached" if cached else "")
                + (f" main-ahead={len(ahead)}" if ahead else "")
                + "".join(f" non-pr={n}@{o.started.astimezone(tz):%H:%M}" for n, o in sorted(other_busy.items())
                          if o.started and any(s.name == n for s in p.slots)))
        state.update({
            "queued": len(p.jobs), "running": len(running), "medians_min": {k: round(v, 1) for k, v in med.items()},
            "slots": [{"cls": s.cls, "name": s.name, "free": s.free.isoformat(), "one_shot": s.one_shot}
                      for s in p.slots],
            "spot_alive": [i["InstanceId"] for i in insts], "predicted_finish": d.finish,
            "finish_with_launch": d.finish_after, "deadline": d.deadline, "decision": verb, "reason": d.reason,
            "launched": launched, "idle_terminated": gone, "runners_cached": cached, "main_ahead": len(ahead), "main_box": main_box,
            "non_pr_busy": {n: o.started.isoformat() for n, o in other_busy.items() if o.started},
            "non_pr_min": {k: [round(a, 1), round(b, 1) if b else None] for k, (a, b) in other_min.items()}, "ended_without_job": no_job, "usd_window": which, "usd_spent": round(usd, 2), "usd_held": round(held, 2), "usd_left": round(left, 2),
            "runner_caps": {"max_usd": caps[0], "max_hours": caps[1]} if caps else None,
            "usd_cap": cap, "spot_price": price, "line": line})
    except Exception as e:      # one line, no launch; the next tick tries again
        line = f"{now.strftime('%Y-%m-%d %H:%M %Z')} error: {type(e).__name__}: {e}"
        state.update({"error": str(e), "line": line})
    _log(log_path, line)
    _write_state(state_path, state)
    return state


@contextlib.contextmanager
def single(lock_path: Path = LOCK_PATH):
    """Only one tick at a time; a second one finds the lock and yields False."""
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with open(lock_path, "w") as fh:
        try:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
            return
        try:
            yield True
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)
