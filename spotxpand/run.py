"""`spotxpand run`: plan (Describe calls only) -> guards -> launch -> push -> run -> pull -> terminate."""
from __future__ import annotations

import datetime as dt
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

from . import aws, ledger
from .guards import (GuardError, check_cost, check_instance_type, check_remote_listing, check_uploads,
                     estimate_cost, max_spot_bid, split_host_path)
from .remote import LOG, Remote, remote_listing


@dataclass
class RunArgs:
    itype: str
    max_hours: float
    max_usd: float
    command: str
    up: list = field(default_factory=list)
    up_from: list = field(default_factory=list)
    down: list = field(default_factory=list)
    tag_key: str = "project"
    tag_value: str = "spotxpand"
    families: tuple = ("g6", "g6e")
    az: str | None = None
    ami_id: str | None = None
    ami_name: str = aws.DEFAULT_AMI_NAME
    ami_owner: str = "amazon"
    ami_tags: dict | None = None
    kind: str = "train"             # ledger: train | ci-runner | bake
    disk_gb: int = 150
    ssh_user: str = "ubuntu"
    out: Path = Path("spotxpand-out")
    ledger_path: Path | None = None
    poll_s: float = 30.0
    grace_min: float = 8.0
    deny: tuple = ()
    dry_run: bool = False


@dataclass
class Plan:
    region: str
    az: str
    subnet: str
    vpc: str
    ami: dict
    disk_gb: int
    spot: float
    prices: dict
    estimate: object
    max_bid: float
    ip: str
    uploads: list


def say(*a):
    print("spotxpand:", *a, file=sys.stderr, flush=True)


def plan(ec2, a: RunArgs, ip_fetch=None, lister=remote_listing) -> Plan:
    """Everything a run needs to know, from Describe calls only. Raises GuardError on any refusal."""
    check_instance_type(a.itype, a.families)
    uploads = check_uploads(a.up, a.deny)
    for spec in a.up_from:
        host, path = split_host_path(spec)
        check_remote_listing(spec, lister(host, path), a.deny)
    region = aws.region_of(ec2)
    prices = aws.spot_prices(ec2, a.itype)
    subnets = aws.default_subnets(ec2)
    offered = aws.offered_azs(ec2, a.itype)
    usable = {z: p for z, p in prices.items() if z in subnets and z in offered}
    if a.az:
        usable = {z: p for z, p in usable.items() if z == a.az}
    if not usable:
        raise GuardError(f"no spot price for {a.itype} in a usable AZ of {region}"
                         + (f" (asked for {a.az})" if a.az else ""))
    az = min(usable, key=usable.get)
    ami = aws.find_ami(ec2, a.ami_name, a.ami_id, owner=a.ami_owner, tags=a.ami_tags)
    disk = max(a.disk_gb, aws.root_size_gb(ami))
    est = estimate_cost(usable[az], a.max_hours, disk)
    check_cost(est, a.max_usd)
    vpc = ec2.describe_subnets(SubnetIds=[subnets[az]])["Subnets"][0]["VpcId"]
    return Plan(region=region, az=az, subnet=subnets[az], vpc=vpc, ami=ami, disk_gb=disk, spot=usable[az],
                prices=prices, estimate=est, max_bid=max_spot_bid(a.max_usd, a.max_hours, disk),
                ip=aws.my_ip(ip_fetch), uploads=uploads)


