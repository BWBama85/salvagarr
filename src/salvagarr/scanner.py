"""Filesystem scanning."""

from __future__ import annotations

import fnmatch
import os
import stat
from pathlib import Path
from typing import Optional

from .models import FileRecord
from .planner import collapse_roots, is_directory, is_within_any, normalize_path


def _matches_glob(path: Path, patterns: tuple[str, ...]) -> bool:
    basename = path.name
    full_path = str(path)
    for pattern in patterns:
        if "/" in pattern:
            if fnmatch.fnmatch(full_path, pattern):
                return True
            continue
        if fnmatch.fnmatch(basename, pattern):
            return True
    return False


def scan_filesystem(
    watch_roots: tuple[Path, ...],
    excluded_globs: tuple[str, ...],
    *,
    protected_dirs: tuple[Path, ...] = (),
    skipped_roots: Optional[list[Path]] = None,
) -> list[FileRecord]:
    """Recursively scan files while skipping protected directories.

    A watch root that is missing, not a directory, or cannot be listed is skipped;
    when ``skipped_roots`` is given, each such root is appended to it at the moment
    it is skipped. A watch root that cannot be looked up raises ``OSError``.
    """

    results: list[FileRecord] = []
    normalized_roots = collapse_roots(watch_roots)
    normalized_protected_dirs = tuple(normalize_path(path) for path in protected_dirs)

    for root in normalized_roots:
        if not is_directory(root):
            if skipped_roots is not None:
                skipped_roots.append(root)
            continue

        def _on_error(exc: OSError, root: Path = root) -> None:
            # Only the root itself failing to list is a skipped root; an unreadable
            # subdirectory is skipped silently, as before.
            if skipped_roots is not None and normalize_path(exc.filename or "") == root:
                skipped_roots.append(root)

        for current_root, dirs, files in os.walk(root, topdown=True, onerror=_on_error, followlinks=False):
            current_path = normalize_path(current_root)
            if is_within_any(current_path, normalized_protected_dirs):
                dirs[:] = []
                continue

            pruned_dirs: list[str] = []
            for directory in dirs:
                candidate = normalize_path(current_path / directory)
                try:
                    is_symlink = stat.S_ISLNK(os.lstat(candidate).st_mode)
                except OSError:
                    continue
                if is_symlink:
                    continue
                if is_within_any(candidate, normalized_protected_dirs):
                    continue
                pruned_dirs.append(directory)
            dirs[:] = pruned_dirs

            for filename in files:
                file_path = normalize_path(current_path / filename)
                try:
                    is_symlink = stat.S_ISLNK(os.lstat(file_path).st_mode)
                except OSError:
                    continue
                if is_symlink:
                    continue
                if _matches_glob(file_path, excluded_globs):
                    continue
                try:
                    stat_result = file_path.stat()
                except OSError:
                    continue
                results.append(
                    FileRecord(
                        path=file_path,
                        size=stat_result.st_size,
                        mtime=stat_result.st_mtime,
                    )
                )

    return results
