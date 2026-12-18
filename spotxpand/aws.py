"""The EC2 side: a guarded client plus the few lookups and actions spotxpand needs.

Credentials never pass through this module: boto3 reads them from the named profile, and nothing
here prints, logs or returns them.
"""
from __future__ import annotations

import datetime as dt
import ipaddress
import os
import subprocess
import urllib.request
from pathlib import Path

from .guards import GuardError, check_tagged, has_tag

DEFAULT_AMI_NAME = "Deep Learning OSS Nvidia Driver AMI GPU PyTorch * (Ubuntu *"
LIVE_STATES = ("pending", "running", "stopping", "stopped", "shutting-down")
SG_NAME = "spotxpand-ssh"
# EC2 allows only a-zA-Z0-9. _-:/()#,@[]+=&;{}!$* here (no apostrophe: the first real bake failed on one)
SG_DESCRIPTION = "spotxpand: SSH from the caller IP only"
KEY_PREFIX = "spotxpand"
STATE_DIR = Path(os.environ.get("SPOTXPAND_HOME", "~/.spotxpand")).expanduser()

# Calls a dry run may make: read-only. Everything else is refused in dry-run mode.
READ_ONLY_PREFIXES = ("describe_",)


class GuardedEc2:
    """Wraps a boto3 EC2 client. In dry-run mode only Describe* calls get through.

    Every call is also appended to `calls`, which the tests read."""

    def __init__(self, client, dry_run: bool):
        self._client = client
        self.dry_run = dry_run
        self.calls: list[str] = []

    def __getattr__(self, name):
        attr = getattr(self._client, name)
        if not callable(attr) or name in ("get_waiter",):
            return attr

        def call(*a, **kw):
            if self.dry_run and not name.startswith(READ_ONLY_PREFIXES):
                raise GuardError(f"dry run: refusing EC2 {name}")
            self.calls.append(name)
            return attr(*a, **kw)

        return call


def session(profile: str, region: str | None):
    import boto3  # imported late so the guards and tests need no boto3

    return boto3.Session(profile_name=profile, region_name=region)


def ec2_client(profile: str, region: str | None, dry_run: bool) -> GuardedEc2:
    s = session(profile, region)
    if not s.region_name:
        raise GuardError(f"no region: pass --region or set one for profile {profile!r}")
    return GuardedEc2(s.client("ec2"), dry_run)


def region_of(ec2) -> str:
    c = getattr(ec2, "_client", ec2)
    return c.meta.region_name


# ---------------------------------------------------------------- lookups


def spot_prices(ec2, itype: str) -> dict[str, float]:
    """Latest Linux spot price per availability zone."""
    now = dt.datetime.now(dt.timezone.utc)
    resp = ec2.describe_spot_price_history(
        InstanceTypes=[itype], ProductDescriptions=["Linux/UNIX"], StartTime=now)
    latest: dict[str, tuple] = {}
    for row in resp.get("SpotPriceHistory", []):
        az, ts, price = row["AvailabilityZone"], row["Timestamp"], float(row["SpotPrice"])
        if az not in latest or ts > latest[az][0]:
            latest[az] = (ts, price)
    return {az: p for az, (_, p) in latest.items()}


UBUNTU_OWNER = "099720109477"          # Canonical
UBUNTU_NOBLE = "ubuntu/images/hvm-ssd-gp3/ubuntu-noble-24.04-amd64-server-*"


def find_ami(ec2, name_pattern: str = DEFAULT_AMI_NAME, ami_id: str | None = None, owner: str = "amazon",
             tags: dict | None = None) -> dict:
    """The newest available x86_64 image matching name_pattern (owner: amazon, a Canonical account id, or self),
    and every tag in `tags` if given."""
    if ami_id:
        imgs = ec2.describe_images(ImageIds=[ami_id])["Images"]
    else:
        flt = [{"Name": "name", "Values": [name_pattern]},
               {"Name": "architecture", "Values": ["x86_64"]},
               {"Name": "state", "Values": ["available"]}]
        flt += [{"Name": f"tag:{k}", "Values": [v]} for k, v in (tags or {}).items()]
        imgs = ec2.describe_images(Owners=[owner], Filters=flt)["Images"]
    if not imgs:
        raise GuardError(f"no AMI found for {ami_id or name_pattern!r}"
                         + (f" with tags {tags}" if tags else ""))
    return max(imgs, key=lambda i: i["CreationDate"])


