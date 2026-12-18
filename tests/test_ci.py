import json
import os
import subprocess
import sys
from types import SimpleNamespace

import pytest

from conftest import FakeRemote
from spotxpand import aws, ci, ledger
from spotxpand.guards import GuardError

IP = lambda: "1.2.3.4\n"  # noqa: E731
TOKEN = "AABBCCDDEEFFREGTOKEN1234567890"
VERSION = "deps=c1793e8e"
REPO = "example-org/example-app"


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t

    def sleep(self, s):
        self.t += s


class FakeGh:
    """Stands in for subprocess.run of `gh ...`; records argv (which must never hold the token)."""

    def __init__(self, admin=True):
        self.calls, self.admin = [], admin

    def __call__(self, argv, **kw):
        self.calls.append(argv)
        out = ""
        if "registration-token" in " ".join(argv):
            out = TOKEN
        elif argv[-1] == ".permissions.admin":
            out = "true" if self.admin else "false"
        elif "select(.name" in " ".join(argv):
            out = "4242"
        return SimpleNamespace(returncode=0, stdout=out.encode(), stderr=b"")


def baked_image(fake_ec2, version=VERSION, iid="ami-ci1", created="2026-12-17T00:00:00.000Z"):
    img = {"ImageId": iid, "Name": "spotxpand-ci-old", "State": "available", "CreationDate": created,
           "RootDeviceName": "/dev/sda1",
           "Tags": [{"Key": "project", "Value": "spotxpand-ci"}, {"Key": ci.VERSION_TAG, "Value": version}],
           "BlockDeviceMappings": [{"DeviceName": "/dev/sda1", "Ebs": {"SnapshotId": f"snap-{iid}", "VolumeSize": 30}}]}
    fake_ec2.baked = fake_ec2.baked + [img]
    return img


def ci_prices(fake_ec2):
    fake_ec2.prices = {"us-west-2a": 0.55, "us-west-2b": 0.60}


# ------------------------------------------------------------------ secrets


def test_secret_never_prints():
    s = ci.Secret(TOKEN)
    assert TOKEN not in repr(s) and TOKEN not in str(s) and TOKEN not in f"{s}"
    assert s.scrub(f"x {TOKEN} y") == "x <token> y"


def test_registration_script_reads_token_from_stdin_only():
    sh = ci.registration_script(REPO, "spot-i-1", "spot", 20)
    assert "IFS= read -r ACTIONS_RUNNER_INPUT_TOKEN" in sh
    assert "--token" not in sh            # never in argv
    assert "--ephemeral" in sh and "--labels spot" in sh and "unset ACTIONS_RUNNER_INPUT_TOKEN" in sh
    assert "sudo shutdown -h now" in sh and "sleep 1200" in sh


# ------------------------------------------------------------------ runner


def test_runner_dry_run_is_read_only(guarded, fake_ec2, tmp_path, capsys):
    ci_prices(fake_ec2)
    baked_image(fake_ec2)
    gh = FakeGh()
    a = ci.runner_args("c7a.8xlarge", 2, 3, ledger_path=tmp_path / "l.jsonl", dry_run=True)
    assert ci.runner(guarded(True), a, repo=REPO, want_version=VERSION, ip_fetch=IP, gh_runner=gh) == 0
    assert all(n.startswith("describe_") for n in fake_ec2.names())
    assert all("-X" not in c for c in gh.calls), gh.calls      # no token minted in a dry run
    err = capsys.readouterr().err
    assert "ami-ci1" in err and "ephemeral" in err and "stdin" in err
    assert not (tmp_path / "l.jsonl").exists()


def test_runner_refuses_wrong_family(guarded, fake_ec2, tmp_path):
    a = ci.runner_args("g6e.xlarge", 2, 3, ledger_path=tmp_path / "l.jsonl", dry_run=True)
    with pytest.raises(GuardError):
        ci.runner(guarded(True), a, repo="r/r", ip_fetch=IP, gh_runner=FakeGh())


