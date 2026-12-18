"""SSH and rsync to the instance. Everything goes through `runner`, so the tests can fake it."""
from __future__ import annotations

import shlex
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path

from .guards import deny_rules

WORK = "work"          # remote working dir, under the ssh user's home
LOG = "spotxpand.log"
EXIT = "spotxpand.exit"
PID = "spotxpand.pid"


def shell_path(p: str) -> str:
    """Quote a remote path but keep a leading ~/ so the remote shell expands it."""
    if p == "~":
        return "~"
    if p.startswith("~/"):
        return "~/" + shlex.quote(p[2:])
    return shlex.quote(p)


def remote_listing(host: str, path: str, runner=subprocess.run) -> list[str]:
    r = runner(["ssh", "-o", "BatchMode=yes", host, f"find {shell_path(path)}"], capture_output=True, timeout=120)
    if r.returncode != 0:
        return []
    return r.stdout.decode(errors="replace").splitlines()


@dataclass
class Remote:
    host: str
    key: Path
    known_hosts: Path
    user: str = "ubuntu"
    runner: callable = field(default=subprocess.run)

    def ssh_opts(self) -> list[str]:
        return ["-i", str(self.key), "-o", "IdentitiesOnly=yes", "-o", "BatchMode=yes",
                "-o", "StrictHostKeyChecking=accept-new", "-o", f"UserKnownHostsFile={self.known_hosts}",
                "-o", "ConnectTimeout=10", "-o", "ServerAliveInterval=30", "-o", "ServerAliveCountMax=4",
                "-o", "LogLevel=ERROR"]

    @property
    def target(self) -> str:
        return f"{self.user}@{self.host}"

    def ssh(self, command: str, timeout: float = 120, check: bool = False):
        return self.runner(["ssh", *self.ssh_opts(), self.target, command], capture_output=True,
                           timeout=timeout, check=check)

    def ssh_secret(self, command: str, secret: str, timeout: float = 300):
        """Run `command` with `secret` on its stdin (never in argv, the environment of this process, or a log).
        Output is returned but the caller must not print it unfiltered."""
        return self.runner(["ssh", *self.ssh_opts(), self.target, command], input=(secret + "\n").encode(),
                           capture_output=True, timeout=timeout)

    def wait_ssh(self, deadline_s: float = 600, sleep=time.sleep, clock=time.monotonic) -> None:
        end = clock() + deadline_s
        while True:
            try:
                r = self.ssh("true", timeout=20)
                if r.returncode == 0:
                    return
            except subprocess.TimeoutExpired:
                pass
            if clock() > end:
                raise TimeoutError(f"ssh to {self.host} not up after {deadline_s:.0f} s")
            sleep(10)

    def _rsync(self, src: str, dst: str, excludes=True):
        e = "ssh " + " ".join(shlex.quote(o) for o in self.ssh_opts())
        cmd = ["rsync", "-az", "--partial"]
        if excludes:  # a second line of defence behind guards.check_uploads
            cmd += [f"--exclude={g}" for g in deny_rules()[1]]
        # -e goes last, right before the paths: macOS's rsync 2.6.9 ran an --exclude given after -e as the remote
        # shell ("Failed to exec --exclude")
        return self.runner(cmd + ["-e", e, src, dst], timeout=None, check=True)

    def push(self, local: Path) -> None:
        self.ssh(f"mkdir -p {WORK}", check=True)
        self._rsync(str(local).rstrip("/"), f"{self.target}:{WORK}/")

    def relay(self, host: str, path: str) -> None:
        """Stream HOST:PATH into ~/work/<basename> through this machine (tar over two ssh pipes): nothing is
        staged on local disk. HOST is reached with the user's own ssh config."""
        parent, _, name = path.rpartition("/")
        cd = shell_path(parent or ".")
        src = subprocess.Popen(["ssh", "-o", "BatchMode=yes", host, f"cd {cd} && tar -cf - {shlex.quote(name)}"],
                               stdout=subprocess.PIPE)
        try:
            dst = subprocess.run(["ssh", *self.ssh_opts(), self.target, f"mkdir -p {WORK} && tar -C {WORK} -xf -"],
                                 stdin=src.stdout, timeout=None)
        finally:
            src.stdout.close()
            rc = src.wait()
        if rc != 0 or dst.returncode != 0:
            raise RuntimeError(f"relay of {host}:{path} failed (source {rc}, dest {dst.returncode})")

    def pull(self, remote_rel: str, local_dir: Path) -> bool:
        local_dir.mkdir(parents=True, exist_ok=True)
        try:
            self._rsync(f"{self.target}:{WORK}/{remote_rel.lstrip('/')}", str(local_dir) + "/", excludes=False)
            return True
        except subprocess.CalledProcessError:
            return False

    def start(self, command: str) -> None:
        """Run `command` under nohup in its own process group; exit status lands in spotxpand.exit."""
        inner = (f"echo $$ > {PID}; bash -lc {shlex.quote(command)} > {LOG} 2>&1 < /dev/null; "
                 f"echo $? > {EXIT}")
        outer = (f"mkdir -p {WORK} && cd {WORK} && rm -f {EXIT} && "
                 f"{{ setsid nohup bash -c {shlex.quote(inner)} > /dev/null 2>&1 < /dev/null & }}")
        # the braces matter: a bare trailing & backgrounds the whole && list in a subshell that keeps ssh's
        # stdout open, so ssh waited for the job itself (it timed out at 120 s)
        self.ssh(outer, check=True)

    def poll(self, offset: int) -> tuple[int | None, bytes]:
        """(exit code or None while running, new log bytes since offset)."""
        cmd = (f"cd {WORK}; cat {EXIT} 2>/dev/null || echo; "
               f"tail -c +{offset + 1} {LOG} 2>/dev/null")
        r = self.ssh(cmd, timeout=60)
        if r.returncode not in (0, 1):
            raise ConnectionError(f"ssh poll failed ({r.returncode})")
        head, _, rest = r.stdout.partition(b"\n")
        head = head.strip()
        code = int(head) if head.lstrip(b"-").isdigit() else None
        return code, rest

    def stop(self) -> None:
        """TERM the command's process group (used at the time cap)."""
        self.ssh(f"cd {WORK}; kill -TERM -- -$(cat {PID}) 2>/dev/null; sleep 20; "
                 f"kill -KILL -- -$(cat {PID}) 2>/dev/null; true", timeout=90)
