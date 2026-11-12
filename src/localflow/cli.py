from __future__ import annotations

import argparse
import ipaddress
import logging
import os
import signal
import socket
from contextlib import nullcontext, suppress
from pathlib import Path

import uvicorn

from .api import create_app
from .logging_setup import configure_logging
from .paths import InstanceLock, LocalFlowPaths, initialize_state_root, validate_state_root
from .settings import initialize_config_root, load_settings, validate_deployment

logger = logging.getLogger(__name__)

_INTERNAL_MODE = "LOCALFLOW_INTERNAL_MODE"
_INTERNAL_ROOT = "LOCALFLOW_INTERNAL_ROOT"
_INTERNAL_TASK = "LOCALFLOW_INTERNAL_TASK"
_STARTUP_PROBE = "LOCALFLOW_STARTUP_PROBE"


def _endpoint(scheme: str, host: str, port: int) -> str:
    rendered_host = f"[{host}]" if ":" in host and not host.startswith("[") else host
    return f"{scheme}://{rendered_host}:{port}"


def _preferred_lan_ipv4() -> str:
    candidates: list[str] = []
    with suppress(OSError), socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
        probe.connect(("192.0.2.1", 9))
        candidates.append(probe.getsockname()[0])
    with suppress(OSError):
        candidates.extend(
            item[4][0]
            for item in socket.getaddrinfo(
                socket.gethostname(), None, socket.AF_INET, socket.SOCK_STREAM
            )
        )
    usable = []
    for candidate in dict.fromkeys(candidates):
        try:
            address = ipaddress.ip_address(candidate)
        except ValueError:
            continue
        if not address.is_loopback and not address.is_unspecified and not address.is_link_local:
            usable.append(address)
    preferred = next((address for address in usable if address.is_private), None)
    return str(preferred or (usable[0] if usable else ipaddress.ip_address("127.0.0.1")))


def _display_host(bind: str) -> str:
    return _preferred_lan_ipv4() if bind == "0.0.0.0" else bind


def application_root() -> Path:
    """Return the startup directory used for relative public path options."""
    return Path.cwd().resolve()


def _run_internal_mode() -> bool:
    mode = os.environ.get(_INTERNAL_MODE)
    if mode is None:
        return False
    if mode == "process-owner":
        from .process_owner import main as owner_main

        owner_main()
    if mode != "supervisor":
        raise SystemExit("invalid LocalFlow internal mode")
    root_text = os.environ.pop(_INTERNAL_ROOT, None)
    task_id = os.environ.pop(_INTERNAL_TASK, None)
    os.environ.pop(_INTERNAL_MODE, None)
    if not root_text or not task_id:
        raise SystemExit("incomplete LocalFlow supervisor environment")
    from .supervisor import supervise

    raise SystemExit(supervise(Path(root_text).resolve(), task_id))


def _disable_uvicorn_signal_capture(server: uvicorn.Server) -> None:
    """Keep controller-owned signals across old and current Uvicorn releases."""
    # Uvicorn <= 0.29 called install_signal_handlers(); current releases wrap
    # serve() in capture_signals().  Override both so a dependency update
    # cannot silently reclaim SIGINT/SIGTERM from the controller.
    server.install_signal_handlers = lambda: None
    server.capture_signals = nullcontext


