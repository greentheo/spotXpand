"""spotxpand command line.

  spotxpand run --profile P --region R --type g6e.xlarge --max-hours 1 --max-usd 5 \
      --up code data --down out -- python train.py
  spotxpand ls
  spotxpand kill i-0123... | --all
  spotxpand bake --setup setup.sh --version v1
  spotxpand runner --repo OWNER/REPO
  spotxpand autoscale
"""
from __future__ import annotations

import argparse
import os
import shlex
import sys
from pathlib import Path

from . import __version__, aws, ci, ledger
from .guards import GuardError
from .run import RunArgs, run, run_with_resume, say, utc_age_hours


DEFAULT_TAG = ("project", "spotxpand")


def _tag(s: str) -> tuple[str, str]:
    k, sep, v = s.partition("=")
    if not sep or not k or not v:
        raise argparse.ArgumentTypeError("tag must be KEY=VALUE")
    return k, v


def parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="spotxpand", description="Capped AWS spot boxes: one-off GPU runs, and "
                                 "ephemeral GitHub Actions runners when your own runners fall behind.")
    ap.add_argument("--version", action="version", version=__version__)
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--profile", default=os.environ.get("SPOTXPAND_PROFILE", "spotxpand"),
                        help="AWS CLI/boto3 profile (default: $SPOTXPAND_PROFILE or spotxpand)")
    common.add_argument("--region", default=None, help="default: the profile's region")
    common.add_argument("--tag", type=_tag, default=DEFAULT_TAG,
                        help="KEY=VALUE every resource carries and kill/ls require (default project=spotxpand; "
                             "runner, bake and check --ci use project=spotxpand-ci)")
    sub = ap.add_subparsers(dest="cmd", required=True)

    r = sub.add_parser("run", parents=[common], help="launch, run one command, pull results, terminate")
    r.add_argument("--type", dest="itype", required=True, help="e.g. g6e.xlarge, g6.xlarge")
    r.add_argument("--max-hours", type=float, required=True, help="hard lifetime; the instance self-terminates")
    r.add_argument("--max-usd", type=float, required=True, help="refuse if spot price x max-hours is over this")
    r.add_argument("--up", action="extend", nargs="+", default=[], help="local paths to rsync into ~/work/")
    r.add_argument("--up-from", action="extend", nargs="+", default=[], metavar="HOST:PATH",
                   help="stream a tree from another ssh host into ~/work/ (tar through this machine, no local copy)")
    r.add_argument("--sync", metavar="DIR", help="under ~/work: each finished checkpoint dir in it goes to --sync-to "
                   "while the command runs")
    r.add_argument("--sync-to", metavar="HOST:PATH", help="where --sync's checkpoints go (box to host, not staged here)")
    r.add_argument("--sync-every", type=float, default=30.0, metavar="MIN", help="minutes between syncs (default 30)")
    r.add_argument("--sync-ready", default="trainer_state.json", metavar="FILE",
                   help="a checkpoint dir counts as finished once it holds this (default trainer_state.json)")
    r.add_argument("--until", metavar="HH:MM", help="local time the box must be gone by: caps --max-hours")
    r.add_argument("--relaunches", type=int, default=0, help="if spot takes the box, relaunch this many times with "
                   "--resume-command and --sync-to's checkpoints relayed into ~/work, inside what's left of --max-usd")
    r.add_argument("--resume-command", help="the command for a relaunch (it finds the checkpoints in ~/work)")
    r.add_argument("--secret-from", action="extend", nargs="+", default=[], metavar="HOST:PATH=REMOTE_PATH",
                   help="pipe a secret file (e.g. an HF token) from an ssh host to ~/REMOTE_PATH on the box, mode 600; "
                        "never read, shown or logged here, never in ~/work")
    r.add_argument("--down", action="extend", nargs="+", default=[], help="paths under ~/work/ to pull back")
    r.add_argument("--out", type=Path, default=Path("spotxpand-out"), help="local dir for --down (per instance)")
    r.add_argument("--az", default=None, help="pin an availability zone (default: cheapest)")
    r.add_argument("--ami", default=None, help="AMI id (default: newest DLAMI PyTorch, Ubuntu)")
    r.add_argument("--ami-name", default=aws.DEFAULT_AMI_NAME)
    r.add_argument("--disk-gb", type=int, default=150)
    r.add_argument("--ssh-user", default="ubuntu")
    r.add_argument("--families", default="g6,g6e", help="allowed instance families (default g6,g6e)")
    r.add_argument("--deny", action="append", default=[], help="extra file globs to refuse uploading")
    r.add_argument("--poll", type=float, default=30.0, help="seconds between log polls")
    r.add_argument("--grace-min", type=float, default=8.0,
                   help="stop the command this many minutes before max-hours, to pull results")
    r.add_argument("--ledger", type=Path, default=None, help=f"default {ledger.DEFAULT_LEDGER}")
    r.add_argument("--dry-run", action="store_true", help="print the plan; Describe calls only")
    r.add_argument("command", nargs=argparse.REMAINDER, help="-- then the command to run in ~/work")

    l = sub.add_parser("ls", parents=[common], help="running tagged instances, uptime, est. cost")
    l.add_argument("--all-states", action="store_true", help="include terminated (recent)")

    k = sub.add_parser("kill", parents=[common], help="terminate tagged instances")
    k.add_argument("ids", nargs="*")
    k.add_argument("--all", action="store_true", help="every live instance carrying the tag")
    k.add_argument("--dry-run", action="store_true")

    c = sub.add_parser("check", parents=[common],
                       help="DryRun=True probes of every call a run makes (creates nothing)")
    c.add_argument("--type", dest="itype", default="g6e.xlarge")
    c.add_argument("--az", default=None)
    c.add_argument("--max-hours", type=float, default=1.0)
    c.add_argument("--max-usd", type=float, default=5.0)
    c.add_argument("--json", action="store_true", help="print the verdicts as JSON too")
    c.add_argument("--ci", action="store_true",
                   help="probe the CI calls: c7a/c7i on Ubuntu, tag project=spotxpand-ci unless --tag, bake's image calls")

    ci_common = argparse.ArgumentParser(add_help=False)
    ci_common.add_argument("--max-hours", type=float, default=None,
                           help="hard lifetime (default: runner 2, bake 1.5)")
    ci_common.add_argument("--max-usd", type=float, default=None,
                           help="refuse if spot price x max-hours is over this (default: runner $3, bake $2)")
    ci_common.add_argument("--az", default=None)
    ci_common.add_argument("--families", default=",".join(ci.CI_FAMILIES),
                           help=f"allowed instance families (default {','.join(ci.CI_FAMILIES)})")
    ci_common.add_argument("--ledger", type=Path, default=None)
    ci_common.add_argument("--dry-run", action="store_true", help="print the plan; Describe calls only")

    rn = sub.add_parser("runner", parents=[common, ci_common],
                        help="one CPU spot box as an ephemeral GitHub Actions runner: one job, then it halts")
    rn.add_argument("--type", dest="itype", default="c7a.8xlarge", help="c7a/c7i (default c7a.8xlarge)")
    rn.add_argument("--repo", required=True, help="OWNER/REPO the runner registers with")
    rn.add_argument("--labels", default="spot", help="custom labels, besides self-hosted,Linux,X64 (default spot)")
    rn.add_argument("--idle-min", type=float, default=20, help="halt if no job arrives in this many minutes")
    rn.add_argument("--ami", default=None, help="image id (default: the newest image `bake` made for the tag)")
    rn.add_argument("--want-version", default=None, help="refuse an image baked as any other --version")
    rn.add_argument("--version-cmd", default=None, help="shell command that prints the version to want")
    rn.add_argument("--detach", action="store_true", help="return once registered; the box halts on its own")

    bk = sub.add_parser("bake", parents=[common, ci_common],
                        help="build the runner image (Actions runner + your setup script); remove older ones")
    bk.add_argument("--type", dest="itype", default="c7a.4xlarge", help="builder type (default c7a.4xlarge)")
    bk.add_argument("--setup", type=Path, required=True,
                    help="your setup script: runs as root on the builder after the Actions runner is installed")
    bk.add_argument("--files", type=Path, default=None,
                    help="a directory uploaded with it ($SPOTXPAND_FILES on the builder)")
    bv = bk.add_mutually_exclusive_group(required=True)
    bv.add_argument("--version", dest="image_version", default=None,
                    help="what this image carries (tag spotxpand:version), e.g. your dependency pins")
    bv.add_argument("--version-cmd", default=None, help="shell command that prints the version")
    bk.add_argument("--keep-old", type=int, default=0, help="older images to keep besides the new one")

    au = sub.add_parser("autoscale", help="one tick: add spot runners if the PR queue would miss the deadline")
    au.add_argument("--config", type=Path, default=None, help="default ~/.spotxpand/autoscale.json "
                    "(written with enabled: false if missing)")
    au.add_argument("--ledger", type=Path, default=None)
    au.add_argument("--dry-run", action="store_true", help="print the decision; launch and terminate nothing")

    lg = sub.add_parser("ledger", parents=[common], help="print the local run ledger")
    lg.add_argument("--ledger", type=Path, default=None)
    lg.add_argument("--reconcile", action="store_true",
                    help="add end lines for launches without one (detached runners), from EC2 (Describe only)")
    return ap


