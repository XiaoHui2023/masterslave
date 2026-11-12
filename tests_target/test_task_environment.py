from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from localflow.executor import SubprocessExecutor, SystemdExecutor
from localflow.models import TaskCreate
from localflow.service import TaskService
from localflow.settings import initialize_root
from localflow.storage import Store

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="Ubuntu task environment")


async def finished(store, task):
    for _ in range(400):
        result = store.get_task(task.id)
        if result.ended_at:
            return result
        await asyncio.sleep(0.025)
    raise AssertionError("task did not finish")


@pytest.mark.parametrize("backend", ["subprocess", "systemd"])
@pytest.mark.parametrize("shell", ["/bin/csh", "/bin/tcsh"])
@pytest.mark.asyncio
async def test_login_file_and_cshrc_are_loaded_before_command(
    tmp_path, monkeypatch, shell, backend
):
    if not Path(shell).exists():
        pytest.skip("selected C shell is not installed")
    home, project, root = (tmp_path / name for name in ("home", "project", "state"))
    home.mkdir()
    project.mkdir()
    initialize_root(root)
    (home / ".cshrc").write_text("setenv LF_QA_CSHRC cshrc-value\n")
    (home / ".login").write_text(f"setenv LF_QA_LOGIN login-value\ncd {home}\n")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("SHELL", shell)
    store = Store(root / "runtime/localflow.db")
    if (
        backend == "systemd"
        and subprocess.run(
            ["systemctl", "--user", "show-environment"], capture_output=True
        ).returncode
    ):
        store.close()
        pytest.skip("user manager unavailable")
    executor = SystemdExecutor(root) if backend == "systemd" else SubprocessExecutor()
    service = TaskService(root, store, executor)
    task = service.submit(
        TaskCreate(
            name="login-profile",
            working_directory=str(project),
            command="/usr/bin/printenv LF_QA_LOGIN LF_QA_CSHRC > env.txt; pwd > cwd.txt",
        )
    )
    await service.start()
    try:
        result = await finished(store, task)
        assert result.state == "succeeded"
        assert (project / "env.txt").read_text().splitlines() == ["login-value", "cshrc-value"]
        assert (project / "cwd.txt").read_text().strip() == str(project)
    finally:
        await service.shutdown_all()
        await service.stop()
        store.close()


@pytest.mark.asyncio
async def test_systemd_job_inherits_controller_environment_not_manager(tmp_path, monkeypatch):
    if subprocess.run(["systemctl", "--user", "show-environment"], capture_output=True).returncode:
        pytest.skip("user manager unavailable")
    root = tmp_path / "state"
    initialize_root(root)
    monkeypatch.setenv("LF_QA_EDA", "controller path:含空格\nsecond line=ok")
    subprocess.run(
        ["systemctl", "--user", "set-environment", "LF_QA_MANAGER_ONLY=stale"], check=True
    )
    script = "import os,json;from pathlib import Path;Path('environment.json').write_text(json.dumps([os.getenv('LF_QA_EDA'),os.getenv('LF_QA_MANAGER_ONLY')]))"
    store = Store(root / "runtime/localflow.db")
    executor = SystemdExecutor(root)
    service = TaskService(root, store, executor)
    task = service.submit(
        TaskCreate(
            name="controller-environment",
            working_directory=str(root),
            command=[sys.executable, "-c", script],
        )
    )
    await service.start()
    try:
        assert (await finished(store, task)).state == "succeeded"
        assert json.loads((root / "environment.json").read_text()) == [
            os.environ["LF_QA_EDA"],
            None,
        ]
        assert not list((root / "runtime/instances").glob("*.env.json"))
        assert os.environ["LF_QA_EDA"] not in json.dumps(
            store.get_task(task.id).model_dump(mode="json"), ensure_ascii=False
        )
    finally:
        await service.shutdown_all()
        await service.stop()
        store.close()
        subprocess.run(
            ["systemctl", "--user", "unset-environment", "LF_QA_MANAGER_ONLY"], check=True
        )


