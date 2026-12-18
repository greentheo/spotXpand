"""CI on spot boxes: `spotxpand runner` (one ephemeral GitHub Actions runner, one job, gone) and
`spotxpand bake` (the image those runners boot from).

Secrets: the only one is the runner registration token. It is minted on this machine with `gh api`, held in
a `Secret` (whose repr is redacted), sent to the box on ssh stdin, read there into
ACTIONS_RUNNER_INPUT_TOKEN for config.sh, and never put in user-data (DescribeInstanceAttribute reads that),
argv, the ledger or a log. Output that passes through spotxpand is scrubbed of it as well.

The box holds no other credential: no instance profile, no PAT, no gh login. What the jobs need (toolchains,
caches, private dependencies as local git mirrors) goes into the image through your own setup script at bake time,
so a job never needs a token beyond its own GITHUB_TOKEN.
"""
from __future__ import annotations

import datetime as dt
import json
import re
import shlex
import shutil
import subprocess
import time
from pathlib import Path

from . import aws, ledger
from .guards import GuardError
from .run import RunArgs, connect, launch, plan, run, say

CI_TAG = ("project", "spotxpand-ci")
CI_FAMILIES = ("c7a", "c7i")
RUNNER_DIR = "/opt/actions-runner"
VERSION_TAG = "spotxpand:version"


def image_prefix(tag: tuple[str, str]) -> str:
    """Baked images are named <tag value>-<UTC stamp>, so each tag finds only its own images."""
    return f"{tag[1]}-"


class Secret:
    """A string that won't print itself."""

    def __init__(self, value: str):
        self._v = value

    def reveal(self) -> str:
        return self._v

    def scrub(self, text: str) -> str:
        return text.replace(self._v, "<token>") if self._v else text

    def __repr__(self):
        return "Secret(<redacted>)"

    __str__ = __repr__


# ---------------------------------------------------------------- GitHub (through the gh CLI)


def gh(args: list[str], runner=subprocess.run, check=True) -> str:
    r = runner(["gh", *args], capture_output=True, timeout=60)
    if check and r.returncode != 0:
        raise GuardError(f"gh {' '.join(args[:3])} failed: {r.stderr.decode(errors='replace').strip()[:300]}")
    return r.stdout.decode(errors="replace").strip()


def can_admin(repo: str, runner=subprocess.run) -> bool:
    """Read-only: does the gh login have admin on the repo (needed to mint registration tokens)?"""
    return gh(["api", f"repos/{repo}", "--jq", ".permissions.admin"], runner, check=False) == "true"


def registration_token(repo: str, runner=subprocess.run) -> Secret:
    """Mint a one-hour runner registration token. The value never leaves the returned Secret unless revealed."""
    tok = gh(["api", "-X", "POST", f"repos/{repo}/actions/runners/registration-token", "--jq", ".token"], runner)
    if not tok or " " in tok:
        raise GuardError("gh returned no registration token")
    return Secret(tok)


def remove_runner(repo: str, name: str, runner=subprocess.run) -> str:
    """Delete a leftover registration by name (an ephemeral runner removes itself after its job; one that never got
    a job stays registered, offline)."""
    ids = gh(["api", f"repos/{repo}/actions/runners", "--paginate", "--jq",
              f'.runners[] | select(.name == "{name}") | .id'], runner, check=False).split()
    for i in ids:
        gh(["api", "-X", "DELETE", f"repos/{repo}/actions/runners/{i}"], runner, check=False)
    return f"removed {len(ids)} leftover registration(s)" if ids else "no leftover registration"


# ---------------------------------------------------------------- image version (what the image must carry)


def version_from(cmd: str | None, cwd: str | None = None, runner=subprocess.run) -> str | None:
    """The image version a shell command prints (e.g. the dependency pins of your main branch), or None."""
    if not cmd:
        return None
    r = runner(["bash", "-c", cmd], capture_output=True, timeout=60, cwd=cwd)
    out = r.stdout.decode(errors="replace").strip()
    if r.returncode != 0 or not out:
        raise GuardError(f"version command failed ({r.returncode}): {r.stderr.decode(errors='replace').strip()[:200]}")
    if len(out) > 250 or "\n" in out:
        raise GuardError("version command must print one line of at most 250 characters (an EC2 tag value)")
    return out


# ---------------------------------------------------------------- runner


