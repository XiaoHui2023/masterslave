from __future__ import annotations

import json
import os
import sys

import pytest

from localflow.models import CommonConfigFields, TaskCreate
from localflow.task_environment import (
    TaskEnvironment,
    consume_launch,
    controller_environment,
    write_private_json,
)


def test_environment_preserves_eda_and_removes_loader_state(tmp_path, monkeypatch):
    monkeypatch.setattr(os, "environ", {"HOME": str(tmp_path), "PATH": "/usr/bin:/bin"})
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setenv("LM_LICENSE_FILE", "space value:7000@host\nsecond=行")
    monkeypatch.setenv("LD_LIBRARY_PATH", "/tmp/_MEI-wrapper")
    monkeypatch.setenv("LD_LIBRARY_PATH_ORIG", "/tools/eda/lib:/tools/common lib")
    monkeypatch.setenv("TMPDIR", "/private/loader-bundle")
    monkeypatch.setenv("LOCALFLOW_RUNTIME_USER_TEMPDIRS", json.dumps({"TMPDIR": "/tools/user scratch", "TMP": None, "TEMP": None}))
    keys = (
        "_PYI_PARENT_PROCESS_LEVEL",
        "PYINSTALLER_RESET_ENVIRONMENT",
        "STATICX_BUNDLE_DIR",
        "LOCALFLOW_INTERNAL_MODE",
        "LOCALFLOW_RUNTIME_LEASE_FD",
        "LOCALFLOW_PROCESS_OWNER",
        "LOCALFLOW_STARTUP_PROBE",
    )
    for key in keys:
        monkeypatch.setenv(key, "internal")
    value = controller_environment()
    assert value["LM_LICENSE_FILE"] == os.environ["LM_LICENSE_FILE"]
    assert value["LD_LIBRARY_PATH"] == "/tools/eda/lib:/tools/common lib"
    assert "LD_LIBRARY_PATH_ORIG" not in value
    assert value["TMPDIR"] == "/tools/user scratch"
    assert "TMP" not in value and "TEMP" not in value
    assert not set(keys) & value.keys()
    path = tmp_path / "launch.env.json"
    write_private_json(path, {"environment": value})
    if os.name != "nt":
        assert path.stat().st_mode & 0o077 == 0
    assert consume_launch(path)["environment"] == value
    assert not path.exists()


def test_source_keeps_user_library_path(monkeypatch):
    monkeypatch.setattr(sys, "frozen", False, raising=False)
    monkeypatch.setenv("LD_LIBRARY_PATH", "/real/user/path")
    assert controller_environment()["LD_LIBRARY_PATH"] == "/real/user/path"


def test_command_shape_and_obsolete_switch_do_not_select_environment(tmp_path):
    def task(command, **kwargs):
        return TaskCreate(name="test", working_directory=str(tmp_path), command=command, **kwargs)

    argv = ["/bin/csh", "-ic", "echo raw"]
    assert task(argv).command == argv
    for shell in ("/bin/csh", "/bin/bash"):
        for flag in (None, False, True):
            value = task("echo test", shell=shell, shell_login=flag)
            assert "_shell_login" not in value.custom
            assert value.command[0:2] == [shell, "-ic"]
    assert "shell_login" not in TaskCreate.model_json_schema()["properties"]
    assert "shell_login" not in CommonConfigFields.model_json_schema()["properties"]


@pytest.mark.asyncio
async def test_instance_environment_resolves_once_and_returns_independent_copies(tmp_path, monkeypatch):
    import asyncio

    monkeypatch.setattr(sys, "platform", "linux")
    calls = []

    async def resolve(self, base, root):
        calls.append(root)
        await asyncio.sleep(0.01)
        return {"LF_QA_LOGIN": root.name}

    monkeypatch.setattr(TaskEnvironment, "_resolve", resolve)
    owner = TaskEnvironment()
    results = await asyncio.gather(*(owner.get(tmp_path) for _ in range(5)))
    assert len(calls) == 1
    results[0]["LF_QA_LOGIN"] = "changed"
    assert (await owner.get(tmp_path))["LF_QA_LOGIN"] == tmp_path.name
    other = TaskEnvironment()
    assert (await other.get(tmp_path / "other"))["LF_QA_LOGIN"] == "other"


@pytest.mark.asyncio
async def test_resolution_failure_is_cached_instead_of_silent_fallback(tmp_path, monkeypatch):
    monkeypatch.setattr(sys, "platform", "linux")
    calls = []

    async def fail(self, base, root):
        calls.append(root)
        raise RuntimeError("shell exited 2")

    monkeypatch.setattr(TaskEnvironment, "_resolve", fail)
    owner = TaskEnvironment()
    for _ in range(2):
        with pytest.raises(RuntimeError, match="shell exited 2.*restart LocalFlow"):
            await owner.get(tmp_path)
    assert len(calls) == 1