def _serve(paths: LocalFlowPaths) -> None:
    config_root, state_root = paths.config_root, paths.state_root
    initialize_state_root(state_root)
    initialize_config_root(config_root)
    settings = load_settings(config_root)
    try:
        validate_deployment(settings)
    except ValueError as exc:
        raise SystemExit(str(exc)) from None
    configure_logging(state_root, settings.logging)
    logger.info(
        "LocalFlow starting config_root=%s state_root=%s backend=%s",
        config_root,
        state_root,
        settings.execution.backend,
    )
    if settings.execution.backend in {"auto", "systemd"} and os.name != "nt":
        user_runtime = f"/run/user/{os.getuid()}"
        os.environ["XDG_RUNTIME_DIR"] = user_runtime
        os.environ["DBUS_SESSION_BUS_ADDRESS"] = f"unix:path={user_runtime}/bus"
    server: uvicorn.Server | None = None

    def request_shutdown() -> None:
        if server is not None:
            server.should_exit = True

    app = create_app(
        config_root,
        state_root=state_root,
        settings=settings,
        request_shutdown=request_shutdown,
    )
    config = uvicorn.Config(
        app,
        host=settings.server.bind,
        port=settings.server.port,
        log_level="info",
        ssl_certfile=settings.server.tls_certfile,
        ssl_keyfile=settings.server.tls_keyfile,
        forwarded_allow_ips=",".join(settings.server.trusted_proxies),
        # Long-lived application streams close immediately on LocalFlow's
        # shutdown event.  This finite outer bound prevents an unrelated ASGI
        # connection defect from holding the controller forever.
        timeout_graceful_shutdown=10,
        log_config=None,
    )
    server = uvicorn.Server(config)
    if os.name != "nt":
        # Ctrl+C, terminal closure and ordinary service-manager TERM must not
        # accidentally abandon a long-running task fleet.  SIGUSR1 is the
        # explicit, package-owned graceful shutdown channel.
        _disable_uvicorn_signal_capture(server)

        # Use a caught no-op instead of SIG_IGN.  Caught dispositions reset to
        # SIG_DFL across exec(), so tasks launched by the development executor
        # still receive Ctrl+C/SIGTERM normally instead of inheriting immunity.
        def protect_controller(_signum, _frame):
            return None

        for protected in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
            signal.signal(protected, protect_controller)
        signal.signal(signal.SIGUSR1, lambda _signum, _frame: setattr(server, "should_exit", True))
        logger.info(
            "Controller signals protected; stop from the administrator settings page "
            "or with systemctl stop localflow"
        )
    original_started = server.startup

    async def startup_with_port(sockets=None):
        await original_started(sockets=sockets)
        servers = getattr(server, "servers", [])
        if servers and servers[0].sockets:
            port = servers[0].sockets[0].getsockname()[1]
            port_file = state_root / "runtime" / "port"
            scheme = "https" if settings.server.tls_certfile else "http"
            port_file.write_text(
                _endpoint(scheme, _display_host(settings.server.bind), port) + "\n",
                encoding="ascii",
            )
            if os.name != "nt":
                os.chmod(port_file, 0o600)
            print(port_file.read_text(encoding="ascii").strip(), flush=True)
            pid_file = state_root / "runtime" / "localflow.pid"
            pid_file.write_text(f"{os.getpid()}\n", encoding="ascii")
            os.chmod(pid_file, 0o600)
            if os.environ.get(_STARTUP_PROBE) == "1":
                server.should_exit = True

    server.startup = startup_with_port
    try:
        server.run()
    except KeyboardInterrupt:
        pass
    finally:
        logger.info("LocalFlow stopped")
        port_file = state_root / "runtime" / "port"
        if port_file.is_file():
            port_file.unlink()
        pid_file = state_root / "runtime" / "localflow.pid"
        if pid_file.is_file() and pid_file.read_text(encoding="ascii").strip() == str(os.getpid()):
            pid_file.unlink()


def _compatible_path_option(
    parser: argparse.ArgumentParser,
    startup_directory: Path,
    canonical: Path | None,
    legacy: Path | None,
    canonical_name: str,
    legacy_name: str,
) -> Path | None:
    """Merge a canonical path option with its backwards-compatible spelling."""
    if canonical is None:
        return legacy
    if legacy is None:
        return canonical
    canonical_path = (
        canonical if canonical.is_absolute() else startup_directory / canonical
    ).resolve()
    legacy_path = (legacy if legacy.is_absolute() else startup_directory / legacy).resolve()
    if canonical_path != legacy_path:
        parser.error(f"{canonical_name} and {legacy_name} select different directories")
    return canonical


def main() -> None:
    if os.environ.get(_INTERNAL_MODE):
        from .runtime_cache import ROOT_ENV, ensure_durable_runtime

        runtime_root = os.environ.get(ROOT_ENV) or os.environ.get(_INTERNAL_ROOT)
        if runtime_root:
            ensure_durable_runtime(Path(runtime_root))
        if _run_internal_mode():
            return
    parser = argparse.ArgumentParser(
        prog="localflow",
        description="Run one LocalFlow service instance.",
    )
    parser.add_argument(
        "--workspace",
        type=Path,
        help="shared configuration and plugin workspace (default: current directory)",
    )
    parser.add_argument(
        "--data",
        type=Path,
        help="exclusive instance database, logs and cache (default: ./.localflow)",
    )
    parser.add_argument("--config-root", type=Path, help=argparse.SUPPRESS)
    parser.add_argument("--state-dir", type=Path, help=argparse.SUPPRESS)
    args = parser.parse_args()
    startup_directory = application_root()
    workspace = _compatible_path_option(
        parser,
        startup_directory,
        args.workspace,
        args.config_root,
        "--workspace",
        "--config-root",
    )
    data = _compatible_path_option(
        parser,
        startup_directory,
        args.data,
        args.state_dir,
        "--data",
        "--state-dir",
    )
    paths = LocalFlowPaths.resolve(
        startup_directory=startup_directory,
        config_root=workspace,
        state_root=data,
    )
    try:
        validate_state_root(paths.state_root)
        from .runtime_cache import ensure_durable_runtime

        ensure_durable_runtime(paths.state_root)
        with InstanceLock(paths.state_root):
            _serve(paths)
    except (RuntimeError, OSError) as exc:
        raise SystemExit(str(exc)) from None


if __name__ == "__main__":
    main()
