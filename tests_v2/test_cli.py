import sys
from contextlib import nullcontext
from pathlib import Path
from types import ModuleType

import pytest

from localflow import cli
from localflow import executor as executor_module
from localflow.executor import SystemdExecutor
from localflow.models import TaskCreate
from localflow.settings import initialize_root, load_settings
from localflow.storage import Store


def test_controller_disables_current_and_legacy_uvicorn_signal_capture() -> None:
    class Server:
        def install_signal_handlers(self) -> None:
            raise AssertionError("legacy Uvicorn signal capture remained active")

        def capture_signals(self):
            raise AssertionError("current Uvicorn signal capture remained active")

    server = Server()
    cli._disable_uvicorn_signal_capture(server)
    server.install_signal_handlers()
    assert server.capture_signals is nullcontext
    with server.capture_signals():
        pass


def test_source_entry_uses_current_directory(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.chdir(tmp_path)
    assert cli.application_root() == tmp_path.resolve()


def test_new_root_defaults_to_lan_listener(tmp_path: Path) -> None:
    initialize_root(tmp_path)
    config = (tmp_path / "config.yaml").read_text(encoding="utf-8")
    assert "bind:" not in config
    assert load_settings(tmp_path).server.bind == "0.0.0.0"
    assert load_settings(tmp_path).execution.backend == "auto"


def test_frozen_entry_still_uses_current_directory(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.chdir(tmp_path)
    assert cli.application_root() == tmp_path.resolve()


def test_public_entry_starts_directly_without_arguments(monkeypatch, tmp_path: Path) -> None:
    called = []
    monkeypatch.setattr(sys, "argv", ["localflow"])
    monkeypatch.setattr(cli, "application_root", lambda: tmp_path)
    monkeypatch.setattr(cli, "_run_internal_mode", lambda: False)
    monkeypatch.setattr(cli, "_serve", called.append)
    cli.main()
    assert len(called) == 1
    assert called[0].config_root == tmp_path
    assert called[0].state_root == tmp_path / ".localflow"


@pytest.mark.parametrize(
    "arguments",
    [["init"], ["serve", "--root", "/tmp/localflow"]],
)
def test_public_entry_rejects_every_argument_before_starting(
    monkeypatch, arguments: list[str]
) -> None:
    monkeypatch.setattr(sys, "argv", ["localflow", *arguments])
    monkeypatch.setattr(
        cli, "_serve", lambda _root: pytest.fail("server must not start with arguments")
    )
    with pytest.raises(SystemExit):
        cli.main()


def test_public_entry_resolves_explicit_roots_from_startup_directory(
    monkeypatch, tmp_path: Path
) -> None:
    called = []
    monkeypatch.setattr(
        sys,
        "argv",
        ["localflow", "--config-root", "shared", "--state-dir", "instances/alpha"],
    )
    monkeypatch.setattr(cli, "application_root", lambda: tmp_path)
    monkeypatch.setattr(cli, "_run_internal_mode", lambda: False)
    monkeypatch.setattr(cli, "_serve", called.append)
    cli.main()
    assert called[0].config_root == (tmp_path / "shared").resolve()
    assert called[0].state_root == (tmp_path / "instances" / "alpha").resolve()


def test_public_entry_uses_short_semantic_path_options(monkeypatch, tmp_path: Path) -> None:
    called = []
    monkeypatch.setattr(
        sys,
        "argv",
        ["localflow", "--workspace", "shared", "--data", "instances/alpha"],
    )
    monkeypatch.setattr(cli, "application_root", lambda: tmp_path)
    monkeypatch.setattr(cli, "_run_internal_mode", lambda: False)
    monkeypatch.setattr(cli, "_serve", called.append)
    cli.main()
    assert called[0].config_root == (tmp_path / "shared").resolve()
    assert called[0].state_root == (tmp_path / "instances" / "alpha").resolve()


def test_public_entry_accepts_matching_canonical_and_legacy_paths(
    monkeypatch, tmp_path: Path
) -> None:
    called = []
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "localflow",
            "--workspace",
            "shared",
            "--config-root",
            "./shared",
            "--data",
            "instance",
            "--state-dir",
            "./instance",
        ],
    )
    monkeypatch.setattr(cli, "application_root", lambda: tmp_path)
    monkeypatch.setattr(cli, "_run_internal_mode", lambda: False)
    monkeypatch.setattr(cli, "_serve", called.append)
    cli.main()
    assert called[0].config_root == (tmp_path / "shared").resolve()
    assert called[0].state_root == (tmp_path / "instance").resolve()


