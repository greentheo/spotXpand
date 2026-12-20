import io
import json
import pathlib
from functools import partial

import pytest

from conftest import FakeEc2, FakeRemote, inst
from spotxpand import aws, cli, guards, ledger
from spotxpand.guards import (GuardError, check_cost, check_instance_type, check_remote_listing, check_uploads,
                              estimate_cost, max_spot_bid, split_host_path)
from spotxpand.run import RunArgs, run

IP = lambda: "1.2.3.4\n"  # noqa: E731


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t

    def sleep(self, s):
        self.t += s


def args(tmp_path, **kw):
    base = dict(itype="g6e.xlarge", max_hours=1.0, max_usd=5.0, command="python train.py",
                ledger_path=tmp_path / "ledger.jsonl", out=tmp_path / "out")
    base.update(kw)
    return RunArgs(**base)


# ------------------------------------------------------------------ dry run


def test_dry_run_calls_only_describe(guarded, fake_ec2, tmp_path, capsys):
    ec2 = guarded(True)
    assert run(ec2, args(tmp_path, dry_run=True), ip_fetch=IP) == 0
    assert fake_ec2.names(), "the plan made no calls"
    assert all(n.startswith("describe_") for n in fake_ec2.names()), fake_ec2.names()
    err = capsys.readouterr().err
    assert "us-west-2b" in err and "ami-new" in err and "dry run" in err
    assert "shutdown -h +60" in err
    assert not (tmp_path / "ledger.jsonl").exists()


def test_dry_run_client_refuses_mutations(guarded):
    ec2 = guarded(True)
    for name in ("run_instances", "terminate_instances", "create_security_group", "import_key_pair",
                 "authorize_security_group_ingress"):
        with pytest.raises(GuardError):
            getattr(ec2, name)()


def test_dry_run_kill_does_not_terminate(guarded, fake_ec2):
    fake_ec2.instances = {"i-a": inst("i-a")}
    out = io.StringIO()
    assert cli.cmd_kill(guarded(True), "project", "spotxpand", ["i-a"], False, out) == 0
    assert "would terminate i-a" in out.getvalue()
    assert "terminate_instances" not in fake_ec2.names()


def test_dry_run_picks_cheapest_usable_az(guarded, fake_ec2, tmp_path, capsys):
    # 2d is cheapest but not offered for the type; 2b is the cheapest usable one
    fake_ec2.prices = {"us-west-2a": 1.85, "us-west-2b": 1.69, "us-west-2d": 0.5}
    run(guarded(True), args(tmp_path, dry_run=True), ip_fetch=IP)
    assert "AZ us-west-2b" in capsys.readouterr().err


# ------------------------------------------------------------------ cost guard


def test_cost_estimate_includes_disk():
    e = estimate_cost(1.5, 2, disk_gb=730)
    assert e.disk_usd_per_hour == pytest.approx(0.08)
    assert e.total_usd == pytest.approx((1.5 + 0.08) * 2)


def test_cost_guard_refuses_over_cap():
    with pytest.raises(GuardError, match="over --max-usd"):
        check_cost(estimate_cost(1.5, 4), 5.0)
    check_cost(estimate_cost(1.5, 3), 5.0)  # 4.5 fits


@pytest.mark.parametrize("hours,usd", [(0, 5), (-1, 5)])
def test_cost_guard_rejects_nonsense(hours, usd):
    with pytest.raises(GuardError):
        estimate_cost(1.5, hours)


def test_run_over_cap_launches_nothing(guarded, fake_ec2, tmp_path):
    ec2 = guarded(False)
    with pytest.raises(GuardError, match="over --max-usd"):
        run(ec2, args(tmp_path, max_hours=4, max_usd=5), ip_fetch=IP)
    assert "run_instances" not in fake_ec2.names()
    assert all(n.startswith("describe_") for n in fake_ec2.names())


def test_cli_over_cap_exits_2(monkeypatch, fake_ec2, tmp_path):
    monkeypatch.setattr(aws, "ec2_client", lambda p, r, d: aws.GuardedEc2(fake_ec2, d))
    monkeypatch.setattr(aws, "my_ip", lambda fetch=None: "1.2.3.4")
    rc = cli.main(["run", "--type", "g6e.xlarge", "--max-hours", "10", "--max-usd", "5",
                   "--ledger", str(tmp_path / "l.jsonl"), "--", "python", "train.py"])
    assert rc == 2
    assert "run_instances" not in fake_ec2.names()


def test_max_bid_keeps_full_run_under_cap():
    bid = max_spot_bid(5.0, 1.0, disk_gb=150)
    assert estimate_cost(bid, 1.0, 150).total_usd == pytest.approx(5.0)


