#!/usr/bin/env python3
"""Assert that a rendered Compose configuration stays inside the rehearsal.

Usage: verify_overlay.py <rendered.json> <project> <http_port> <https_port>

The overlay is the only thing preventing a rehearsal from attaching to the
production Compose project. This guard fails loudly if a service keeps its
production container name, a named volume or network keeps its production
name, or Traefik keeps the production host ports.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path


def main(argv: list[str]) -> int:
    if len(argv) != 5:
        print(
            "usage: verify_overlay.py <rendered.json> <project> <http_port> <https_port>",
            file=sys.stderr,
        )
        return 2

    rendered_path, project, http_port, https_port = argv[1], argv[2], argv[3], argv[4]
    try:
        rendered = json.loads(Path(rendered_path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        print(f"rendered Compose configuration is unreadable: {exc}", file=sys.stderr)
        return 1

    failures: list[str] = []
    services = rendered.get("services") or {}
    volumes = rendered.get("volumes") or {}
    networks = rendered.get("networks") or {}

    for name, service in services.items():
        container_name = service.get("container_name")
        if container_name and not container_name.startswith(f"{project}-"):
            failures.append(
                f"service {name} container_name is outside the project: {container_name}"
            )

    for name, volume in volumes.items():
        volume_name = volume.get("name")
        if volume_name and not volume_name.startswith(f"{project}-"):
            failures.append(f"volume {name} is outside the project: {volume_name}")

    for name, network in networks.items():
        network_name = network.get("name")
        if network_name and not network_name.startswith(f"{project}-"):
            failures.append(f"network {name} is outside the project: {network_name}")

    traefik = services.get("traefik") or {}
    published: set[str] = set()
    for port in traefik.get("ports") or []:
        if isinstance(port, dict) and port.get("published"):
            published.add(str(port["published"]))
    for expected in (http_port, https_port):
        if expected not in published:
            failures.append(f"traefik does not publish the rehearsal port {expected}")

    production_names = {"nukelab-network", "nukelab-postgres-data", "nukelab-uploads"}
    observed_names = {
        network.get("name") for network in networks.values() if network.get("name")
    } | {volume.get("name") for volume in volumes.values() if volume.get("name")}
    for production in production_names & observed_names:
        failures.append(f"production resource name leaked into the rehearsal: {production}")

    if failures:
        for failure in failures:
            print(f"[FAIL] {failure}", file=sys.stderr)
        return 1

    print(
        f"[PASS] overlay isolation: project={project} containers={len(services)} "
        f"volumes={len(volumes)} networks={len(networks)}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
