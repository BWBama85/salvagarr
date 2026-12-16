from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from unraid_cache_cleaner.scanner import scan_filesystem


class SkippedRootTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name).resolve()
        self.root = self.tmp / "root"
        self.root.mkdir()
        (self.root / "a.mkv").write_text("x")

    def test_missing_and_file_roots_are_reported_when_asked(self) -> None:
        (self.tmp / "file-root").write_text("x")
        skipped: list[Path] = []

        records = scan_filesystem(
            (self.root, self.tmp / "missing", self.tmp / "file-root"), (), skipped_roots=skipped
        )

        self.assertEqual([r.path for r in records], [self.root / "a.mkv"])
        self.assertEqual(set(skipped), {self.tmp / "missing", self.tmp / "file-root"})

    def test_without_a_list_the_behaviour_is_unchanged(self) -> None:
        records = scan_filesystem((self.root, self.tmp / "missing"), ())

        self.assertEqual([r.path for r in records], [self.root / "a.mkv"])

    @unittest.skipIf(hasattr(os, "geteuid") and os.geteuid() == 0, "root reads unreadable directories")
    def test_an_unlistable_root_is_reported_but_not_an_unlistable_subdirectory(self) -> None:
        locked_root = self.tmp / "locked-root"
        locked_root.mkdir()
        locked_sub = self.root / "locked-sub"
        locked_sub.mkdir()
        for path in (locked_root, locked_sub):
            path.chmod(0)
            self.addCleanup(path.chmod, 0o755)
        skipped: list[Path] = []

        scan_filesystem((self.root, locked_root), (), skipped_roots=skipped)

        self.assertEqual(skipped, [locked_root])


if __name__ == "__main__":
    unittest.main()