# ------------------------------------------------------------------ tag / type guards


@pytest.mark.parametrize("t", ["p5.48xlarge", "g5.xlarge", "g6exlarge", "t3.micro"])
def test_type_guard_refuses_other_families(t):
    with pytest.raises(GuardError):
        check_instance_type(t)


def test_type_guard_allows_g6_g6e():
    check_instance_type("g6.xlarge")
    check_instance_type("g6e.2xlarge")


def test_kill_refuses_untagged(guarded, fake_ec2):
    fake_ec2.instances = {"i-a": inst("i-a"), "i-x": inst("i-x", tagged=False)}
    with pytest.raises(GuardError, match="without tag"):
        cli.cmd_kill(guarded(False), "project", "spotxpand", ["i-a", "i-x"], False, io.StringIO())
    assert "terminate_instances" not in fake_ec2.names()


def test_kill_unknown_id_refused(guarded, fake_ec2):
    with pytest.raises(GuardError, match="no such"):
        cli.cmd_kill(guarded(False), "project", "spotxpand", ["i-nope"], False, io.StringIO())


def test_kill_all_only_tagged(guarded, fake_ec2):
    fake_ec2.instances = {"i-a": inst("i-a"), "i-b": inst("i-b"), "i-x": inst("i-x", tagged=False)}
    cli.cmd_kill(guarded(False), "project", "spotxpand", [], True, io.StringIO())
    killed = [kw for n, kw in fake_ec2.log if n == "terminate_instances"][0]["InstanceIds"]
    assert sorted(killed) == ["i-a", "i-b"]
    assert fake_ec2.instances["i-x"]["State"]["Name"] == "running"


def test_kill_needs_ids_or_all(guarded):
    with pytest.raises(GuardError):
        cli.cmd_kill(guarded(False), "project", "spotxpand", [], False, io.StringIO())


def test_ls_shows_tagged_with_cost(guarded, fake_ec2):
    fake_ec2.instances = {"i-a": inst("i-a", hours=2.0), "i-x": inst("i-x", tagged=False)}
    out = io.StringIO()
    cli.cmd_ls(guarded(True), "project", "spotxpand", out=out)
    text = out.getvalue()
    assert "i-a" in text and "i-x" not in text
    assert "3.38" in text  # 2.0 h x $1.69 in us-west-2b
    assert all(n.startswith("describe_") for n in fake_ec2.names())


def test_run_params_tag_and_terminate_everything():
    ami = {"ImageId": "ami-1", "RootDeviceName": "/dev/sda1"}
    p = aws.run_params(ami=ami, itype="g6e.xlarge", subnet="s", sg="sg", key_name="k", user_data_text="x",
                       tags={"project": "spotxpand"}, disk_gb=150, max_bid=4.98)
    kinds = {t["ResourceType"] for t in p["TagSpecifications"]}
    assert kinds == {"instance", "volume", "network-interface"}
    for t in p["TagSpecifications"]:
        assert {"Key": "project", "Value": "spotxpand"} in t["Tags"]
    assert p["InstanceInitiatedShutdownBehavior"] == "terminate"
    so = p["InstanceMarketOptions"]["SpotOptions"]
    assert so["InstanceInterruptionBehavior"] == "terminate" and so["SpotInstanceType"] == "one-time"
    assert so["MaxPrice"] == "4.9800"
    assert p["BlockDeviceMappings"][0]["Ebs"]["DeleteOnTermination"] is True


def test_user_data_self_terminates():
    ud = aws.user_data(1.5)
    assert "shutdown -h +90" in ud
    assert "systemd-run --on-active=92min" in ud
    assert "authorized_keys" not in ud
    assert "authorized_keys" in aws.user_data(1, pub="ssh-ed25519 AAAA x")


def test_sg_only_current_ip(fake_ec2):
    fake_ec2.sg = {"GroupId": "sg-1", "IpPermissions": [
        {"IpProtocol": "tcp", "FromPort": 22, "ToPort": 22, "IpRanges": [{"CidrIp": "192.0.2.1/32"}]},
        {"IpProtocol": "tcp", "FromPort": 22, "ToPort": 22, "IpRanges": [{"CidrIp": "0.0.0.0/0"}]}]}
    aws.ensure_ssh_only_from(fake_ec2, "vpc-1", "1.2.3.4", {"project": "spotxpand"})
    revoked = [kw for n, kw in fake_ec2.log if n == "revoke_security_group_ingress"][0]["IpPermissions"]
    assert {r["IpRanges"][0]["CidrIp"] for r in revoked} == {"192.0.2.1/32", "0.0.0.0/0"}
    added = [kw for n, kw in fake_ec2.log if n == "authorize_security_group_ingress"][0]["IpPermissions"]
    assert added[0]["IpRanges"][0]["CidrIp"] == "1.2.3.4/32" and added[0]["FromPort"] == 22