def test_runner_refuses_an_image_of_another_version(guarded, fake_ec2, tmp_path):
    ci_prices(fake_ec2)
    baked_image(fake_ec2, version="deps=old")
    a = ci.runner_args("c7a.8xlarge", 2, 3, ledger_path=tmp_path / "l.jsonl")
    with pytest.raises(GuardError, match="spotxpand bake"):
        ci.runner(guarded(False), a, repo="r/r", want_version=VERSION, ip_fetch=IP, gh_runner=FakeGh())
    assert "run_instances" not in fake_ec2.names()


def test_runner_lifecycle_token_only_on_stdin(guarded, fake_ec2, tmp_path, capsys):
    ci_prices(fake_ec2)
    baked_image(fake_ec2)
    sent = []

    class Box(FakeRemote):
        def ssh_secret(self, command, secret, timeout=300):
            sent.append((command, secret))
            fake_ec2.instances["i-new"]["State"] = {"Name": "terminated"}     # the job ran and the box halted
            return SimpleNamespace(returncode=0, stdout=f"registered (token {secret})".encode(), stderr=b"")

        def ssh(self, cmd, timeout=60, check=False):
            return SimpleNamespace(returncode=0, stdout=b"", stderr=b"")

    clk = Clock()
    gh = FakeGh()
    a = ci.runner_args("c7a.8xlarge", 2, 3, ledger_path=tmp_path / "l.jsonl")
    rc = ci.runner(guarded(False), a, repo=REPO, want_version=VERSION, ip_fetch=IP, gh_runner=gh,
                   remote_factory=Box, sleep=clk.sleep, clock=clk, poll_s=60)
    assert rc == 0
    assert sent and sent[0][1] == TOKEN and TOKEN not in sent[0][0]
    ud = fake_ec2.run_kwargs["UserData"]
    assert TOKEN not in ud and "shutdown -h +120" in ud
    assert "IamInstanceProfile" not in fake_ec2.run_kwargs
    assert fake_ec2.run_kwargs["MetadataOptions"] == {"HttpTokens": "required", "HttpPutResponseHopLimit": 1}
    assert {"Key": "project", "Value": "spotxpand-ci"} in fake_ec2.run_kwargs["TagSpecifications"][0]["Tags"]
    out = capsys.readouterr()
    assert TOKEN not in out.err + out.out
    assert TOKEN not in (tmp_path / "l.jsonl").read_text()
    assert any(c[:3] == ["gh", "api", "-X"] and "DELETE" in c for c in gh.calls)     # leftover removal
    assert all(TOKEN not in " ".join(c) for c in gh.calls)
    rows = ledger.read(tmp_path / "l.jsonl")
    assert [r["event"] for r in rows] == ["launch", "end"] and rows[-1]["kind"] == "ci-runner"
    assert rows[-1]["status"] == "terminated" and rows[-1]["est_usd"] is not None
    assert rows[0]["max_usd"] == 3                       # the launch row carries the cap the hold uses


def test_runner_registration_failure_terminates(guarded, fake_ec2, tmp_path):
    ci_prices(fake_ec2)
    baked_image(fake_ec2)

    class Box(FakeRemote):
        def ssh_secret(self, command, secret, timeout=300):
            return SimpleNamespace(returncode=1, stdout=b"", stderr=f"bad token {secret}".encode())

    clk = Clock()
    a = ci.runner_args("c7a.8xlarge", 2, 3, ledger_path=tmp_path / "l.jsonl")
    assert ci.runner(guarded(False), a, repo="r/r", ip_fetch=IP, gh_runner=FakeGh(), remote_factory=Box,
                     sleep=clk.sleep, clock=clk) == 1
    assert "terminate_instances" in fake_ec2.names()
    assert TOKEN not in (tmp_path / "l.jsonl").read_text()


def test_dry_run_reports_missing_admin(guarded, fake_ec2, tmp_path):
    ci_prices(fake_ec2)
    baked_image(fake_ec2)
    a = ci.runner_args("c7a.8xlarge", 2, 3, dry_run=True)
    assert ci.runner(guarded(True), a, repo="r/r", ip_fetch=IP, gh_runner=FakeGh(admin=False)) == 2


# ------------------------------------------------------------------ bake


@pytest.fixture
def setup(tmp_path):
    """A user's setup script and the files it uses."""
    sh = tmp_path / "setup.sh"
    sh.write_text('#!/bin/bash\nset -euo pipefail\ncp "$SPOTXPAND_FILES/tools.txt" /etc/tools.txt\n')
    files = tmp_path / "files"
    files.mkdir()
    (files / "tools.txt").write_text("make\n")
    return sh, files


