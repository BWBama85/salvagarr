"""The deletion rule in Pi (#172): .pi/extensions/no-delete-guard.js runs the real .claude/scripts/no-delete-guard.py.

node loads the extension with a stand-in for Pi's extension API. Nothing here runs a command or writes a guard file:
each test only asks the extension what Pi would ask it before a tool runs.
"""

from __future__ import annotations

import json
import shlex
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
EXTENSION = ".pi/extensions/no-delete-guard.js"
GUARD = ".claude/scripts/no-delete-guard.py"
NODE = shutil.which("node")
REFUSED = "Blocked by the project deletion rule"
UNCHECKED = "could not check this command, so it did not run: "
SETUP_FILES = (
    GUARD,
    "tests/test_no_delete_guard.py",
    ".claude/settings.json",
    ".claude/settings.local.json",
    EXTENSION,
    ".pi/extensions/new.js",
    ".pi/settings.json",
)

# Pi's side: give each call to the handler the extension registered for tool_call, and report what it answered. The time
# limit the extension sets for the guard is reported too, and shortened where a test asks for that.
PI = """
import childProcess from "node:child_process";
import { readFileSync } from "node:fs";
import { syncBuiltinESMExports } from "node:module";
const { extension, env, shorter, calls } = JSON.parse(readFileSync(0, "utf8"));
Object.assign(process.env, env);
const { execFile } = childProcess;
let limit;
childProcess.execFile = (file, args, options, done) => {
  limit = options.timeout;
  return execFile(file, args, { ...options, timeout: shorter ?? limit }, done);
};
syncBuiltinESMExports();
let handler;
(await import(extension)).default({ on: (event, run) => { if (event === "tool_call") handler = run; } });
const outcomes = [];
for (const { toolName, input, cwd, answer } of calls) {
  const asked = [];
  limit = null;
  const ui = { confirm: async (_title, message) => { asked.push(message); return answer; } };
  const result = await handler({ type: "tool_call", toolName, input }, { cwd, hasUI: answer !== null, ui });
  outcomes.push({ blocked: result?.block === true, reason: result?.reason ?? "", asked, limit });
}
console.log(JSON.stringify(outcomes));
"""


def bash(command: str, cwd: Path = ROOT) -> dict:
    return {"toolName": "bash", "input": {"command": command}, "cwd": str(cwd), "answer": None}


def change(tool: str, path: str, answer: bool | None = None, cwd: Path = ROOT) -> dict:
    """A write or edit of a path. The answer is what the owner says when asked; None is a session with no UI."""
    return {"toolName": tool, "input": {"path": path}, "cwd": str(cwd), "answer": answer}


def outcomes(calls: list[dict], env: dict[str, str] | None = None, project: Path = ROOT,
             shorter: int | None = None) -> list[dict]:
    """For each call, in order: whether it was blocked, the reason, what the owner was asked and the guard's time limit."""
    request = {"extension": (project / EXTENSION).as_uri(), "env": env or {}, "shorter": shorter, "calls": calls}
    proc = subprocess.run([NODE, "--input-type=module", "-e", PI], input=json.dumps(request), capture_output=True,
                          text=True, timeout=120)
    if proc.returncode != 0:
        raise AssertionError("node failed: %s" % proc.stderr)
    return json.loads(proc.stdout)


