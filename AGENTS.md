# AGENTS.md

`CLAUDE.md` holds this project's conventions, commands and workflow: read it before you start, unless it is already in your context.

## Deletion rule — enforced, no exceptions

- **Never delete anything on the Unraid server from a shell.** In any command that reaches the server (`ssh`, `scp`, `sftp`, `rsync host:`) there is no `rm`, `rmdir`, `unlink`, `shred`, `truncate`, `find -delete`, `rsync --delete`, `docker rmi`/`prune`, Python `os.remove`/`shutil.rmtree`, `mv`/`cp` without `-n`, or `>` redirect onto a file. Whatever must go is removed through the API of the software that owns it: Sonarr/Radarr for media files, qBittorrent for torrents and their data, Plex for library items and downloaded subtitles.
- **Locally, `rm`/`rmdir`/`unlink`/`shred` and `find -delete` may only name:** a literal absolute path inside `/tmp`, `/private/tmp`, `/var/folders` or `$TMPDIR`; a variable assigned from `mktemp` into one of those in the same command (and never reassigned); or a literal path inside this project's gitignored `.claude/state/` (relative paths only when the command doesn't `cd`). No other variables, `~`, relative paths, or `xargs`.
- **Plan server work so nothing is left to clean up:** stream results back over SSH into local `/tmp`, and bring replacement media in through the owning app's import instead of swapping files by hand.
- **Enforced by** the `PreToolUse` hook `.claude/scripts/no-delete-guard.py` (exit 2 refuses the call before permission rules run), guarded by `tests/test_no_delete_guard.py`. `permissions.ask` rules make Claude Code prompt before any edit to the guard, its test or `.claude/settings.json`. In Pi, the project extension `.pi/extensions/no-delete-guard.js`, guarded by `tests/test_pi_guard_extension.py`, runs the same guard on every `bash` call. It also asks the owner before a `write` or `edit` of the guard, its test, `.claude/settings.json`, `.claude/settings.local.json` or anything in a `.pi/` folder, and refuses where the session has no dialog to ask in. A command that reaches a remote host is refused if a deletion token appears *anywhere* in it or in a script it executes, so keep local temp cleanup in a separate command. Scripts run from `~/.claude/scripts/`, the baseline tool's `~/.claude/baseline/bin/` or `.claude/scripts/` get only that remote check; any other script gets the full check. A URL scheme such as `ssh://` or `git+ssh://` is not a call of the client (#131): in a `case` pattern, a `${var#...}` strip or a string it is text. So the guard does not see a program that opens its own ssh connection from a URL (git or docker with `ssh://`, `DOCKER_HOST`), nor a configured git remote, a docker context or an ssh config alias; never use those to reach the server.
- **Limits:** it reads command text; it is not a sandbox. It cannot see commands assembled at runtime, or deletions by a local Python script that never touches the network. In Claude Code the command runs anyway if the hook times out or can't start (for example, no `python3`), the hook loads only for sessions started at the repo root, and `bypassPermissions` mode skips the edit prompts. In remote mode it scans heredoc data too, so a heredoc commit message that names a remote client can be refused; pass long messages with `git commit -F` and a message file. Five review rounds on #124 fixed 41 bypasses and findings kept arriving, so enforcement that does not depend on command text (the OS sandbox locally, a restricted key on the server) is tracked in #185 and #186.
- **Limits in Pi:** the extension loads only in a session started at the repo root, once the owner has trusted that folder in Pi (the prompt at the start, or `/trust` for later sessions). Pi saves trust for a folder and what is below it: trust given at the main checkout covers `.claude/worktrees/`, trust given in one worktree does not cover the next. Where trust was declined, or was never given and the session cannot ask for it (print, JSON and RPC modes), the extension does not load and nothing is checked. It fails closed where the Claude Code hook fails open: if the guard times out, can't start or fails, the command does not run. Pi has no sandbox, so nothing stands behind the guard. The extension checks Pi's own `bash`, `write` and `edit`, also when a codemode script calls them, but no tool of an MCP server or another extension. Pi checks every call of a message before it runs the first one, so a script that the same message changes is checked as it was before: change it in one message and run it in the next. A shell write to `.pi/` is let through (#227): never edit that folder from a shell.

## Server disruptions — announce first

Before anything that interrupts the Unraid server or containers other than the one you own (reboot, array stop/start, `rc.docker` stop/restart, stopping another app's container), announce it, and announce again when it's over:

```bash
ssh -i ~/.ssh/claude_unraid_cache_cleaner_ed25519 -o IdentitiesOnly=yes root@192.168.1.218 \
  'bash /boot/config/scripts/announce-disruption.sh start "unraid-cache-cleaner" "reboot" 10'
# … the disruptive step …
ssh … 'bash /boot/config/scripts/announce-disruption.sh done "unraid-cache-cleaner" "reboot"'
```

It posts to the operator's Discord and raises an Unraid notification. Exit 1 means neither was delivered: stop and tell the user rather than proceeding unannounced. Source and tests: `scripts/announce-disruption.sh`, `tests/test_announce_disruption.py`; the server copy at `/boot/config/scripts/` is installed from it. The webhook lives only in `/mnt/user/appdata/server-announce/discord-webhook` (root, 600): never print it, and never put it on the flash drive (Unraid Connect backs the flash up).

<!-- baseline:start -->
## Baseline

- Check: `python3 -m compileall -q src tests && python3 -m unittest discover -s tests`
- Versions: latest stable
- Merge: auto
- PR review: codex
- Release: see `.claude/skills/release/SKILL.md`
- Issues: planned
- Setup: 3

### Lessons

<!-- One line per lesson, twenty at most, changed one line at a time and never merged; at twenty the least specific goes. A new line says when it applies and ends with where it came from, in brackets. "Review:" lines are for the reviewers. -->
- Match a command name by its basename, with or without a leading directory, and on text with quotes, backslashes, empty and ANSI-C quotes removed as well as the raw text; test the full-path and each quoted spelling.
- Resolve every executed script the way the shell will (expand variables, honour earlier `cd`, ignore the file suffix, let the interpreter decide its type) and refuse when it cannot be resolved; test relative-after-cd and suffix-less cases.
- Treat every wrapper (sudo, env, xargs, timeout, find -exec, a shell or interpreter with -c) as hiding the real command: unwrap it fully, including option values, or refuse; test each wrapper with an option that takes a value.
- Never test a flag by equality: match single-letter clusters by their letters (-lc, -Bc) and long options by prefix; add a combined-form case for every flag the code branches on.
- Cover every redirect spelling when detecting writes or inputs: attached to the word, with a descriptor number, with `&`, appending, force-clobber, and before the command word; one test per spelling.
- Check an operand as the shell will expand it: reject `..` anywhere, brace expansion and anything after a glob character, and follow symlinks before matching; one test per expansion form.
- Prove a value safe from the statements that run before it: every binding form (assignment, printf -v, read, mapfile, for, eval) rebinds, and a conditional or grouped assignment is unproven; add a case per binding form.
- Protect a file against every write path (redirects, cp/mv/tee, in-place editors, chmod, git restores, Python file, descriptor and truncation APIs), matched after normalising and resolving the path; add a case per write path.
- Evaluate an expression to its runtime value (concatenated literals, escapes, aliased imports) before validating it, and refuse what will not evaluate.
- State in operator docs only what the code guarantees, checked against the code path including its failure, fallback and dry-run cases; a docs rewrite keeps every still-true section, field name and anchor.
- Make a forced stop (a watchdog's exit, a lock release) run in a `finally` around every best-effort step before it, so a step that cannot start or write cannot skip it; test that step failing.
- Hand host values to code run in a container as its arguments, never through `docker exec` options, so no test double has to model Docker's option grammar.
- Read a file whose size you must bound through an unbuffered descriptor, in a loop that never asks for more than the remaining allowance, where only `b""` ends it and a `None` (would block) fails; test a file that grows after `fstat` and a read that would block.
- When a test puts a path into a shell command, quote it with `shlex.quote`: a checkout can be in a folder with a space in its name (#172).
- When a test module imports a helper from `tests/`, it puts that folder on `sys.path` itself: discovery does so, `python3 -m unittest tests.<module>` does not (#239).
- When code decides by whether something is at a path, it asks `planner.stat_or_none` or `planner.is_directory`, not `Path.exists()`, `is_dir()` or `is_symlink()`: since Python 3.14 those answer `False` to every error, as `os.path.exists()` and its kind always did, so a failing mount reads as "not there" (#239).
- When code decides by where a path leads, it follows the links with `Path.resolve(strict=True)`: without `strict`, a link that cannot be looked up, and since Python 3.13 also one that cannot be read, counts as a plain folder, so a path that leads out of a folder seems to stay in it (#242).
<!-- baseline:end -->
