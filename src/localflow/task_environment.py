"""Instance-owned task environment and native login-shell launch policy."""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import shutil
import sys
import tempfile
import time
from contextlib import suppress
from pathlib import Path
from uuid import UUID, uuid4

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
PROBE_NAME = re.compile(r"probe-(?:([0-9a-f]{32}|unknown)-(\d+)-(\d+)-)?[a-z0-9_]{8}")


def current_boot() -> str | None:
    try:
        return UUID(Path("/proc/sys/kernel/random/boot_id").read_text().strip()).hex
    except (OSError, ValueError):
        return None


def process_start(pid: int) -> str | None:
    try:
        fields = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
    except FileNotFoundError:
        return None
    if fields[0] in {"Z", "X"}:
        return None
    return fields[19]


def cleanup_environment_probes(state_root: Path) -> int:
    if sys.platform != "linux":
        return 0
    parent = state_root / "runtime" / "environment"
    if parent.is_symlink():
        logger.warning("environment probe cleanup deferred: unsafe probe root")
        return 0
    removed = 0
    boot = current_boot()
    for directory in parent.glob("probe-*"):
        match = PROBE_NAME.fullmatch(directory.name)
        if not match or directory.is_symlink() or not directory.is_dir():
            continue
        try:
            generation, controller, started = match.groups()
            previous_boot = bool(boot and generation not in {None, "unknown", boot})
            if controller and not previous_boot and process_start(int(controller)) == started:
                continue
            ready_path = directory / "ready"
            if ready_path.is_symlink():
                continue
            ready = json.loads(ready_path.read_text()) if ready_path.is_file() else {}
            if not isinstance(ready, dict):
                raise ValueError("invalid probe receipt")
            expected_owner = ready.get("owner_start")
            if expected_owner is not None and (not isinstance(expected_owner, str) or not expected_owner.isdigit()):
                raise ValueError("invalid probe owner identity")
            owner = ready.get("owner")
            if owner and not previous_boot:
                current = process_start(int(owner))
                if current is not None and (not ready.get("owner_start") or current == ready["owner_start"]):
                    continue
            elif controller is None and "error" not in ready:
                # Preserve legacy directories whose ownership cannot be proved.
                continue
            shutil.rmtree(directory)
            removed += 1
        except (OSError, ValueError, IndexError, TypeError):
            logger.warning("environment probe cleanup deferred: owner could not be verified")
    if removed:
        logger.info("reclaimed abandoned environment probes count=%s", removed)
    return removed


async def read_environment_capture(stream: asyncio.StreamReader) -> bytes:
    chunks = []
    size = 0
    oversized = False
    while block := await stream.read(65536):
        size += len(block)
        if size > _ENVIRONMENT_LIMIT:
            oversized = True
            chunks.clear()
        elif not oversized:
            chunks.append(block)
    if oversized:
        raise RuntimeError("login environment capture exceeded output limit")
    return b"".join(chunks)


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
        if parent.is_symlink():
            raise RuntimeError("environment probe root must not be a symlink")
        cleanup_environment_probes(state_root)
        parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        started = process_start(os.getpid())
        if started is None:
            raise RuntimeError("cannot establish login probe controller identity")
        prefix = f"probe-{current_boot() or 'unknown'}-{os.getpid()}-{started}-"
        with tempfile.TemporaryDirectory(prefix=prefix, dir=parent) as folder:
            directory = Path(folder)
            marker = "localflow-env-" + uuid4().hex
            begin = b"\0" + marker.encode() + b":begin\0"
            end = b"\0" + marker.encode() + b":end\0"
            script = (f"/usr/bin/printf '\\0{marker}:begin\\0'\n"
                      "/usr/bin/env -0\n"
                      f"/usr/bin/printf '\\0{marker}:end\\0'\nexit\n")
            input_path = directory / "commands.stdin"
            input_path.write_text(script, encoding="utf-8")
            command = [shell, "-l"] if Path(shell).name in {"csh", "tcsh"} else [shell, "-ilc", script]
            environment = {**base, "HOME": home}
            write_private_json(directory / "launch.json", {
                "argv": command, "executable": shell, "environment": environment,
                "input_path": str(input_path), "timeout_seconds": _PROBE_SECONDS,
            })
            argv, bootstrap = owner_bootstrap(command, directory, state_root)
            process = await asyncio.create_subprocess_exec(
                *argv, cwd=home, env=bootstrap, stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL, start_new_session=True,
            )
            combined = asyncio.gather(read_environment_capture(process.stdout), process.wait(), return_exceptions=True)
            try:
                captured, code = await asyncio.wait_for(asyncio.shield(combined), timeout=_PROBE_SECONDS + 10)
                if isinstance(captured, BaseException):
                    raise captured
                if isinstance(code, BaseException):
                    raise RuntimeError("login probe wait failed") from code
                if code:
                    raise RuntimeError(f"{Path(shell).name} login probe exited with code {code}")
                first = captured.find(begin)
                last = captured.find(end, first + len(begin)) if first >= 0 else -1
                if first < 0 or last < 0:
                    raise RuntimeError("login probe did not return a complete environment frame")
                data = captured[first + len(begin):last]
                if not data:
                    raise RuntimeError("login probe produced an empty environment")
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
                try:
                    if process.returncode is None and (directory / "ready").exists():
                        with suppress(ProcessLookupError):
                            process.terminate()
                    # Keep draining bounded stdout while the owner reaps its family.
                    await asyncio.wait_for(asyncio.shield(combined), timeout=_PROBE_SECONDS + 2)
                except TimeoutError as exc:
                    raise RuntimeError("login probe family cleanup was not confirmed") from exc
                finally:
                    if not combined.done():
                        combined.cancel()
                    await asyncio.gather(combined, return_exceptions=True)
