# spotXpand

Capped AWS spot instances for two jobs:

1. **One-off runs.** Rent a spot GPU (or any instance) for one command: upload your code, run it, pull the results back, terminate. The cost and lifetime are capped before launch.
2. **GitHub Actions overflow.** Every 10 minutes, spotXpand predicts whether the queued PR jobs will finish on your own self-hosted runners by a deadline (say 08:00). If they won't, it launches ephemeral spot runners, each taking one job, within a nightly dollar cap.

```
pip install .
spotxpand run --type g6e.xlarge --max-hours 1 --max-usd 3 --up ./trainer --down out -- python trainer/train.py
spotxpand autoscale --dry-run      # what the overflow would do right now
```

See [INSTALL.md](INSTALL.md) for the AWS and GitHub setup, and [USAGE.md](USAGE.md) for every command and the config file.

## How it works

**One-off runs (`spotxpand run`).** The run is planned with read-only Describe calls: the cheapest availability zone, the newest Deep Learning AMI, and the cost guard (spot $/h × `--max-hours` ≤ `--max-usd`). It then launches one one-time spot instance, rsyncs `--up` into `~/work`, runs the command, streams its log, rsyncs `--down` back, and terminates.

**Actions overflow (`spotxpand autoscale`).** Each tick does the following:
- Reads the PR job queue, your runners and recent job durations with `gh`.
- Simulates the queue first-in first-out on the runners that will be there. Some can be limited to set hours, for example a workstation that takes jobs only by day.
- If the last job would finish after the deadline, launches the fewest spot runners that make it on time.

Each runner boots from an image you bake once (`spotxpand bake`: the Actions runner plus your own setup script). It registers as an `--ephemeral` runner, takes one job and halts.

## Safety model

- **Hard caps before launch.** The cost guard refuses a run whose spot price × max hours exceeds `--max-usd`. The spot `MaxPrice` holds that rate even if the market moves. Autoscale also caps runners alive at once, the dollars per night window (spent plus what running boxes may still spend), and dollars per runner.
- **Self-terminating instances.** Shutdown means terminate. User-data schedules `shutdown` at max hours with two independent timers, so a box dies on time even if your laptop sleeps or spotXpand crashes. A runner also halts after its one job, or after 20 minutes with no job.
- **Tag-scoped kill.** Everything is launched with a tag (`project=spotxpand`, or `project=spotxpand-ci` for runners). `ls`, `kill` and the idle backstop only touch instances carrying it, and they check the tag again before terminating.
- **Ledger.** Every launch is written to `~/.spotxpand/ledger.jsonl` the moment EC2 returns, and every end is recorded with hours and estimated dollars. Autoscale budgets from it.
- **No credentials on the box.** There is no instance profile; IMDSv2 is required with a hop limit of 1. SSH is open only to your IP. The runner registration token goes over ssh stdin and never into user-data, argv or a log. Uploads are refused if they contain keys, `.env` files or other secrets (the deny-list is extendable).
- **Dry runs and a kill switch.** `--dry-run` makes Describe calls only, and the EC2 wrapper refuses anything else. Autoscale ships with `"enabled": false`: off, it logs what it would do and launches nothing.

## A real result

One project's full test suite took **40 min on a c7a.8xlarge spot runner**, against **2 h 09 min on the home box**. A PR job on spot costs about **$0.25–0.50** (c7a.8xlarge at about $0.62/h spot, boot included). With a $4 night cap, that is 8 or more overnight PR jobs that would otherwise have missed the morning.

## Status

Early. The test suite runs offline against fake EC2 and GitHub clients:

```
pip install -e '.[test]'
python -m pytest -q tests examples
```

## License

MIT. See [LICENSE](LICENSE).
