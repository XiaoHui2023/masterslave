"""Instance-owned task environment and native login-shell launch policy."""
from __future__ import annotations

import asyncio
import json
import logging
import os
import sys
import tempfile
import time
from pathlib import Path

_INTERNAL_PREFIXES = ("_PYI_", "PYINSTALLER_", "STATICX_", "LOCALFLOW_INTERNAL_", "LOCALFLOW_RUNTIME_")


def controller_environment() -> dict[str, str]:
    environment = {
        key: value for key, value in os.environ.items()
        if not key.startswith(_INTERNAL_PREFIXES) and key not in {"LOCALFLOW_PROCESS_OWNER", "LOCALFLOW_STARTUP_PROBE"}
    }
    if getattr(sys, "frozen", False) and sys.platform == "linux":
        saved_temporary = os.environ.get("LOCALFLOW_RUNTIME_USER_TEMPDIRS")
        if saved_temporary:
            temporary = json.loads(saved_temporary)
            for key in ("TMPDIR", "TMP", "TEMP"):
                value = temporary.get(key)
                if value is None:
                    environment.pop(key, None)
                elif isinstance(value, str):
                    environment[key] = value
                else:
                    raise ValueError("invalid original user temporary-directory environment")
        original = environment.pop("LD_LIBRARY_PATH_ORIG", None)
        if original is None:
            environment.pop("LD_LIBRARY_PATH", None)
        else:
            environment["LD_LIBRARY_PATH"] = original
    return environment


def write_private_json(path: Path, value: dict) -> None:
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
        json.dump(value, stream, ensure_ascii=True)


def consume_launch(path: Path) -> dict:
    value = json.loads(path.read_text(encoding="utf-8"))
    path.unlink()
    return value


logger = logging.getLogger(__name__)
_ENVIRONMENT_LIMIT = 1024 * 1024
_PROBE_SECONDS = 10


class TaskEnvironment:
    """One bounded login-environment resolution shared by an executor instance."""

    def __init__(self) -> None:
        self._lock = asyncio.Lock()
        self._environment: dict[str, str] | None = None
        self._error: str | None = None

    async def get(self, state_root: Path) -> dict[str, str]:
        async with self._lock:
            if self._error is not None:
                raise RuntimeError(self._error)
            if self._environment is None:
                base = controller_environment()
                started = time.monotonic()
                try:
                    self._environment = await self._resolve(base, state_root) if sys.platform == "linux" else base
                except Exception as exc:
                    self._error = f"login environment preparation failed: {exc}; review login configuration and restart LocalFlow"
                    raise RuntimeError(self._error) from exc
                logger.info("task environment prepared variables=%s elapsed_seconds=%.3f", len(self._environment), time.monotonic() - started)
            return dict(self._environment)

    async def _resolve(self, base: dict[str, str], state_root: Path) -> dict[str, str]:
        import pwd

        from .models import detected_login_shell
        from .process_owner import owner_bootstrap

        shell = detected_login_shell()
        home = base.get("HOME") or pwd.getpwuid(os.geteuid()).pw_dir
        if not Path(home).is_dir():
            raise RuntimeError("login HOME directory is unavailable")
        parent = state_root / "runtime" / "environment"
        parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        with tempfile.TemporaryDirectory(prefix="probe-", dir=parent) as folder:
            directory = Path(folder)
            output = directory / "environment.bin"
            output.touch(mode=0o600)
            # BSD csh limits expanded variable names to 20 characters.
            script = 'cd "$LOCALFLOW_INTERNAL_D"\n/usr/bin/env -0 > environment.bin\nexit\n'
            input_path = directory / "commands.stdin"
            input_path.write_text(script, encoding="utf-8")
            command = [shell, "-l"] if Path(shell).name in {"csh", "tcsh"} else [shell, "-ilc", script]
            environment = {**base, "HOME": home, "LOCALFLOW_INTERNAL_D": str(directory)}
            write_private_json(directory / "launch.json", {
                "argv": command, "executable": shell, "environment": environment,
                "input_path": str(input_path), "timeout_seconds": _PROBE_SECONDS,
                "file_size_limit": _ENVIRONMENT_LIMIT,
            })
            argv, bootstrap = owner_bootstrap(command, directory, state_root)
            process = await asyncio.create_subprocess_exec(
                *argv, cwd=home, env=bootstrap, stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
            )
            try:
                code = await asyncio.wait_for(process.wait(), timeout=_PROBE_SECONDS + 10)
                if code:
                    raise RuntimeError(f"{Path(shell).name} login probe exited with code {code}")
                if not 0 < output.stat().st_size <= _ENVIRONMENT_LIMIT:
                    raise RuntimeError("login probe produced empty or oversized environment")
                data = output.read_bytes()
                if not data.endswith(b"\0"):
                    raise RuntimeError("login probe produced an incomplete environment")
                result = {}
                for item in data[:-1].split(b"\0"):
                    key, separator, value = item.partition(b"=")
                    if not separator or not key:
                        raise RuntimeError("login probe produced a malformed environment")
                    result[os.fsdecode(key)] = os.fsdecode(value)
                result = {key: value for key, value in result.items() if not key.startswith(_INTERNAL_PREFIXES)}
                for key in ("PWD", "OLDPWD", "SHLVL", "_"):
                    if key in base:
                        result[key] = base[key]
                    else:
                        result.pop(key, None)
                return result
            finally:
                if process.returncode is None:
                    # The owner installs its handlers before publishing readiness.
                    # During loader startup, let its own deadline acquire cleanup.
                    if (directory / "ready").exists():
                        process.terminate()
                    try:
                        await asyncio.wait_for(asyncio.shield(process.wait()), timeout=_PROBE_SECONDS + 2)
                    except TimeoutError as exc:
                        raise RuntimeError("login probe family cleanup was not confirmed") from exc