@pytest.mark.parametrize("shell", ["/bin/csh", "/bin/tcsh"])
@pytest.mark.asyncio
async def test_obsolete_switch_cannot_disable_environment_and_array_stays_exact(tmp_path, monkeypatch, shell):
    if not Path(shell).exists():
        pytest.skip("C shell unavailable")
    home, root = tmp_path / "home", tmp_path / "state"
    home.mkdir()
    initialize_root(root)
    (home / ".login").write_text("setenv LF_QA_LOGIN always-loaded\n")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("SHELL", shell)
    monkeypatch.delenv("LF_QA_LOGIN", raising=False)
    store = Store(root / "runtime/localflow.db")
    service = TaskService(root, store, SubprocessExecutor(), max_concurrency=1)
    a = service.submit(
        TaskCreate(
            name="disabled",
            working_directory=str(root),
            shell=shell,
            shell_login=False,
            command="/usr/bin/printenv > disabled.txt",
        )
    )
    b = service.submit(
        TaskCreate(
            name="raw-array",
            working_directory=str(root),
            command=[shell, "-ic", "/usr/bin/printenv > array.txt"],
        )
    )
    await service.start()
    try:
        assert (await finished(store, a)).state == "succeeded"
        assert (await finished(store, b)).state == "succeeded"
        assert "LF_QA_LOGIN=always-loaded" in (root / "disabled.txt").read_text()
        assert "LF_QA_LOGIN=always-loaded" in (root / "array.txt").read_text()
    finally:
        await service.shutdown_all()
        await service.stop()
        store.close()


@pytest.mark.parametrize("backend", ["subprocess", "systemd"])
@pytest.mark.parametrize("shell", ["/bin/csh", "/bin/tcsh"])
@pytest.mark.asyncio
async def test_direct_program_gets_login_environment_without_command_rewrite(tmp_path, monkeypatch, backend, shell):
    home, root = tmp_path / "home", tmp_path / "state"
    home.mkdir()
    initialize_root(root)
    (home / ".cshrc").write_text("setenv LF_QA_RC rc-value\n")
    (home / ".login").write_text("setenv LF_QA_LOGIN login-value\n")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("SHELL", shell)
    monkeypatch.delenv("LF_QA_LOGIN", raising=False)
    store = Store(root / "runtime/localflow.db")
    executor = SystemdExecutor(root) if backend == "systemd" else SubprocessExecutor()
    service = TaskService(root, store, executor)
    command = ["/usr/bin/python3", "-c", "import os,json;from pathlib import Path;Path('env.json').write_text(json.dumps([os.getenv('LF_QA_LOGIN'),os.getenv('LF_QA_RC'),os.getenv('PWD'),os.getcwd()]))"]
    task = service.submit(TaskCreate(name="direct", working_directory=str(root), command=command))
    await service.start()
    try:
        result = await finished(store, task)
        assert result.state == "succeeded"
        assert result.command == command
        assert json.loads((root / "env.json").read_text()) == ["login-value", "rc-value", str(root), str(root)]
    finally:
        await service.shutdown_all()
        await service.stop()
        store.close()