def test_public_entry_rejects_conflicting_path_aliases(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr(
        sys,
        "argv",
        ["localflow", "--workspace", "left", "--config-root", "right"],
    )
    monkeypatch.setattr(cli, "application_root", lambda: tmp_path)
    monkeypatch.setattr(cli, "_run_internal_mode", lambda: False)
    monkeypatch.setattr(
        cli, "_serve", lambda _paths: pytest.fail("conflicting roots must not start")
    )
    with pytest.raises(SystemExit):
        cli.main()


def test_public_help_shows_only_canonical_path_options(monkeypatch, capsys) -> None:
    monkeypatch.setattr(sys, "argv", ["localflow", "--help"])
    monkeypatch.setattr(cli, "_run_internal_mode", lambda: False)
    with pytest.raises(SystemExit) as stopped:
        cli.main()
    assert stopped.value.code == 0
    help_text = capsys.readouterr().out
    assert "--workspace" in help_text
    assert "--data" in help_text
    assert "--config-root" not in help_text
    assert "--state-dir" not in help_text


def test_frozen_supervisor_environment_is_not_inherited(monkeypatch, tmp_path: Path) -> None:
    task_id = "a" * 32
    supervisor = ModuleType("localflow.supervisor")
    supervisor.supervise = lambda root, task: 17 if (root, task) == (tmp_path, task_id) else 99
    monkeypatch.setitem(sys.modules, "localflow.supervisor", supervisor)
    monkeypatch.setenv("LOCALFLOW_INTERNAL_MODE", "supervisor")
    monkeypatch.setenv("LOCALFLOW_INTERNAL_ROOT", str(tmp_path))
    monkeypatch.setenv("LOCALFLOW_INTERNAL_TASK", task_id)
    with pytest.raises(SystemExit) as stopped:
        cli._run_internal_mode()
    assert stopped.value.code == 17
    assert "LOCALFLOW_INTERNAL_MODE" not in cli.os.environ
    assert "LOCALFLOW_INTERNAL_ROOT" not in cli.os.environ
    assert "LOCALFLOW_INTERNAL_TASK" not in cli.os.environ


@pytest.mark.asyncio
async def test_staticx_systemd_supervisor_reenters_outer_executable(
    monkeypatch, tmp_path: Path
) -> None:
    initialize_root(tmp_path)
    task = Store(tmp_path / "runtime" / "localflow.db").create_task(
        "b" * 32,
        TaskCreate(name="probe", working_directory=str(tmp_path), command=["true"]),
    )
    outer = tmp_path / "localflow"
    inner = tmp_path / "staticx-temporary" / "localflow"
    captured = []

    class Completed:
        returncode = 0

        async def communicate(self):
            return b"", b""

    async def create_subprocess(*command, **_kwargs):
        captured.extend(command)
        return Completed()

    monkeypatch.setattr(executor_module.sys, "frozen", True, raising=False)
    monkeypatch.setattr(executor_module.sys, "executable", str(inner))
    monkeypatch.setenv("STATICX_PROG_PATH", str(outer))
    monkeypatch.setattr(executor_module.asyncio, "create_subprocess_exec", create_subprocess)
    executor = SystemdExecutor(tmp_path)
    # The frozen launcher unit uses fake executable paths, after preparation.
    executor._environment._environment = {"PATH": "/usr/bin:/bin"}
    await executor.start(task, tmp_path / "logs" / "output.log")
    assert captured[-1] == str(outer)
    assert str(inner) not in captured