def describe_plan(p: Plan, a: RunArgs) -> str:
    e = p.estimate
    lines = [
        f"region {p.region}, AZ {p.az} (cheapest usable), subnet {p.subnet}",
        f"type {a.itype}: spot ${p.spot:.4f}/h; all AZs: "
        + ", ".join(f"{z} ${v:.4f}" for z, v in sorted(p.prices.items())),
        f"AMI {p.ami['ImageId']} {p.ami.get('Name', '')}",
        f"disk {p.disk_gb} GB gp3 (${e.disk_usd_per_hour:.4f}/h), delete on termination",
        f"estimate ${e.total_usd:.2f} = ${e.usd_per_hour:.4f}/h x {a.max_hours:g} h  (cap ${a.max_usd:.2f})",
        f"spot MaxPrice ${p.max_bid:.4f}/h (AWS interrupts above it, so the cap holds if prices move)",
        f"self-terminate: shutdown -h +{int(round(a.max_hours * 60))} min in user-data; "
        f"shutdown behaviour = terminate",
        f"command stops at max-hours - {a.grace_min:g} min to leave time to pull results",
        f"SSH only from {p.ip}/32 (security group {aws.SG_NAME})",
        f"tags: {a.tag_key}={a.tag_value} on instance, volume, ENI",
        "up: " + (", ".join(str(u) for u in p.uploads) or "(nothing)"),
        "up-from (relayed, not staged): " + (", ".join(a.up_from) or "(nothing)"),
        "down: " + (", ".join(a.down) or "(log only)") + f" -> {a.out}/<instance-id>/",
        f"command: {a.command}",
    ]
    return "\n".join("  " + l for l in lines)


def launch(ec2, p: Plan, a: RunArgs, clock=time.time, user_data_extra: str = "") -> tuple[str, Path, float]:
    """Key pair, SSH-only security group, one tagged spot instance, and a `launch` ledger line.
    Returns (instance id, private key path, launch time)."""
    tags = {a.tag_key: a.tag_value, "Name": f"spotxpand-{a.kind}-{a.itype}"}
    key_path, key_name = aws.local_key(p.region)
    pub = aws.public_key(key_path)
    have_kp = aws.ensure_key_pair(ec2, key_name, pub, {a.tag_key: a.tag_value}, warn=say)
    sg = aws.ensure_ssh_only_from(ec2, p.vpc, p.ip, {a.tag_key: a.tag_value}, warn=say)
    ud = aws.user_data(a.max_hours, None if have_kp else pub, a.ssh_user) + user_data_extra
    params = aws.run_params(ami=p.ami, itype=a.itype, subnet=p.subnet, sg=sg,
                            key_name=key_name if have_kp else None, user_data_text=ud, tags=tags,
                            disk_gb=p.disk_gb, max_bid=p.max_bid)
    inst = ec2.run_instances(**params)["Instances"][0]
    iid = inst["InstanceId"]
    t0 = clock()
    ledger.record(a.ledger_path, event="launch", kind=a.kind, instance=iid, type=a.itype, region=p.region,
                  az=p.az, max_hours=a.max_hours, spot_usd_per_hour=p.spot,
                  est_usd=round(p.estimate.total_usd, 4), max_usd=a.max_usd, command=a.command)
    say(f"launched {iid} in {p.az}")
    return iid, key_path, t0


def connect(ec2, iid: str, key_path: Path, a: RunArgs, remote_factory=Remote, sleep=time.sleep):
    host = wait_running(ec2, iid, sleep)
    known = aws.STATE_DIR / "known_hosts" / iid
    known.parent.mkdir(parents=True, exist_ok=True)
    r = remote_factory(host=host, key=key_path, known_hosts=known, user=a.ssh_user)
    say(f"{iid} running at {host}; waiting for ssh")
    r.wait_ssh(sleep=sleep)
    return r


