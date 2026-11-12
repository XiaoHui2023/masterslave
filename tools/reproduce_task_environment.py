"""Check the final executable's private job environment against a stale user manager."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import signal
import subprocess
import tempfile
import time
from pathlib import Path

from reproduce_crash_recovery import Instance, until


def submit(instance, name, command, **fields):
    key = instance.request("/api/v1/tasks", {
        "name": name, "working_directory": str(instance.root), "command": command, **fields,
    })["task_id"]
    last = {}

    def ready():
        nonlocal last
        last = instance.request("/api/v1/tasks/" + key)
        return last["state"] in {"succeeded", "failed", "cancelled", "lost"}

    until(ready, 25)
    assert last["state"] == "succeeded", last
    if last["executor_ref"] and not last["executor_ref"].startswith("process:"):
        instance.units.add(last["executor_ref"])
    return last


def manager_environment():
    return subprocess.check_output(["systemctl", "--user", "show-environment"], text=True).splitlines()


def launch(instance, home, marker, shell="/bin/csh"):
    saved = dict(os.environ)
    scratch = instance.root / "scratch"
    scratch.mkdir(exist_ok=True)
    try:
        os.environ.update({"HOME": str(home), "SHELL": shell, "LF_QA_EDA": marker,
                           "LD_LIBRARY_PATH": "/tools/qa-private-lib:" + marker,
                           "LM_LICENSE_FILE": "27000@qa-" + marker, "TMPDIR": str(scratch)})
        instance.launch()
    finally:
        os.environ.clear()
        os.environ.update(saved)


def run(binary, output):
    evidence = {"scenario": "environment", "binary_sha256": hashlib.sha256(binary.read_bytes()).hexdigest(),
                "passed": False, "actual_eda_installation": False}
    evidence["resolved_shells"] = {name: str(Path(name).resolve()) for name in ("/bin/csh", "/bin/tcsh")}
    assert Path("/bin/csh").resolve() != Path("/bin/tcsh").resolve(), "fixture must install distinct BSD csh and tcsh"
    original_manager = manager_environment()
    assert not any(line.startswith("LF_QA_MANAGER_ONLY=") for line in original_manager)
    subprocess.run(["systemctl", "--user", "set-environment", "LF_QA_MANAGER_ONLY=stale-manager"], check=True)
    baseline_manager = sorted(manager_environment())
    instances = []
    temporary = tempfile.TemporaryDirectory(prefix="localflow-env-probe-", dir=Path.home())
    try:
        base = Path(temporary.name)
        homes = []
        for name in ("a", "b"):
            root = base / name
            root.mkdir()
            home = base / ("home-" + name)
            home.mkdir()
            (home / ".cshrc").write_text("setenv LF_QA_RC rc-" + name + "\n")
            (home / "eda-settings.csh").write_text("setenv LF_QA_LOGIN login-" + name + "\n")
            (home / ".login").write_text("source ./eda-settings.csh\n/usr/bin/head -c 2097152 /dev/zero > \"$home/profile-output.dat\"\ncd " + str(home) + "\n")
            instance = Instance(binary, root)
            instances.append(instance)
            homes.append(home)
            launch(instance, home, "private-" + name)
        assert "shell_login" not in instances[0].request("/api/v1/openapi")["components"]["schemas"]["TaskCreate"]["properties"]
        fields = ["LF_QA_EDA", "LF_QA_MANAGER_ONLY", "LD_LIBRARY_PATH", "LM_LICENSE_FILE", "TMPDIR", "LF_QA_LOGIN", "LF_QA_RC", "PWD"]
        script = ("import os,json;from pathlib import Path;Path('actual-env.json').write_text(json.dumps({"
                  + ",".join(repr(k) + ":os.getenv(" + repr(k) + ")" for k in fields)
                  + "}));Path('loader-keys.json').write_text(json.dumps([k for k in os.environ if k.startswith(('_PYI_','STATICX_','PYINSTALLER_','LOCALFLOW_INTERNAL_','LOCALFLOW_RUNTIME_'))]))")
        results = []
        for index in (0, 1, 0):
            instance = instances[index]
            name = "a" if index == 0 else "b"
            task = submit(instance, "raw-environment", ["/usr/bin/python3", "-c", script])
            actual = json.loads((instance.root / "actual-env.json").read_text())
            assert actual == {"LF_QA_EDA": "private-" + name, "LF_QA_MANAGER_ONLY": None,
                              "LD_LIBRARY_PATH": "/tools/qa-private-lib:private-" + name,
                              "LM_LICENSE_FILE": "27000@qa-private-" + name, "TMPDIR": str(instance.root / "scratch"),
                              "LF_QA_LOGIN": "login-" + name, "LF_QA_RC": "rc-" + name, "PWD": str(instance.root)}, actual
            assert json.loads((instance.root / "loader-keys.json").read_text()) == []
            assert (homes[index] / "profile-output.dat").stat().st_size == 2097152
            assert "private-" + name not in json.dumps(task)
            assert "private-" + name not in (instance.state / "logs" / task["id"] / "output.log").read_text()
            assert not list((instance.state / "runtime/instances").glob("*.env.json"))
            results.append(name)
        for backend in ("systemd", "subprocess"):
            for shell in ("/bin/csh", "/bin/tcsh"):
                instance = instances[0]
                instance.shutdown()
                config = instance.workspace / "config.yaml"
                payload = json.loads(config.read_text())
                payload["execution"]["backend"] = backend
                config.write_text(json.dumps(payload))
                launch(instance, homes[0], "private-a", shell=shell)
                task = submit(instance, "direct-login", ["/usr/bin/python3", "-c", script])
                assert json.loads((instance.root / "actual-env.json").read_text())["LF_QA_LOGIN"] == "login-a"
                assert not list((instance.state / "runtime/environment").glob("probe-*"))
                (homes[0] / ".login").write_text("setenv LF_QA_LOGIN changed-after-cache\n")
                submit(instance, "cached-direct-login", ["/usr/bin/python3", "-c", script], shell_login=False)
                assert json.loads((instance.root / "actual-env.json").read_text())["LF_QA_LOGIN"] == "login-a"
                (homes[0] / ".login").write_text("source ./eda-settings.csh\n/usr/bin/head -c 2097152 /dev/zero > \"$home/profile-output.dat\"\ncd " + str(homes[0]) + "\n")
                submit(instance, "string-login", "/usr/bin/printenv LF_QA_LOGIN LF_QA_RC > shell.txt; pwd > cwd.txt", shell=shell)
                assert (instance.root / "shell.txt").read_text().splitlines() == ["login-a", "rc-a"]
                assert (instance.root / "cwd.txt").read_text().strip() == str(instance.root)
                assert task["command"] == ["/usr/bin/python3", "-c", script]
        # Kill the actual frozen controller, not its outer staticx wrapper.
        instance = instances[0]
        instance.shutdown()
        (homes[0] / ".bash_profile").write_text("sleep 60\n")
        launch(instance, homes[0], "private-a", shell="/bin/bash")
        instance.request("/api/v1/tasks", {"name": "probe-crash", "working_directory": str(instance.root),
                                          "command": ["/usr/bin/true"]})
        parent = instance.state / "runtime/environment"
        until(lambda: bool(list(parent.glob("probe-*/ready"))), 10)
        abandoned = list(parent.glob("probe-*"))
        probe_ready = json.loads(next(parent.glob("probe-*/ready")).read_text())
        assert os.getpgid(probe_ready["owner"]) != os.getpgid(instance.pid)
        os.kill(instance.pid, signal.SIGKILL)
        instance.process.wait(timeout=5)
        time.sleep(12)  # owner deadline completes before reclamation is measured
        (homes[0] / ".bash_profile").write_text("export LF_QA_LOGIN=login-a\n")
        launch(instance, homes[0], "private-a", shell="/bin/bash")
        submit(instance, "after-probe-crash", ["/usr/bin/python3", "-c", script])
        assert all(not path.exists() for path in abandoned)
        assert json.loads((instance.root / "actual-env.json").read_text())["LF_QA_LOGIN"] == "login-a"
        # Empty successful login must fail preparation, never execute a user job.
        instance = instances[0]
        instance.shutdown()
        (homes[0] / ".bash_profile").write_text("exit 0\n")
        launch(instance, homes[0], "private-a", shell="/bin/bash")
        key = instance.request("/api/v1/tasks", {"name": "empty-login", "working_directory": str(instance.root),
                               "command": ["/usr/bin/touch", "must-not-run"]})["task_id"]
        until(lambda: instance.request("/api/v1/tasks/" + key)["state"] == "failed", 20)
        assert not (instance.root / "must-not-run").exists()
        assert "login environment preparation failed" in (instance.state / "logs" / key / "output.log").read_text()
        assert not list((instance.state / "runtime/environment").glob("probe-*"))
        assert sorted(manager_environment()) == baseline_manager
        for instance in instances:
            instance.shutdown()
        evidence.update(instance_order=results, login_shells=["BSD-csh", "tcsh"],
                        backends=["systemd", "subprocess"], library_path_restored=True,
                        loader_state_absent=True, manager_unchanged=True,
                        private_values_absent_from_public_task_and_log=True,
                        environment_file_consumed=True, command_independent_login=True, profile_file_writes_preserved=True, relative_login_source_from_home=True, working_directory_environment=True, instance_cache=True, crash_restart_probe_cleanup=True, probe_signal_group_isolated=True,
                        empty_login_fails_before_user_command=True, no_public_environment_switch=True,
                        product_assertions_before_cleanup=True, passed=True)
    except Exception as exc:
        evidence["error"] = f"{type(exc).__name__}: {exc}"
        raise
    finally:
        try:
            for index, instance in enumerate(instances):
                for log in instance.root.glob("controller-*.log"):
                    output.with_suffix(f".{index}-" + log.name).write_bytes(log.read_bytes())
                instance.cleanup()
        finally:
            subprocess.run(["systemctl", "--user", "unset-environment", "LF_QA_MANAGER_ONLY"], check=True)
            output.parent.mkdir(parents=True, exist_ok=True)
            output.write_text(json.dumps(evidence, indent=2) + "\n")
            temporary.cleanup()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--binary", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--scenario", choices=["environment"], default="environment")
    args = parser.parse_args()
    run(args.binary.resolve(), args.output.resolve())