def test_my_ip_rejects_private():
    with pytest.raises(GuardError):
        aws.my_ip(lambda: "10.0.0.1")
    assert aws.my_ip(IP) == "1.2.3.4"


# ------------------------------------------------------------------ upload guard


@pytest.mark.parametrize("rel", [".env", "sub/.env.local", "keys/id_ed25519", "x/server.pem", ".ssh/config",
                                 "repo/.git/config", "a/credentials", "b/.netrc"])
def test_upload_guard_refuses(tmp_path, rel):
    root = tmp_path / "proj"
    f = root / rel
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text("x")
    (root / "train.py").write_text("print(1)")
    with pytest.raises(GuardError, match="refusing to upload"):
        check_uploads([root], home=str(tmp_path / "home"))


DENY_TXT = """# my own rules
private/
data/eval/holdout     # a held-out set
secrets.yaml
"""


@pytest.mark.parametrize("rel", ["private/notes.md", "data/eval/holdout/dev.jsonl", "conf/secrets.yaml"])
def test_deny_file_adds_dirs_subpaths_and_globs(tmp_path, monkeypatch, rel):
    deny = tmp_path / "deny.txt"
    deny.write_text(DENY_TXT)
    root = tmp_path / "proj"
    f = root / rel
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text("x")
    check_uploads([root], home=str(tmp_path / "home"))        # no deny file yet: allowed
    monkeypatch.setattr(guards, "DENY_FILE", deny)
    with pytest.raises(GuardError, match="refusing to upload"):
        check_uploads([root], home=str(tmp_path / "home"))
    with pytest.raises(GuardError, match="refusing to relay"):
        check_remote_listing("h:/home/u/proj", [str(pathlib.Path("/home/u/proj") / rel)])


def test_deny_file_rules_parse(tmp_path):
    deny = tmp_path / "deny.txt"
    deny.write_text(DENY_TXT)
    dirs, globs, subs = guards.deny_rules(deny)
    assert "private" in dirs and "secrets.yaml" in globs and "data/eval/holdout" in subs
    assert ".ssh" in dirs and ".env" in globs                 # the built-ins stay


def test_upload_guard_allows_clean_tree(tmp_path):
    root = tmp_path / "proj"
    (root / "data").mkdir(parents=True)
    (root / "data" / "train.jsonl").write_text("{}")
    (root / "train.py").write_text("print(1)")
    assert check_uploads([root], home=str(tmp_path / "home")) == [root.resolve()]


def test_upload_guard_refuses_home_and_missing(tmp_path):
    with pytest.raises(GuardError):
        check_uploads([tmp_path], home=str(tmp_path))
    with pytest.raises(GuardError, match="does not exist"):
        check_uploads([tmp_path / "nope"], home=str(tmp_path / "home"))


def test_upload_guard_extra_deny(tmp_path):
    (tmp_path / "p").mkdir()
    (tmp_path / "p" / "secret.json").write_text("{}")
    with pytest.raises(GuardError):
        check_uploads([tmp_path / "p"], extra_globs=["secret*"], home=str(tmp_path / "home"))


# ------------------------------------------------------------------ full run (faked) + ledger


def test_full_run_lifecycle_and_ledger(guarded, fake_ec2, tmp_path, capsys):
    code = tmp_path / "code"
    code.mkdir()
    (code / "train.py").write_text("print(1)")
    clk = Clock()
    a = args(tmp_path, up=[str(code)], down=["adapter"], poll_s=30)
    rc = run(guarded(False), a, ip_fetch=IP, remote_factory=FakeRemote, sleep=clk.sleep, clock=clk)
    assert rc == 0
    names = fake_ec2.names()
    assert names.index("run_instances") < names.index("terminate_instances")
    assert fake_ec2.instances["i-new"]["State"]["Name"] == "shutting-down"
    ev = FakeRemote.instances[0].events
    assert ("push", str(code.resolve())) in ev and ("start", "python train.py") in ev
    assert ("pull", "adapter") in ev and ("pull", "spotxpand.log") in ev
    assert "step 1 loss 2.0" in capsys.readouterr().out
    rows = ledger.read(tmp_path / "ledger.jsonl")
    assert [r["event"] for r in rows] == ["launch", "end"]
    end = rows[-1]
    for k in ("instance", "type", "hours", "est_usd", "command", "exit_code"):
        assert k in end
    assert end["instance"] == "i-new" and end["type"] == "g6e.xlarge" and end["exit_code"] == 0
    assert end["command"] == "python train.py"
    assert end["hours"] == pytest.approx(30 / 3600, abs=1e-3)
    assert end["est_usd"] == pytest.approx(end["hours"] * (1.69 + 150 * 0.08 / 730), abs=1e-4)


