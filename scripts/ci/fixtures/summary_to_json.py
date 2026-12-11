#!/usr/bin/env python3
"""Convert the rehearsal summary.env evidence into summary.json.

Usage:
    summary_to_json.py <summary.env> <summary.json>
    summary_to_json.py --check <summary.env> <summary.json>

Keys and values are written verbatim as JSON strings. Verification parses the
numeric fields itself, so the JSON file stays trivially consistent with the
KEY=VALUE source. --check exits nonzero when the two files differ.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path


def read_env(path: Path) -> dict[str, str]:
    data: dict[str, str] = {}
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        key, sep, value = line.partition("=")
        if not sep or not key or "=" in key:
            raise SystemExit(f"invalid summary line: {raw!r}")
        data[key] = value
    return data


def main(argv: list[str]) -> int:
    if len(argv) == 4 and argv[1] == "--check":
        env_path, json_path = Path(argv[2]), Path(argv[3])
        expected = read_env(env_path)
        try:
            observed = json.loads(json_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            print(f"summary JSON is unreadable: {exc}", file=sys.stderr)
            return 1
        if not isinstance(observed, dict):
            print("summary JSON is not an object", file=sys.stderr)
            return 1
        if observed != expected:
            missing = sorted(set(expected) - set(observed))
            extra = sorted(set(observed) - set(expected))
            changed = sorted(
                key
                for key in set(expected) & set(observed)
                if expected[key] != observed[key]
            )
            print(
                "summary JSON does not match summary.env: "
                f"missing={missing} extra={extra} changed={changed}",
                file=sys.stderr,
            )
            return 1
        return 0

    if len(argv) != 3:
        print("usage: summary_to_json.py [--check] <summary.env> <summary.json>", file=sys.stderr)
        return 2

    env_path, json_path = Path(argv[1]), Path(argv[2])
    data = read_env(env_path)
    json_path.write_text(
        json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
