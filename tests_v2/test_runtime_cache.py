from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

from localflow.runtime_cache import collect_runtime_cache, ensure_durable_runtime

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="Linux frozen loader leases")


def test_cache_collector_preserves_live_lease_and_symlink(tmp_path):
    import fcntl
    cache = tmp_path / "cache/bundles"
    cache.mkdir(parents=True)
    live = cache / "run-live"
    live.mkdir()
    stream = (live / "lease").open("w")
    fcntl.flock(stream, fcntl.LOCK_EX)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "important").write_text("keep")
    (cache / "run-link").symlink_to(outside, target_is_directory=True)
    try:
        for cycle in range(40):
            dead = cache / f"run-dead-{cycle}"
            dead.mkdir()
            (dead / "lease").touch()
            (dead / "payload").write_bytes(b"x" * 8192)
            assert collect_runtime_cache(tmp_path) == 1
            assert live.exists()
        assert len(list(cache.iterdir())) == 2
        assert (outside / "important").read_text() == "keep"
    finally:
        stream.close()
    assert collect_runtime_cache(tmp_path) == 1


def test_frozen_bootstrap_sets_private_tmpdir_and_independent_loader(tmp_path, monkeypatch):
    import fcntl
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.delenv("LOCALFLOW_RUNTIME_LEASE_FD", raising=False)
    monkeypatch.delenv("STATICX_PROG_PATH", raising=False)
    monkeypatch.setenv("LD_LIBRARY_PATH", "/tmp/_MEI-old")
    monkeypatch.setenv("LD_LIBRARY_PATH_ORIG", "/tools/eda/lib")
    observed = {}

    def exec_probe(binary, argv, env):
        bundle = Path(env["TMPDIR"])
        assert bundle.parent == tmp_path / "cache/bundles"
        assert bundle.stat().st_mode & 0o077 == 0
        assert env["PYINSTALLER_RESET_ENVIRONMENT"] == "1"
        assert env["LD_LIBRARY_PATH"] == "/tools/eda/lib"
        assert "LD_LIBRARY_PATH_ORIG" not in env
        assert os.get_inheritable(int(env["LOCALFLOW_RUNTIME_LEASE_FD"]))
        stream = (bundle / "lease").open("r+")
        with pytest.raises(BlockingIOError):
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        stream.close()
        observed.update(bundle=bundle, binary=binary, argv=argv)
        raise RuntimeError("bounded exec probe")

    monkeypatch.setattr(os, "execve", exec_probe)
    with pytest.raises(RuntimeError, match="bounded exec probe"):
        ensure_durable_runtime(tmp_path)
    assert observed and not observed["bundle"].exists()


def test_existing_private_lease_does_not_reexec(tmp_path, monkeypatch):
    import fcntl
    cache = tmp_path / "cache/bundles"
    cache.mkdir(parents=True, mode=0o700)
    bundle = cache / "run-live"
    bundle.mkdir()
    stream = (bundle / "lease").open("w")
    fcntl.flock(stream, fcntl.LOCK_EX)
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "_MEIPASS", str(bundle / "_MEIabc"), raising=False)
    monkeypatch.setenv("LOCALFLOW_RUNTIME_BUNDLE", str(bundle))
    monkeypatch.setenv("LOCALFLOW_RUNTIME_LEASE_FD", str(stream.fileno()))
    monkeypatch.delenv("STATICX_BUNDLE_DIR", raising=False)
    monkeypatch.setattr(os, "execve", lambda *args: pytest.fail("unexpected reexec"))
    try:
        ensure_durable_runtime(tmp_path)
    finally:
        stream.close()


def test_cache_refuses_public_permissions_and_low_space(tmp_path, monkeypatch):
    from collections import namedtuple
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    cache = tmp_path / "cache/bundles"
    cache.mkdir(parents=True, mode=0o755)
    with pytest.raises(RuntimeError, match="private"):
        ensure_durable_runtime(tmp_path)
    cache.chmod(0o700)
    usage = namedtuple("usage", "total used free")
    monkeypatch.setattr("localflow.runtime_cache.shutil.disk_usage", lambda _: usage(100,100,0))
    with pytest.raises(RuntimeError, match="insufficient free space"):
        ensure_durable_runtime(tmp_path)
    assert not list(cache.iterdir())


def test_control_socket_fallback_is_independent_of_loader_tmpdir(tmp_path, monkeypatch):
    from localflow.control import control_socket_path
    monkeypatch.setattr(Path, "home", lambda: tmp_path / "home")
    original = Path.is_dir
    monkeypatch.setattr(Path, "is_dir", lambda p: False if str(p).startswith("/run/user/") else original(p))
    monkeypatch.setenv("TMPDIR", str(tmp_path / "first-loader"))
    first = control_socket_path(tmp_path / "state", "task")
    monkeypatch.setenv("TMPDIR", str(tmp_path / "second-loader"))
    assert control_socket_path(tmp_path / "state", "task") == first
    assert first.parent == tmp_path / "home/.cache/localflow/ipc"