def test_run_time_cap_stops_and_terminates(guarded, fake_ec2, tmp_path):
    clk = Clock()
    a = args(tmp_path, max_hours=0.25, grace_min=5, poll_s=60)
    rc = run(guarded(False), a, ip_fetch=IP, remote_factory=partial(FakeRemote, never_exit=True),
             sleep=clk.sleep, clock=clk)
    assert rc == 124
    assert "stop" in FakeRemote.instances[0].events
    assert "terminate_instances" in fake_ec2.names()
    assert ledger.read(tmp_path / "ledger.jsonl")[-1]["status"] == "time-cap"


def test_run_crash_still_terminates_and_records(guarded, fake_ec2, tmp_path):
    class Boom(FakeRemote):
        def start(self, cmd):
            raise RuntimeError("ssh broke")

    clk = Clock()
    rc = run(guarded(False), args(tmp_path), ip_fetch=IP, remote_factory=Boom, sleep=clk.sleep, clock=clk)
    assert rc == 1
    assert "terminate_instances" in fake_ec2.names()
    end = ledger.read(tmp_path / "ledger.jsonl")[-1]
    assert end["event"] == "end" and end["exit_code"] is None and end["status"] == "error"


def test_ledger_jsonl_appends(tmp_path):
    p = tmp_path / "l.jsonl"
    ledger.record(p, event="launch", instance="i-1", type="g6.xlarge", command="x")
    ledger.record(p, event="end", instance="i-1", type="g6.xlarge", hours=0.5, est_usd=0.21, command="x",
                  exit_code=3)
    lines = p.read_text().splitlines()
    assert len(lines) == 2 and json.loads(lines[1])["exit_code"] == 3
    assert set(ledger.FIELDS) <= set(json.loads(lines[0]))


def test_command_string():
    assert cli.command_string(["--", "python", "t.py", "--lr", "1e-4"]) == "python t.py --lr 1e-4"
    assert cli.command_string(["--", "cd x && python t.py"]) == "cd x && python t.py"
    with pytest.raises(GuardError):
        cli.command_string(["--"])


def test_no_credentials_touched():
    """spotxpand never reads credential material itself: no module mentions the secret key names."""
    import pathlib
    src = "".join(p.read_text() for p in pathlib.Path(aws.__file__).parent.glob("*.py"))
    for needle in ("aws_secret_access_key", "get_credentials", "SecretAccessKey", "AWS_SECRET"):
        assert needle not in src


# ------------------------------------------------------------------ --up-from relay

MODEL_LISTING = ["/home/u/models/base-7b", "/home/u/models/base-7b/config.json",
                 "/home/u/models/base-7b/model.safetensors"]


def test_up_from_spec():
    assert split_host_path("gpu-box:~/models/base-7b/") == ("gpu-box", "~/models/base-7b")
    for bad in ("gpu-box", "gpu-box:", "gpu-box:~", ":x", "gpu-box:/"):
        with pytest.raises(GuardError):
            split_host_path(bad)


@pytest.mark.parametrize("bad", ["/home/u/proj/.env", "/home/u/proj/.git/config", "/home/u/.ssh/id_ed25519",
                                 "/home/u/proj/sub/server.key"])
def test_up_from_listing_refuses(bad):
    with pytest.raises(GuardError, match="refusing to relay"):
        check_remote_listing("h:/home/u/proj", MODEL_LISTING + [bad])
    with pytest.raises(GuardError, match="empty or missing"):
        check_remote_listing("h:/nope", [])


def test_dry_run_checks_up_from_and_never_relays(guarded, fake_ec2, tmp_path, capsys):
    seen = []
    lister = lambda h, p: seen.append((h, p)) or MODEL_LISTING  # noqa: E731
    a = args(tmp_path, dry_run=True, up_from=["gpu-box:~/models/base-7b"])
    assert run(guarded(True), a, ip_fetch=IP, lister=lister) == 0
    assert seen == [("gpu-box", "~/models/base-7b")]
    assert "gpu-box:~/models/base-7b" in capsys.readouterr().err
    assert all(n.startswith("describe_") for n in fake_ec2.names())


def test_up_from_refusal_launches_nothing(guarded, fake_ec2, tmp_path):
    a = args(tmp_path, up_from=["gpu-box:~/proj"])
    with pytest.raises(GuardError):
        run(guarded(False), a, ip_fetch=IP, lister=lambda h, p: ["/x/proj", "/x/proj/.env"])
    assert "run_instances" not in fake_ec2.names()


