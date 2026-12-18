# Installing spotXpand

## 1. The tool

```
git clone <this repo> spotxpand && cd spotxpand
pip install .                  # or: pip install -e '.[test]' to run the tests
spotxpand --help
```

You need Python 3.9+, boto3 (installed with it), and `ssh`, `ssh-keygen` and `rsync` on PATH. The Actions overflow also needs the GitHub CLI `gh`, logged in.

State lives in `~/.spotxpand/` (set `SPOTXPAND_HOME` to move it): the ledger, ssh keys, pinned host keys, the autoscale config, its log and its state.

## 2. AWS account

- **Spot quota.** Service Quotas → EC2:
  - for GPUs: "All G and VT Spot Instance Requests" (4 vCPUs for one `xlarge`, 8 for a `2xlarge`);
  - for CPU runners: "All Standard (A, C, D, H, I, M, R, T, Z) Spot Instance Requests" (32 vCPUs per c7a.8xlarge runner, 16 for the c7a.4xlarge bake builder).
- **A budget alarm.** AWS Budgets, for example $50/month. spotXpand's caps are estimates from spot prices; billing is the final word.
- **An IAM user** with the policy below and nothing else. Configure it under its own profile:

```
aws configure --profile spotxpand      # access key of the IAM user; region, e.g. us-west-2
export SPOTXPAND_PROFILE=spotxpand     # or pass --profile each time
```

spotXpand never reads the credentials itself: boto3 loads the named profile.

### IAM policy: least privilege

Replace `REGION` with your region, and adjust the instance types you allow. One policy covers both modes:
- one-off runs use tag `project=spotxpand` and GPU types;
- CI runners and the bake use tag `project=spotxpand-ci` and CPU types.

Every `Resource` uses `*` for the account, so no account id is needed. Even minified, the document is about 2,250 characters, over the 2,048-character limit for an inline user policy. Create it as a **customer-managed policy** and attach that to the user.

```json
{
  "Version": "2012-10-17",
  "Statement": [
    {"Sid": "Read", "Effect": "Allow", "Action": "ec2:Describe*", "Resource": "*"},

    {"Sid": "LaunchTaggedOnly", "Effect": "Allow", "Action": "ec2:RunInstances",
     "Resource": "arn:aws:ec2:*:*:instance/*",
     "Condition": {"StringEquals": {"aws:RequestedRegion": "REGION",
                                    "aws:RequestTag/project": ["spotxpand", "spotxpand-ci"],
                                    "ec2:InstanceType": ["g6.xlarge", "g6e.xlarge", "g6e.2xlarge",
                                                         "c7a.4xlarge", "c7a.8xlarge", "c7i.8xlarge"]}}},
    {"Sid": "LaunchSupportingResources", "Effect": "Allow", "Action": "ec2:RunInstances",
     "Resource": ["arn:aws:ec2:*::image/*", "arn:aws:ec2:*:*:subnet/*", "arn:aws:ec2:*:*:network-interface/*",
                  "arn:aws:ec2:*:*:volume/*", "arn:aws:ec2:*:*:key-pair/*", "arn:aws:ec2:*:*:security-group/*"]},

    {"Sid": "TagOnlyWhileCreating", "Effect": "Allow", "Action": "ec2:CreateTags", "Resource": "*",
     "Condition": {"StringEquals": {"ec2:CreateAction": ["RunInstances", "CreateSecurityGroup", "ImportKeyPair",
                                                         "CreateImage"]}}},

    {"Sid": "TerminateOwnOnly", "Effect": "Allow", "Action": ["ec2:TerminateInstances", "ec2:StopInstances"],
     "Resource": "arn:aws:ec2:*:*:instance/*",
     "Condition": {"StringEquals": {"aws:ResourceTag/project": ["spotxpand", "spotxpand-ci"]}}},

    {"Sid": "SshSetup", "Effect": "Allow",
     "Action": ["ec2:ImportKeyPair", "ec2:CreateSecurityGroup", "ec2:AuthorizeSecurityGroupIngress"],
     "Resource": "*"},
    {"Sid": "RevokeOwnSsh", "Effect": "Allow", "Action": "ec2:RevokeSecurityGroupIngress",
     "Resource": "arn:aws:ec2:*:*:security-group/*",
     "Condition": {"StringEquals": {"aws:ResourceTag/project": ["spotxpand", "spotxpand-ci"]}}},

    {"Sid": "BakeImageFromOwnBuilder", "Effect": "Allow", "Action": "ec2:CreateImage",
     "Resource": "arn:aws:ec2:*:*:instance/*",
     "Condition": {"StringEquals": {"aws:ResourceTag/project": "spotxpand-ci"}}},
    {"Sid": "BakeImageOutputs", "Effect": "Allow", "Action": "ec2:CreateImage",
     "Resource": ["arn:aws:ec2:*::image/*", "arn:aws:ec2:*::snapshot/*"]},
    {"Sid": "RemoveOwnOldImages", "Effect": "Allow", "Action": ["ec2:DeregisterImage", "ec2:DeleteSnapshot"],
     "Resource": ["arn:aws:ec2:*::image/*", "arn:aws:ec2:*::snapshot/*"],
     "Condition": {"StringEquals": {"aws:ResourceTag/project": "spotxpand-ci"}}},

    {"Sid": "SpotServiceRole", "Effect": "Allow", "Action": "iam:CreateServiceLinkedRole", "Resource": "*",
     "Condition": {"StringEquals": {"iam:AWSServiceName": "spot.amazonaws.com"}}}
  ]
}
```

