# AGENTS.md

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
<!-- baseline:end -->
