"""Decide which rotated log files to delete."""

import os
import time
from typing import Callable, Iterable


def limit_log_files(max_age_days: int, max_files: int) -> Callable[[Iterable[str]], None]:
    """Return a loguru retention function that limits both age and number of files.

    Loguru's built-in retention accepts either an age or a count, not both. With
    age alone, unusually heavy traffic can fill the disk before the files get old
    enough to be removed. Loguru calls the function each time a log is rotated,
    with every file that belongs to that log.
    """
    def remove_old_logs(paths: Iterable[str]) -> None:
        # Collect modification times first; a file may disappear in the meantime.
        files = []
        for path in paths:
            try:
                files.append((os.stat(path).st_mtime, path))
            except OSError:
                continue

        # Newest first: keep the first max_files that are also young enough.
        files.sort(reverse=True)
        oldest_allowed = time.time() - max_age_days * 24 * 60 * 60
        for position, (modified_at, path) in enumerate(files):
            if position < max_files and modified_at > oldest_allowed:
                continue
            try:
                os.remove(path)
            except OSError:
                # A log file that cannot be removed must never stop the app.
                continue

    return remove_old_logs