def test_full_run_relays(guarded, fake_ec2, tmp_path):
    clk = Clock()
    a = args(tmp_path, up_from=["gpu-box:~/models/base-7b"])
    run(guarded(False), a, ip_fetch=IP, lister=lambda h, p: MODEL_LISTING, remote_factory=FakeRemote,
        sleep=clk.sleep, clock=clk)
    ev = FakeRemote.instances[0].events
    assert ("relay", "gpu-box", "~/models/base-7b") in ev
    assert ev.index(("relay", "gpu-box", "~/models/base-7b")) < [i for i, e in enumerate(ev) if e[0] == "start"][0]


# ------------------------------------------------------------------ --secret-from


def test_secret_spec():
    from spotxpand.run import split_secret
    assert split_secret("trainhost:~/.cache/huggingface/token=.cache/huggingface/token") == \
        (("trainhost", "~/.cache/huggingface/token"), ".cache/huggingface/token")
    assert split_secret("h:~/t=~/.hf/token")[1] == ".hf/token"
    for bad in ("trainhost:~/t", "trainhost:~/t=work/token", "trainhost:~/t=/etc/token", "trainhost:~/t=a/../b",
                "trainhost:~/t=", "trainhost=x"):
        with pytest.raises(GuardError):
            split_secret(bad)


def test_bad_secret_spec_launches_nothing(guarded, fake_ec2, tmp_path):
    a = args(tmp_path, secret_from=["trainhost:~/t=work/t"])
    with pytest.raises(GuardError):
        run(guarded(False), a, ip_fetch=IP)
    assert "run_instances" not in fake_ec2.names()


def test_full_run_pipes_the_secret_after_uploads_before_the_command(guarded, fake_ec2, tmp_path, capsys):
    clk = Clock()
    a = args(tmp_path, secret_from=["trainhost:~/.cache/huggingface/token=.cache/huggingface/token"])
    run(guarded(False), a, ip_fetch=IP, remote_factory=FakeRemote, sleep=clk.sleep, clock=clk)
    ev = FakeRemote.instances[-1].events
    sec = ("secret", "trainhost", "~/.cache/huggingface/token", ".cache/huggingface/token")
    assert sec in ev and ev.index(sec) < [i for i, e in enumerate(ev) if e[0] == "start"][0]
    assert "piped, not shown" in capsys.readouterr().err


def test_put_secret_from_pipes_between_processes_mode_600(tmp_path, monkeypatch):
    """ssh swapped for bash: the source runs in src/, the box in box/. The secret's bytes reach the box file and
    appear in no argv."""
    import subprocess
    from spotxpand import remote as rm
    secret = "hf_" + "x" * 30
    (tmp_path / "src" / ".hf").mkdir(parents=True)
    (tmp_path / "src" / ".hf" / "token").write_text(secret)
    (tmp_path / "box").mkdir()
    argvs = []
    real_popen = subprocess.Popen

    def local(argv, where):
        argvs.append(argv)
        return ["bash", "-c", argv[-1]], {"cwd": tmp_path / where, "env": {"HOME": str(tmp_path / where),
                                                                         "PATH": "/usr/bin:/bin"}}
    monkeypatch.setattr(rm.subprocess, "Popen", lambda argv, **kw: real_popen(*[local(argv, "src")[0]],
                                                                              **{**kw, **local(argv, "src")[1]}))
    def box_run(argv, timeout=None, **kw):                     # subprocess.run itself calls Popen: use the real one
        cmd, extra = local(argv, "box")
        p = real_popen(cmd, **{**kw, **extra})
        return subprocess.CompletedProcess(cmd, p.wait(timeout))
    monkeypatch.setattr(rm.subprocess, "run", box_run)
    r = rm.Remote("1.2.3.4", tmp_path / "k", tmp_path / "kh")
    r.put_secret_from("trainhost", "~/.hf/token", ".cache/huggingface/token")
    dest = tmp_path / "box" / ".cache" / "huggingface" / "token"
    assert dest.read_text() == secret and (dest.stat().st_mode & 0o777) == 0o600
    assert not any(secret in " ".join(map(str, a)) for a in argvs)
    with pytest.raises(RuntimeError, match="secret trainhost:~/.hf/missing") as e:
        r.put_secret_from("trainhost", "~/.hf/missing", ".cache/huggingface/token2")
    assert secret not in str(e.value)


# ------------------------------------------------------------------ in-run sync, --until, resume


