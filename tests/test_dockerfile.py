"""The image's labels and command (#176), its health check (#167) and its last build step (#287), read from the
Dockerfile as Docker reads it."""

from __future__ import annotations

import json
import os
import re
import shlex
import subprocess
import sys
import tempfile
import tomllib
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DOCKERFILE = ROOT / "Dockerfile"


def _instructions(name: str) -> list[str]:
    """The arguments of each ``name`` instruction, its continued lines joined."""

    lines = DOCKERFILE.read_text(encoding="utf-8").replace("\\\n", " ").splitlines()
    return [line.split(" ", 1)[1].strip() for line in lines if line.split(" ", 1)[0] == name]


def _instruction(name: str) -> str:
    """The arguments of the only ``name`` instruction."""

    (found,) = _instructions(name)
    return found


class LabelInstructionTests(unittest.TestCase):
    def test_they_name_the_product_and_its_repository(self) -> None:
        labels = dict(re.findall(r'^LABEL org\.opencontainers\.image\.([a-z]+)="([^"]+)"$',
                                 DOCKERFILE.read_text(encoding="utf-8"), re.MULTILINE))
        self.assertEqual(labels["title"], "Salvagarr")
        for name in ("source", "url"):
            self.assertEqual(labels[name], "https://github.com/BWBama85/salvagarr")
        guide = labels["documentation"].removeprefix("https://github.com/BWBama85/salvagarr/blob/main/")
        self.assertTrue((ROOT / guide).is_file(), labels["documentation"])


class EntrypointInstructionTests(unittest.TestCase):
    def test_it_runs_the_command_that_the_package_installs(self) -> None:
        scripts = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]["scripts"]
        self.assertEqual(json.loads(_instruction("ENTRYPOINT")), ["salvagarr"])
        self.assertIn("salvagarr", scripts)


class HealthcheckInstructionTests(unittest.TestCase):
    def test_it_runs_the_subcommand_of_the_image_in_exec_form(self) -> None:
        _, _, command = _instruction("HEALTHCHECK").partition(" CMD ")
        self.assertEqual(json.loads(command), [*json.loads(_instruction("ENTRYPOINT")), "healthcheck"])

    def test_it_waits_out_the_first_cycle_and_a_short_episode(self) -> None:
        flags = dict(re.findall(r"--([a-z-]+)=(\d+)s?(?= )", _instruction("HEALTHCHECK").partition("CMD")[0]))
        self.assertGreaterEqual(int(flags["start-period"]), 300)  # the default POLL_INTERVAL_SECONDS
        self.assertGreaterEqual(int(flags["retries"]), 3)
        # Docker 25+ checks every 5 s in the start period where this is not set.
        self.assertEqual(flags["start-interval"], flags["interval"])


class CompiledFilesTests(unittest.TestCase):
    """What the build does once the package is installed, run with the image's environment (#287)."""

    def test_the_build_leaves_a_health_check_next_to_nothing_to_compile(self) -> None:
        steps = _instructions("RUN")
        installed = next(number for number, step in enumerate(steps) if step.startswith("pip install"))
        with tempfile.TemporaryDirectory() as folder:
            compiled, python = Path(folder, "compiled"), Path(folder, "python")
            python.write_text(f'#!/bin/sh\nexec {shlex.quote(sys.executable)} "$@"\n', encoding="utf-8")
            python.chmod(0o755)
            image = {
                **dict(setting.split("=", 1) for setting in _instructions("ENV")),
                "PATH": os.pathsep.join((folder, "/usr/bin", "/bin")),
                "PYTHONPATH": str(ROOT / "src"),
                "PYTHONPYCACHEPREFIX": str(compiled),  # not among this interpreter's own files
            }
            for step in steps[installed + 1 :]:
                subprocess.run(["sh", "-c", step], env=image, cwd=folder, check=True)
            by_the_build = set(compiled.rglob("*.pyc"))
            paths = {name: f"{folder}/config/{name}" for name in (
                "STATE_DB_PATH", "REPORT_PATH", "PLEX_DUPLICATE_REPORT_PATH", "HASH_CACHE_PATH")}
            subprocess.run([python, "-m", "salvagarr", "healthcheck"], cwd=folder, check=True, capture_output=True,
                           env={**image, **paths, "PYTHONDONTWRITEBYTECODE": ""})
            by_the_check = set(compiled.rglob("*.pyc")) - by_the_build
        self.assertGreater(len(by_the_build), 50)
        self.assertLess(len(by_the_check), 5, sorted(path.name for path in by_the_check))


if __name__ == "__main__":
    unittest.main()