def root_size_gb(ami: dict) -> int:
    for bdm in ami.get("BlockDeviceMappings", []):
        if bdm.get("DeviceName") == ami.get("RootDeviceName") and "Ebs" in bdm:
            return int(bdm["Ebs"].get("VolumeSize", 0))
    return 0


def default_subnets(ec2) -> dict[str, str]:
    """Default-VPC subnet per AZ (they map public IPs on launch)."""
    vpcs = ec2.describe_vpcs(Filters=[{"Name": "isDefault", "Values": ["true"]}])["Vpcs"]
    if not vpcs:
        raise GuardError("no default VPC in this region")
    subs = ec2.describe_subnets(Filters=[{"Name": "vpc-id", "Values": [vpcs[0]["VpcId"]]},
                                         {"Name": "default-for-az", "Values": ["true"]}])["Subnets"]
    return {s["AvailabilityZone"]: s["SubnetId"] for s in subs}


def offered_azs(ec2, itype: str) -> set[str]:
    resp = ec2.describe_instance_type_offerings(
        LocationType="availability-zone", Filters=[{"Name": "instance-type", "Values": [itype]}])
    return {o["Location"] for o in resp.get("InstanceTypeOfferings", [])}


def my_ip(fetch=None) -> str:
    """The caller's public IPv4, from AWS's own checkip endpoint."""
    if fetch is None:
        def fetch():
            with urllib.request.urlopen("https://checkip.amazonaws.com", timeout=10) as r:
                return r.read().decode()
    ip = fetch().strip()
    addr = ipaddress.ip_address(ip)
    if addr.version != 4 or addr.is_private:
        raise GuardError(f"unexpected caller IP {ip!r}")
    return ip


def tagged_instances(ec2, key: str, value: str, states=LIVE_STATES, ids=None) -> list[dict]:
    kw = {"Filters": [{"Name": f"tag:{key}", "Values": [value]},
                      {"Name": "instance-state-name", "Values": list(states)}]}
    if ids:
        kw = {"InstanceIds": list(ids)}
    out = []
    for r in ec2.describe_instances(**kw).get("Reservations", []):
        out.extend(r.get("Instances", []))
    return out


def find_security_group(ec2, vpc_id: str | None = None):
    flt = [{"Name": "group-name", "Values": [SG_NAME]}]
    if vpc_id:
        flt.append({"Name": "vpc-id", "Values": [vpc_id]})
    sgs = ec2.describe_security_groups(Filters=flt)["SecurityGroups"]
    return sgs[0] if sgs else None


def find_key_pair(ec2, name: str):
    try:
        kps = ec2.describe_key_pairs(KeyNames=[name])["KeyPairs"]
    except Exception as e:  # InvalidKeyPair.NotFound
        if "NotFound" in str(e):
            return None
        raise
    return kps[0] if kps else None


# ---------------------------------------------------------------- local ssh key


def local_key(region: str) -> tuple[Path, str]:
    """(private key path, key-pair name). The private key is made locally with ssh-keygen and only
    the public half is ever sent to AWS; spotxpand never reads or prints the private key."""
    path = STATE_DIR / "keys" / f"{KEY_PREFIX}-{region}"
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        os.chmod(path.parent, 0o700)
        subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", f"{KEY_PREFIX}-{region}",
                        "-f", str(path)], check=True)
    return path, f"{KEY_PREFIX}-{region}"


def public_key(path: Path) -> str:
    return Path(str(path) + ".pub").read_text().strip()


# ---------------------------------------------------------------- actions (never in dry run)


