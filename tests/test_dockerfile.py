"""The image's health check (#167), read from the Dockerfile as Docker reads it."""

from __future__ import annotations

import json
import re
import unittest
from pathlib import Path

DOCKERFILE = Path(__file__).resolve().parents[1] / "Dockerfile"


def _instruction(name: str) -> str:
    """The arguments of the only ``name`` instruction, its continued lines joined."""

    lines = DOCKERFILE.read_text(encoding="utf-8").replace("\\\n", " ").splitlines()
    (found,) = [line for line in lines if line.split(" ", 1)[0] == name]
    return found.split(" ", 1)[1].strip()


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


if __name__ == "__main__":
    unittest.main()