If you only want one mode, drop the other tag and its instance types, and for one-off runs only, the three `*Image*` statements.

Check it without creating anything. These send every mutating call with `DryRun=True` and print "would succeed" or the denied action and resource:

```
spotxpand check --type g6e.xlarge --max-hours 1 --max-usd 3
spotxpand check --ci --type c7a.8xlarge
```

Notes on how spotXpand behaves under a tighter policy:
- **Without the setup tags.** If `CreateTags` isn't allowed for `CreateSecurityGroup`/`ImportKeyPair`, the security group and key pair are created untagged, with a warning. Instances, volumes and network interfaces are always tagged at launch.
- **Without `RevokeSecurityGroupIngress`.** When your IP changes, a stale `/32` SSH rule is left in place with a warning. A wider rule refuses the run.
- **Without `DeregisterImage`.** A bake still succeeds, and older images stay, with a warning.
- **The spot request itself is not tagged.** That would need `RunInstances` on `spot-instances-request/*`.

## 3. GitHub (Actions overflow only)

spotXpand talks to GitHub through `gh`. Log in as an account with admin rights on the repository, because minting runner registration tokens needs admin:

```
gh auth login
gh api repos/OWNER/REPO --jq .permissions.admin      # must print true
```

If you log in with a token instead:
- **Fine-grained token**, for that one repository:
  - *Administration: read and write* (registration tokens, listing and removing runners);
  - *Actions: read* (runs and jobs, for the queue and job durations);
  - *Metadata: read*.
- **Classic token:** the `repo` scope.

The token stays on your machine. A box only ever sees a one-hour registration token, sent on ssh stdin.

Then:
1. **Bake the runner image** once. Re-bake when your dependencies change, and about monthly so the Actions runner stays within GitHub's supported versions:

   ```
   spotxpand bake --setup ./ci/setup.sh --files ./ci/files --version "deps-$(git rev-parse --short HEAD)"
   ```

   See [examples/private-dep-ci/](examples/private-dep-ci/) for a full recipe: a conda environment, pip requirements, and a private git dependency baked in as a local mirror, so jobs need no extra credentials.
2. **Point your PR jobs at the labels.** The PR workflow's `runs-on` must accept the spot runner's labels, for example `[self-hosted, pr]` with your own runners also labelled `pr`. Keep fork PRs off self-hosted runners. The runner's `--max-hours` must exceed the job's `timeout-minutes`.
3. **Write the autoscale config**, `~/.spotxpand/autoscale.json`, as described in [USAGE.md](USAGE.md#autoscale-config). It is created with `"enabled": false` on the first `spotxpand autoscale`. Set `repo`, `tz`, your runner `classes` and the caps, then watch a few `--dry-run` ticks before you flip `enabled`.

## 4. Run autoscale every 10 minutes

Use whichever scheduler your machine has. A tick takes about 20 s with nothing to launch, plus about 1.5 min per runner it launches. A lock file keeps ticks from overlapping. Make sure `gh`, `ssh` and `rsync` are on the scheduler's PATH.

**macOS (launchd)**: save as `~/Library/LaunchAgents/com.example.spotxpand-autoscale.plist`, then `launchctl load` it:

```xml
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>com.example.spotxpand-autoscale</string>
  <key>ProgramArguments</key><array>
    <string>/path/to/python3</string><string>-m</string><string>spotxpand.cli</string><string>autoscale</string>
  </array>
  <key>EnvironmentVariables</key><dict><key>PATH</key><string>/opt/homebrew/bin:/usr/bin:/bin</string></dict>
  <key>StartInterval</key><integer>600</integer>
  <key>RunAtLoad</key><true/>
  <key>StandardOutPath</key><string>/tmp/spotxpand-autoscale.out</string>
  <key>StandardErrorPath</key><string>/tmp/spotxpand-autoscale.out</string>
</dict></plist>
```

**Linux (systemd user timer)**: in `~/.config/systemd/user/`, then `systemctl --user enable --now spotxpand-autoscale.timer`:

```ini
# spotxpand-autoscale.service
[Unit]
Description=spotXpand autoscale tick
[Service]
Type=oneshot
ExecStart=%h/.local/bin/spotxpand autoscale

# spotxpand-autoscale.timer
[Unit]
Description=spotXpand autoscale every 10 min
[Timer]
OnBootSec=2min
OnUnitActiveSec=10min
[Install]
WantedBy=timers.target
```

Run `loginctl enable-linger $USER` so the timer runs while you're logged out.

**cron**:

```
*/10 * * * * PATH=/usr/local/bin:/usr/bin:/bin $HOME/.local/bin/spotxpand autoscale >> $HOME/.spotxpand/autoscale.cron.log 2>&1
```
