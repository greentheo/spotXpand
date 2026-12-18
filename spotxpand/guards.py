"""Local guards that run before any AWS call that could cost money.

- instance-type guard: only the families the IAM policy allows (g6, g6e by default);
- cost guard: spot price x max-hours (+ disk) must fit under --max-usd;
- upload guard: refuse to rsync secrets or private data (designs, keys, .env, real eval sets);
- tag guard: only instances carrying the project tag may be terminated.
"""
from __future__ import annotations

import fnmatch
import os
from dataclasses import dataclass
from pathlib import Path

DEFAULT_FAMILIES = ("g6", "g6e")

# gp3 list price in us-west-2/us-east-1: $0.08 per GB-month (730 h).
GP3_USD_PER_GB_HOUR = 0.08 / 730.0


class GuardError(Exception):
    """A guard refused the run. The message says why; nothing was launched."""


# ---------------------------------------------------------------- instance type


def check_instance_type(itype: str, families=DEFAULT_FAMILIES) -> None:
    family = itype.split(".", 1)[0]
    if "." not in itype or family not in families:
        raise GuardError(
            f"instance type {itype!r} is not allowed (families: {', '.join(families)}); "
            "the IAM policy would refuse it anyway")


# ---------------------------------------------------------------- cost


@dataclass(frozen=True)
class CostEstimate:
    spot_usd_per_hour: float
    disk_gb: int
    max_hours: float

    @property
    def disk_usd_per_hour(self) -> float:
        return self.disk_gb * GP3_USD_PER_GB_HOUR

    @property
    def usd_per_hour(self) -> float:
        return self.spot_usd_per_hour + self.disk_usd_per_hour

    @property
    def total_usd(self) -> float:
        return self.usd_per_hour * self.max_hours


def estimate_cost(spot_usd_per_hour: float, max_hours: float, disk_gb: int = 0) -> CostEstimate:
    if max_hours <= 0:
        raise GuardError("--max-hours must be > 0")
    if spot_usd_per_hour <= 0:
        raise GuardError(f"no usable spot price (got {spot_usd_per_hour})")
    return CostEstimate(spot_usd_per_hour, int(disk_gb), float(max_hours))


def check_cost(est: CostEstimate, max_usd: float) -> None:
    if max_usd <= 0:
        raise GuardError("--max-usd must be > 0")
    if est.total_usd > max_usd:
        raise GuardError(
            f"estimated cost ${est.total_usd:.2f} (${est.usd_per_hour:.3f}/h x {est.max_hours:g} h) "
            f"is over --max-usd ${max_usd:.2f}; lower --max-hours or raise --max-usd")


def max_spot_bid(max_usd: float, max_hours: float, disk_gb: int = 0) -> float:
    """The per-hour spot MaxPrice that keeps a full-length run under max_usd.

    AWS interrupts the instance if the spot price rises above it, so the cap holds even if the
    market moves mid-run."""
    return max_usd / max_hours - disk_gb * GP3_USD_PER_GB_HOUR


# ---------------------------------------------------------------- uploads

# Matched against every path component (dirs) or the file name (files), case-insensitive.
DENY_DIR_NAMES = (".aws", ".ssh", ".gnupg", ".git")
DENY_FILE_GLOBS = (
    ".env", ".env.*", "*.env", "*.pem", "*.key", "*.p12", "*.pfx", "id_rsa*", "id_ed25519*", "id_ecdsa*",
    "credentials", "credentials.*", ".netrc", ".pypirc", "*.kdbx",
)
# Matched against the path relative to any ancestor.
DENY_SUBPATHS: tuple = ()

# Your own additions, one per line: `name/` is a directory name, `a/b/c` a sub-path, anything else a file glob.
DENY_FILE = Path(os.environ.get("SPOTXPAND_HOME", "~/.spotxpand")).expanduser() / "deny.txt"