def registration_script(repo: str, name: str, labels: str, idle_min: float) -> str:
    """Runs on the box as the ssh user. The token arrives on stdin; config.sh reads ACTIONS_RUNNER_INPUT_TOKEN."""
    idle_s = int(idle_min * 60)
    run_then_halt = "./run.sh > runner.log 2>&1; sudo shutdown -h now"
    idle_watch = (f"sleep {idle_s}; ls _diag/Worker_*.log >/dev/null 2>&1 || "
                  f"{{ echo 'spotxpand: no job in {idle_min:g} min, halting' >> runner.log; sudo shutdown -h now; }}")
    return "\n".join([
        "set -e",
        f"cd {RUNNER_DIR}",
        "IFS= read -r ACTIONS_RUNNER_INPUT_TOKEN",
        "export ACTIONS_RUNNER_INPUT_TOKEN",
        f"./config.sh --unattended --ephemeral --replace --url https://github.com/{repo} "
        f"--name {shlex.quote(name)} --labels {shlex.quote(labels)} --work _work > config.log 2>&1 "
        "|| { tail -5 config.log; exit 1; }",
        "unset ACTIONS_RUNNER_INPUT_TOKEN",
        f"setsid nohup bash -c {shlex.quote(run_then_halt)} > /dev/null 2>&1 < /dev/null &",
        f"setsid nohup bash -c {shlex.quote(idle_watch)} > /dev/null 2>&1 < /dev/null &",
        "echo registered",
    ])


def runner_args(itype, max_hours, max_usd, *, tag=CI_TAG, az=None, ami_id=None, ledger_path=None,
                dry_run=False, families=CI_FAMILIES) -> RunArgs:
    return RunArgs(itype=itype, max_hours=max_hours, max_usd=max_usd, command="(ci runner)", tag_key=tag[0],
                   tag_value=tag[1], families=tuple(families), az=az, ami_id=ami_id, ami_name=image_prefix(tag) + "*",
                   ami_owner="self", ami_tags=None if ami_id else {tag[0]: tag[1]}, disk_gb=0, kind="ci-runner",
                   ledger_path=ledger_path, dry_run=dry_run)


def check_version(ami: dict, want: str) -> None:
    have = next((t["Value"] for t in ami.get("Tags", []) if t["Key"] == VERSION_TAG), None)
    if have != want:
        raise GuardError(f"image {ami['ImageId']} was baked as version {have!r}, not {want!r}; "
                         "run `spotxpand bake` first")


def runner(ec2, a: RunArgs, *, repo: str, labels: str = "spot", idle_min: float = 20, want_version: str | None = None,
           detach: bool = False, ip_fetch=None, gh_runner=subprocess.run, remote_factory=None, sleep=time.sleep,
           clock=time.time, poll_s: float = 60, result: dict | None = None) -> int:
    """Launch one box, register it as an ephemeral runner, and (unless detach) wait until it has terminated.
    `result` (if given) gets the instance id once launched."""
    p = plan(ec2, a, ip_fetch)
    if want_version:
        check_version(p.ami, want_version)
    name_hint = "spot-<instance-id>"
    say("runner plan\n" + "\n".join("  " + l for l in [
        f"{a.itype} in {p.az}: spot ${p.spot:.4f}/h; estimate ${p.estimate.total_usd:.2f} for the {a.max_hours:g} h "
        f"cap (limit ${a.max_usd:.2f}); MaxPrice ${p.max_bid:.4f}/h",
        f"image {p.ami['ImageId']} {p.ami.get('Name', '')}" + (f", version {want_version}" if want_version else ""),
        f"repo {repo}; runner {name_hint}; labels self-hosted, Linux, X64, {labels}; --ephemeral (one job)",
        f"halts after its job, after {idle_min:g} min with no job, or at {a.max_hours:g} h (user-data timer)",
        "registration token: minted here at boot, sent on ssh stdin; not in user-data, argv or any log",
        f"no instance profile; IMDSv2, hop limit 1; SSH only from {p.ip}/32",
        f"tags {a.tag_key}={a.tag_value}; then " + ("detach (ledger --reconcile fills the end)" if detach
                                                    else "wait for termination, remove any leftover registration"),
    ]))
    if a.dry_run:
        ok = can_admin(repo, gh_runner)
        say(f"gh login can mint registration tokens for {repo}: {'yes' if ok else 'NO'}")
        say("dry run: stopping here (only Describe calls and a read-only gh api call were made)")
        return 0 if ok else 2

    iid, key_path, t0 = launch(ec2, p, a, clock)
    if result is not None:
        result["instance"] = iid
    name = f"spot-{iid}"
    status, exit_code = "error", None
    try:
        r = connect(ec2, iid, key_path, a, **({"remote_factory": remote_factory} if remote_factory else {}),
                    sleep=sleep)
        boot_s = round(clock() - t0, 1)
        tok = registration_token(repo, gh_runner)
        res = r.ssh_secret(registration_script(repo, name, labels, idle_min), tok.reveal())
        out = tok.scrub((res.stdout + res.stderr).decode(errors="replace")).strip()
        del tok
        if res.returncode != 0 or "registered" not in out:
            raise RuntimeError(f"runner registration failed: {out[-500:]}")
        say(f"{name} registered (boot {boot_s / 60:.1f} min); waiting for one job")
        if detach:
            status = "detached"
            say(f"detached: {iid} halts itself; `spotxpand ledger --reconcile` records its end")
            return 0
        status = wait_gone(ec2, iid, r, t0 + a.max_hours * 3600 + 600, sleep, clock, poll_s)
        exit_code = 0 if status == "terminated" else None
    except KeyboardInterrupt:
        status = "interrupted-by-user"
    except Exception as e:
        say(f"error: {type(e).__name__}: {e}")
    finally:
        if status != "detached":        # a registered, detached box halts on its own; anything else ends here
            _finish(ec2, a, p, iid, t0, clock, status, exit_code, repo, name, gh_runner)
    return 0 if status == "terminated" else 1


