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
async def test_login_can_be_disabled_and_array_stays_exact(tmp_path, monkeypatch, shell):
    if not Path(shell).exists():
        pytest.skip("C shell unavailable")
    home, root = tmp_path / "home", tmp_path / "state"
    home.mkdir()
    initialize_root(root)
    (home / ".login").write_text("setenv LF_QA_LOGIN should-not-be-loaded\n")
    monkeypatch.setenv("HOME", str(home))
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
        assert "LF_QA_LOGIN=" not in (root / "disabled.txt").read_text()
        assert "LF_QA_LOGIN=" not in (root / "array.txt").read_text()
    finally:
        await service.shutdown_all()
        await service.stop()
        store.close()