def tag_spec(kinds, tags: dict) -> list[dict]:
    tl = [{"Key": k, "Value": v} for k, v in tags.items()]
    return [{"ResourceType": k, "Tags": tl} for k in kinds]


def denied(e: Exception) -> bool:
    return "UnauthorizedOperation" in str(e) or "AccessDenied" in str(e)


def _create_tagged(fn, tags_kind: str, tags: dict, warn=print, **kw):
    """Create with tags on create; if the policy only allows tag-on-create for RunInstances, create untagged."""
    try:
        return fn(TagSpecifications=tag_spec([tags_kind], tags), **kw)
    except Exception as e:
        if not denied(e):
            raise
        warn(f"policy refused tagging the new {tags_kind}; creating it untagged")
        return fn(**kw)


def ensure_key_pair(ec2, name: str, pub: str, tags: dict, warn=print) -> bool:
    """Import the public key as a key pair. False if the policy forbids it (user-data then installs
    the key instead)."""
    if find_key_pair(ec2, name):
        return True
    try:
        _create_tagged(ec2.import_key_pair, "key-pair", tags, warn, KeyName=name, PublicKeyMaterial=pub.encode())
        return True
    except Exception as e:
        if denied(e):
            warn("policy refused ImportKeyPair; user-data will install the public key")
            return False
        raise


def _narrow_ssh(rule: dict) -> bool:
    """A single-address SSH rule: harmless enough to leave if it can't be revoked."""
    if rule.get("IpProtocol") != "tcp" or rule.get("FromPort") != 22 or rule.get("ToPort") != 22:
        return False
    return all(c.endswith("/32") or c.endswith("/128") for c in _cidrs(rule))


def _cidrs(rule: dict) -> list[str]:
    return [r["CidrIp"] for r in rule.get("IpRanges", [])] + [r["CidrIpv6"] for r in rule.get("Ipv6Ranges", [])]



def ensure_ssh_only_from(ec2, vpc_id: str, ip: str, tags: dict, warn=print) -> str:
    """A security group whose only ingress is SSH from ip/32. Older rules are revoked; if the policy
    forbids revoking, old single-address SSH rules are left (with a warning) and anything wider refuses
    the run."""
    sg = find_security_group(ec2, vpc_id)
    if sg is None:
        gid = _create_tagged(ec2.create_security_group, "security-group", tags, warn, GroupName=SG_NAME,
                             Description=SG_DESCRIPTION, VpcId=vpc_id)["GroupId"]
        perms = []
    else:
        gid, perms = sg["GroupId"], sg.get("IpPermissions", [])
    want = f"{ip}/32"
    stale = []
    have = False
    for p in perms:
        for r in p.get("IpRanges", []):
            if p.get("IpProtocol") == "tcp" and p.get("FromPort") == 22 and p.get("ToPort") == 22 \
                    and r.get("CidrIp") == want:
                have = True
            else:
                stale.append({"IpProtocol": p["IpProtocol"], "FromPort": p.get("FromPort"),
                              "ToPort": p.get("ToPort"), "IpRanges": [{"CidrIp": r["CidrIp"]}]})
        for r in p.get("Ipv6Ranges", []):
            stale.append({"IpProtocol": p["IpProtocol"], "FromPort": p.get("FromPort"),
                          "ToPort": p.get("ToPort"), "Ipv6Ranges": [{"CidrIpv6": r["CidrIpv6"]}]})
    if stale:
        try:
            ec2.revoke_security_group_ingress(GroupId=gid, IpPermissions=stale)
        except Exception as e:
            if not denied(e):
                raise
            wide = [r for r in stale if not _narrow_ssh(r)]
            if wide:
                raise GuardError(f"security group {gid} has rules wider than one SSH address and the policy "
                                 f"can't revoke them (add ec2:RevokeSecurityGroupIngress): {wide}")
            warn(f"policy can't revoke old SSH rules on {gid}; left open: "
                 + ", ".join(c for r in stale for c in _cidrs(r)))
    if not have:
        ec2.authorize_security_group_ingress(GroupId=gid, IpPermissions=[{
            "IpProtocol": "tcp", "FromPort": 22, "ToPort": 22,
            "IpRanges": [{"CidrIp": want, "Description": "spotxpand caller"}]}])
    return gid


