"""`spotxpand check`: ask EC2 whether the policy allows each call a run makes, with DryRun=True.

DryRun calls create nothing and cost nothing: EC2 answers DryRunOperation ("would succeed") or
UnauthorizedOperation. Every mutating call goes through DryRunOnlyEc2, which refuses any call that
doesn't carry DryRun=True, so this command cannot create anything.
"""
from __future__ import annotations

from . import aws
from .guards import GuardError, check_instance_type, max_spot_bid

PROBE_PUB = ("ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIDryRunOnlyProbeKeyNotUsedAnywhere0000000000 spotxpand-check")


class DryRunOnlyEc2(aws.GuardedEc2):
    def __getattr__(self, name):
        attr = getattr(self._client, name)
        if not callable(attr) or name in ("get_waiter",):
            return attr

        def call(*a, **kw):
            if not name.startswith(aws.READ_ONLY_PREFIXES) and kw.get("DryRun") is not True:
                raise GuardError(f"check: refusing EC2 {name} without DryRun=True")
            self.calls.append(name)
            return attr(*a, **kw)

        return call


def verdict(fn, **kw) -> tuple[str, str]:
    """('would succeed' | 'DENIED' | 'error', detail)."""
    try:
        fn(DryRun=True, **kw)
        return "error", "returned without DryRunOperation (unexpected)"
    except Exception as e:
        code = getattr(e, "response", {}).get("Error", {}).get("Code", "") or str(e)
        msg = getattr(e, "response", {}).get("Error", {}).get("Message", "") or str(e)
        if "DryRunOperation" in code:
            return "would succeed", ""
        if "UnauthorizedOperation" in code or "AccessDenied" in code:
            return "DENIED", msg
        return "error", f"{code}: {msg}"


def decode(sts, msg: str) -> str:
    """Decode an encoded authorization failure, if the policy allows sts:DecodeAuthorizationMessage."""
    marker = "Encoded authorization failure message: "
    if sts is None or marker not in msg:
        return ""
    enc = msg.split(marker, 1)[1].strip()
    try:
        return sts.decode_authorization_message(EncodedMessage=enc)["DecodedMessage"]
    except Exception as e:
        return f"(could not decode: {type(e).__name__})"


