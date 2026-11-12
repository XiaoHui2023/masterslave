"""Instance-owned task environment and native login-shell launch policy."""
from __future__ import annotations

import json
import os
import sys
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


def shell_launch(command: list[str], login: bool) -> dict:
    argv = list(command)
    executable = command[0]
    mode = "interactive" if len(command) > 1 and command[1] == "-ic" else "argv"
    if login:
        name = Path(executable).name
        resolved = Path(executable).resolve().name
        if name == "csh" and resolved != "tcsh":
            # BSD csh rejects -l with -c and suppresses argv[0] login startup.
            # Preserve interactive command/terminal semantics while explicitly
            # loading login profiles. Do not feed commands through task stdin.
            profile = (
                'if ( ! $?prompt ) set prompt = "localflow"\n'
                'if ( -r /etc/csh.login ) then\n'
                'source /etc/csh.login\n'
                'if ( $status != 0 ) exit $status\n'
                'endif\n'
                'if ( -r "$home/.login" ) then\n'
                'source "$home/.login"\n'
                'if ( $status != 0 ) exit $status\n'
                'endif\n'
            )
            argv[2] = profile + command[2]
            mode = "login-files"
        else:
            argv[0] = "-" + name
            mode = "native-login"
    return {"executable": executable, "argv": argv, "shell_mode": mode}


def consume_launch(path: Path) -> dict:
    value = json.loads(path.read_text(encoding="utf-8"))
    path.unlink()
    return value
