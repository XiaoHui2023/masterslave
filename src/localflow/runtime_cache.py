"""Private extraction storage leased by the frozen loader process family."""
from __future__ import annotations

import json
import logging
import os
import shutil
import sys
import tempfile
from pathlib import Path

logger = logging.getLogger(__name__)
ROOT_ENV = "LOCALFLOW_RUNTIME_STATE_ROOT"
_LEASE_ENV = "LOCALFLOW_RUNTIME_LEASE_FD"
_BUNDLE_ENV = "LOCALFLOW_RUNTIME_BUNDLE"


def collect_runtime_cache(state_root: Path, limit: int = 16) -> int:
    """Remove only unlocked managed bundles; never follow cache symlinks."""
    if sys.platform != "linux":
        return 0
    import fcntl

    cache = state_root / "cache" / "bundles"
    if not cache.is_dir() or cache.is_symlink():
        return 0
    removed = 0
    for bundle in cache.iterdir():
        if not bundle.name.startswith("run-") or bundle.is_symlink() or not bundle.is_dir():
            continue
        try:
            fd = os.open(bundle / "lease", os.O_RDWR | os.O_NOFOLLOW)
        except OSError:
            continue
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                continue
            shutil.rmtree(bundle)
            removed += 1
        except OSError as exc:
            logger.warning("Frozen cache cleanup deferred: %s", exc)
        finally:
            os.close(fd)
        if removed >= limit:
            break
    return removed


def ensure_durable_runtime(state_root: Path) -> None:
    """Re-exec Linux onefile loaders once with a private persistent TMPDIR."""
    if sys.platform != "linux" or not getattr(sys, "frozen", False):
        return
    import fcntl

    state_root = state_root.resolve()
    cache = state_root / "cache" / "bundles"
    cache.mkdir(parents=True, exist_ok=True, mode=0o700)
    if cache.is_symlink() or cache.stat().st_uid != os.getuid() or cache.stat().st_mode & 0o077:
        raise RuntimeError(f"frozen runtime cache must be private and owned by this user: {cache}")
    bundle_text = os.environ.get(_BUNDLE_ENV, "")
    try:
        fd = int(os.environ.get(_LEASE_ENV, ""))
        bundle = Path(bundle_text)
        lease = bundle / "lease"
        owned = (bundle.parent == cache and bundle.name.startswith("run-")
                 and os.path.samestat(os.fstat(fd), lease.stat()))
        unpacked = Path(getattr(sys, "_MEIPASS", ""))
        if owned and unpacked.is_relative_to(bundle):
            outer = os.environ.get("STATICX_BUNDLE_DIR")
            if not outer or Path(outer).is_relative_to(bundle):
                return
    except (OSError, ValueError):
        pass
    collect_runtime_cache(state_root)
    binary = Path(os.environ.get("STATICX_PROG_PATH", sys.executable)).resolve()
    required = max(256 * 1024 * 1024, binary.stat().st_size * 6)
    if shutil.disk_usage(cache).free < required:
        raise RuntimeError(f"insufficient free space for frozen runtime: need {required} bytes in {cache}")
    bundle = Path(tempfile.mkdtemp(prefix="run-", dir=cache))
    fd = os.open(bundle / "lease", os.O_RDWR | os.O_CREAT | os.O_EXCL, 0o600)
    fcntl.flock(fd, fcntl.LOCK_EX)
    os.set_inheritable(fd, True)
    env = dict(os.environ)
    if "LOCALFLOW_RUNTIME_USER_TEMPDIRS" not in env:
        env["LOCALFLOW_RUNTIME_USER_TEMPDIRS"] = json.dumps({
            key: env.get(key) for key in ("TMPDIR", "TMP", "TEMP")
        })
    # A fresh PyInstaller loader must see the user's library search path,
    # otherwise its next *_ORIG snapshot would capture the old _MEI path.
    original_library_path = env.pop("LD_LIBRARY_PATH_ORIG", None)
    if original_library_path is None:
        env.pop("LD_LIBRARY_PATH", None)
    else:
        env["LD_LIBRARY_PATH"] = original_library_path
    env.update({"TMPDIR": str(bundle), "TMP": str(bundle), "TEMP": str(bundle),
                "PYINSTALLER_RESET_ENVIRONMENT": "1", _LEASE_ENV: str(fd),
                _BUNDLE_ENV: str(bundle), ROOT_ENV: str(state_root)})
    # Re-enter the outer executable as an independent loader, not a worker
    # that borrows the previous PyInstaller instance's extraction directory.
    try:
        os.execve(binary, [str(binary), *sys.argv[1:]], env)
    except BaseException:
        os.close(fd)
        shutil.rmtree(bundle)
        raise
