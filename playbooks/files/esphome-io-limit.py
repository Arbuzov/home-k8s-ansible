#!/usr/bin/python3
"""Reapply the ESPHome build pod's NVMe I/O limit when its cgroup changes."""

import json
import re
import subprocess
import sys
import time
from pathlib import Path, PurePosixPath
from uuid import UUID


CGROUP_ROOT = Path("/sys/fs/cgroup")
LABELS = {
    "io.kubernetes.pod.namespace": "esphome",
    "io.kubernetes.pod.name": "esphome-0",
    "io.kubernetes.container.name": "esphome",
}
FILTER = ",".join(f'labels."{key}"=={value}' for key, value in LABELS.items())
LIMITS = {"rbps": "8388608", "wbps": "6291456", "riops": "300", "wiops": "300"}


def storage_device():
    mounted_device = subprocess.check_output(
        ["/usr/bin/findmnt", "-n", "-o", "MAJ:MIN", "--target", "/mnt/ssd"],
        text=True, stderr=subprocess.PIPE, timeout=4,
    ).strip()
    block_device = (Path("/sys/dev/block") / mounted_device).resolve(strict=True)
    if (block_device / "partition").is_file():
        block_device = block_device.parent
    return (block_device / "dev").read_text().strip()


def limit_build_pod():
    container_ids = subprocess.check_output(
        ["/usr/bin/ctr", "--namespace", "k8s.io", "containers", "list", "--quiet", FILTER],
        text=True, stderr=subprocess.PIPE, timeout=4,
    ).splitlines()
    if not container_ids:
        return

    device = storage_device()
    for container_id in container_ids:
        if not re.fullmatch(r"[0-9a-f]{64}", container_id):
            raise ValueError(f"Unexpected container ID: {container_id}")
        container = json.loads(subprocess.check_output(
            ["/usr/bin/ctr", "--namespace", "k8s.io", "containers", "info", container_id],
            text=True, stderr=subprocess.PIPE, timeout=4,
        ))
        labels = container["Labels"]
        if any(labels.get(key) != value for key, value in LABELS.items()):
            continue

        uid = UUID(labels["io.kubernetes.pod.uid"])
        task = PurePosixPath(container["Spec"]["linux"]["cgroupsPath"])
        if (task.parts[:2] != ("/", "kubepods") or ".." in task.parts
                or task.name != container_id or task.parent.name != f"pod{uid}"):
            raise ValueError(f"Unexpected ESPHome cgroup path: {task}")
        pod_group = CGROUP_ROOT / task.parent.relative_to("/")

        try:
            limits_file = pod_group / "io.max"
            current = limits_file.read_text().splitlines()
        except FileNotFoundError:
            if pod_group.is_dir():
                raise RuntimeError(f"I/O controller unavailable in {pod_group}") from None
            continue

        expected = {f"{key}={value}" for key, value in LIMITS.items()}
        if any(row and row[0] == device and set(row[1:]) == expected for row in map(str.split, current)):
            continue
        line = " ".join([device, *(f"{key}={value}" for key, value in LIMITS.items())])
        try:
            limits_file.write_text(line + "\n")
        except FileNotFoundError:
            continue
        print(f"Applied I/O limits to ESPHome pod {uid}: {line}", flush=True)


def main():
    last_error = None
    while True:
        try:
            limit_build_pod()
            last_error = None
        except (OSError, ValueError, KeyError, RuntimeError, subprocess.SubprocessError) as error:
            message = str(error)
            if message != last_error:
                print(f"Cannot reconcile ESPHome I/O limits: {message}", file=sys.stderr, flush=True)
                last_error = message
        time.sleep(3)


if __name__ == "__main__":
    main()