def test_hours_until_leaves_the_box_gone_by_then():
    import datetime as dt
    from zoneinfo import ZoneInfo
    from spotxpand.run import hours_until
    tz = ZoneInfo("America/Denver")
    assert hours_until("08:00", dt.datetime(2026, 12, 19, 20, 0, tzinfo=tz)) == 11.96
    assert hours_until("08:00", dt.datetime(2026, 12, 20, 7, 30, tzinfo=tz)) == 0.46
    assert hours_until("08:00", dt.datetime(2026, 12, 20, 8, 30, tzinfo=tz)) == 23.46     # tomorrow's


def test_sync_runs_every_n_min_while_it_runs_and_once_at_the_end(guarded, fake_ec2, tmp_path):
    clk = Clock()
    a = args(tmp_path, max_hours=1.0, sync_dir="out/ckpt", sync_to="trainhost:~/runs/ckpts", sync_every_min=10)
    res = {}
    run(guarded(False), a, ip_fetch=IP, remote_factory=lambda *x, **k: FakeRemote(*x, never_exit=True, **k),
        sleep=clk.sleep, clock=clk, result=res)
    ev = FakeRemote.instances[-1].events
    syncs = [e for e in ev if e[0] == "sync"]
    assert syncs[0][1:4] == ("out/ckpt", "trainhost", "~/runs/ckpts")
    assert len(syncs) == 6                                  # ~10, 20, 30, 40, 50 min, then the last one after
    assert ev.index("stop") < ev.index(syncs[-1])
    assert res["status"] == "time-cap" and res["synced"] == [f"checkpoint-{k}" for k in range(1, 7)]


def test_sync_needs_both_halves_and_a_work_dir(guarded, fake_ec2, tmp_path):
    for kw in ({"sync_dir": "ckpt"}, {"sync_to": "trainhost:~/x"}, {"sync_dir": "../x", "sync_to": "trainhost:~/x"},
               {"sync_dir": "~/x", "sync_to": "trainhost:~/x"}):
        with pytest.raises(GuardError):
            run(guarded(False), args(tmp_path, **kw), ip_fetch=IP)
    assert "run_instances" not in fake_ec2.names()


def _resume_fake(statuses, synced=("checkpoint-50",)):
    calls = []

    def fake(ec2, a, result, **kw):
        st = statuses[len(calls)]
        calls.append(a)
        result.update(status=st, instance=f"i-{len(calls)}", spot=1.1119, est_usd=4.0,
                      synced=list(synced) if st == "instance-lost" else [])
        return 0 if st == "done" else 1
    return fake, calls


def test_a_lost_box_relaunches_once_with_the_checkpoints_and_what_is_left(tmp_path):
    from spotxpand.run import run_with_resume
    fake, calls = _resume_fake(["instance-lost", "done"])
    a = args(tmp_path, max_hours=12.0, max_usd=15.0, sync_dir="out", sync_to="trainhost:~/runs/ckpts")
    assert run_with_resume(None, a, relaunches=1, resume_command="bash resume.sh", run_fn=fake) == 0
    first, second = calls
    assert first.command == "python train.py" and second.command == "bash resume.sh"
    assert second.up_from == ["trainhost:~/runs/ckpts"] and second.max_usd == 11.0
    assert second.max_hours == int(11.0 / (1.1119 * 1.05 + 0.02) * 100) / 100 < 12


def test_a_second_loss_stops_and_no_checkpoint_means_nothing_relayed(tmp_path):
    from spotxpand.run import run_with_resume
    fake, calls = _resume_fake(["instance-lost", "instance-lost", "done"], synced=())
    a = args(tmp_path, max_hours=12.0, max_usd=15.0, sync_dir="out", sync_to="trainhost:~/runs/ckpts")
    assert run_with_resume(None, a, relaunches=1, resume_command="bash resume.sh", run_fn=fake) == 1
    assert len(calls) == 2 and calls[1].up_from == []           # nothing synced: resume starts fresh


def test_too_little_money_left_does_not_relaunch(tmp_path):
    from spotxpand.run import run_with_resume
    fake, calls = _resume_fake(["instance-lost", "done"])
    a = args(tmp_path, max_hours=12.0, max_usd=4.2, sync_dir="out", sync_to="trainhost:~/runs/ckpts")
    run_with_resume(None, a, relaunches=1, resume_command="bash resume.sh", run_fn=fake)
    assert len(calls) == 1                                     # $0.20 left: under a quarter hour


def test_until_caps_the_first_launch(tmp_path):
    import datetime as dt
    from zoneinfo import ZoneInfo
    from spotxpand.run import run_with_resume
    fake, calls = _resume_fake(["done"])
    now = lambda: dt.datetime(2026, 12, 19, 21, 0, tzinfo=ZoneInfo("America/Denver"))  # noqa: E731
    run_with_resume(None, args(tmp_path, max_hours=12.0), relaunches=0, resume_command=None, until="08:00",
                    now=now, run_fn=fake)
    assert calls[0].max_hours == 10.96