def _finish(ec2, a, p, iid, t0, clock, status, exit_code, repo, name, gh_runner):
    try:
        aws.terminate(ec2, [iid], a.tag_key, a.tag_value)
    except Exception as e:
        say(f"terminate {iid}: {e} (it halts itself at max-hours; `spotxpand kill {iid}`)")
    say(remove_runner(repo, name, gh_runner))
    hours = (clock() - t0) / 3600.0
    ledger.record(a.ledger_path, event="end", kind=a.kind, instance=iid, type=a.itype, region=p.region, az=p.az,
                  max_hours=a.max_hours, hours=round(hours, 4), spot_usd_per_hour=p.spot,
                  est_usd=round(hours * p.estimate.usd_per_hour, 4), command=f"runner {repo} {name}",
                  exit_code=exit_code, status=status)
    say(f"{status}: {hours * 60:.1f} min wall, est ${hours * p.estimate.usd_per_hour:.2f}")


def wait_gone(ec2, iid, r, deadline, sleep, clock, poll_s) -> str:
    """Poll until the box has halted (job done, idle, or timer); stream new runner.log lines on the way."""
    seen = 0
    while True:
        i = aws.tagged_instances(ec2, "", "", ids=[iid])
        state = i[0]["State"]["Name"] if i else "terminated"
        if state in ("shutting-down", "terminated"):
            return "terminated"
        if clock() > deadline:
            say("past max-hours and still up: terminating")
            return "time-cap"
        try:
            res = r.ssh(f"tail -n +{seen + 1} {RUNNER_DIR}/runner.log 2>/dev/null", timeout=30)
            lines = res.stdout.decode(errors="replace").splitlines()
            for line in lines:
                say("runner: " + line)
            seen += len(lines)
        except Exception:
            pass
        sleep(poll_s)


# ---------------------------------------------------------------- bake


BAKE_SH = r"""#!/bin/bash
# spotxpand bake: an Ubuntu image for ephemeral GitHub Actions runners. Runs as root on the builder.
set -euo pipefail
HERE=$(cd "$(dirname "$0")" && pwd)
export DEBIAN_FRONTEND=noninteractive
apt-get update -q
apt-get install -y -q git curl jq unzip rsync ca-certificates

# the Actions runner, latest release
RV=$(curl -fsSL https://api.github.com/repos/actions/runner/releases/latest | jq -r .tag_name | sed 's/^v//')
mkdir -p __RUNNER__ && cd __RUNNER__
curl -fsSL -o r.tgz "https://github.com/actions/runner/releases/download/v${RV}/actions-runner-linux-x64-${RV}.tar.gz"
tar xzf r.tgz && rm r.tgz
./bin/installdependencies.sh

# your setup script, as root, from its own file (inline bash -c quoting is how specs get split)
export RUNNER_DIR=__RUNNER__ RUNNER_USER=__USER__ SPOTXPAND_FILES="$HERE/files" SPOTXPAND_VERSION="__VERSION__"
cd "$HERE"
bash -euo pipefail "$HERE/setup.sh"
chown -R __USER__:__USER__ __RUNNER__
echo "{\"runner\": \"$RV\", \"baked\": \"$(date -u +%FT%TZ)\", \"version\": \"__VERSION__\"}" > /etc/spotxpand-bake.json
cat /etc/spotxpand-bake.json
echo BAKE OK
"""

