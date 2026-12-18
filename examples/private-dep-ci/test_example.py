"""Tests for the MyApp example (run: python -m pytest -q tests examples)."""
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from spotxpand import autoscale as au

HERE = Path(__file__).parent
DEP_URL = "https://github.com/OWNER/privlib.git"


def git(*args, cwd):
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *args], cwd=cwd, check=True,
                   capture_output=True)


@pytest.fixture
def repos(tmp_path):
    w = tmp_path / "privlib"
    w.mkdir()
    git("init", "-q", cwd=w)
    (w / "a.py").write_text("x = 1\n")
    git("add", ".", cwd=w)
    git("commit", "-qm", "one", cwd=w)
    ref = subprocess.run(["git", "rev-parse", "HEAD"], cwd=w, capture_output=True, text=True).stdout.strip()
    c = tmp_path / "app"
    c.mkdir()
    git("init", "-q", cwd=c)
    (c / "Makefile").write_text(f"PRIVLIB_REF ?= {ref}\nUNFOLD_REF  ?= 8fc66c94\n")
    (c / "requirements-pip.txt").write_text("pytest\n")
    git("add", ".", cwd=c)
    git("commit", "-qm", "one", cwd=c)
    return c, w, ref


def test_version_is_the_sorted_makefile_pins(repos):
    c, w, ref = repos
    out = subprocess.run(["bash", str(HERE / "version.sh"), str(c), "HEAD"], capture_output=True, text=True,
                         check=True).stdout.strip()
    assert out == f"PRIVLIB_REF={ref},UNFOLD_REF=8fc66c94"


def stage(repos, tmp_path):
    c, w, ref = repos
    out = tmp_path / "files"
    subprocess.run(["bash", str(HERE / "stage.sh"), str(c), str(w), str(out), "HEAD"], check=True,
                   capture_output=True, env={**os.environ, "DEP_URL": DEP_URL})
    return out


def test_stage_builds_the_files_dir(repos, tmp_path):
    out = stage(repos, tmp_path)
    assert (out / "requirements-pip.txt").read_text() == "pytest\n"
    assert (out / "dep.git" / "HEAD").exists() and (out / "env.sh").exists() and (out / "envcheck.py").exists()
    env = subprocess.run(["bash", "-c", f'source {out}/dep.vars; echo "$DEP_NAME|$DEP_URL|$DEP_REF|$CONDA_PKGS"'],
                         capture_output=True, text=True, check=True).stdout.strip()
    assert env == f"privlib|{DEP_URL}|{repos[2]}|python=3.11 cadquery libgl libegl libglu"
    from spotxpand.guards import check_uploads
    check_uploads([out], home=str(tmp_path / "home"))           # nothing the upload guard refuses


def test_stage_refuses_a_pin_the_dep_checkout_lacks(repos, tmp_path):
    c, w, ref = repos
    (c / "Makefile").write_text("PRIVLIB_REF ?= " + "f" * 40 + "\n")
    git("commit", "-qam", "two", cwd=c)
    r = subprocess.run(["bash", str(HERE / "stage.sh"), str(c), str(w), str(tmp_path / "f"), "HEAD"],
                       capture_output=True, text=True, env={**os.environ, "DEP_URL": DEP_URL})
    assert r.returncode != 0 and "is not in" in r.stderr


def test_env_sh_passes_the_dep_spec_as_one_argument(repos, tmp_path):
    """Inline quoting once split the spec and pip took "privlib" from PyPI. Run env.sh for real against a stub
    micromamba and look at the argv each call got."""
    out = stage(repos, tmp_path)
    calls, mm = tmp_path / "calls", tmp_path / "mm"
    mm.write_text(f'#!/bin/bash\nfor a in "$@"; do printf "%s\\x1f" "$a"; done >> {calls}\necho >> {calls}\n')
    mm.chmod(0o755)
    subprocess.run(["bash", str(out / "env.sh")], check=True,
                   env={**os.environ, "MM": str(mm), "F": str(out), "RUNNER_DIR": str(tmp_path / "runner")})
    argvs = [line.rstrip("\x1f").split("\x1f") for line in calls.read_text().splitlines()]
    assert argvs[0][-6:] == ["conda-forge", "python=3.11", "cadquery", "libgl", "libegl", "libglu"]
    assert argvs[2] == ["run", "-n", "myapp", "python", "-m", "pip", "install", "-q",
                        f"privlib @ git+{DEP_URL}@{repos[2]}"]
    assert argvs[3] == ["run", "-n", "myapp", "python", str(out / "envcheck.py"), "privlib", repos[2], DEP_URL,
                        "cadquery", "privlib"]


def test_envcheck_refuses_a_same_named_pypi_package(tmp_path):
    site = tmp_path / "site"
    for mod in ("cadquery", "privlib"):
        (site / mod).mkdir(parents=True)
        (site / mod / "__init__.py").write_text("")
    di = site / "privlib-0.6.0.dist-info"
    di.mkdir()
    (di / "METADATA").write_text("Metadata-Version: 2.1\nName: privlib\nVersion: 0.6.0\n")
    env = {**os.environ, "PYTHONPATH": str(site)}
    argv = [sys.executable, str(HERE / "envcheck.py"), "privlib", "a" * 40, DEP_URL, "cadquery", "privlib"]
    r = subprocess.run(argv, env=env, capture_output=True, text=True)
    assert r.returncode != 0 and "not the pinned git build" in r.stderr
    (di / "direct_url.json").write_text(json.dumps({"url": DEP_URL, "vcs_info": {"vcs": "git", "commit_id": "a" * 40}}))
    r = subprocess.run(argv, env=env, capture_output=True, text=True)
    assert r.returncode == 0 and "env ok" in r.stdout


def test_setup_sh_parses():
    subprocess.run(["bash", "-n", str(HERE / "setup.sh")], check=True)


def test_autoscale_config_loads(tmp_path):
    c = au.load_config(HERE / "autoscale.json")
    assert c["enabled"] is False and list(c["classes"]) == ["spot", "server", "workstation"]
    assert au.classify("workstation-x-2", c["classes"]) == "workstation" and au.class_spec(c, "workstation")["hours"]
    assert au.parse_tag(c["tag"]) == ("project", "myapp-ci")