def command_string(parts: list[str]) -> str:
    if parts and parts[0] == "--":
        parts = parts[1:]
    if not parts:
        raise GuardError("no command: put it after --")
    return parts[0] if len(parts) == 1 else shlex.join(parts)


def cmd_ls(ec2, key, value, all_states=False, out=None) -> int:
    out = out or sys.stdout
    states = aws.LIVE_STATES + (("terminated",) if all_states else ())
    insts = aws.tagged_instances(ec2, key, value, states=states)
    if not insts:
        print(f"no instances tagged {key}={value} in {aws.region_of(ec2)}", file=out)
        return 0
    prices: dict = {}
    print(f"{'instance':21} {'type':12} {'state':13} {'az':11} {'up h':>6} {'$/h':>7} {'est $':>7}  ip",
          file=out)
    total = 0.0
    for i in insts:
        t, az = i["InstanceType"], i.get("Placement", {}).get("AvailabilityZone", "?")
        if t not in prices:
            prices[t] = aws.spot_prices(ec2, t)
        ph = prices[t].get(az, 0.0)
        live = i["State"]["Name"] != "terminated"
        hours = utc_age_hours(i["LaunchTime"]) if live else 0.0
        est = hours * ph
        total += est
        print(f"{i['InstanceId']:21} {t:12} {i['State']['Name']:13} {az:11} {hours:6.2f} {ph:7.4f} "
              f"{est:7.2f}  {i.get('PublicIpAddress', '-')}", file=out)
    print(f"{len(insts)} instance(s), est. ${total:.2f} so far (spot price now x uptime)", file=out)
    return 0


