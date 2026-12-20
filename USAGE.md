# Using spotXpand

Every command takes `--profile` (default `$SPOTXPAND_PROFILE` or `spotxpand`), `--region` (default: the profile's) and `--tag KEY=VALUE`. The tag defaults to `project=spotxpand`, or `project=spotxpand-ci` for `runner`, `bake` and `check --ci`.

## One-off runs

### `run`: launch, run one command, pull results, terminate

```
spotxpand run --type g6e.xlarge --max-hours 1 --max-usd 3 \
    --up ./trainer ./data --down out \
    -- 'source /opt/pytorch/bin/activate && python trainer/train.py --out out'
```

- `--up PATH...` is rsynced into `~/work/` on the box. `--up-from HOST:PATH` streams a tree from another ssh host through this machine without a local copy, for example model weights on a GPU server.
- `--down PATH...` (relative to `~/work`) and the log come back to `--out/<instance-id>/` (default `spotxpand-out/`).
- At `--max-hours` minus `--grace-min` (default 8), the command gets SIGTERM so results can still be pulled; its exit code is recorded as 124. At `--max-hours` the box halts and terminates itself, whatever state spotXpand is in.
- `--families` (default `g6,g6e`) is a local guard on the instance type, backing up the IAM condition.
- `--ami` / `--ami-name` choose the image. The default is the newest *Deep Learning OSS Nvidia Driver AMI GPU PyTorch (Ubuntu)*.
- `--deny GLOB` adds a file pattern to refuse uploading (see [Upload deny-list](#upload-deny-list)).
- `--dry-run` prints the plan (zone, price, estimate, image, uploads) and makes Describe calls only.

Ctrl-C, an error or a spot interruption still ends in a tag-checked terminate and a ledger `end` line.

### `ls` and `kill`

```
spotxpand ls                      # live tagged instances: uptime, $/h now, est. $ so far (both default tags)
spotxpand ls --all-states         # include recently terminated
spotxpand kill i-0123456789abcdef0
spotxpand kill --all              # every live instance with the tag
spotxpand kill --all --dry-run
```

`kill` describes the ids first and refuses if any of them lacks the tag.

### `check`: what the IAM policy allows

```
spotxpand check --type g6e.2xlarge --max-hours 1.5 --max-usd 3
spotxpand check --ci --type c7a.8xlarge
```

Every mutating call goes out with `DryRun=True`, so nothing is created. Each call prints "would succeed" or the denied action and resource.

## GitHub Actions overflow

### `bake`: the runner image

```
spotxpand bake --setup ci/setup.sh --files ci/files --version "deps-$(git rev-parse --short HEAD)"
spotxpand bake --setup ci/setup.sh --version-cmd 'ci/version.sh'     # the version from a command
spotxpand bake --setup ci/setup.sh --version v1 --dry-run
```

The bake runs these steps:
1. Launches an Ubuntu 24.04 builder (`--type`, default c7a.4xlarge; 1.5 h / $2 caps).
2. Installs the latest Actions runner in `/opt/actions-runner`.
3. Runs **your setup script as root**, with these variables set:
   - `RUNNER_DIR=/opt/actions-runner`;
   - `RUNNER_USER=ubuntu`;
   - `SPOTXPAND_FILES` (the `--files` directory on the builder);
   - `SPOTXPAND_VERSION`.
4. Creates an image named `<tag value>-<UTC time>`, tagged with your tag and `spotxpand:version`.
5. Terminates the builder and removes older images with that tag (`--keep-old N` keeps some).

The setup script is where your jobs' toolchain goes: packages, a warmed package cache, private dependencies as local git mirrors (`git config --system url.file:///opt/mirrors/x.git.insteadOf https://...`). See [examples/private-dep-ci/](examples/private-dep-ci/).

The `--version` string is whatever identifies what the image carries, such as your dependency pins. A runner given `--want-version` (or autoscale with `image_version` / `image_version_cmd`) refuses an image baked as any other version, so it never runs jobs on a stale environment.

### `runner`: one ephemeral runner by hand

```
spotxpand runner --repo OWNER/REPO                         # c7a.8xlarge, 2 h / $3 caps, labels self-hosted,Linux,X64,spot
spotxpand runner --repo OWNER/REPO --labels pr,spot --max-hours 3.25 --max-usd 4 --detach
spotxpand runner --repo OWNER/REPO --dry-run              # plan + whether your gh login can mint tokens
```

The runner process works like this:
1. It boots from the newest baked image for the tag, or `--ami`.
2. It mints a one-hour registration token with `gh api`, sends it on ssh stdin, and registers `spot-<instance-id>` as `--ephemeral`.
3. The box halts after one job, after `--idle-min` (default 20) with no job, or at `--max-hours`.
4. Without `--detach`, spotXpand waits, streams `runner.log`, then removes any leftover registration and records the end. With `--detach` it returns once the runner is registered, and `ledger --reconcile` records the end later.

### `autoscale`: one tick

```
spotxpand autoscale --dry-run     # read, predict, log; launch nothing
spotxpand autoscale               # what the scheduler runs every 10 min
```

A tick does the following, in order:
1. Records the end of any spot runner that has gone. If one ended **without taking a job**, because your own runner got there first, the tick launches nothing; the next tick decides again.
2. Reads the queued and running same-repo PR jobs that need `pr_label`, your runners, and the durations of recent finished jobs. It takes the median minutes per runner class; spot uses the overall median until it has its own history.
3. Simulates the queue first-in first-out on the runners that will be there:
   - always-on classes, while online with `pr_label`;
   - scheduled classes, only inside their `hours`;
   - live spot runners, one job each, counted from launch + `boot_min` while still booting.
4. If the last job would end after the next `deadline`, launches the fewest spot runners (labels `runner_labels`) that bring it on time. Each is capped at `min(runner_max_usd, what the window has left)`, with hours to match. If even the caps can't make the deadline, it launches as many as they allow.
5. Terminates a spot runner seen idle for `idle_min`. This is a backstop: the box halts itself anyway.
6. Writes one line to `~/.spotxpand/autoscale.log` and the full picture to `~/.spotxpand/autoscale-state.json`.

A typical log line:

```
2026-12-18 06:13 MST queued=2 running=1 slots=server,workstation,workstation spot_alive=0 finish=Fri 09:03 deadline=Fri 08:00 decision=launched i-0abc… at $3.49/3.25 h each: late: fewest runners that make the deadline $0.50/4 night
```

`$0.50/4 night` reads as $0.50 spent of tonight's $4. A `+1.92 held` part is what running runners may still spend under their caps.

#### Autoscale config

`~/.spotxpand/autoscale.json` (or `--config PATH`) is written with these defaults on the first run:

| Key | Default | Meaning |
|---|---|---|
| `enabled` | `false` | Kill switch. Only a literal `true` lets a tick launch or terminate. |
| `repo` | `""` | `OWNER/REPO` to watch. Required. |
| `profile`, `region` | `spotxpand`, profile's | AWS profile and region. |
| `tz` | `UTC` | Time zone for `deadline`, `night_start` and class `hours`. |
| `deadline` | `08:00` | The queue should be clear by the next one of these. |
| `night_start` | `18:00` | The dollar windows: night is `night_start`→`deadline`, day is `deadline`→`night_start`. |
| `night_usd` / `day_usd` | `4.0` / `0.0` | Dollar cap per window. It counts the ledger's ended runners, running runners' spend so far, and what they may still spend under their caps. |
| `max_alive` | `1` | Spot runners alive at once (booting, idle or busy). |
| `tag` | `project=spotxpand-ci` | Tag on runners and images. The backstop only touches instances carrying it. |
| `runner_type`, `families` | `c7a.8xlarge`, `["c7a","c7i"]` | Instance type, and the families allowed. |
| `runner_max_hours` | `3.25` | Per-runner lifetime. Must exceed your PR jobs' `timeout-minutes`. |
| `runner_max_usd` | `4.0` | Per-runner cap, further limited by what the window has left. |
| `runner_labels` | `pr,spot` | Labels the spot runners register with. |
| `pr_label` | `pr` | The label the watched jobs ask for. |
| `idle_min` | `20` | A runner with no job halts after this; the backstop uses it too. |
| `boot_min` | `3` | Launch → registered and taking a job, used in the prediction. |
| `classes` | see below | Your runners, by name pattern. |
| `history_runs`, `history_jobs` | `20`, `10` | How many finished PR runs to read, and jobs per class, for the medians. |
| `default_job_min` | `45` | Job minutes before there is any history. |
| `main_branch` | `"main"` | A runner busy with a job that isn't a PR job (a push run, say) is free no sooner than that job's start plus the typical push-job minutes on its class, and at least as long again as it has run. A waiting push job to this branch is logged as `main-ahead`; GitHub doesn't hand a free runner the oldest job, so it isn't assumed to go first. |
| `main_wait_min` | `null` | A push job to `main_branch` waiting this long gets one spot runner, if `runner_labels` cover its labels, no runner of yours with them is free within 10 min, no spot runner is up, there's alive room and half an hour of money left. `null`: never. |
| `main_runner_max_usd` | `1.5` | That runner's cap, and what it's held at; a PR runner's is `runner_max_usd`. |
| `full_job_min` | `null` | A non-PR job running past twice its class's PR median is taken as a whole-suite run, this many minutes. `null`: the median of such jobs in the branch's push history. |
| `image_version` | `null` | If set, runners refuse an image baked as any other version. |
| `image_version_cmd`, `image_version_cwd` | `null` | Or a shell command (run in that directory) that prints the version to want. |

`classes` maps a class name to name patterns. The first match wins; `spot` is spotXpand's own and always comes first. A class with `hours` takes jobs only inside them. Its job must also end by `offline_after`, if set, or it dies there and goes back in the queue. A runner matching no class is `other`.

```json
"classes": {
  "spot":        {"match": ["spot-*"]},
  "server":      {"match": ["build-server*"]},
  "workstation": {"match": ["ws-*"], "hours": ["06:00", "17:45"], "offline_after": "20:45"}
}
```

## Ledger

`~/.spotxpand/ledger.jsonl`: one JSON object per line, written by every command that launches.

```json
{"ts": "...", "event": "launch", "kind": "ci-runner", "instance": "i-...", "type": "c7a.8xlarge", "region": "us-west-2", "az": "us-west-2d", "max_hours": 3.25, "hours": null, "spot_usd_per_hour": 0.6205, "est_usd": 2.038, "max_usd": 3.49, "command": "(ci runner, autoscale)", "exit_code": null}
{"ts": "...", "event": "end", "kind": "ci-runner", "instance": "i-...", "hours": 0.4225, "est_usd": 0.2649, "status": "reconciled", "end_from": "seen", ...}
```

- `kind` is `train` (a `run`), `bake` or `ci-runner`.
- `status` is one of `done`, `time-cap` (exit 124), `instance-lost` (spot interruption), `error`, `interrupted-by-user`, `terminated` or `reconciled`.
- `run` end lines also carry `boot_s`, `upload_s`, `command_s` and `download_s`.
- `max_usd` (launch rows) is the box's `--max-usd`. Autoscale holds a running box at it, minus what it has spent so far: its spot MaxPrice lets it spend that much if prices rise.
- `est_usd` is the spot price at launch × wall hours (+ disk). For what you were billed, see Cost Explorer a day later.

```
spotxpand ledger                  # print it
spotxpand ledger --reconcile      # add end lines for detached runners that have terminated (Describe only)
```

## Upload deny-list

`run --up`, `--up-from` and `bake --files` refuse to send any tree that contains these:
- directories `.aws/ .ssh/ .gnupg/ .git/`;
- files `.env*`, `*.env`, `*.pem`, `*.key`, `*.p12`, `*.pfx`, `id_rsa*`, `id_ed25519*`, `id_ecdsa*`, `credentials*`, `.netrc`, `.pypirc`, `*.kdbx`.

Files are refused, not silently skipped. Uploading `~` or `/` is refused outright.

Add your own rules in `~/.spotxpand/deny.txt`, one per line (`#` starts a comment):

```
private/              # a directory name anywhere in the path
data/eval/holdout     # a sub-path
secrets.yaml          # a file name glob
```

## Troubleshooting

**`MaxSpotInstanceCountExceeded` / `VcpuLimitExceeded` at launch.** The account's **spot** vCPU quota for that family is too low, or zero. It is separate from the on-demand quota. Request an increase in Service Quotas → EC2:
- "All G and VT Spot Instance Requests" for GPUs;
- "All Standard (A, C, D, H, I, M, R, T, Z) Spot Instance Requests" for c7a/c7i.

It is per region: check you asked in the region you launch in.

**`InsufficientInstanceCapacity` or no spot price in a zone.** Try `--az` with another zone, or another type. `run --dry-run` shows each zone's price.

**A runner's end time looks late by a few minutes.** EC2 records the termination time only when something terminates the instance through the API. A box that shuts itself down, like every runner after its job, gets no timestamp. `ledger --reconcile` and autoscale then record the end as when they first saw it terminated (`"end_from": "seen"`), at most one tick late and never past the launch's `max_hours`. Autoscale's dollar count is high by that much, never low.

**`image ... was baked as version 'X', not 'Y'`.** Your dependencies moved since the last bake. Run `spotxpand bake` again, or drop `--want-version` / `image_version` if you don't pin.

**`gh login can mint registration tokens: NO`.** The `gh` account needs admin on the repository (see [INSTALL.md](INSTALL.md#3-github-actions-overflow-only)).

**Autoscale launches, but the runner never takes a job.** Check that the workflow's `runs-on` labels are a subset of `self-hosted` plus `runner_labels`, and that `pr_label` matches what the jobs ask for. A runner that ends without a job makes the next tick skip launching, so a mismatch can't loop.

**`UnauthorizedOperation`.** Run `spotxpand check` (or `check --ci`). It names the denied action and resource for each call.

**Nothing in the log for a while.** Look at the scheduler's own output file for a Python traceback, and at `autoscale-state.json` for the last tick. If a tick dies mid-way, the lock is released with the process.