FINISH_SH = """set -e
sudo rm -rf ~/work /tmp/bin
sudo cloud-init clean --logs
sudo rm -f /root/.bash_history ~/.bash_history
sync
"""


def stage_bake(dest: Path, *, setup: Path, version: str, files: Path | None = None, user: str = "ubuntu") -> Path:
    """The upload for a bake: bake.sh, your setup script, and (optionally) a directory of files it uses, as
    bake/files/ ($SPOTXPAND_FILES on the builder). The upload guard checks every file before launch."""
    setup = Path(setup).expanduser()
    if not setup.is_file():
        raise GuardError(f"setup script {setup} not found")
    if not version or len(version) > 250 or "\n" in version or '"' in version or "\\" in version:
        raise GuardError("--version must be one line of at most 250 characters without quotes (an EC2 tag value)")
    d = dest / "bake"
    if d.exists():
        shutil.rmtree(d)
    d.mkdir(parents=True)
    if files is not None:
        files = Path(files).expanduser()
        if not files.is_dir():
            raise GuardError(f"--files {files} is not a directory")
        shutil.copytree(files, d / "files", symlinks=True)
    else:
        (d / "files").mkdir()
    shutil.copy2(setup, d / "setup.sh")
    text = BAKE_SH
    for k, v in {"__RUNNER__": RUNNER_DIR, "__USER__": user, "__VERSION__": version}.items():
        text = text.replace(k, v)
    (d / "bake.sh").write_text(text)
    (d / "manifest.json").write_text(json.dumps({"version": version, "setup": setup.name}, indent=1))
    return d


def bake_args(itype, max_hours, max_usd, staged: Path, *, tag=CI_TAG, az=None, ledger_path=None,
              dry_run=False, families=CI_FAMILIES) -> RunArgs:
    return RunArgs(itype=itype, max_hours=max_hours, max_usd=max_usd, command="sudo bash bake/bake.sh",
                   up=[str(staged)], tag_key=tag[0], tag_value=tag[1], families=tuple(families), az=az,
                   ami_name=aws.UBUNTU_NOBLE, ami_owner=aws.UBUNTU_OWNER, disk_gb=60, kind="bake",
                   ledger_path=ledger_path, grace_min=5, poll_s=30, dry_run=dry_run,
                   out=aws.STATE_DIR / "bake-logs")


def make_image(tag, version: str, sleep=time.sleep, clock=time.time, timeout_s=2400, result=None):
    """The after-step of a bake: tidy the box, CreateImage (no reboot: a reboot would drop the self-halt timers),
    wait until it is available."""
    def after(ec2, iid, r):
        r.ssh(FINISH_SH, check=True)
        name = image_prefix(tag) + dt.datetime.now(dt.timezone.utc).strftime("%Y%m%d-%H%M%S")
        tags = [{"Key": tag[0], "Value": tag[1]}, {"Key": VERSION_TAG, "Value": version},
                {"Key": "Name", "Value": name}]
        img = ec2.create_image(InstanceId=iid, Name=name, NoReboot=True,
                               Description="spotxpand bake: ephemeral Actions runner",
                               TagSpecifications=[{"ResourceType": "image", "Tags": tags},
                                                  {"ResourceType": "snapshot", "Tags": tags}])["ImageId"]
        say(f"creating {img} ({name})")
        end = clock() + timeout_s
        while True:
            im = ec2.describe_images(ImageIds=[img])["Images"]
            state = im[0]["State"] if im else "pending"
            if state == "available":
                break
            if state in ("failed", "invalid", "error") or clock() > end:
                raise RuntimeError(f"image {img} is {state}")
            sleep(20)
        say(f"{img} available")
        if result is not None:
            result["image"] = img
    return after