def cmd_kill(ec2, key, value, ids, all_, out=None) -> int:
    out = out or sys.stdout
    if all_ == bool(ids):
        raise GuardError("give instance ids or --all (not both)")
    if all_:
        ids = [i["InstanceId"] for i in aws.tagged_instances(ec2, key, value)]
        if not ids:
            print("nothing to kill", file=out)
            return 0
    if ec2.dry_run:
        insts = aws.tagged_instances(ec2, key, value, ids=ids)
        from .guards import check_tagged
        check_tagged(insts, key, value)
        print("dry run: would terminate " + " ".join(ids), file=out)
        return 0
    done = aws.terminate(ec2, ids, key, value)
    print("terminating " + " ".join(done), file=out)
    return 0


def cmd_autoscale(a) -> int:
    import dataclasses
    import datetime as dt
    from . import autoscale as au
    cfg = au.load_config(a.config or au.CONFIG_PATH)
    with au.single() as mine:
        if not mine:
            au._log(au.LOG_PATH, f"{dt.datetime.now().astimezone():%Y-%m-%d %H:%M %Z} skipped: the last tick still runs")
            return 0
        act = cfg["enabled"] and not a.dry_run
        ec2 = aws.ec2_client(cfg["profile"], cfg["region"], dry_run=not act)   # Describe-only unless it may act

        def launch(n: int, max_usd: float, max_hours: float) -> list[str]:
            cwd = cfg.get("image_version_cwd")
            want = cfg.get("image_version") or ci.version_from(cfg.get("image_version_cmd"),
                                                               str(Path(cwd).expanduser()) if cwd else None)
            ids = []
            for _ in range(n):
                ra = dataclasses.replace(
                    ci.runner_args(cfg["runner_type"], max_hours, max_usd, tag=au.parse_tag(cfg["tag"]),
                                   families=cfg["families"], ledger_path=a.ledger),
                    command="(ci runner, autoscale)")
                res: dict = {}
                try:
                    ci.runner(ec2, ra, repo=cfg["repo"], labels=cfg["runner_labels"], idle_min=cfg["idle_min"],
                              want_version=want, detach=True, result=res)
                except GuardError as e:
                    say(f"refused: {e}")
                    break
                if "instance" in res:
                    ids.append(res["instance"])
            return ids

        st = au.tick(cfg, ec2=ec2, get=au.gh_json, launch=launch, now=dt.datetime.now(dt.timezone.utc),
                     dry_run=a.dry_run, ledger_path=a.ledger,
                     reconcile=lambda: ci.reconcile(a.ledger, lambda r: aws.ec2_client(cfg["profile"], r, True)))
        print(st["line"])
        return 1 if "error" in st else 0