@pytest.mark.parametrize("profile", ["exit 1", "exit 0", "sleep 60", "yes noisy-output"])
@pytest.mark.asyncio
async def test_failed_empty_or_hung_login_is_bounded_and_not_cached_as_success(tmp_path, monkeypatch, profile):
    from localflow import task_environment
    from localflow.task_environment import TaskEnvironment

    monkeypatch.setattr(task_environment, "_PROBE_SECONDS", 1)
    home = tmp_path / "home"
    home.mkdir()
    if profile == "sleep 60":
        profile = '/usr/bin/setsid /bin/sleep 60 &\necho $! > "$HOME/probe-child.pid"\nsleep 60'
    (home / ".bash_profile").write_text(profile + "\n")
    monkeypatch.setenv("SHELL", "/bin/bash")
    monkeypatch.setenv("HOME", str(home))
    owner = TaskEnvironment()
    started = asyncio.get_running_loop().time()
    with pytest.raises(RuntimeError, match="login environment preparation failed"):
        await owner.get(tmp_path / "state")
    assert asyncio.get_running_loop().time() - started < 5
    assert not list((tmp_path / "state/runtime/environment").iterdir())
    if (home / "probe-child.pid").exists():
        pid = int((home / "probe-child.pid").read_text())
        assert not Path(f"/proc/{pid}").exists()
    (home / ".bash_profile").write_text("export LF_QA_LOGIN=repaired\n")
    with pytest.raises(RuntimeError, match="restart LocalFlow"):
        await owner.get(tmp_path / "state")
    assert (await TaskEnvironment().get(tmp_path / "new-state"))["LF_QA_LOGIN"] == "repaired"


@pytest.mark.asyncio
async def test_login_environment_is_private_bounded_and_preserves_unusual_values(tmp_path, monkeypatch):
    from localflow import task_environment
    from localflow.task_environment import TaskEnvironment

    home = tmp_path / "home with spaces"
    home.mkdir()
    (home / ".bash_profile").write_text("export LF_QA_LOGIN='first line\nsecond=行 with spaces'\necho startup-noise\n")
    monkeypatch.setenv("SHELL", "/bin/bash")
    monkeypatch.setenv("HOME", str(home))
    value = await TaskEnvironment().get(tmp_path / "state with spaces")
    assert value["LF_QA_LOGIN"] == "first line\nsecond=行 with spaces"
    assert not any(key.startswith("LOCALFLOW_INTERNAL_") for key in value)
    monkeypatch.setattr(task_environment, "_ENVIRONMENT_LIMIT", 64)
    with pytest.raises(RuntimeError, match="login environment preparation failed"):
        await TaskEnvironment().get(tmp_path / "small-state")
    assert not list((tmp_path / "small-state/runtime/environment").iterdir())


@pytest.mark.asyncio
async def test_cancelled_environment_probe_reaps_its_owned_family(tmp_path, monkeypatch):
    from localflow import task_environment
    from localflow.task_environment import TaskEnvironment

    monkeypatch.setattr(task_environment, "_PROBE_SECONDS", 1)
    home = tmp_path / "home"
    home.mkdir()
    (home / ".bash_profile").write_text('echo $$ > "$HOME/probe.pid"\nsleep 60\n')
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("SHELL", "/bin/bash")
    pending = asyncio.create_task(TaskEnvironment().get(tmp_path / "state"))
    for _ in range(100):
        if (home / "probe.pid").exists():
            break
        await asyncio.sleep(0.02)
    assert (home / "probe.pid").exists()
    pid = int((home / "probe.pid").read_text())
    for _ in range(100):
        receipts = list((tmp_path / "state/runtime/environment").glob("probe-*/ready"))
        if receipts:
            break
        await asyncio.sleep(0.01)
    ready = json.loads(receipts[0].read_text())
    assert os.getpgid(ready["owner"]) != os.getpgrp()
    pending.cancel()
    with pytest.raises(asyncio.CancelledError):
        await pending
    assert not Path(f"/proc/{pid}").exists()
    assert not list((tmp_path / "state/runtime/environment").iterdir())


@pytest.mark.parametrize("shell", ["/bin/bash", "/bin/csh", "/bin/tcsh"])
@pytest.mark.asyncio
async def test_login_relative_sources_start_in_home(tmp_path, monkeypatch, shell):
    from localflow.task_environment import TaskEnvironment

    home = tmp_path / "home"
    home.mkdir()
    bash = shell.endswith("bash")
    (home / "eda-settings").write_text("export LF_QA_RELATIVE=from-home\n" if bash else "setenv LF_QA_RELATIVE from-home\n")
    (home / (".bash_profile" if bash else ".login")).write_text(". ./eda-settings\n" if bash else "source ./eda-settings\n")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("SHELL", shell)
    value = await TaskEnvironment().get(tmp_path / "state")
    assert value["LF_QA_RELATIVE"] == "from-home"


