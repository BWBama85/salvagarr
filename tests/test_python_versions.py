"""The Python that the image runs is one that CI tests (#206)."""

from __future__ import annotations

import re
import unittest
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[1]


def _tested_versions() -> list[str]:
    """The Python versions in the CI workflow's matrix, the only quoted ``x.y`` list items there."""

    workflow = (_REPO_ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    return re.findall(r'^ +- "(\d+\.\d+)"$', workflow, re.MULTILINE)


class PythonVersionTests(unittest.TestCase):
    def test_ci_tests_the_python_that_the_image_runs(self) -> None:
        base_image = (_REPO_ROOT / "Dockerfile").read_text(encoding="utf-8").splitlines()[0]
        self.assertIn(base_image, [f"FROM python:{version}-slim" for version in _tested_versions()])


if __name__ == "__main__":
    unittest.main()