def test_relaunches_need_a_resume_command(capsys):
    from spotxpand import cli
    assert cli.main(["run", "--type", "g6e.2xlarge", "--max-hours", "1", "--max-usd", "2", "--relaunches", "1",
                     "--", "true"]) != 0


def test_sync_out_streams_finished_checkpoints_once(tmp_path, monkeypatch):
    """ssh swapped for bash: the box is box/, the host host/."""
    import subprocess
    from spotxpand import remote as rm
    ck = tmp_path / "box" / "work" / "out"
    (ck / "checkpoint-10").mkdir(parents=True)
    (ck / "checkpoint-10" / "trainer_state.json").write_text("{}")
    (ck / "checkpoint-10" / "adapter.bin").write_text("w10")
    (ck / "checkpoint-20").mkdir()                                 # still being written: no trainer_state.json
    (tmp_path / "host").mkdir()
    real_popen = subprocess.Popen

    def where(argv):
        return "host" if "trainhost" in argv else "box"

    def popen(argv, **kw):
        w = where(argv)
        return real_popen(["bash", "-c", argv[-1]], **{**kw, "cwd": tmp_path / w,
                                                        "env": {"HOME": str(tmp_path / w), "PATH": "/usr/bin:/bin"}})

    def run_(argv, timeout=None, **kw):
        p = popen(argv, **kw)
        out, _ = p.communicate(timeout=timeout)
        return subprocess.CompletedProcess(argv, p.returncode, out or b"")
    monkeypatch.setattr(rm.subprocess, "Popen", popen)
    monkeypatch.setattr(rm.subprocess, "run", run_)
    r = rm.Remote("1.2.3.4", tmp_path / "k", tmp_path / "kh")
    monkeypatch.setattr(r, "ssh", lambda cmd, timeout=None: run_(["ssh", "box", cmd], timeout=timeout,
                                                               stdout=subprocess.PIPE))
    sent = set()
    assert r.sync_out("out", "trainhost", "~/ckpts", "trainer_state.json", sent) == ["checkpoint-10"]
    assert (tmp_path / "host" / "ckpts" / "checkpoint-10" / "adapter.bin").read_text() == "w10"
    assert r.sync_out("out", "trainhost", "~/ckpts", "trainer_state.json", sent) == []
    (ck / "checkpoint-20" / "trainer_state.json").write_text("{}")
    assert r.sync_out("out", "trainhost", "~/ckpts", "trainer_state.json", sent) == ["checkpoint-20"]


# ------------------------------------------------------------------ the reference policy's gaps


class Denied(Exception):
    pass


def deny(msg="UnauthorizedOperation"):
    def f(**kw):
        raise Denied(f"An error occurred ({msg}) when calling the operation")
    return f


def test_untagged_create_when_tag_on_create_denied(fake_ec2):
    real = fake_ec2.create_security_group

    def sg(**kw):
        if "TagSpecifications" in kw:
            raise Denied("An error occurred (UnauthorizedOperation): not authorized to perform ec2:CreateTags")
        return real(**kw)

    fake_ec2.create_security_group = sg
    warns = []
    gid = aws.ensure_ssh_only_from(fake_ec2, "vpc-1", "1.2.3.4", {"project": "spotxpand"}, warn=warns.append)
    assert gid == "sg-1" and any("untagged" in w for w in warns)
    assert "authorize_security_group_ingress" in fake_ec2.names()


def test_key_pair_untagged_then_userdata_fallback(fake_ec2):
    calls = []

    def imp(**kw):
        calls.append("TagSpecifications" in kw)
        if "TagSpecifications" in kw:
            raise Denied("UnauthorizedOperation")
        return {}

    fake_ec2.import_key_pair = imp
    assert aws.ensure_key_pair(fake_ec2, "k", "ssh-ed25519 AAAA", {"project": "x"}, warn=lambda m: None)
    assert calls == [True, False]
    fake_ec2.import_key_pair = deny()
    assert not aws.ensure_key_pair(fake_ec2, "k", "ssh-ed25519 AAAA", {"project": "x"}, warn=lambda m: None)


def test_revoke_denied_leaves_single_ssh_address_with_warning(fake_ec2):
    fake_ec2.sg = {"GroupId": "sg-1", "IpPermissions": [
        {"IpProtocol": "tcp", "FromPort": 22, "ToPort": 22, "IpRanges": [{"CidrIp": "192.0.2.1/32"}]}]}
    fake_ec2.revoke_security_group_ingress = deny()
    warns = []
    aws.ensure_ssh_only_from(fake_ec2, "vpc-1", "1.2.3.4", {}, warn=warns.append)
    assert any("192.0.2.1/32" in w for w in warns)
    assert "authorize_security_group_ingress" in fake_ec2.names()


