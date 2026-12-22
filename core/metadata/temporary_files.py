"""Temporary file names shared by the polling scanner and filesystem watcher."""

import os


def is_temporary_file(path: str) -> bool:
    """Apply only to file names, never to the containing directories."""
    name = os.path.basename(path)
    return name.startswith("~$") or name.lower().endswith(
        (".crswap", ".crdownload", ".tmp", ".part")
    )