def run(ec2, a: RunArgs, *, ip_fetch=None, lister=remote_listing, remote_factory=Remote, on_success=None, sleep=time.sleep, clock=time.time,
        out=None) -> int:
    out = out or sys.stdout
    p = plan(ec2, a, ip_fetch, lister)
    say("plan\n" + describe_plan(p, a))
    if a.dry_run:
        say("dry run: stopping here (only Describe calls were made)")
        return 0

    iid, key_path, t0 = launch(ec2, p, a, clock)

    exit_code = None
    status = "error"
    timing = {}                     # seconds per phase: boot (to ssh), upload, command, download
    try:
        r = connect(ec2, iid, key_path, a, remote_factory, sleep)
        timing["boot_s"] = round(clock() - t0, 1)
        t = clock()
        for u in p.uploads:
            say(f"rsync up {u}")
            r.push(u)
        for spec in a.up_from:
            say(f"relay {spec} -> ~/work/")
            r.relay(*split_host_path(spec))
        timing["upload_s"] = round(clock() - t, 1)
        say(f"upload took {timing['upload_s'] / 60:.1f} min")
        t = clock()
        r.start(a.command)
        say("command started; streaming its log")
        stop_at = t0 + a.max_hours * 3600 - a.grace_min * 60
        exit_code, status = follow(ec2, r, iid, stop_at, a.poll_s, sleep, clock, out)
        timing["command_s"] = round(clock() - t, 1)
        t = clock()
        dest = Path(a.out) / iid
        for d in list(a.down) + [LOG]:
            ok = r.pull(d, dest)
            say(f"rsync down {d}: {'ok' if ok else 'FAILED'}")
        timing["download_s"] = round(clock() - t, 1)
        if on_success is not None and exit_code == 0:   # after the pulls: a bake's after-step tidies ~/work away
            t = clock()
            say("command succeeded; running the after-step")
            on_success(ec2, iid, r)
            timing["after_s"] = round(clock() - t, 1)
    except KeyboardInterrupt:
        status = "interrupted-by-user"
        say("interrupted: terminating")
    except Exception as e:  # report, then fall through to terminate
        say(f"error: {type(e).__name__}: {e}")
    finally:
        try:
            aws.terminate(ec2, [iid], a.tag_key, a.tag_value)
            say(f"terminate requested for {iid}")
        except Exception as e:
            say(f"TERMINATE FAILED for {iid}: {e} -- it still self-terminates at max-hours; "
                f"run `spotxpand kill {iid}`")
        hours = (clock() - t0) / 3600.0
        ledger.record(a.ledger_path, event="end", kind=a.kind, instance=iid, type=a.itype, region=p.region, az=p.az,
                      max_hours=a.max_hours, hours=round(hours, 4), spot_usd_per_hour=p.spot,
                      est_usd=round(hours * p.estimate.usd_per_hour, 4), command=a.command,
                      exit_code=exit_code, status=status, **timing)
        say(f"{status}: exit {exit_code}, {hours:.3f} h, est ${hours * p.estimate.usd_per_hour:.2f}; "
            + ", ".join(f"{k[:-2]} {v / 60:.1f} min" for k, v in timing.items()))
    return exit_code if isinstance(exit_code, int) else 1


def wait_running(ec2, iid: str, sleep=time.sleep, tries: int = 60) -> str:
    for _ in range(tries):
        insts = aws.tagged_instances(ec2, "", "", ids=[iid])
        i = insts[0] if insts else {}
        state = i.get("State", {}).get("Name")
        if state == "running" and i.get("PublicIpAddress"):
            return i["PublicIpAddress"]
        if state in ("shutting-down", "terminated"):
            reason = i.get("StateReason", {}).get("Message", "")
            raise RuntimeError(f"{iid} went {state} before it ran: {reason}")
        sleep(10)
    raise TimeoutError(f"{iid} not running after {tries * 10} s")


def follow(ec2, r, iid, stop_at, poll_s, sleep, clock, out) -> tuple[int | None, str]:
    """Stream the remote log until the command exits, the time cap, or the instance dies."""
    offset, fails = 0, 0
    while True:
        try:
            code, new = r.poll(offset)
            fails = 0
        except Exception as e:
            fails += 1
            code, new = None, b""
            if fails >= 3:
                state = aws.tagged_instances(ec2, "", "", ids=[iid])[0]["State"]["Name"]
                if state != "running":
                    say(f"{iid} is {state} (spot interruption?)")
                    return None, "instance-lost"
                say(f"poll failing ({e}); instance still running, retrying")
        if new:
            offset += len(new)
            out.write(new.decode(errors="replace"))
            out.flush()
        if code is not None:
            return code, "done"
        if clock() >= stop_at:
            say("time cap reached: stopping the command")
            r.stop()
            return 124, "time-cap"
        sleep(poll_s)


def utc_age_hours(launch_time) -> float:
    now = dt.datetime.now(dt.timezone.utc)
    return (now - launch_time).total_seconds() / 3600.0