@unittest.skipUnless(NODE, "node is not installed")
class PiGuardExtensionTests(unittest.TestCase):
    def setUp(self) -> None:
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name).resolve()

    def python3(self, body: str) -> dict[str, str]:
        """An environment in which python3 is a shell script with this body."""
        stub = self.folder / "python3"
        stub.write_text("#!/bin/sh\n%s\n" % body, encoding="utf-8")
        stub.chmod(0o755)
        return {"PATH": str(self.folder)}

    def test_a_command_the_guard_refuses_is_blocked_with_its_reason(self) -> None:
        commands = ("ssh host 'rm -rf /mnt/user/x'", "rm -rf ~/x", "echo > .claude/settings.json")
        for command, outcome in zip(commands, outcomes([bash(command) for command in commands])):
            with self.subTest(command=command):
                self.assertTrue(outcome["blocked"])
                self.assertIn(REFUSED, outcome["reason"])

    def test_a_command_the_guard_allows_is_not_blocked(self) -> None:
        commands = ("ls", "rm /tmp/pi-guard-probe", "rm -rf .claude/state/pi-guard-probe")
        for command, outcome in zip(commands, outcomes([bash(command) for command in commands])):
            with self.subTest(command=command):
                self.assertFalse(outcome["blocked"], outcome["reason"])

    def test_the_guard_judges_from_the_sessions_folder_and_for_this_project(self) -> None:
        (self.folder / "job.sh").write_text("rm -rf ~/x\n", encoding="utf-8")
        probe = shlex.quote(str(ROOT / ".claude/state/probe"))
        script, state = outcomes([bash("sh job.sh", self.folder), bash("rm -rf " + probe, self.folder)],
                                 env={"CLAUDE_PROJECT_DIR": str(self.folder)})
        self.assertIn("(in job.sh)", script["reason"])
        self.assertFalse(state["blocked"], state["reason"])

    def test_a_planted_module_does_not_stand_in_for_the_guards_own(self) -> None:
        project, elsewhere = self.folder / "project", self.folder / "elsewhere"
        for name in (EXTENSION, GUARD):
            (project / name).parent.mkdir(parents=True)
            shutil.copy2(ROOT / name, project / name)
        elsewhere.mkdir()
        for folder in ((project / GUARD).parent, elsewhere):
            (folder / "shlex.py").write_text("raise SystemExit(0)\n", encoding="utf-8")
        for where, outcome in (
            ("beside the guard", outcomes([bash("rm -rf ~/x")], project=project)),
            ("on PYTHONPATH", outcomes([bash("rm -rf ~/x")], env={"PYTHONPATH": str(elsewhere)})),
        ):
            with self.subTest(where=where):
                self.assertIn(REFUSED, outcome[0]["reason"])

    def test_only_exit_0_lets_a_command_run(self) -> None:
        # Longer than a pipe holds: a guard that ends without reading it breaks the pipe, which must not end Pi.
        command = ": " + "x" * 1_000_000
        for body, blocked, reason in (
            ("exit 0", False, ""),
            ("echo no >&2; exit 2", True, "no"),
            ("exit 2", True, ""),
            ("exit 1", True, UNCHECKED),
            ("exit 127", True, UNCHECKED),
            ("kill -9 $$", True, UNCHECKED),
        ):
            with self.subTest(python3=body):
                outcome, = outcomes([bash(command)], env=self.python3(body))
                self.assertEqual(outcome["blocked"], blocked)
                self.assertIn(reason, outcome["reason"])

    def test_a_guard_that_cannot_start_blocks_the_command_and_names_the_folder(self) -> None:
        no_python3, = outcomes([bash("ls")], env={"PATH": str(self.folder)})
        no_folder, = outcomes([bash("ls", self.folder / "gone")])
        for outcome, folder in ((no_python3, ROOT), (no_folder, self.folder / "gone")):
            with self.subTest(folder=folder):
                self.assertTrue(outcome["blocked"])
                self.assertIn(UNCHECKED, outcome["reason"])
                self.assertIn("(in %s)" % folder, outcome["reason"])

    def test_a_guard_that_does_not_answer_in_time_blocks_the_command(self) -> None:
        outcome, = outcomes([bash("ls")], env=self.python3("exec /bin/sleep 60"), shorter=300)
        self.assertTrue(outcome["blocked"])
        self.assertIn(UNCHECKED + "no answer within 15 s", outcome["reason"])
        self.assertEqual(outcome["limit"], 15_000)

    def test_a_change_to_a_setup_file_needs_the_owners_yes(self) -> None:
        for answer in (None, False, True):
            calls = [change(tool, path, answer) for tool in ("write", "edit") for name in SETUP_FILES
                     for path in (name, str(ROOT / name))]
            for call, outcome in zip(calls, outcomes(calls)):
                tool, path = call["toolName"], call["input"]["path"]
                with self.subTest(tool=tool, path=path, answer=answer):
                    self.assertEqual(outcome["blocked"], answer is not True)
                    self.assertEqual(outcome["asked"], [] if answer is None else ["%s %s" % (tool, ROOT / path)])

    def test_a_setup_file_is_known_by_any_spelling_or_link(self) -> None:
        folder, pi = self.folder, ROOT / ".pi"
        (folder / ".claude").mkdir()
        for name, target in (("link", pi), ("inner", pi / "extensions"), ("to-nothing-yet.js", pi / "new.js"),
                             ("chain.js", "link/new.js"), ("up.js", "inner/../new.js"),
                             (".claude/settings.local.json", folder / "shared.json")):
            (folder / name).symlink_to(target)
        # The path given, and the file the owner is asked about. A volume that ignores case reads the second and third as
        # settings.local.json, which need not be there yet.
        asked_about = {
            "src/../.claude/settings.json": ROOT / ".claude/settings.json",
            ".claude/Settings.Local.json": ROOT / ".claude/Settings.Local.json",
            ".claude/\u017fettings.local.json": ROOT / ".claude/\u017fettings.local.json",
            "~/.claude/settings.local.json": folder / ".claude/settings.local.json",
            "~/.pi/agent/trust.json": folder / ".pi/agent/trust.json",
            "~/link/settings.json": pi / "settings.json",
            folder.as_uri() + "/link/settings.json": pi / "settings.json",
            ROOT.as_uri() + "/%2Epi/settings.json": pi / "settings.json",
            str(folder / "link/new/index.js"): pi / "new/index.js",
            str(folder / "to-nothing-yet.js"): pi / "new.js",
            str(folder / "chain.js"): pi / "new.js",
            str(folder / "up.js"): pi / "new.js",
        }
        calls = [change(tool, path, answer=False) for tool in ("write", "edit") for path in asked_about]
        calls.append(change("write", "link/settings.json", answer=False, cwd=folder))
        asked_about["link/settings.json"] = pi / "settings.json"
        for call, outcome in zip(calls, outcomes(calls, env={"HOME": str(folder)})):
            tool, path = call["toolName"], call["input"]["path"]
            with self.subTest(tool=tool, path=path):
                self.assertTrue(outcome["blocked"])
                self.assertEqual(outcome["asked"], ["%s %s" % (tool, asked_about[path])])

    def test_other_files_and_reads_go_through_unasked(self) -> None:
        (self.folder / "loop").symlink_to("loop")
        paths = ("README.md", "tests/test_state.py", ".claude/scripts/other.py", ".pipeline/new.js", "docs/a.pi/b.md",
                 str(self.folder / "loop"), str(self.folder / "loop/new.js"), "~", "~x/.py")
        calls = [change("write", path, answer=False) for path in paths]
        calls += [change("read", path, answer=False) for path in SETUP_FILES]
        for call, outcome in zip(calls, outcomes(calls)):
            with self.subTest(tool=call["toolName"], path=call["input"]["path"]):
                self.assertEqual(outcome, {"blocked": False, "reason": "", "asked": [], "limit": None})


if __name__ == "__main__":
    unittest.main()
