"""Fault-inject only owned frozen resources; exercise refresh and bounded restart storage."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import tempfile
from pathlib import Path
from urllib.parse import urljoin

from reproduce_crash_recovery import Instance, until


def footprint(path):
    return sum(p.stat().st_size for p in path.rglob("*") if p.is_file() and not p.is_symlink())


def usage(pid):
    return {"rss": int(Path(f"/proc/{pid}/statm").read_text().split()[1]) * os.sysconf("SC_PAGE_SIZE"),
            "fds": len(list(Path(f"/proc/{pid}/fd").iterdir()))}


def probe(binary, output):
    evidence = {"binary_sha256": hashlib.sha256(binary.read_bytes()).hexdigest(),
                "scenario": "runtime", "passed": False, "physical_long_term_soak": False}
    # Real deployment state is persistent. The test's instance also lives
    # outside system temporary directories; only its exact owner is removed.
    with tempfile.TemporaryDirectory(prefix="localflow-runtime-probe-", dir=Path.home()) as folder:
        instance = Instance(binary, Path(folder))
        try:
            instance.launch()
            maps = Path(f"/proc/{instance.pid}/maps").read_text()
            unpacked = {Path(m) for m in re.findall(r"(/[^\s]+/_MEI[^/\s]+)", maps)}
            index = next(p / "frontend/dist/index.html" for p in unpacked
                         if (p / "frontend/dist/index.html").is_file())
            evidence["web_index"] = str(index)
            evidence["private_runtime"] = str(index).startswith(str(instance.state / "cache/bundles") + "/")
            with instance.opener.open(instance.url + "/", timeout=5) as response:
                html = response.read()
            asset = re.search(rb'(?:src|href)="((?:\./|/)?assets/[^"?]+)', html)
            assert asset, "expected real built frontend asset"
            asset_path = asset[1].decode()
            revision = instance.request("/api/v1/system/ui-revision")
            # Original release serves from here on every request and fails 500.
            # New frozen app holds one bounded immutable entry snapshot.
            index.unlink()
            with instance.opener.open(instance.url + "/tasks/active", timeout=5) as response:
                assert response.read() == html
            assert instance.request("/api/v1/system/ui-revision") == revision
            with instance.opener.open(urljoin(instance.url + "/", asset_path), timeout=5) as response:
                assert response.status == 200 and response.read()
            assert evidence["private_runtime"], "frozen runtime still depends on system tmp"
            task_id = instance.request("/api/v1/tasks", {
                "name": "runtime-after-fault", "working_directory": str(instance.root),
                "command": ["/bin/sh", "-c", "printf TASK_READY; sleep 0.3"],
            })["task_id"]
            until(lambda: instance.request("/api/v1/tasks/" + task_id)["state"] == "succeeded")
            instance.units.add(instance.request("/api/v1/tasks/" + task_id)["executor_ref"])
            evidence["new_task_after_fault"] = "succeeded"
            # Warm connections/imports before measuring refresh growth.
            for _ in range(30):
                instance.request("/api/v1/system/ui-revision")
            before = usage(instance.pid)
            for _ in range(500):
                with instance.opener.open(instance.url + "/tasks/active", timeout=5) as response:
                    assert response.read() == html
                assert instance.request("/api/v1/system/ui-revision") == revision
            after = usage(instance.pid)
            evidence.update(refreshes=500, usage_before=before, usage_after=after)
            assert after["rss"] - before["rss"] < 16 * 1024 * 1024, (before, after)
            assert after["fds"] <= before["fds"] + 4, (before, after)
            cache = instance.state / "cache/bundles"
            live_size = footprint(cache)
            cycles = []
            instance.shutdown()
            for _ in range(4):
                instance.launch()
                with instance.opener.open(instance.url + "/", timeout=5) as response:
                    assert response.status == 200
                size = footprint(cache)
                cycles.append(size)
                assert size <= live_size + 1024 * 1024, (live_size, cycles)
                instance.shutdown()
            evidence.update(restarts=4, cache_cycle_bytes=cycles,
                            cache_after_exit_bytes=footprint(cache),
                            product_assertions_before_cleanup=True, passed=True)
        except Exception as exc:
            if "task_id" in locals():
                evidence["last_task"] = instance.request("/api/v1/tasks/" + task_id)
                log = instance.state / "logs" / task_id / "output.log"
                if log.is_file():
                    evidence["task_log_tail"] = log.read_text(errors="replace")[-8192:]
            evidence["error"] = f"{type(exc).__name__}: {exc}"
            raise
        finally:
            output.parent.mkdir(parents=True, exist_ok=True)
            for log in Path(folder).glob("controller-*.log"):
                output.with_suffix("." + log.name).write_bytes(log.read_bytes())
            try:
                instance.cleanup()
            finally:
                output.write_text(json.dumps(evidence, indent=2) + "\n")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--binary", type=Path, required=True)
    parser.add_argument("--scenario", choices=["runtime"], default="runtime")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    probe(args.binary.resolve(), args.output.resolve())
