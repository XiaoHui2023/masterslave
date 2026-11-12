from __future__ import annotations

import json
import os
import sys

from localflow.models import TaskCreate, freeze_command_working_directory
from localflow.task_environment import (
    consume_launch,
    controller_environment,
    shell_launch,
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


def test_login_policy_preserves_raw_argv_and_bash_default(tmp_path):
    def task(command, **kwargs):
        return TaskCreate(name="test", working_directory=str(tmp_path), command=command, **kwargs)

    argv = ["/bin/csh", "-ic", "echo raw"]
    raw = task(argv)
    assert raw.command == argv and "_shell_login" not in raw.custom
    assert task("echo login", shell="/bin/csh").custom["_shell_login"] is True
    assert (
        task("echo interactive", shell="/bin/csh", shell_login=False).custom["_shell_login"]
        is False
    )
    assert task("echo interactive", shell="/bin/bash").custom.get("_shell_login", False) is False
    explicit = task("echo login", shell="/bin/bash", shell_login=True)
    launch = shell_launch(freeze_command_working_directory(explicit.command, str(tmp_path)), True)
    assert launch["executable"] == "/bin/bash" and launch["argv"][0] == "-bash"
