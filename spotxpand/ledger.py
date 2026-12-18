"""Local run ledger: one JSON object per line.

A `launch` line is written the moment RunInstances returns, so a crash still leaves a record of
what is (or was) running; an `end` line follows with hours, estimated dollars and the exit code.
"""
from __future__ import annotations

import json
import os
import time
from pathlib import Path

DEFAULT_LEDGER = Path(os.environ.get("SPOTXPAND_HOME", "~/.spotxpand")).expanduser() / "ledger.jsonl"

FIELDS = ("ts", "event", "kind", "instance", "type", "region", "az", "max_hours", "hours", "spot_usd_per_hour",
          "est_usd", "command", "exit_code")


def record(path: Path | str | None, **fields) -> dict:
    path = Path(path).expanduser() if path else DEFAULT_LEDGER
    path.parent.mkdir(parents=True, exist_ok=True)
    row = {k: None for k in FIELDS}
    row["ts"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    row.update(fields)
    with open(path, "a") as f:
        f.write(json.dumps(row, sort_keys=False) + "\n")
    return row


def read(path: Path | str | None = None) -> list[dict]:
    path = Path(path).expanduser() if path else DEFAULT_LEDGER
    if not path.exists():
        return []
    rows = []
    for line in path.read_text().splitlines():
        line = line.strip()
        if line:
            rows.append(json.loads(line))
    return rows