def cleanup_images(ec2, tag, keep: list[str], dry_run=False) -> list[str]:
    """Deregister our older images (owner self, tag, name prefix) and delete their snapshots."""
    imgs = ec2.describe_images(Owners=["self"], Filters=[{"Name": f"tag:{tag[0]}", "Values": [tag[1]]},
                                                         {"Name": "name", "Values": [image_prefix(tag) + "*"]}])["Images"]
    gone = []
    for im in imgs:
        if im["ImageId"] in keep:
            continue
        snaps = [b["Ebs"]["SnapshotId"] for b in im.get("BlockDeviceMappings", []) if b.get("Ebs", {}).get("SnapshotId")]
        if dry_run:
            say(f"would deregister {im['ImageId']} {im.get('Name')} and delete {', '.join(snaps) or 'no snapshot'}")
            continue
        ec2.deregister_image(ImageId=im["ImageId"])
        for s in snaps:
            ec2.delete_snapshot(SnapshotId=s)
        gone.append(im["ImageId"])
        say(f"deregistered {im['ImageId']}, deleted {', '.join(snaps) or 'no snapshot'}")
    return gone


def bake(ec2, a: RunArgs, *, version: str, keep_old: int = 0, ip_fetch=None, remote_factory=None,
         sleep=time.sleep, clock=time.time) -> int:
    result: dict = {}
    kw = {"remote_factory": remote_factory} if remote_factory else {}
    rc = run(ec2, a, ip_fetch=ip_fetch, on_success=make_image((a.tag_key, a.tag_value), version, sleep, clock,
                                                              result=result),
             sleep=sleep, clock=clock, **kw)
    if a.dry_run:
        say(f"version to bake: {version}")
        cleanup_images(ec2, (a.tag_key, a.tag_value), keep=[], dry_run=True)
        return rc
    if rc != 0 or "image" not in result:
        say("bake failed: no image made; old images left as they are")
        return rc or 1
    imgs = ec2.describe_images(Owners=["self"], Filters=[{"Name": f"tag:{a.tag_key}", "Values": [a.tag_value]},
                                                         {"Name": "name", "Values": [image_prefix((a.tag_key, a.tag_value)) + "*"]}])["Images"]
    newest = [i["ImageId"] for i in sorted(imgs, key=lambda i: i["CreationDate"], reverse=True)][:1 + keep_old]
    try:
        cleanup_images(ec2, (a.tag_key, a.tag_value), keep=list({result["image"], *newest}))
    except Exception as e:      # the new image stands; old ones wait for the next bake or a hand clean-up
        say(f"WARNING: removing older images failed ({e}); {result['image']} is ready, old images remain")
    say(f"baked {result['image']}")
    return 0


# ---------------------------------------------------------------- ledger reconcile


_WHEN = re.compile(r"\((\d{4}-\d\d-\d\d \d\d:\d\d:\d\d) GMT\)")


def reconcile(path, ec2_for_region, runner_names=True, now: dt.datetime | None = None) -> list[dict]:
    """End lines for launches that have none (detached runners), from EC2's record of when each terminated.

    EC2 stamps the time only on an API terminate ("User initiated (... GMT)"); a box that halts itself gets a bare
    "User initiated". Then the end is when we first saw it terminated (`now`): high by at most one tick, never null,
    and never past the launch's own max_hours."""
    now = (now or dt.datetime.now(dt.timezone.utc)).astimezone(dt.timezone.utc).replace(tzinfo=None)
    rows = ledger.read(path)
    ended = {r["instance"] for r in rows if r.get("event") == "end"}
    added = []
    for r in rows:
        if r.get("event") != "launch" or r["instance"] in ended:
            continue
        ec2 = ec2_for_region(r["region"])
        inst = aws.tagged_instances(ec2, "", "", ids=[r["instance"]])
        if not inst or inst[0]["State"]["Name"] != "terminated":
            continue
        m = _WHEN.search(inst[0].get("StateTransitionReason", ""))
        start = dt.datetime.strptime(r["ts"], "%Y-%m-%dT%H:%M:%SZ")
        end = dt.datetime.strptime(m.group(1), "%Y-%m-%d %H:%M:%S") if m else now
        if r.get("max_hours"):
            end = min(end, start + dt.timedelta(hours=r["max_hours"]))
        hours = max(0.0, (end - start).total_seconds() / 3600)
        per_h = (r.get("est_usd") or 0) / (r.get("max_hours") or 1)
        added.append(ledger.record(path, event="end", kind=r.get("kind"), instance=r["instance"], type=r["type"],
                                   region=r["region"], az=r.get("az"), max_hours=r.get("max_hours"),
                                   hours=round(hours, 4), spot_usd_per_hour=r.get("spot_usd_per_hour"),
                                   est_usd=round(hours * per_h, 4), command=r.get("command"), status="reconciled",
                                   end_from="ec2" if m else "seen"))
    return added