def user_data(max_hours: float, pub: str | None = None, ssh_user: str = "ubuntu") -> str:
    """Boot script: the instance terminates itself after max_hours, whatever happens to spotxpand.

    Two independent timers: `shutdown -h +N` and a systemd timer, so one `shutdown -c` doesn't
    lift the cap. Shutdown behaviour is `terminate`, so halting = terminating."""
    minutes = max(1, int(round(max_hours * 60)))
    lines = [
        "#!/bin/bash",
        f"shutdown -h +{minutes} 'spotxpand: max-hours reached'",
        f"systemd-run --on-active={minutes + 2}min --unit=spotxpand-deadline /sbin/shutdown -h now || true",
        f"echo {minutes} > /var/log/spotxpand-max-minutes",
    ]
    if pub:
        home = f"/home/{ssh_user}"
        lines += [
            f"install -d -m 700 -o {ssh_user} -g {ssh_user} {home}/.ssh",
            f"echo '{pub}' >> {home}/.ssh/authorized_keys",
            f"chown {ssh_user}:{ssh_user} {home}/.ssh/authorized_keys && chmod 600 {home}/.ssh/authorized_keys",
        ]
    return "\n".join(lines) + "\n"


def run_params(*, ami: dict, itype: str, subnet: str, sg: str, key_name: str | None, user_data_text: str,
               tags: dict, disk_gb: int, max_bid: float) -> dict:
    """RunInstances arguments for one one-time spot instance. Pure, so the tests can check it."""
    p = {
        "ImageId": ami["ImageId"],
        "InstanceType": itype,
        "MinCount": 1,
        "MaxCount": 1,
        "InstanceInitiatedShutdownBehavior": "terminate",
        "InstanceMarketOptions": {
            "MarketType": "spot",
            "SpotOptions": {"SpotInstanceType": "one-time", "InstanceInterruptionBehavior": "terminate",
                            "MaxPrice": f"{max_bid:.4f}"}},
        "NetworkInterfaces": [{"DeviceIndex": 0, "SubnetId": subnet, "Groups": [sg],
                               "AssociatePublicIpAddress": True, "DeleteOnTermination": True}],
        "BlockDeviceMappings": [{"DeviceName": ami["RootDeviceName"],
                                 "Ebs": {"VolumeSize": int(disk_gb), "VolumeType": "gp3",
                                         "DeleteOnTermination": True}}],
        "UserData": user_data_text,
        # IMDSv2 only, one hop: and no instance profile is ever attached, so the box holds no AWS credentials
        "MetadataOptions": {"HttpTokens": "required", "HttpPutResponseHopLimit": 1},
        # The spot request itself is not tagged: tagging it needs RunInstances on spot-instances-request/*
        # with a tag condition, which the reference policy doesn't grant (spotxpand check). The
        # instance, its volume and ENI carry the tag, and every guard works on instances.
        "TagSpecifications": tag_spec(["instance", "volume", "network-interface"], tags),
    }
    if key_name:
        p["KeyName"] = key_name
    return p


def terminate(ec2, ids, key: str, value: str) -> list[str]:
    """Terminate only instances that carry key=value; refuse the whole call otherwise."""
    ids = list(ids)
    if not ids:
        return []
    insts = tagged_instances(ec2, key, value, ids=ids)
    found = {i["InstanceId"] for i in insts}
    missing = [i for i in ids if i not in found]
    if missing:
        raise GuardError(f"no such instance(s): {', '.join(missing)}")
    check_tagged(insts, key, value)
    ec2.terminate_instances(InstanceIds=ids)
    return ids


__all__ = ["GuardedEc2", "has_tag"]
