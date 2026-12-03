"""Config paths, locks, and atomic writes, importable without pydantic."""

import os
import tempfile
from contextlib import contextmanager
from pathlib import Path

from .errors import PigeonError


def default_config() -> Path:
    base = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    return base / "pigeon" / "config.json"


def write_atomic(path: Path, content: str | bytes):
    """Replace a file in one step. A new file is private. An existing file keeps its mode."""
    mode = path.stat().st_mode & 0o777 if path.exists() else None
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as handle:
        temporary = Path(handle.name)
        try:
            handle.write(content.encode() if isinstance(content, str) else content)
            handle.flush()
            os.fsync(handle.fileno())
            if mode is not None:
                temporary.chmod(mode)
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)


@contextmanager
def config_lock(path: Path):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with local_lock(path.with_name(path.name + ".lock")):
        yield


@contextmanager
def local_lock(path: Path, *, check_only: bool = False):
    import fcntl

    with path.open("a") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            if check_only:
                yield True
                return
            raise PigeonError("locked", f"Another Pigeon process is using {path.name}.") from None
        yield False
