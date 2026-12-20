import datetime as dt
from types import SimpleNamespace

import pytest

from spotxpand import aws, guards


@pytest.fixture(autouse=True)
def _no_user_deny_file(tmp_path, monkeypatch):
    """Tests see only the built-in deny rules, never the deny.txt of whoever runs them."""
    monkeypatch.setattr(guards, "DENY_FILE", tmp_path / "no-deny.txt")

NOW = dt.datetime.now(dt.timezone.utc)
TAG = {"Key": "project", "Value": "spotxpand"}


class FakeEc2:
    """Just enough of the EC2 API. Mutating calls change `instances` so the run flow can be followed."""

    def __init__(self, prices=None, instances=None):
        self.meta = SimpleNamespace(region_name="us-west-2")
        self.prices = prices or {"us-west-2a": 1.85, "us-west-2b": 1.69, "us-west-2c": 1.86}
        self.instances = {i["InstanceId"]: i for i in (instances or [])}
        self.log = []
        self.run_kwargs = None
        self.sg = None

    def _rec(self, name, **kw):
        self.log.append((name, kw))

    # describes
    def describe_spot_price_history(self, **kw):
        self._rec("describe_spot_price_history", **kw)
        return {"SpotPriceHistory": [
            {"AvailabilityZone": z, "SpotPrice": str(p), "Timestamp": NOW, "InstanceType": kw["InstanceTypes"][0]}
            for z, p in self.prices.items()]}

    def describe_vpcs(self, **kw):
        self._rec("describe_vpcs", **kw)
        return {"Vpcs": [{"VpcId": "vpc-1"}]}

    def describe_subnets(self, **kw):
        self._rec("describe_subnets", **kw)
        subs = [{"AvailabilityZone": z, "SubnetId": f"subnet-{z[-1]}", "VpcId": "vpc-1"}
                for z in ("us-west-2a", "us-west-2b", "us-west-2c", "us-west-2d")]
        if "SubnetIds" in kw:
            subs = [s for s in subs if s["SubnetId"] in kw["SubnetIds"]]
        return {"Subnets": subs}

    def describe_instance_type_offerings(self, **kw):
        self._rec("describe_instance_type_offerings", **kw)
        return {"InstanceTypeOfferings": [{"Location": z} for z in ("us-west-2a", "us-west-2b", "us-west-2c")]}

    baked = []      # self-owned images (bake tests)

    def describe_images(self, **kw):
        self._rec("describe_images", **kw)
        if "ImageIds" in kw:
            return {"Images": [i for i in self.baked if i["ImageId"] in kw["ImageIds"]]
                    or [{"ImageId": kw["ImageIds"][0], "Name": "given", "CreationDate": "2026-12-01T00:00:00.000Z",
                         "RootDeviceName": "/dev/sda1", "BlockDeviceMappings": [], "State": "available"}]}
        if kw.get("Owners") == ["self"]:
            want = {f["Name"][4:]: f["Values"][0] for f in kw.get("Filters", []) if f["Name"].startswith("tag:")}
            return {"Images": [i for i in self.baked
                               if all({"Key": k, "Value": v} in i.get("Tags", []) for k, v in want.items())]}
        return {"Images": [
            {"ImageId": "ami-old", "Name": "DLAMI old", "CreationDate": "2026-11-01T00:00:00.000Z",
             "RootDeviceName": "/dev/sda1", "BlockDeviceMappings": []},
            {"ImageId": "ami-new", "Name": "DLAMI new", "CreationDate": "2026-12-13T00:00:00.000Z",
             "RootDeviceName": "/dev/sda1",
             "BlockDeviceMappings": [{"DeviceName": "/dev/sda1", "Ebs": {"VolumeSize": 100}}]}]}

    def describe_instances(self, **kw):
        self._rec("describe_instances", **kw)
        if "InstanceIds" in kw:
            insts = [self.instances[i] for i in kw["InstanceIds"] if i in self.instances]
        else:
            flt = {f["Name"]: f["Values"] for f in kw.get("Filters", [])}
            insts = [i for i in self.instances.values()
                     if i["State"]["Name"] in flt.get("instance-state-name", [i["State"]["Name"]])
                     and all(any(t["Key"] == k[4:] and t["Value"] in v for t in i.get("Tags", []))
                             for k, v in flt.items() if k.startswith("tag:"))]
        return {"Reservations": [{"Instances": insts}]}

    def describe_key_pairs(self, **kw):
        self._rec("describe_key_pairs", **kw)
        raise Exception("An error occurred (InvalidKeyPair.NotFound)")

    def describe_security_groups(self, **kw):
        self._rec("describe_security_groups", **kw)
        return {"SecurityGroups": [self.sg] if self.sg else []}

    # mutations
    def import_key_pair(self, **kw):
        self._rec("import_key_pair", **kw)
        return {}

    def create_security_group(self, **kw):
        self._rec("create_security_group", **kw)
        self.sg = {"GroupId": "sg-1", "IpPermissions": []}
        return {"GroupId": "sg-1"}

    def authorize_security_group_ingress(self, **kw):
        self._rec("authorize_security_group_ingress", **kw)

    def create_tags(self, **kw):
        self._rec("create_tags", **kw)

    def revoke_security_group_ingress(self, **kw):
        self._rec("revoke_security_group_ingress", **kw)

    def run_instances(self, **kw):
        self._rec("run_instances", **kw)
        self.run_kwargs = kw
        tags = kw["TagSpecifications"][0]["Tags"]
        inst = {"InstanceId": "i-new", "InstanceType": kw["InstanceType"], "State": {"Name": "running"},
                "PublicIpAddress": "203.0.113.9", "Tags": tags, "LaunchTime": NOW,
                "Placement": {"AvailabilityZone": "us-west-2b"}}
        self.instances["i-new"] = inst
        return {"Instances": [inst]}

    def create_image(self, **kw):
        self._rec("create_image", **kw)
        img = {"ImageId": f"ami-baked{len(self.baked)}", "Name": kw["Name"], "State": "available",
               "CreationDate": "2026-12-18T00:00:00.000Z", "RootDeviceName": "/dev/sda1",
               "Tags": kw["TagSpecifications"][0]["Tags"],
               "BlockDeviceMappings": [{"DeviceName": "/dev/sda1", "Ebs": {"SnapshotId": "snap-new", "VolumeSize": 60}}]}
        self.baked = self.baked + [img]
        return {"ImageId": img["ImageId"]}

    def deregister_image(self, **kw):
        self._rec("deregister_image", **kw)
        self.baked = [i for i in self.baked if i["ImageId"] != kw["ImageId"]]

    def delete_snapshot(self, **kw):
        self._rec("delete_snapshot", **kw)

    def terminate_instances(self, **kw):
        self._rec("terminate_instances", **kw)
        for i in kw["InstanceIds"]:
            self.instances[i]["State"] = {"Name": "shutting-down"}

    def names(self):
        return [n for n, _ in self.log]