def test_stage_bake(tmp_path, setup):
    sh, files = setup
    d = ci.stage_bake(tmp_path / "stage", setup=sh, files=files, version=VERSION)
    bake = (d / "bake.sh").read_text()
    assert 'bash -euo pipefail "$HERE/setup.sh"' in bake and 'SPOTXPAND_FILES="$HERE/files"' in bake
    assert f'SPOTXPAND_VERSION="{VERSION}"' in bake and "RUNNER_USER=ubuntu" in bake
    assert "__" not in bake                                   # every placeholder filled
    subprocess.run(["bash", "-n", str(d / "bake.sh")], check=True)
    assert (d / "setup.sh").read_text() == sh.read_text()
    assert (d / "files" / "tools.txt").read_text() == "make\n"
    assert json.loads((d / "manifest.json").read_text())["version"] == VERSION
    from spotxpand.guards import check_uploads
    check_uploads([d], home=str(tmp_path / "home"))           # passes the upload guard


def test_stage_bake_without_files(tmp_path, setup):
    d = ci.stage_bake(tmp_path / "stage", setup=setup[0], version="v1")
    assert (d / "files").is_dir() and not any((d / "files").iterdir())


@pytest.mark.parametrize("version", ["", "two\nlines", 'a"quote', "x" * 251])
def test_stage_bake_refuses_a_bad_version(tmp_path, setup, version):
    with pytest.raises(GuardError, match="version"):
        ci.stage_bake(tmp_path / "stage", setup=setup[0], version=version)


def test_stage_bake_refuses_missing_setup(tmp_path):
    with pytest.raises(GuardError, match="not found"):
        ci.stage_bake(tmp_path / "stage", setup=tmp_path / "nope.sh", version="v1")


def test_a_secret_in_the_bake_files_is_refused_at_upload(tmp_path, setup):
    sh, files = setup
    (files / ".env").write_text("TOKEN=x\n")
    d = ci.stage_bake(tmp_path / "stage", setup=sh, files=files, version="v1")
    from spotxpand.guards import check_uploads
    with pytest.raises(GuardError, match=".env"):
        check_uploads([d], home=str(tmp_path / "home"))


def test_version_from_a_command():
    assert ci.version_from("echo deps=abc") == "deps=abc"
    assert ci.version_from(None) is None
    with pytest.raises(GuardError, match="failed"):
        ci.version_from("exit 3")
    with pytest.raises(GuardError, match="one line"):
        ci.version_from("printf 'a\\nb\\n'")


def test_bake_makes_image_then_removes_old(guarded, fake_ec2, tmp_path, setup):
    ci_prices(fake_ec2)
    baked_image(fake_ec2, iid="ami-older")
    d = ci.stage_bake(tmp_path / "stage", setup=setup[0], files=setup[1], version=VERSION)

    class Box(FakeRemote):
        def ssh(self, cmd, timeout=60, check=False):
            self.events.append(("ssh", cmd))
            return SimpleNamespace(returncode=0, stdout=b"", stderr=b"")

    clk = Clock()
    a = ci.bake_args("c7a.2xlarge", 1.5, 2, d, ledger_path=tmp_path / "l.jsonl")
    assert ci.bake(guarded(False), a, version=VERSION, remote_factory=Box, sleep=clk.sleep, clock=clk) == 0
    names = fake_ec2.names()
    assert names.index("create_image") < names.index("terminate_instances")
    ci_kw = [kw for n, kw in fake_ec2.log if n == "create_image"][0]
    assert ci_kw["NoReboot"] is True
    assert {t["ResourceType"] for t in ci_kw["TagSpecifications"]} == {"image", "snapshot"}
    assert {"Key": ci.VERSION_TAG, "Value": VERSION} in ci_kw["TagSpecifications"][0]["Tags"]
    assert ci_kw["Name"].startswith("spotxpand-ci-")
    assert [kw["ImageId"] for n, kw in fake_ec2.log if n == "deregister_image"] == ["ami-older"]
    assert [kw["SnapshotId"] for n, kw in fake_ec2.log if n == "delete_snapshot"] == ["snap-ami-older"]
    assert [i["ImageId"] for i in fake_ec2.baked] == ["ami-baked1"]
    ev = Box.instances[0].events
    assert ("start", "sudo bash bake/bake.sh") in ev
    assert any(e[0] == "ssh" and "cloud-init clean" in e[1] for e in ev)
    assert ledger.read(tmp_path / "l.jsonl")[-1]["kind"] == "bake"


