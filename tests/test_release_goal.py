"""The release procedure's goal gate and milestone roll, run from SKILL.md against a fake gh.

Release goals are open milestones named exactly for a version; the current one is the lowest
version above the last release tag (#202). The blocks are taken from the skill's text, so the
test runs what an agent runs, under bash and under zsh.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

_SKILL = Path(__file__).resolve().parents[1] / ".claude" / "skills" / "release" / "SKILL.md"

#: A stand-in for the few gh calls the blocks make. It keeps milestones and issues in a JSON
#: state file and answers as gh does after its --jq has run, honouring --limit. A milestone
#: title with a space is printed as gh would print it, so the block's own filtering is tested.
FAKE_GH = r'''#!{python}
import json, os, sys

state_path = os.environ["FAKE_GH_STATE"]
with open(state_path) as fh:
    state = json.load(fh)
args = sys.argv[1:]
with open(os.environ["FAKE_GH_LOG"], "a") as fh:
    fh.write(json.dumps(args) + "\n")
fail = state.get("fail", [])


def opt(name):
    return args[args.index(name) + 1] if name in args else None


def fields():
    out = {}
    for i, a in enumerate(args):
        if a == "-f":
            key, _, value = args[i + 1].partition("=")
            out[key] = value
    return out


def save():
    with open(state_path, "w") as fh:
        json.dump(state, fh)


if args[0] == "api":
    endpoint = next(a for a in args[1:] if a.startswith("repos/"))
    method = opt("--method") or ("POST" if "-f" in args else "GET")
    if method == "GET" and "/milestones?" in endpoint:
        if "milestones" in fail:
            sys.exit("HTTP 502")
        for m in state["milestones"]:
            if m["state"] == "open":
                print(f"{m['number']} {m['title']}")
    elif method == "POST" and endpoint.endswith("/milestones"):
        if "create" in fail:
            sys.exit("HTTP 422")
        number = max([m["number"] for m in state["milestones"]] or [0]) + 1
        state["milestones"].append({"number": number, "title": fields()["title"], "state": "open"})
        save()
    elif method == "PATCH" and "/milestones/" in endpoint:
        if "patch" in fail:
            sys.exit("HTTP 502")
        number = int(endpoint.rsplit("/", 1)[1])
        for m in state["milestones"]:
            if m["number"] == number:
                m.update(fields())
        save()
    else:
        sys.exit(f"fake gh: unexpected api call {args}")
elif args[:2] == ["issue", "list"]:
    title = opt("--milestone")
    if "issues" in fail or not any(m["title"] == title for m in state["milestones"]):
        sys.exit(f"could not add to milestone '{title}': '{title}' not found")
    label = opt("--label")
    found = [i for i in state["issues"]
             if i["milestone"] == title and i["state"] == "open" and (label is None or label in i["labels"])]
    for i in found[:int(opt("--limit") or 30)]:
        print(f"#{i['number']} {i['title']}" if opt("--json") == "number,title" else i["number"])
elif args[:2] == ["issue", "edit"]:
    if "edit" in fail:
        sys.exit("HTTP 502")
    for i in state["issues"]:
        if i["number"] == int(args[2]):
            i["milestone"] = opt("--milestone")
    save()
else:
    sys.exit(f"fake gh: unexpected call {args}")
'''


def _block(heading: str) -> str:
    """The first ```bash block after a heading of SKILL.md."""
    lines = _SKILL.read_text(encoding="utf-8").splitlines()
    start = next(i for i, line in enumerate(lines) if line.startswith(heading))
    begin = next(i for i in range(start, len(lines)) if lines[i].strip() == "```bash")
    end = next(i for i in range(begin + 1, len(lines)) if lines[i].strip() == "```")
    return "\n".join(lines[begin + 1:end]) + "\n"


GATE = "## Release-goal gate"
ROLL = "## Roll the release milestone"
SHELLS = [s for s in ("bash", "zsh") if shutil.which(s)]
GOALS = [(1, "v1.1.0", "open"), (2, "v2.0.0", "open"), (5, "v1.10.0", "open"), (3, "v1.2.0", "open"),
         (4, "Backlog", "open")]


