/**
 * The deletion rule (AGENTS.md) in Pi. Every bash call goes through the guard that Claude Code runs as a hook, and the
 * owner is asked before a write or edit of the files that set the guard up. Pi loads this once the project is trusted.
 *
 * Fails closed: a command runs only when the guard answers with exit 0.
 */

import { execFile } from "node:child_process";
import { readlinkSync, realpathSync } from "node:fs";
import { homedir } from "node:os";
import { basename, dirname, isAbsolute, join, resolve } from "node:path";
import { fileURLToPath } from "node:url";

const PROJECT = resolve(dirname(realpathSync(fileURLToPath(import.meta.url))), "../..");
const GUARD = join(PROJECT, ".claude/scripts/no-delete-guard.py");
const GUARD_SECONDS = 15; // what the Claude Code hook allows it

// The files the guard keeps from a shell, and Pi's own folder: this extension and the settings that can turn it off.
const SETUP_FILE =
  /\/(?:\.claude\/(?:settings(?:\.local)?\.json|scripts\/no-delete-guard\.py)|tests\/test_no_delete_guard\.py|\.pi)(?:\/|$)/iu;

/** Why the guard keeps a command from running, or undefined when it may run. */
function refusal(command, cwd) {
  return new Promise((done) => {
    const env = { ...process.env, CLAUDE_PROJECT_DIR: PROJECT };
    const options = { cwd, env, timeout: GUARD_SECONDS * 1000, killSignal: "SIGKILL" };
    // -I: a module planted beside the guard or on PYTHONPATH cannot stand in for one the guard imports.
    const guard = execFile("python3", ["-I", GUARD], options, (error, _stdout, stderr) => {
      if (!error) return done(undefined);
      if (error.code === 2) return done(stderr.trim());
      const cause = error.killed ? `no answer within ${GUARD_SECONDS} s` : `${error.message} (in ${cwd})`;
      done(`The deletion guard could not check this command, so it did not run: ${cause}`);
    });
    guard.stdin?.on("error", () => {}); // a guard that ends without reading its input is judged by its exit code
    guard.stdin?.end(JSON.stringify({ tool_input: { command }, cwd }));
  });
}

/** The path with every link in it followed, a link to nothing included: writing to that one creates its target. */
function followed(path) {
  try {
    return realpathSync.native(path);
  } catch (error) {
    const parent = dirname(path);
    if (parent === path || error.code === "ELOOP") return path; // nothing can be written behind a loop of links
    const here = join(followed(parent), basename(path));
    let link;
    try {
      link = readlinkSync(here);
    } catch {
      return here;
    }
    return followed(isAbsolute(link) ? link : `${dirname(here)}/${link}`); // not join(): ".." after a link leaves its target
  }
}

/** The setup file that Pi's write or edit of a path changes, or undefined: by the path given, or where its links lead. */
function setupFile(path, cwd) {
  const plain = path.startsWith("file://") ? fileURLToPath(path) : path.replace(/^~(?=\/|$)/, () => homedir());
  const target = resolve(cwd, plain);
  return [target, followed(target)].find((file) => SETUP_FILE.test(file));
}

export default function (pi) {
  pi.on("tool_call", async ({ toolName, input }, ctx) => {
    if (toolName === "bash") {
      const reason = await refusal(input.command, ctx.cwd);
      return reason === undefined ? undefined : { block: true, reason };
    }
    if (toolName !== "write" && toolName !== "edit") return undefined;
    const file = setupFile(input.path, ctx.cwd);
    if (!file) return undefined;
    if (ctx.hasUI && (await ctx.ui.confirm("Change the deletion guard's setup?", `${toolName} ${file}`))) return undefined;
    const why = ctx.hasUI ? "the owner did not allow it" : "this session has no dialog to ask the owner in";
    return { block: true, reason: `${file} is part of the deletion guard's setup (AGENTS.md, 'Deletion rule'): ${why}.` };
  });
}