def main(argv=None) -> int:
    a = parser().parse_args(argv)
    try:
        if a.cmd == "autoscale":
            return cmd_autoscale(a)
        if a.cmd in ("runner", "bake"):     # per-command defaults (parent options are shared objects)
            dh, du = (2.0, 3.0) if a.cmd == "runner" else (1.5, 2.0)
            a.max_hours = dh if a.max_hours is None else a.max_hours
            a.max_usd = du if a.max_usd is None else a.max_usd
        if a.cmd in ("runner", "bake") or (a.cmd == "check" and a.ci):
            if a.tag == DEFAULT_TAG:                           # the default tag: CI uses its own
                a.tag = ci.CI_TAG
        key, value = a.tag
        if a.cmd == "ledger":
            if a.reconcile:
                for row in ci.reconcile(a.ledger, lambda r: aws.ec2_client(a.profile, r, True)):
                    print("reconciled", row["instance"], row["hours"], row["est_usd"])
            for row in ledger.read(a.ledger):
                print(row)
            return 0
        if a.cmd == "runner":
            fams = tuple(f.strip() for f in a.families.split(",") if f.strip())
            ra = ci.runner_args(a.itype, a.max_hours, a.max_usd, tag=(key, value), az=a.az, ami_id=a.ami,
                                ledger_path=a.ledger, dry_run=a.dry_run, families=fams)
            want = a.want_version or ci.version_from(a.version_cmd)
            ec2 = aws.ec2_client(a.profile, a.region, a.dry_run)
            return ci.runner(ec2, ra, repo=a.repo, labels=a.labels, idle_min=a.idle_min, want_version=want,
                             detach=a.detach)
        if a.cmd == "bake":
            fams = tuple(f.strip() for f in a.families.split(",") if f.strip())
            version = a.image_version or ci.version_from(a.version_cmd)
            staged = ci.stage_bake(aws.STATE_DIR / "bake-stage", setup=a.setup, files=a.files, version=version)
            ba = ci.bake_args(a.itype, a.max_hours, a.max_usd, staged, tag=(key, value), az=a.az,
                              ledger_path=a.ledger, dry_run=a.dry_run, families=fams)
            ec2 = aws.ec2_client(a.profile, a.region, a.dry_run)
            return ci.bake(ec2, ba, version=version, keep_old=a.keep_old)
        if a.cmd == "run":
            ra = RunArgs(itype=a.itype, max_hours=a.max_hours, max_usd=a.max_usd,
                         command=command_string(a.command), up=a.up, up_from=a.up_from, secret_from=a.secret_from, down=a.down, tag_key=key, tag_value=value,
                         families=tuple(f.strip() for f in a.families.split(",") if f.strip()), az=a.az,
                         ami_id=a.ami, ami_name=a.ami_name, disk_gb=a.disk_gb, ssh_user=a.ssh_user, out=a.out,
                         ledger_path=a.ledger, poll_s=a.poll, grace_min=a.grace_min, deny=tuple(a.deny),
                         dry_run=a.dry_run, sync_dir=a.sync, sync_to=a.sync_to, sync_every_min=a.sync_every,
                         sync_ready=a.sync_ready)
            if a.relaunches and not (a.resume_command and a.sync_to):
                raise GuardError("--relaunches needs --resume-command and --sync/--sync-to")
            ec2 = aws.ec2_client(a.profile, a.region, a.dry_run)
            return run_with_resume(ec2, ra, relaunches=a.relaunches, resume_command=a.resume_command, until=a.until)
        if a.cmd == "check":
            import json
            from .check import DryRunOnlyEc2, run_check
            s = aws.session(a.profile, a.region)
            ec2 = DryRunOnlyEc2(s.client("ec2"), dry_run=False)
            extra = dict(ami_name=aws.UBUNTU_NOBLE, ami_owner=aws.UBUNTU_OWNER, families=ci.CI_FAMILIES,
                         bake_probes=True, disk_gb=60) if a.ci else {}
            itype = a.itype if not (a.ci and a.itype == "g6e.xlarge") else "c7a.8xlarge"
            res = run_check(ec2, itype=itype, az=a.az, max_hours=a.max_hours, max_usd=a.max_usd, tag_key=key,
                            tag_value=value, sts=s.client("sts"), **extra)
            if a.json:
                print(json.dumps(res, indent=1))
            return 0
        ec2 = aws.ec2_client(a.profile, a.region, a.cmd == "ls" or getattr(a, "dry_run", False))
        if a.cmd == "ls":
            if a.tag == DEFAULT_TAG:                         # the default: show the CI boxes too
                cmd_ls(ec2, key, value, a.all_states)
                return cmd_ls(ec2, *ci.CI_TAG, a.all_states)
            return cmd_ls(ec2, key, value, a.all_states)
        if a.cmd == "kill":
            return cmd_kill(ec2, key, value, a.ids, a.all)
    except GuardError as e:
        say(f"refused: {e}")
        return 2
    return 1


if __name__ == "__main__":
    sys.exit(main())