def test_bake_failure_keeps_old_images(guarded, fake_ec2, tmp_path, setup):
    ci_prices(fake_ec2)
    baked_image(fake_ec2, iid="ami-older")
    d = ci.stage_bake(tmp_path / "stage", setup=setup[0], files=setup[1], version=VERSION)
    clk = Clock()
    a = ci.bake_args("c7a.2xlarge", 1.5, 2, d, ledger_path=tmp_path / "l.jsonl")
    from functools import partial
    rc = ci.bake(guarded(False), a, version=VERSION, remote_factory=partial(FakeRemote, exit_code=1),
                 sleep=clk.sleep, clock=clk)
    assert rc == 1
    assert "create_image" not in fake_ec2.names() and "deregister_image" not in fake_ec2.names()
    assert "terminate_instances" in fake_ec2.names()


def test_bake_dry_run_read_only(guarded, fake_ec2, tmp_path, setup, capsys):
    ci_prices(fake_ec2)
    baked_image(fake_ec2, iid="ami-older")
    d = ci.stage_bake(tmp_path / "stage", setup=setup[0], files=setup[1], version=VERSION)
    a = ci.bake_args("c7a.2xlarge", 1.5, 2, d, dry_run=True)
    assert ci.bake(guarded(True), a, version=VERSION, ip_fetch=IP) == 0
    assert all(n.startswith("describe_") for n in fake_ec2.names())
    assert "would deregister ami-older" in capsys.readouterr().err


# ------------------------------------------------------------------ ledger reconcile + check --ci


def test_reconcile_detached_runner(fake_ec2, tmp_path):
    p = tmp_path / "l.jsonl"
    row = ledger.record(p, event="launch", kind="ci-runner", instance="i-d", type="c7a.8xlarge", region="us-west-2",
                        max_hours=2, est_usd=1.2, command="runner")
    launched = row["ts"].replace("T", " ").rstrip("Z")
    import datetime as dt
    end = (dt.datetime.strptime(launched, "%Y-%m-%d %H:%M:%S") + dt.timedelta(minutes=30)).strftime("%Y-%m-%d %H:%M:%S")
    fake_ec2.instances = {"i-d": {"InstanceId": "i-d", "State": {"Name": "terminated"},
                                  "StateTransitionReason": f"User initiated ({end} GMT)"}}
    added = ci.reconcile(p, lambda r: fake_ec2)
    assert len(added) == 1 and added[0]["hours"] == pytest.approx(0.5) and added[0]["est_usd"] == pytest.approx(0.3)
    assert added[0]["end_from"] == "ec2"
    assert ci.reconcile(p, lambda r: fake_ec2) == []          # idempotent