@pytest.mark.asyncio
async def test_probe_cleanup_preserves_active_owners_and_ignores_symlinks(tmp_path):
    from localflow.task_environment import cleanup_environment_probes, current_boot, process_start

    parent = tmp_path / "runtime/environment"
    parent.mkdir(parents=True)
    identity = process_start(os.getpid())
    boot = current_boot()
    assert boot is not None
    live = parent / f"probe-{boot}-{os.getpid()}-{identity}-abcdefgh"
    live.mkdir()
    dead = parent / f"probe-{boot}-999999999-1-abcdefgh"
    dead.mkdir()
    (dead / "environment.bin").write_bytes(b"private")
    adopted = parent / f"probe-{boot}-999999999-1-ijklmnop"
    adopted.mkdir()
    (adopted / "ready").write_text(json.dumps({"owner": os.getpid(), "owner_start": identity}))
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "important").write_text("keep")
    (parent / f"probe-{boot}-999999999-1-qrstuvwx").symlink_to(outside, target_is_directory=True)
    previous_boot = ("0" if boot[0] != "0" else "1") + boot[1:]
    rebooted = parent / f"probe-{previous_boot}-{os.getpid()}-{identity}-abcdefgh"
    rebooted.mkdir()
    (rebooted / "ready").write_text(json.dumps({"owner": os.getpid(), "owner_start": identity}))
    malformed = parent / f"probe-{boot}-999999999-1-yyyyyyyy"
    malformed.mkdir()
    (malformed / "ready").write_text("[]")
    assert cleanup_environment_probes(tmp_path) == 2
    assert not rebooted.exists()
    assert malformed.exists()
    assert live.exists() and adopted.exists() and not dead.exists()
    assert (outside / "important").read_text() == "keep"
    (adopted / "ready").write_text(json.dumps({"owner": os.getpid(), "owner_start": "0"}))
    assert cleanup_environment_probes(tmp_path) == 1
    assert not adopted.exists() and live.exists()


def test_existing_maintenance_reclaims_legacy_finished_probe(tmp_path):
    initialize_root(tmp_path)
    orphan = tmp_path / "runtime/environment/probe-abcdefgh"
    orphan.mkdir(parents=True)
    (orphan / "ready").write_text(json.dumps({"owner": 999999999}))
    store = Store(tmp_path / "runtime/localflow.db")
    service = TaskService(tmp_path, store, SubprocessExecutor())
    try:
        service.maintain()
        assert not orphan.exists()
    finally:
        store.close()


def test_missing_probe_envelope_cannot_fall_back_to_a_user_command(tmp_path, monkeypatch):
    from localflow import process_owner
    from localflow.task_environment import current_boot

    directory = tmp_path / f"probe-{current_boot()}-999999999-1-abcdefgh"
    directory.mkdir()

    def forbidden(*args, **kwargs):
        raise AssertionError("probe fallback reached process acquisition")

    monkeypatch.setattr(process_owner.ctypes, "CDLL", forbidden)
    assert process_owner.own(["/usr/bin/touch", str(tmp_path / "must-not-run")], directory) == 127
    assert not (tmp_path / "must-not-run").exists()


@pytest.mark.asyncio
async def test_environment_capture_does_not_limit_profile_file_writes(tmp_path, monkeypatch):
    from localflow.task_environment import TaskEnvironment

    home = tmp_path / "home"
    home.mkdir()
    (home / ".bash_profile").write_text('/usr/bin/head -c 2097152 /dev/zero > "$HOME/profile-output.dat"\nexport LF_QA_LOGIN=ready\n')
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("SHELL", "/bin/bash")
    value = await TaskEnvironment().get(tmp_path / "state")
    assert value["LF_QA_LOGIN"] == "ready"
    assert (home / "profile-output.dat").stat().st_size == 2097152
