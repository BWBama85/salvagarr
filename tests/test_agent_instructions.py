"""Guards where the safety rules live: AGENTS.md, which Pi and Codex read and CLAUDE.md imports (#171).

Pi loads AGENTS.md and not the CLAUDE.md beside it, so a rule that is only in CLAUDE.md never reaches a Pi session.
"""

from __future__ import annotations

import ast
import json
import re
import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
AGENTS = ROOT / "AGENTS.md"
CLAUDE = ROOT / "CLAUDE.md"
GUARD = ROOT / ".claude" / "scripts" / "no-delete-guard.py"
DELETION_RULE = "Deletion rule"
# Each safety section by the start of its heading, with what it has to say: a heading alone is no rule.
SAFETY_SECTIONS = {
    DELETION_RULE: ("Never delete anything on the Unraid server from a shell.", "`find -delete` may only name:"),
    "Server disruptions": ("announce it, and announce again when it's over", "announce-disruption.sh start"),
}


def own_text(path: Path) -> str:
    """The file without its baseline block, which the baseline tool rewrites; an unclosed block runs to the end."""
    block = re.compile(r"<!-- baseline:start -->.*?(?:<!-- baseline:end -->|\Z)", re.DOTALL)
    return block.sub("", path.read_text(encoding="utf-8"))


def section(path: Path, title: str) -> str:
    """The level-2 section whose heading starts with the title, or "" where the file has none of its own."""
    parts = re.split(r"^## ", own_text(path), flags=re.MULTILINE)[1:]
    return next((part for part in parts if part.startswith(title)), "")


class AgentInstructionsTests(unittest.TestCase):
    def test_agents_md_holds_the_safety_sections_outside_the_baseline_block(self) -> None:
        for title, rules in SAFETY_SECTIONS.items():
            for rule in rules:
                with self.subTest(section=title, rule=rule):
                    self.assertIn(rule, section(AGENTS, title))

    def test_agents_md_points_to_claude_md(self) -> None:
        self.assertIn("`CLAUDE.md`", own_text(AGENTS))

    def test_claude_md_imports_agents_md_and_holds_no_second_copy(self) -> None:
        text = CLAUDE.read_text(encoding="utf-8")
        self.assertEqual(text.rstrip().splitlines()[-1], "@AGENTS.md")
        for rules in SAFETY_SECTIONS.values():
            for rule in rules:
                self.assertEqual(text.count(rule), 0, "CLAUDE.md holds a second copy of: %s" % rule)

    def test_claude_md_sends_a_session_without_the_import_to_agents_md(self) -> None:
        # Claude Code started in a subfolder loads CLAUDE.md, but its import only where that was approved.
        self.assertIn("read `AGENTS.md`", CLAUDE.read_text(encoding="utf-8").split("\n## ")[0])

    def test_the_guard_names_the_file_that_holds_the_deletion_rule(self) -> None:
        payload = json.dumps({"tool_name": "Bash", "tool_input": {"command": "rm -rf ~/x"}})
        refusal = subprocess.run([sys.executable, str(GUARD)], input=payload, capture_output=True, text=True,
                                 timeout=60).stderr
        docstring = ast.get_docstring(ast.parse(GUARD.read_text(encoding="utf-8"))) or ""
        for place, text in {"refusal": refusal, "docstring": docstring}.items():
            with self.subTest(place=place):
                named = re.findall(r"[\w./-]+\.md\b", text)
                self.assertTrue(named, "the guard's %s names no instruction file: %s" % (place, text))
                for name in named:
                    self.assertIn(SAFETY_SECTIONS[DELETION_RULE][0], section(ROOT / name, DELETION_RULE),
                                  "the guard's %s names %s" % (place, name))


if __name__ == "__main__":
    unittest.main()