def test_reconcile_self_halted_box_ends_when_first_seen(fake_ec2, tmp_path):
    # an ephemeral runner halted itself after its job; EC2 said only "User initiated", the end row was null
    import datetime as dt
    p = tmp_path / "l.jsonl"
    row = ledger.record(p, event="launch", kind="ci-runner", instance="i-h", type="c7a.8xlarge", region="us-west-2",
                        max_hours=3.25, est_usd=2.038, command="(ci runner, autoscale)")
    t0 = dt.datetime.strptime(row["ts"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=dt.timezone.utc)
    fake_ec2.instances = {"i-h": {"InstanceId": "i-h", "State": {"Name": "terminated"},
                                  "StateTransitionReason": "User initiated"}}
    added = ci.reconcile(p, lambda r: fake_ec2, now=t0 + dt.timedelta(minutes=32))
    assert len(added) == 1 and added[0]["end_from"] == "seen"
    assert added[0]["hours"] == pytest.approx(32 / 60, abs=1e-4)
    assert added[0]["est_usd"] == pytest.approx(32 / 60 * 2.038 / 3.25, abs=1e-3)
    assert ci.reconcile(p, lambda r: fake_ec2, now=t0 + dt.timedelta(hours=1)) == []


def test_reconcile_seen_end_never_past_max_hours(fake_ec2, tmp_path):
    import datetime as dt
    p = tmp_path / "l.jsonl"
    row = ledger.record(p, event="launch", kind="ci-runner", instance="i-h", type="c7a.8xlarge", region="us-west-2",
                        max_hours=2, est_usd=1.2, command="runner")
    t0 = dt.datetime.strptime(row["ts"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=dt.timezone.utc)
    fake_ec2.instances = {"i-h": {"InstanceId": "i-h", "State": {"Name": "terminated"},
                                  "StateTransitionReason": "User initiated"}}
    added = ci.reconcile(p, lambda r: fake_ec2, now=t0 + dt.timedelta(hours=9))   # launchd was down all day
    assert added[0]["hours"] == 2 and added[0]["est_usd"] == pytest.approx(1.2)


def test_check_ci_probes_bake_calls_with_dryrun(fake_ec2):
    from spotxpand.check import DryRunOnlyEc2, run_check
    ci_prices(fake_ec2)
    fake_ec2.sg = {"GroupId": "sg-1", "GroupName": "spotxpand-ssh", "IpPermissions": []}
    seen = []

    def dry(name):
        def f(**kw):
            assert kw["DryRun"] is True
            seen.append(name)
            raise Exception("An error occurred (DryRunOperation)")
        return f

    for n in ("run_instances", "create_security_group", "authorize_security_group_ingress",
              "revoke_security_group_ingress", "import_key_pair", "create_tags", "create_image",
              "deregister_image", "delete_snapshot"):
        setattr(fake_ec2, n, dry(n))
    res = run_check(DryRunOnlyEc2(fake_ec2, dry_run=False), itype="c7a.8xlarge", az=None, max_hours=2, max_usd=3,
                    tag_key="project", tag_value="spotxpand-ci", families=ci.CI_FAMILIES, bake_probes=True,
                    ami_owner=aws.UBUNTU_OWNER, out=lambda m: None)
    assert {"create_image", "deregister_image", "delete_snapshot"} <= set(seen)
    assert all(r["verdict"] == "would succeed" for r in res)


def test_cli_ci_defaults_per_command(monkeypatch):
    from spotxpand import cli
    seen = {}
    monkeypatch.setattr(aws, "ec2_client", lambda *x: None)
    monkeypatch.setattr(ci, "runner", lambda ec2, ra, **kw: seen.setdefault("runner", ra) and 0)
    monkeypatch.setattr(ci, "stage_bake", lambda *a, **k: "staged")
    monkeypatch.setattr(ci, "bake", lambda ec2, ba, **kw: seen.setdefault("bake", ba) and 0)
    cli.main(["bake", "--dry-run", "--setup", "setup.sh", "--version", "v1"])
    cli.main(["runner", "--dry-run", "--repo", REPO])
    assert (seen["runner"].max_hours, seen["runner"].max_usd) == (2.0, 3.0)
    assert (seen["bake"].max_hours, seen["bake"].max_usd) == (1.5, 2.0)
    assert seen["runner"].tag_value == "spotxpand-ci" and seen["bake"].tag_value == "spotxpand-ci"


def test_bake_cleanup_denied_still_succeeds(guarded, fake_ec2, tmp_path, setup, capsys):
    ci_prices(fake_ec2)
    baked_image(fake_ec2, iid="ami-older")
    d = ci.stage_bake(tmp_path / "stage", setup=setup[0], files=setup[1], version=VERSION)

    def denied(**kw):
        raise Exception("An error occurred (UnauthorizedOperation) when calling DeregisterImage")

    fake_ec2.deregister_image = denied

    class Box(FakeRemote):
        def ssh(self, cmd, timeout=60, check=False):
            return SimpleNamespace(returncode=0, stdout=b"", stderr=b"")

    clk = Clock()
    a = ci.bake_args("c7a.2xlarge", 1.5, 2, d, ledger_path=tmp_path / "l.jsonl")
    assert ci.bake(guarded(False), a, version=VERSION, remote_factory=Box, sleep=clk.sleep, clock=clk) == 0
    assert "old images remain" in capsys.readouterr().err
