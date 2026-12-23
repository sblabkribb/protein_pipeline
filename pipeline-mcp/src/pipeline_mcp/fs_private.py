"""Write credential files so that only the service account can read them."""

from __future__ import annotations

import os
from pathlib import Path
import tempfile


def restrict_file(path: Path) -> None:
    """Tighten an existing file to 0600; best effort on filesystems without modes."""
    try:
        if path.is_file():
            path.chmod(0o600)
    except OSError:
        pass


def write_private_bytes(path: Path, data: bytes) -> None:
    """Atomically replace ``path`` with a 0600 file.

    The temporary file is created 0600 by ``mkstemp``, so the content is never
    readable by other accounts, not even between the write and a later chmod.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
        os.replace(tmp_name, path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def write_private_text(path: Path, text: str) -> None:
    write_private_bytes(path, text.encode("utf-8"))