def inst(iid, tagged=True, itype="g6e.xlarge", state="running", hours=0.5):
    return {"InstanceId": iid, "InstanceType": itype, "State": {"Name": state},
            "Tags": [TAG] if tagged else [{"Key": "project", "Value": "other"}],
            "LaunchTime": NOW - dt.timedelta(hours=hours), "Placement": {"AvailabilityZone": "us-west-2b"}}


class FakeRemote:
    """Stands in for remote.Remote: records pushes/pulls, returns a canned log and exit code."""
    instances = []

    def __init__(self, host, key, known_hosts, user="ubuntu", exit_code=0, never_exit=False):
        self.host, self.events = host, []
        self.exit_code, self.never_exit = exit_code, never_exit
        self.polls = 0
        FakeRemote.instances.append(self)

    def wait_ssh(self, sleep=None):
        self.events.append("wait_ssh")

    def push(self, p):
        self.events.append(("push", str(p)))

    def relay(self, host, path):
        self.events.append(("relay", host, path))

    def put_secret_from(self, host, path, dest):
        self.events.append(("secret", host, path, dest))

    def start(self, cmd):
        self.events.append(("start", cmd))

    def poll(self, offset):
        self.polls += 1
        if self.never_exit:
            return None, b"step\n"
        return (None, b"step 1 loss 2.0\n") if self.polls == 1 else (self.exit_code, b"done\n")

    def pull(self, rel, dest):
        self.events.append(("pull", rel))
        return True

    def stop(self):
        self.events.append("stop")

    def sync_out(self, rel_dir, host, path, ready, sent):
        n = f"checkpoint-{len(sent) + 1}"
        sent.add(n)
        self.events.append(("sync", rel_dir, host, path, n))
        return [n]


@pytest.fixture
def fake_ec2():
    return FakeEc2()


@pytest.fixture
def guarded(fake_ec2):
    def make(dry_run):
        return aws.GuardedEc2(fake_ec2, dry_run)
    return make


@pytest.fixture(autouse=True)
def isolated_home(tmp_path, monkeypatch):
    monkeypatch.setattr(aws, "STATE_DIR", tmp_path / "state")
    FakeRemote.instances = []
    return tmp_path