@unittest.skipUnless(SHELLS, "a POSIX shell is required")
class ReleaseGoalTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        bindir = self.tmp / "bin"
        bindir.mkdir()
        gh = bindir / "gh"
        gh.write_text(FAKE_GH.replace("{python}", sys.executable))
        gh.chmod(0o755)
        self.state = self.tmp / "state.json"
        self.log = self.tmp / "gh.log"

    def run_block(self, shell, heading, milestones, issues, fail=(), version="v1.2.0", latest="v1.1.0"):
        self.state.write_text(json.dumps({
            "milestones": [{"number": n, "title": t, "state": s} for n, t, s in milestones],
            "issues": [{"number": n, "milestone": m, "labels": list(labels), "title": f"issue {n}", "state": "open"}
                       for n, m, labels in issues],
            "fail": list(fail),
        }))
        self.log.write_text("")
        # A real gh, should one ever be reached, has no login and no host it can talk to.
        env = dict(os.environ, PATH=f"{self.tmp / 'bin'}{os.pathsep}{os.environ['PATH']}",
                   FAKE_GH_STATE=str(self.state), FAKE_GH_LOG=str(self.log), VERSION=version,
                   LATEST=latest, DRY_RUN="0", GH_CONFIG_DIR=str(self.tmp / "gh-config"),
                   GH_HOST="gh.invalid", GH_TOKEN="", GITHUB_TOKEN="", BASH_ENV="", ENV="")
        # zsh -f and bash --norc read no startup file, which could put another gh ahead of the fake.
        argv = [shell, "-f", "-c"] if shell == "zsh" else [shell, "--noprofile", "--norc", "-c"]
        result = subprocess.run([*argv, _block(heading)], cwd=self.tmp, env=env,
                                capture_output=True, text=True, timeout=120)
        self.assertTrue(self.log.read_text(), f"the fake gh was not called: {result.stderr}")
        return result, json.loads(self.state.read_text())

    def calls(self) -> list:
        return [json.loads(line) for line in self.log.read_text().splitlines()]

    def writes(self) -> list:
        return [c for c in self.calls()
                if c[:2] in (["issue", "edit"], ["label", "create"]) or "-f" in c or "--method" in c]

    # --- the gate -------------------------------------------------------------

    def test_gate_refuses_on_a_blocker_in_the_lowest_goal_above_the_last_release(self) -> None:
        for shell in SHELLS:
            with self.subTest(shell=shell):
                result, _ = self.run_block(
                    shell, GATE, milestones=GOALS,
                    issues=[(10, "v1.2.0", ["release-blocker"]), (11, "v2.0.0", ["release-blocker"]),
                            (12, "v1.1.0", ["release-blocker"]), (13, "v1.10.0", ["release-blocker"])],
                )

                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                self.assertIn("open release-blocker issues in v1.2.0", result.stdout)
                self.assertIn("#10 issue 10", result.stdout)
                for other in ("#11", "#12", "#13"):
                    self.assertNotIn(other, result.stdout)
                self.assertEqual(self.writes(), [])

    def test_gate_passes_when_no_goal_the_release_reaches_has_a_blocker(self) -> None:
        for shell in SHELLS:
            with self.subTest(shell=shell):
                result, _ = self.run_block(
                    shell, GATE, milestones=GOALS,
                    issues=[(10, "v1.2.0", []), (11, "v2.0.0", ["release-blocker"]), (13, "v1.10.0", ["release-blocker"])],
                )

                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertIn("release goals checked: v1.2.0 — no open release-blocker", result.stdout)

    def test_gate_checks_every_goal_a_release_ships_past(self) -> None:
        for shell in SHELLS:
            with self.subTest(shell=shell):
                result, _ = self.run_block(
                    shell, GATE, version="v2.0.0", milestones=GOALS,
                    issues=[(10, "v1.2.0", []), (11, "v2.0.0", ["release-blocker"])],
                )

                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                self.assertIn("open release-blocker issues in v2.0.0", result.stdout)
                self.assertIn("#11 issue 11", result.stdout)

    def test_gate_still_checks_the_current_goal_for_a_patch_below_it(self) -> None:
        result, _ = self.run_block(
            SHELLS[0], GATE, version="v1.1.1", milestones=GOALS, issues=[(10, "v1.2.0", ["release-blocker"])],
        )

        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("open release-blocker issues in v1.2.0", result.stdout)

    def test_gate_ignores_a_milestone_that_only_starts_with_a_version(self) -> None:
        for shell in SHELLS:
            with self.subTest(shell=shell):
                result, _ = self.run_block(
                    shell, GATE, version="v2.0.0",
                    milestones=[(6, "v1.2.0 planning", "open"), (2, "v2.0.0", "open")],
                    issues=[(10, "v1.2.0 planning", ["release-blocker"])],
                )

                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertIn("release goals checked: v2.0.0", result.stdout)
                self.assertNotIn("v1.2.0", [c[c.index("--milestone") + 1] for c in self.calls() if "--milestone" in c])

    def test_gate_without_a_version_milestone_has_no_goal(self) -> None:
        result, _ = self.run_block(SHELLS[0], GATE, milestones=[(4, "Backlog", "open")], issues=[])

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("release goals: none", result.stdout)

    def test_gate_fails_closed_when_github_cannot_be_read(self) -> None:
        for fail in ("milestones", "issues"):
            for shell in SHELLS:
                with self.subTest(fail=fail, shell=shell):
                    result, _ = self.run_block(shell, GATE, milestones=[(3, "v1.2.0", "open")], issues=[], fail=[fail])

                    self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                    self.assertIn("cut is blocked", result.stdout)
                    self.assertEqual(self.writes(), [])

    # --- the roll -------------------------------------------------------------

    def test_roll_closes_the_shipped_milestone_and_moves_its_open_issues_to_the_next_goal(self) -> None:
        for shell in SHELLS:
            with self.subTest(shell=shell):
                result, state = self.run_block(
                    shell, ROLL,
                    milestones=[(3, "v1.2.0", "open"), (2, "v2.0.0", "open"), (4, "Backlog", "open")],
                    issues=[(10, "v1.2.0", []), (11, "v1.2.0", ["release-blocker"]), (12, "Backlog", [])],
                )

                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                by_title = {m["title"]: m["state"] for m in state["milestones"]}
                self.assertEqual(by_title, {"v1.2.0": "closed", "v2.0.0": "open", "Backlog": "open"})
                self.assertEqual({i["number"]: i["milestone"] for i in state["issues"]},
                                 {10: "v2.0.0", 11: "v2.0.0", 12: "Backlog"})
                self.assertIn("milestones closed: v1.2.0 — next goal: v2.0.0", result.stdout)

    def test_roll_creates_the_next_minor_goal_when_none_is_open(self) -> None:
        for shell in SHELLS:
            with self.subTest(shell=shell):
                result, state = self.run_block(
                    shell, ROLL, milestones=[(3, "v1.2.0", "open"), (4, "Backlog", "open")], issues=[(10, "v1.2.0", [])],
                )

                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                by_title = {m["title"]: m["state"] for m in state["milestones"]}
                self.assertEqual(by_title, {"v1.2.0": "closed", "v1.3.0": "open", "Backlog": "open"})
                self.assertEqual(state["issues"][0]["milestone"], "v1.3.0")

    def test_roll_moves_every_open_issue_however_many_there_are(self) -> None:
        many = [(n, "v1.2.0", []) for n in range(1000, 1201)]
        result, state = self.run_block(SHELLS[0], ROLL, milestones=[(3, "v1.2.0", "open"), (2, "v2.0.0", "open")],
                                       issues=many)

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual({i["milestone"] for i in state["issues"]}, {"v2.0.0"})
        self.assertEqual({m["title"]: m["state"] for m in state["milestones"]}, {"v1.2.0": "closed", "v2.0.0": "open"})

    def test_roll_leaves_a_milestone_open_when_its_issues_cannot_be_moved(self) -> None:
        for fail in ("issues", "edit", "create"):
            for shell in SHELLS:
                with self.subTest(fail=fail, shell=shell):
                    milestones = [(3, "v1.2.0", "open")] + ([] if fail == "create" else [(2, "v2.0.0", "open")])
                    result, state = self.run_block(shell, ROLL, milestones=milestones,
                                                   issues=[(10, "v1.2.0", [])], fail=[fail])

                    self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                    self.assertIn("WARNING: v1.2.0 left open", result.stdout)
                    self.assertIn("milestones closed: none", result.stdout)
                    self.assertEqual({m["title"]: m["state"] for m in state["milestones"]}["v1.2.0"], "open")
                    self.assertEqual(state["issues"][0]["milestone"], "v1.2.0")

    def test_roll_keeps_the_shipped_goal_open_when_no_next_goal_can_be_made(self) -> None:
        # Even an empty shipped milestone stays open: closing it would leave no release goal.
        for shell in SHELLS:
            with self.subTest(shell=shell):
                result, state = self.run_block(shell, ROLL, milestones=[(3, "v1.2.0", "open")], issues=[],
                                               fail=["create"])

                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertIn("WARNING: could not create the milestone v1.3.0", result.stdout)
                self.assertIn("WARNING: v1.2.0 left open", result.stdout)
                self.assertEqual(state["milestones"], [{"number": 3, "title": "v1.2.0", "state": "open"}])

    def test_roll_reports_a_milestone_it_could_not_close(self) -> None:
        result, state = self.run_block(SHELLS[0], ROLL, milestones=[(3, "v1.2.0", "open"), (2, "v2.0.0", "open")],
                                       issues=[], fail=["patch"])

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("WARNING: v1.2.0 could not be closed", result.stdout)
        self.assertIn("milestones closed: none", result.stdout)

    def test_roll_never_touches_a_milestone_that_only_starts_with_a_version(self) -> None:
        for shell in SHELLS:
            with self.subTest(shell=shell):
                result, state = self.run_block(
                    shell, ROLL, milestones=[(6, "v1.2.0 planning", "open"), (3, "v1.2.0", "open"), (2, "v2.0.0", "open")],
                    issues=[(10, "v1.2.0 planning", [])],
                )

                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                by_title = {m["title"]: m["state"] for m in state["milestones"]}
                self.assertEqual(by_title, {"v1.2.0 planning": "open", "v1.2.0": "closed", "v2.0.0": "open"})
                self.assertEqual(state["issues"][0]["milestone"], "v1.2.0 planning")

    def test_roll_of_a_release_below_every_goal_changes_nothing(self) -> None:
        result, state = self.run_block(
            SHELLS[0], ROLL, version="v1.1.1", milestones=[(3, "v1.2.0", "open"), (2, "v2.0.0", "open")],
            issues=[(10, "v1.2.0", [])],
        )

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertTrue(all(m["state"] == "open" for m in state["milestones"]))
        self.assertEqual(state["issues"][0]["milestone"], "v1.2.0")
        self.assertEqual(self.writes(), [])

    # --- the guard ------------------------------------------------------------

    def test_both_blocks_pass_the_projects_deletion_guard(self) -> None:
        # An agent runs these blocks as Bash calls, which the PreToolUse guard reads first.
        guard = _SKILL.parents[2] / "scripts" / "no-delete-guard.py"
        for heading in (GATE, ROLL):
            with self.subTest(block=heading):
                payload = json.dumps({"tool_name": "Bash", "tool_input": {"command": _block(heading)},
                                      "cwd": str(_SKILL.parents[3])})
                result = subprocess.run([sys.executable, str(guard)], input=payload,
                                        capture_output=True, text=True, timeout=60)

                self.assertEqual(result.returncode, 0, result.stderr)


if __name__ == "__main__":
    unittest.main()
