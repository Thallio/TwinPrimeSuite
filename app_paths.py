"""Portable path resolver for TwinPrimeSuite."""
from __future__ import annotations

import json
import os
import sys
import time
import urllib.request
from contextlib import contextmanager
from pathlib import Path


def is_compiled_binary() -> bool:
    """Return True if running inside a frozen/compiled executable."""
    return bool(getattr(sys, "frozen", False) or "__compiled__" in globals())


def get_workspace_dir() -> Path:
    """Return the root workspace directory containing config/, batches/, logs/, and DLLs."""
    if is_compiled_binary():
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent


def get_assets_dir() -> Path:
    """Return the local offline web-assets directory (assets/vendor)."""
    return get_workspace_dir() / "assets" / "vendor"


def try_file_lock(path: Path):
    """Hold the returned handle open for the lifetime of the lease."""
    path.parent.mkdir(parents=True, exist_ok=True)
    handle = path.open("a+b")
    try:
        handle.seek(0)
        if os.name == "nt":
            import msvcrt

            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except (BlockingIOError, PermissionError):
        handle.close()
        return None
    except OSError as exc:
        handle.close()
        # Windows reports a contended byte-range lock as a sharing violation.
        if getattr(exc, "winerror", None) in (32, 33):
            return None
        raise
    return handle


def lab_instance_path(workspace: Path) -> Path:
    return workspace / "logs" / "web_lab_instance.json"


@contextmanager
def edit_hardware_profile(path: Path):
    for _ in range(20):
        handle = try_file_lock(path.with_suffix(".guard"))
        if handle is not None:
            with handle:
                yield
            return
        time.sleep(0.05)
    raise OSError("The hardware profile is being saved in another window. Try again.")


def find_running_lab(workspace: Path, default_port: int = 8765) -> str | None:
    ports = [default_port]
    try:
        port = int(json.loads(lab_instance_path(workspace).read_text(encoding="utf-8"))["port"])
        if 0 < port <= 65535 and port != default_port:
            ports.insert(0, port)
    except (OSError, ValueError, KeyError, TypeError):
        pass
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    for port in ports:
        url = f"http://127.0.0.1:{port}"
        try:
            with opener.open(f"{url}/api/instance", timeout=0.3) as response:
                data = json.loads(response.read(4096))
                if (data.get("service") == "TwinPrimeSuite Web Lab"
                        and Path(data["workspace"]).resolve() == workspace.resolve()):
                    return url
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            pass
    return None
