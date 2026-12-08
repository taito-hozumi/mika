"""Create private storage directories without changing existing permissions."""

import errno
from pathlib import Path


def broken_link(path: Path) -> Path | None:
    """Return the path or nearest ancestor that is a dangling symbolic link."""
    for candidate in (path, *path.parents):
        if candidate.is_symlink() and not candidate.exists():
            return candidate
    return None


def mkdir_private(path: Path) -> None:
    try:
        path.mkdir(mode=0o700)
    except FileNotFoundError:
        mkdir_private(path.parent)
        mkdir_private(path)
    except FileExistsError as exc:
        if path.is_symlink() and not path.exists():
            raise FileExistsError(errno.EEXIST, "broken symbolic link", str(path)) from exc
        if not path.is_dir():
            raise
    else:
        path.chmod(0o700)
