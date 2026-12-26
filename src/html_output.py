"""Publish a local report without replacing files or writing inside its inputs."""

import os
from pathlib import Path
from tempfile import TemporaryDirectory

from vision import DataError


def save_html(path, page: bytes, *, protected, code):
    path = Path(path).absolute()
    try:
        if (path.suffix.lower() != ".html" or ":" in path.name or path.is_reserved()
                or not path.parent.is_dir() or path.parent.resolve(strict=True) != path.parent
                or any(path.is_relative_to(Path(root).resolve()) for root in protected if root is not None)):
            raise DataError(code + "_PATH")
        # Stage privately on the same volume. link publishes complete bytes and
        # never replaces a file, including a dangling link or a competing writer.
        with TemporaryDirectory(dir=path.parent, prefix=".pending-report-") as folder:
            pending = Path(folder) / "report"
            pending.write_bytes(page)
            pending.chmod(0o600)
            os.link(pending, path)
    except FileExistsError as error:
        raise DataError(code + "_EXISTS") from error
    except OSError as error:
        raise DataError(code + "_WRITE") from error