def test_revoke_denied_with_wide_rule_refuses(fake_ec2):
    fake_ec2.sg = {"GroupId": "sg-1", "IpPermissions": [
        {"IpProtocol": "tcp", "FromPort": 22, "ToPort": 22, "IpRanges": [{"CidrIp": "0.0.0.0/0"}]}]}
    fake_ec2.revoke_security_group_ingress = deny()
    with pytest.raises(GuardError, match="RevokeSecurityGroupIngress"):
        aws.ensure_ssh_only_from(fake_ec2, "vpc-1", "1.2.3.4", {}, warn=lambda m: None)


def test_ledger_times_each_phase(guarded, fake_ec2, tmp_path):
    clk = Clock()
    run(guarded(False), args(tmp_path), ip_fetch=IP, remote_factory=FakeRemote, sleep=clk.sleep, clock=clk)
    end = ledger.read(tmp_path / "ledger.jsonl")[-1]
    for k in ("boot_s", "upload_s", "command_s", "download_s"):
        assert k in end
    assert end["command_s"] == 30.0


# ------------------------------------------------------------------ check (DryRun=True probes)


def test_check_client_refuses_calls_without_dryrun(fake_ec2):
    from spotxpand.check import DryRunOnlyEc2
    ec2 = DryRunOnlyEc2(fake_ec2, dry_run=False)
    for name in ("run_instances", "create_security_group", "import_key_pair", "create_tags"):
        with pytest.raises(GuardError, match="without DryRun"):
            getattr(ec2, name)(InstanceType="g6e.xlarge")
    assert "run_instances" not in fake_ec2.names()


def test_check_verdicts():
    from spotxpand.check import verdict

    class E(Exception):
        def __init__(self, code):
            self.response = {"Error": {"Code": code, "Message": f"{code} msg"}}

    def raiser(code):
        def f(**kw):
            assert kw["DryRun"] is True
            raise E(code)
        return f

    assert verdict(raiser("DryRunOperation"))[0] == "would succeed"
    assert verdict(raiser("UnauthorizedOperation")) == ("DENIED", "UnauthorizedOperation msg")
    assert verdict(raiser("InvalidParameter"))[0] == "error"


def test_sg_description_uses_ec2_charset():
    import re
    assert re.fullmatch(r"[a-zA-Z0-9. _\-:/()#,@\[\]+=&;{}!$*]{1,255}", aws.SG_DESCRIPTION)


def test_rsync_argv_uses_joined_excludes(tmp_path):
    from spotxpand.remote import Remote
    seen = []
    r = Remote(host="h", key=tmp_path / "k", known_hosts=tmp_path / "kh", runner=lambda argv, **kw: seen.append(argv))
    r._rsync("/src", "u@h:work/")
    argv = seen[0]
    assert "--exclude=.env" in argv
    i = argv.index("-e")
    assert argv[i + 1].startswith("ssh ") and argv[i + 2:] == ["/src", "u@h:work/"]   # -e last (rsync 2.6.9)


def test_start_backgrounds_only_the_job(tmp_path):
    from spotxpand.remote import Remote
    seen = []
    r = Remote(host="h", key=tmp_path / "k", known_hosts=tmp_path / "kh", runner=lambda argv, **kw: seen.append(argv))
    r.ssh = lambda cmd, **kw: seen.append(cmd)
    r.start("sleep 1")
    assert seen[0].rstrip().endswith("< /dev/null & }")   # not a backgrounded && list holding ssh open


def test_wait_running_waits_out_a_new_instance_describe_does_not_know_yet():
    from spotxpand.run import wait_running

    class EC2:
        calls = 0

        def describe_instances(self, **kw):
            EC2.calls += 1
            if EC2.calls <= 2:
                raise Exception("An error occurred (InvalidInstanceID.NotFound) when calling the DescribeInstances "
                                "operation: The instance ID 'i-1' does not exist")
            return {"Reservations": [{"Instances": [{"InstanceId": "i-1", "State": {"Name": "running"},
                                                     "PublicIpAddress": "1.2.3.4", "Tags": []}]}]}

    slept = []
    assert wait_running(EC2(), "i-1", sleep=slept.append) == "1.2.3.4"
    assert EC2.calls == 3 and slept == [10, 10]


def test_wait_running_still_raises_other_describe_errors():
    from spotxpand.run import wait_running

    class EC2:
        def describe_instances(self, **kw):
            raise Exception("An error occurred (UnauthorizedOperation)")

    with pytest.raises(Exception, match="UnauthorizedOperation"):
        wait_running(EC2(), "i-1", sleep=lambda s: None)
