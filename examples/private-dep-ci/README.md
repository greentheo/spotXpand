# Example: MyApp's CI overflow

This is the setup spotXpand was built for. MyApp is a Python app whose test suite needs:
- a conda environment (`cadquery` and GL libraries);
- the app's pip requirements;
- a **private** git dependency (`privlib`), pinned by commit in the app's Makefile and installed with `pip install "privlib @ git+URL@REF"`.

Own runners: an always-on server (`server*`) and two workstation runners (`workstation*`) that take PR jobs only from 06:00 to 17:45 and go offline at 20:45. Goal: the PR queue clear by 08:00 (America/Denver), at most $8 a night on spot.

| File | What it is |
|---|---|
| `autoscale.json` | The autoscale config. Copy it to `~/.spotxpand/autoscale.json` and set `repo` and the paths. |
| `deny.txt` | Extra upload rules: the app's private design data. Copy it to `~/.spotxpand/deny.txt`. |
| `version.sh` | Prints the image version: the Makefile's dependency pins on `origin/main`. |
| `stage.sh` | Builds the `--files` directory for the bake: the pip requirements, a bare mirror of the private dependency at its pin, and `dep.vars`. |
| `setup.sh` | The bake's setup script (as root): GL libraries, the dependency mirror with `url.insteadOf`, then `env.sh` as the runner user. |
| `env.sh` | As the runner user: warms micromamba where the workflow's `setup-micromamba` looks, installs the requirements and the pinned dependency, then runs `envcheck.py`. |
| `envcheck.py` | Fails the bake unless the dependency is the pinned git build. A same-named package on PyPI once slipped in through a quoting bug. |
| `test_example.py` | Tests for the scripts above. |

Bake and run:

```
DEP_URL=https://github.com/OWNER/privlib.git \
  examples/private-dep-ci/stage.sh ~/src/app ~/src/privlib /tmp/bake-files
spotxpand bake --tag project=myapp-ci --setup examples/private-dep-ci/setup.sh --files /tmp/bake-files \
  --version-cmd 'examples/private-dep-ci/version.sh ~/src/app'
spotxpand autoscale --config examples/private-dep-ci/autoscale.json --dry-run
```

Result: the full suite took 40 min on a c7a.8xlarge spot runner, against 2 h 09 min on the home server; a PR job costs about $0.25–0.50.
