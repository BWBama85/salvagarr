"""A lookup that fails, as on a mount that has gone away, for the tests of what the cleaner does then.

A test cannot make a real mount fail, and a folder without permissions stops nothing where the tests
run as root. So the two calls that every lookup ends in are replaced for one path.
"""

from __future__ import annotations

import errno
import itertools
import os
from contextlib import contextmanager
from pathlib import Path
from typing import Callable, Iterator, Optional
from unittest import mock


@contextmanager
def failing_lookup(target: Path, code: int = errno.EIO, *, times: Optional[int] = None) -> Iterator[None]:
    """Make the lookups of ``target`` itself fail: all of them, or the first ``times``.

    What is below ``target`` still answers, and ``target`` can still be listed.
    """

    failures = itertools.count() if times is None else iter(range(times))

    def failing(real: Callable[..., os.stat_result]) -> Callable[..., os.stat_result]:
        def lookup(path: object, *args: object, **kwargs: object) -> os.stat_result:
            if isinstance(path, (str, Path)) and Path(path) == target and next(failures, None) is not None:
                raise OSError(code, os.strerror(code), str(path))
            return real(path, *args, **kwargs)

        return lookup

    with mock.patch.object(os, "stat", failing(os.stat)), mock.patch.object(os, "lstat", failing(os.lstat)):
        yield