def deny_rules(path: Path | None = None) -> tuple[tuple, tuple, tuple]:
    """(directory names, file globs, sub-paths): the built-ins plus the deny file's lines."""
    dirs, globs, subs = list(DENY_DIR_NAMES), list(DENY_FILE_GLOBS), list(DENY_SUBPATHS)
    f = Path(path) if path is not None else DENY_FILE
    if f.is_file():
        for line in f.read_text().splitlines():
            line = line.split("#", 1)[0].strip()
            if not line:
                continue
            if line.endswith("/") and "/" not in line[:-1]:
                dirs.append(line[:-1])
            elif "/" in line.strip("/"):
                subs.append(line.strip("/"))
            else:
                globs.append(line)
    return tuple(dirs), tuple(globs), tuple(subs)


def _denied(path: Path, extra_globs=(), rules=None) -> str | None:
    dirs, globs, subs = rules or deny_rules()
    parts = [p.lower() for p in path.parts]
    for d in dirs:
        if d.lower() in parts[:-1] or (path.is_dir() and parts and parts[-1] == d.lower()):
            return f"directory {d!r}"
    name = path.name.lower()
    for g in tuple(globs) + tuple(extra_globs):
        if fnmatch.fnmatch(name, g.lower()):
            return f"file pattern {g!r}"
    posix = path.as_posix().lower()
    for sub in subs:
        sub = sub.lower()
        if f"/{sub}/" in f"/{posix}/" or posix.endswith(sub):
            return f"private path {sub!r}"
    return None


def check_uploads(paths, extra_globs=(), home: str | None = None) -> list[Path]:
    """Walk every --up path; refuse the run if any file in it matches the deny rules.

    Returns the resolved paths. Refusing (not silently excluding) keeps the user in charge of
    what leaves the machine."""
    home = os.path.realpath(home or os.path.expanduser("~"))
    rules = deny_rules()
    bad: list[str] = []
    out: list[Path] = []
    for raw in paths:
        p = Path(raw).expanduser()
        if not p.exists():
            raise GuardError(f"--up path does not exist: {raw}")
        rp = Path(os.path.realpath(p))
        if str(rp) == home or str(rp) == "/":
            raise GuardError(f"refusing to upload a whole home or root directory: {raw}")
        why = _denied(rp, extra_globs, rules)
        if why:
            bad.append(f"{raw}: {why}")
        elif rp.is_dir():
            for root, dirs, files in os.walk(rp, followlinks=False):
                for name in dirs + files:
                    q = Path(root) / name
                    why = _denied(q, extra_globs, rules)
                    if why:
                        bad.append(f"{q}: {why}")
                        if name in dirs:
                            dirs.remove(name)
        out.append(rp)
    if bad:
        shown = "\n  ".join(bad[:20]) + ("\n  ..." if len(bad) > 20 else "")
        raise GuardError("refusing to upload private or secret files:\n  " + shown)
    return out


def check_remote_listing(spec: str, listing: list[str], extra_globs=()) -> None:
    """The same deny rules for an --up-from HOST:PATH tree, applied to `find PATH` output from HOST."""
    rules = deny_rules()
    bad = [f"{spec}: {q}: {why}" for q in listing if q.strip()
           for why in [_denied(Path(q.strip()), extra_globs, rules)] if why]
    if not listing:
        raise GuardError(f"--up-from path is empty or missing: {spec}")
    if bad:
        shown = "\n  ".join(bad[:20]) + ("\n  ..." if len(bad) > 20 else "")
        raise GuardError("refusing to relay private or secret files:\n  " + shown)


def split_host_path(spec: str) -> tuple[str, str]:
    host, sep, path = spec.partition(":")
    if not sep or not host or not path or "/" in host:
        raise GuardError(f"--up-from must be HOST:PATH (got {spec!r})")
    path = path.rstrip("/")
    if path in ("", "~", "/", "."):
        raise GuardError(f"refusing to relay a whole home or root directory: {spec}")
    return host, path


# ---------------------------------------------------------------- tags


def has_tag(resource: dict, key: str, value: str) -> bool:
    return any(t.get("Key") == key and t.get("Value") == value for t in resource.get("Tags", []) or [])


def check_tagged(instances: list[dict], key: str, value: str) -> None:
    bad = [i.get("InstanceId", "?") for i in instances if not has_tag(i, key, value)]
    if bad:
        raise GuardError(f"refusing to touch instances without tag {key}={value}: {', '.join(bad)}")
