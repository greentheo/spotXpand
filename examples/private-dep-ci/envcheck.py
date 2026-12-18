"""Fails the bake unless DIST is the git build at REF from URL (not a same-named package from PyPI) and every
module imports. Usage: envcheck.py DIST REF URL [MODULE ...]"""
import importlib
import importlib.metadata as md
import json
import sys

dist_name, want, url, *mods = sys.argv[1:]
for m in mods:
    importlib.import_module(m)
dist = md.distribution(dist_name)
d = json.loads(dist.read_text("direct_url.json") or "{}")
got = d.get("vcs_info", {}).get("commit_id")
if got != want or d.get("url", "").rstrip("/") != url.rstrip("/"):
    sys.exit(f"{dist_name} is not the pinned git build: version {dist.version}, {d}")
print(f"env ok: {dist_name} {got}")