def run_check(ec2: DryRunOnlyEc2, *, itype: str, az: str | None, max_hours: float, max_usd: float,
              tag_key: str, tag_value: str, disk_gb: int = 150, ami_name: str = aws.DEFAULT_AMI_NAME,
              ami_owner: str = "amazon", families=("g6", "g6e"), bake_probes: bool = False,
              sts=None, out=print) -> list[dict]:
    check_instance_type(itype, families)
    tags = {tag_key: tag_value}
    subnets = aws.default_subnets(ec2)
    prices = aws.spot_prices(ec2, itype)
    usable = {z: p for z, p in prices.items() if z in subnets and (az is None or z == az)}
    if not usable:
        raise GuardError(f"no usable AZ for {itype}")
    zone = min(usable, key=usable.get)
    vpc = ec2.describe_subnets(SubnetIds=[subnets[zone]])["Subnets"][0]["VpcId"]
    sg = aws.find_security_group(ec2, vpc) or ec2.describe_security_groups(
        Filters=[{"Name": "vpc-id", "Values": [vpc]}, {"Name": "group-name", "Values": ["default"]}])["SecurityGroups"][0]
    ami = aws.find_ami(ec2, ami_name, owner=ami_owner)
    disk = max(disk_gb, aws.root_size_gb(ami))
    kp = aws.find_key_pair(ec2, aws.KEY_PREFIX + "-" + aws.region_of(ec2))      # as the real launch sends it
    full = aws.run_params(ami=ami, itype=itype, subnet=subnets[zone], sg=sg["GroupId"],
                          key_name=kp["KeyName"] if kp else None,
                          user_data_text=aws.user_data(max_hours), tags={**tags, "Name": f"spotxpand-{itype}"},
                          disk_gb=disk, max_bid=max_spot_bid(max_usd, max_hours, disk))
    out(f"probing {itype} spot in {zone} (${usable[zone]:.4f}/h), {ami['ImageId']}, sg {sg['GroupId']} "
        f"({sg.get('GroupName')}), all calls DryRun=True")

    no_spot = {k: v for k, v in full.items() if k != "InstanceMarketOptions"}
    spot_tag = dict(full, TagSpecifications=full["TagSpecifications"] + aws.tag_spec(["spot-instances-request"], tags))
    untagged = {k: v for k, v in full.items() if k != "TagSpecifications"}
    sg_rule = [{"IpProtocol": "tcp", "FromPort": 22, "ToPort": 22,
                "IpRanges": [{"CidrIp": "192.0.2.1/32", "Description": "spotxpand check"}]}]
    probes = [
        ("RunInstances: the run's request (spot; instance, volume, ENI tagged)", ec2.run_instances, full),
        ("RunInstances: same, spot request tagged too (info)", ec2.run_instances, spot_tag),
        ("RunInstances: same, on-demand (isolates spot)", ec2.run_instances, no_spot),
        ("RunInstances: no tags (must be DENIED)", ec2.run_instances, untagged),
        ("CreateSecurityGroup: tagged", ec2.create_security_group,
         dict(GroupName="spotxpand-check", Description="dry run", VpcId=vpc,
              TagSpecifications=aws.tag_spec(["security-group"], tags))),
        ("CreateSecurityGroup: untagged", ec2.create_security_group,
         dict(GroupName="spotxpand-check", Description="dry run", VpcId=vpc)),
        (f"AuthorizeSecurityGroupIngress on {sg['GroupId']}", ec2.authorize_security_group_ingress,
         dict(GroupId=sg["GroupId"], IpPermissions=sg_rule)),
        (f"RevokeSecurityGroupIngress on {sg['GroupId']}", ec2.revoke_security_group_ingress,
         dict(GroupId=sg["GroupId"], IpPermissions=sg_rule)),
        ("ImportKeyPair: tagged", ec2.import_key_pair,
         dict(KeyName="spotxpand-check", PublicKeyMaterial=PROBE_PUB.encode(),
              TagSpecifications=aws.tag_spec(["key-pair"], tags))),
        ("ImportKeyPair: untagged", ec2.import_key_pair,
         dict(KeyName="spotxpand-check", PublicKeyMaterial=PROBE_PUB.encode())),
        (f"CreateTags on {sg['GroupId']} (outside a create)", ec2.create_tags,
         dict(Resources=[sg["GroupId"]], Tags=[{"Key": tag_key, "Value": tag_value}])),
    ]
    if bake_probes:
        # No builder or image exists yet, so these use placeholder ids: an InvalidInstanceID/InvalidAMIID answer
        # means authorization was not the problem EC2 hit first (inconclusive); UnauthorizedOperation is a real no.
        ptags = [{"Key": tag_key, "Value": tag_value}]
        probes += [
            ("CreateImage, tagged image+snapshot (placeholder instance)", ec2.create_image,
             dict(InstanceId="i-0123456789abcdef0", Name="spotxpand-ci-check", NoReboot=True,
                  TagSpecifications=[{"ResourceType": "image", "Tags": ptags},
                                     {"ResourceType": "snapshot", "Tags": ptags}])),
            ("DeregisterImage (placeholder image)", ec2.deregister_image, dict(ImageId="ami-0123456789abcdef0")),
            ("DeleteSnapshot (placeholder snapshot)", ec2.delete_snapshot, dict(SnapshotId="snap-0abcdef1234567890")),
        ]
    results = []
    for label, fn, kw in probes:
        v, detail = verdict(fn, **kw)
        row = {"call": label, "verdict": v, "detail": detail}
        if v == "DENIED":
            row["decoded"] = decode(sts, detail)
        results.append(row)
        out(f"  {v:13} {label}")
        if v != "would succeed":
            out(f"      {row.get('decoded') or detail}"[:2000])
    return results


__all__ = ["run_check", "DryRunOnlyEc2", "verdict"]
