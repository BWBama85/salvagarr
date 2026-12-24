---
name: release
description: Cut a versioned release of Salvagarr. Bumps the version, updates CHANGELOG.md, commits + tags vX.Y.Z on main, pushes, creates the GitHub Release, and surfaces the GHCR publish run.
argument-hint: '[patch|minor|major] [--auto-changelog] | --version vX.Y.Z | --dry-run [patch|minor|major]'
allowed-tools: Bash, Read, Write, Edit
user-invocable: true
---

# /release

Cut a versioned release of Salvagarr end-to-end and surface the resulting GHCR publish run.

> **Bespoke, not ported.** getrich's `release` skill drives `git-cliff` + `cliff.toml` + `scripts/release.mjs` + a deploy workflow — none of which exist here. This is a from-scratch rewrite: **stdlib-only, `gh`/`git` directly**, no changelog engine, no deploy step. Only the portable ideas were kept (preflight, release-goal gate, authored notes discipline, milestone roll, fix-forward safety).

> **How it runs.** The baseline's `/release` is a personal skill, so it takes precedence over this project skill of the same name; it follows this file because the `Release:` line of the baseline block in `AGENTS.md` names it. `$ARGUMENTS` below is what `/release` was given. The `chore(release)` commit is this project's one sanctioned direct commit to `main` (`CLAUDE.md`), so it lands with the tag below rather than through a pull request.

**$ARGUMENTS** — bump level (`patch` | `minor` | `major`), or `--version vX.Y.Z` (or a bare `vX.Y.Z`) for an explicit version, or `--dry-run [bump]` to preview without committing/pushing. Default: `patch`. Add `--auto-changelog` to draft the `CHANGELOG.md` section mechanically from `git log` instead of authoring the highlights by hand (opt-in; see [CHANGELOG.md](#changelogmd--authored-by-default-or---auto-changelog)). The **first** release ignores the bump arg and is always **`v1.0.0`** (owner-locked decision).

## What a release is here

- The **git tag is the single source of truth.** The GHCR image, the GitHub Release body, and the `CHANGELOG.md` section all derive from the commit the tag points to.
- `.github/workflows/publish.yml` is triggered by `push: tags: v*` — it builds and pushes `ghcr.io/bwbama85/salvagarr:vX.Y.Z`. It also pushes `:latest` on any `main` push. **It does NOT create a GitHub Release** — this skill does that itself with `gh release create`.
- **Two publish runs fire per cut.** Pushing the release commit to `main` triggers a `:latest` build, and pushing the tag triggers the versioned build. Step 8 surfaces the **tag** run specifically — never a blind `gh run list --limit 1`, which may show the `main`/`:latest` run instead.
- The version lives in **two** files that bump together: `pyproject.toml` (`version = "..."`) and `src/salvagarr/__init__.py` (`__version__ = "..."`). Every client's `User-Agent` derives from `__version__` via the `USER_AGENT` constant (`__init__.py`), so there is no third string to bump. Bump both or ship a mismatch (guarded by `tests/test_version.py`).

## Parse the invocation

Resolve `$ARGUMENTS` up front so the version compute and the goal gate below can consume the results (the gate runs on a dry run too). macOS bash 3.2-safe; the `setopt` guard makes the `$ARGUMENTS` word-split under zsh too (a no-op under bash, which splits natively):

```bash
setopt sh_word_split 2>/dev/null || true    # zsh: split $ARGUMENTS on spaces like bash
LEVEL="patch"; EXPLICIT_VERSION=""; DRY_RUN=0; AUTO_CHANGELOG=0; _next_ver=""
for arg in $ARGUMENTS; do
  if [ -n "$_next_ver" ]; then   # the --version value: never another flag
    printf '%s' "$arg" | grep -Eq '^v[0-9]+\.[0-9]+\.[0-9]+$' || { echo "ERROR: --version needs vX.Y.Z (got '$arg')"; exit 1; }
    EXPLICIT_VERSION="$arg"; _next_ver=""; continue
  fi
  case "$arg" in
    patch|minor|major) LEVEL="$arg" ;;
    --dry-run)         DRY_RUN=1 ;;
    --auto-changelog)  AUTO_CHANGELOG=1 ;;
    --version)         _next_ver=1 ;;         # value is the next token
    --version=*)       EXPLICIT_VERSION="${arg#--version=}" ;;
    v[0-9]*)           EXPLICIT_VERSION="$arg" ;;   # a bare version
    *)                 echo "ERROR: unrecognized argument '$arg'"; exit 1 ;;
  esac
done
# Never fall back to the default patch bump for an argument that was not understood.
[ -n "$_next_ver" ] && { echo "ERROR: --version needs a value"; exit 1; }
# Reject a malformed explicit version before it can ever become a tag: publish.yml
# only builds the versioned image for tags matching v*, so `1.2.0` or `v1.2` would
# create a Release with no versioned GHCR image.
if [ -n "$EXPLICIT_VERSION" ] && ! printf '%s' "$EXPLICIT_VERSION" | grep -Eq '^v[0-9]+\.[0-9]+\.[0-9]+$'; then
  echo "ERROR: the version must be vX.Y.Z (got '$EXPLICIT_VERSION')"; exit 1
fi
echo "level=$LEVEL explicit=${EXPLICIT_VERSION:-none} dry_run=$DRY_RUN auto_changelog=$AUTO_CHANGELOG"
```

## Preflight — abort with zero side effects on any failure

Run these before touching anything. Export the Homebrew prefix first if `gh` is not on PATH (non-interactive shells).

```bash
if ! command -v gh >/dev/null 2>&1; then export PATH="/opt/homebrew/bin:$PATH"; fi

# 1. On main.
[ "$(git rev-parse --abbrev-ref HEAD)" = "main" ] || { echo "ERROR: not on main"; exit 1; }
# 2. Clean tree.
[ -z "$(git status --porcelain)" ] || { echo "ERROR: working tree not clean"; exit 1; }
# 3. main in sync with origin/main.
git fetch origin main --tags --quiet
[ "$(git rev-list --left-right --count HEAD...origin/main)" = "0	0" ] || { echo "ERROR: main diverges from origin/main"; exit 1; }
# 4. Latest CI run on HEAD is completed + success (not just local tests).
HEAD_SHA="$(git rev-parse HEAD)"
CI_CONCLUSION="$(gh run list --workflow=ci.yml --branch main --limit 20 \
  --json headSha,status,conclusion \
  --jq "[.[] | select(.headSha==\"$HEAD_SHA\")] | first | .conclusion // \"missing\"")"
[ "$CI_CONCLUSION" = "success" ] || { echo "ERROR: CI on HEAD is '$CI_CONCLUSION' (need success)"; exit 1; }
```

The tag-does-not-already-exist check lives in **Compute the version** below, because it needs `$VERSION` — but it still runs before anything mutating, so the zero-side-effects promise holds.

## Compute the version

Uses `LEVEL` / `EXPLICIT_VERSION` from **Parse the invocation**. `--version vX.Y.Z` overrides the bump level; otherwise bump the newest tag (or `v1.0.0` on the first cut). The tag-existence guard runs here, once `$VERSION` is known but still before any file is touched.

```bash
# Newest existing release tag (vMAJOR.MINOR.PATCH only).
LATEST="$(git tag --list 'v[0-9]*.[0-9]*.[0-9]*' --sort=-v:refname | awk '/^v[0-9]+\.[0-9]+\.[0-9]+$/ && !seen++')"
if [ -z "$LATEST" ] && [ -n "$EXPLICIT_VERSION" ] && [ "$EXPLICIT_VERSION" != "v1.0.0" ]; then
  echo "ERROR: the first cut is always v1.0.0 (got '$EXPLICIT_VERSION')"; exit 1
fi
if [ -n "$EXPLICIT_VERSION" ]; then
  VERSION="$EXPLICIT_VERSION"
else
  if [ -z "$LATEST" ]; then
    VERSION="v1.0.0"                       # owner-locked first cut
  else
    core="${LATEST#v}"
    IFS=. read -r MA MI PA <<EOF
$core
EOF
    case "$LEVEL" in
      major) MA=$((MA + 1)); MI=0; PA=0 ;;
      minor) MI=$((MI + 1)); PA=0 ;;
      *)     PA=$((PA + 1)) ;;
    esac
    VERSION="v${MA}.${MI}.${PA}"
  fi
fi
NUMERIC="${VERSION#v}"
echo "target: $VERSION"

# Tag must not already exist — locally or on origin.
git rev-parse -q --verify "refs/tags/$VERSION" >/dev/null && { echo "ERROR: tag $VERSION already exists locally"; exit 1; }
git ls-remote --exit-code --tags origin "$VERSION" >/dev/null 2>&1 && { echo "ERROR: tag $VERSION already exists on origin"; exit 1; }
```

## Release-goal gate — before bumping anything

Release goals are open milestones named exactly for a version (`v1.2.0`), plus the **`release-blocker`** label (see `CLAUDE.md` → "Release goals"). The current goal is the open milestone with the lowest version above the last release tag, the same rule `/next` uses. The gate checks that goal, and also every goal above the last release up to `$VERSION`, since the roll below closes those as shipped. It makes no write, so an abort has zero side effects:

```bash
OPEN_MS="$(gh api --paginate 'repos/:owner/:repo/milestones?state=open&per_page=100' --jq '.[] | select(.title | test("^v[0-9]+[.][0-9]+[.][0-9]+$")) | "\(.number) \(.title)"')" || { echo "ERROR: could not read the milestones — cut is blocked"; exit 1; }
GOALS="$(printf '%s\n' "$OPEN_MS" | awk -v last="${LATEST#v}" -v ver="${VERSION#v}" 'function gt(x, y, a, b, i) { split(x, a, "."); split(y, b, "."); for (i = 1; i <= 3; i++) if (a[i] + 0 != b[i] + 0) return a[i] + 0 > b[i] + 0; return 0 } NF == 2 && $2 ~ /^v[0-9]+[.][0-9]+[.][0-9]+$/ { v = substr($2, 2); if (!gt(v, last)) next; if (!gt(v, ver)) print $2; if (best == "" || gt(best, v)) best = v } END { if (best != "") print "v" best }' | awk '!seen[$0]++')"
if [ -z "$GOALS" ]; then
  echo "release goals: none (no open version milestone above ${LATEST:-the first release})"
else
  for goal in $(printf '%s\n' "$GOALS"); do
    BLOCKERS="$(gh issue list --milestone "$goal" --label release-blocker --state open --limit 200 --json number,title --jq '.[] | "#\(.number) \(.title)"')" || { echo "ERROR: could not read the release-blocker issues of $goal — cut is blocked"; exit 1; }
    if [ -n "$BLOCKERS" ]; then
      echo "ERROR: open release-blocker issues in $goal — cut is blocked:"; echo "$BLOCKERS"; exit 1
    fi
  done
  echo "release goals checked: $(printf '%s\n' "$GOALS" | xargs) — no open release-blocker"
fi
```

The gate **hard-fails** (`exit 1`) when any blocker is open, and when it cannot read the milestones or the blockers. A `gh` call that fails or prints nothing could otherwise be walked past unnoticed, defeating the zero-side-effect abort. Those issues are declared must-land-before-release: finish them, drop the `release-blocker` label, or move them out of the goal's milestone before cutting. There is no override flag, because a release is deliberate and interactive. The sole exception is the owner explicitly saying "release anyway" **in-session**, in which case skip this gate and continue. A `--dry-run` runs this gate too, so a blocked release shows as blocked before anything is written.

Once the gate has passed, and not on a dry run, make sure the `release-blocker` label exists for the issues that will be filed against the next goal (idempotent: an existing label makes this a no-op). The gate itself needs no label: a label nobody has created lists no issues.

```bash
[ "$DRY_RUN" = 1 ] || gh label create release-blocker --color B60205 --description "Must land before the current release goal's milestone can be cut" 2>/dev/null || true
```

## CHANGELOG.md — authored by default, or `--auto-changelog`

Prepend a new section to `CHANGELOG.md` (create the file on the first cut). Format:

```
## [X.Y.Z] - YYYY-MM-DD

### Highlights

<authored narrative — what this release does and why it matters>

### Changes

- <commit subject> (<short-sha>)
- ...
```

**Gather the window first — don't write from memory.** For the first cut there is no previous tag, so summarize the project to date from merged PRs; afterwards the range is `<previous tag>..HEAD`:

```bash
PREV="$(git tag --list 'v[0-9]*.[0-9]*.[0-9]*' --sort=-v:refname | awk '/^v[0-9]+\.[0-9]+\.[0-9]+$/ && !seen++')"
RANGE="${PREV:+$PREV..}HEAD"
git log $RANGE --no-merges --pretty='- %s (%h)'    # the raw commit list
gh pr list --state merged --base main --limit 60 --json number,title \
  --jq '.[] | "#\(.number) \(.title)"'             # PR titles carry more intent
TODAY="$(date -u +%Y-%m-%d)"
```

The authored path is the **default** — the human narrative is the value this skill adds over a bare commit dump.

**Author `### Highlights`:** open with one sentence naming the theme of the cut, group by subsystem (qBittorrent cleanup, Plex duplicates, `*arr` layer, infra/docs), lead with operator impact, cite PR/issue numbers inline. Scale length to the release — v1.0.0 earns a few themed paragraphs; a patch earns two sentences. Put the `git log $RANGE` output under `### Changes`.

### Opt-in: `--auto-changelog`

When `AUTO_CHANGELOG=1` (the operator passed `--auto-changelog`, handy for a routine patch cut), draft the whole section mechanically instead — a stdlib-only helper (no `git-cliff`, no new deps) groups `git log $RANGE` by conventional-commit type and drafts a first-pass `### Highlights` from the `feat`/breaking commits. Output is deterministic (fixed category order, `git log` order within a group, every commit preserved once — unrecognized types and non-conventional subjects land under `Other`):

```bash
python3 scripts/generate_changelog.py --version "$VERSION" --range "$RANGE" --date "$TODAY" \
  > /tmp/changelog-section-$NUMERIC.md
cat /tmp/changelog-section-$NUMERIC.md   # review before inserting
```

Treat the output as a **draft**: the `### Highlights` block carries a `<!-- First-pass draft … -->` reminder — tighten it into a real narrative (and delete the reminder) before committing. The helper emits the exact `## [X.Y.Z]` / `### Highlights` / `### Changes` headings the [release-note extraction](#create-the-github-release) below depends on; leave those intact.

Insert the section (authored or drafted) with the Write/Edit tools **directly below the `<!-- release sections are inserted below this line, newest first -->` marker** in `CHANGELOG.md` (i.e. under the `# Changelog` preamble, above any prior version section) so newest stays first and the header preamble is preserved.

If there is an `## [Unreleased]` section, its notes ship with this version: move them into the new section, below `### Highlights`, and remove the `## [Unreleased]` heading. The [release-note extraction](#create-the-github-release) reads the version's own section alone, so notes left under the old heading would be missing from the GitHub Release.

On a `--dry-run`, write the section but do not commit — inspect `git diff`, then discard or re-run for real.

## Bump the version

Update **both** sites to `$NUMERIC` (the `USER_AGENT` and all three clients follow automatically):

- `pyproject.toml` → `version = "X.Y.Z"`
- `src/salvagarr/__init__.py` → `__version__ = "X.Y.Z"`

Then prove the tree is consistent before committing:

```bash
python3 -m compileall -q src && python3 -m unittest tests.test_version -v
```

`tests/test_version.py` asserts `pyproject == __init__` and that every client's `User-Agent` is `salvagarr/{__version__}` — a mismatch fails here, before the tag exists.

## Commit, tag, push

The release commit is the **one sanctioned exception** to `CLAUDE.md`'s never-commit-`main` rule. No destructive git, ever (`CLAUDE.md`).

```bash
# A --dry-run must stop here — the blocks above only wrote the CHANGELOG + version
# bumps; nothing is committed, tagged, pushed, or released on a preview.
[ "$DRY_RUN" = 1 ] && { echo "dry-run: stopping before commit/tag/push — inspect 'git diff', then 'git checkout -- .'"; exit 0; }

git add pyproject.toml src/salvagarr/__init__.py CHANGELOG.md
git commit -m "chore(release): $VERSION" -m "Co-Authored-By: Claude Opus 4.8 (1M context) <noreply@anthropic.com>"
git tag -a "$VERSION" -m "$VERSION"
# One atomic transaction so main and the tag advance together: a non-atomic pair
# could leave main bumped + :latest published while the versioned tag/image never
# lands. main push → :latest build; tag push → versioned image.
git push --atomic origin main "$VERSION"
```

The second `-m` supplies the `Co-Authored-By` trailer `CLAUDE.md` requires on every commit.

Never `--force`, never `--no-verify`. The three consequential writes — the annotated `git tag`, this push, and `gh release create` — are meant to be the human-in-the-loop checkpoint; a release is the point to keep a person watching. The read-only preflight/inspection commands (`gh run list/view/watch`, `gh release list/view`, `git ls-remote`, `gh label list`, plus the idempotent `gh label create release-blocker` bootstrap) are allow-listed in `.claude/settings.json`; the three writes are deliberately kept off it.

> **✅ The checkpoint is enforced by tracked `permissions.ask` rules (#51).** `.claude/settings.json` carries `permissions.ask` rules for `git push`, `gh release create`, and every annotated-`git tag` spelling that creates the same tag (`-a`/`--annotate`, `-m`/`--message` — both imply `-a` — `-am`, and the signed `-s`/`--sign` forms), so a reworded tag command cannot dodge the prompt while the read-only `git tag --list`/`-l`/`--sort` queries stay unprompted. Claude Code evaluates permissions **deny → ask → allow**, and `ask`/`deny` rules apply in **every** mode (including `bypassPermissions`) and override any `allow` regardless of scope — so each write prompts no matter which scope granted it. This closes the two silent traps that made absence-from-the-allow-list an unreliable checkpoint:
> - **This skill's `allowed-tools: Bash`** grants *bare* `Bash`, which on its own would otherwise pre-approve every command it runs — including `git push` / `git tag` / `gh release create`.
> - **A broad local `settings.local.json` grant** (e.g. `Bash(gh release *)` or `Bash(git push:*)`) would otherwise re-permit the writes on that one machine.
>
> The `ask` rules override both **when they are loaded**. `tests/test_release_permissions.py` guards them: it fails if a rule is dropped or a release write is reworded out from under its rule. `Bash(git push:*)` is repository-wide, so pushes from other flows (such as `/implement` pushing its branch) also prompt once; that breadth is deliberate — a narrower release-only pattern could be dodged by rewording the push.
>
> **⚠️ Residual gap — launch from the repository root.** Claude Code loads `settings.json` keys only from the **cwd's** `.claude/` folder, with *no* parent-directory fallback ([permissions docs](https://code.claude.com/docs/en/permissions#settings-discovery)), whereas skills *are* discovered up the tree. So launching `claude` from a **subdirectory** would still find this skill (and its bare `allowed-tools: Bash`) but would **not** load these project-root `ask` rules — re-opening the bypass. Project-scoped `ask` rules therefore fully cover only the normal root-launch case. Closing the subdir case needs one of: tightening this skill's `allowed-tools` off bare `Bash` (**#102** — not merely optional given this gap), or replicating the three `ask` rules in user-level `~/.claude/settings.json` / managed settings (which *do* load regardless of cwd). Until then: **run `/release` from the repo root.**

## Create the GitHub Release

`publish.yml` does not create a Release — do it here, with the just-written CHANGELOG section as the body (one source of truth). Extract this version's section with awk:

```bash
awk -v ver="[$NUMERIC]" '
  $0 ~ "^## " && index($0, ver) {grab=1; print; next}
  grab && /^## \[/ {exit}
  grab {print}
' CHANGELOG.md > /tmp/release-notes-$NUMERIC.md

gh release create "$VERSION" --title "$VERSION" --notes-file "/tmp/release-notes-$NUMERIC.md"
```

## Surface the publish run (the tag build, not `:latest`)

Isolate the **tag-triggered** run so the owner watches the versioned image build, not the `main`/`:latest` run that fired from the release commit:

```bash
sleep 5   # let the run register
RUN_ID="$(gh run list --workflow=publish.yml --branch "$VERSION" --limit 1 --json databaseId --jq '.[0].databaseId // empty')"
if [ -n "$RUN_ID" ]; then  # // empty yields "" (not the string "null") when the run hasn't registered yet → fallback path
  gh run watch "$RUN_ID" || gh run view "$RUN_ID" --json url --jq .url
else
  gh run list --workflow=publish.yml --limit 3 --json url,displayTitle,headBranch  # fallback: print recent runs
fi
```

## Roll the release milestone — best-effort, after the tag is pushed

The tag is the source of truth; a milestone hiccup must never fail a release that already shipped. Every open milestone named exactly for a version at or below `$VERSION` has shipped, so it is closed. Its open issues move first, to the next goal: the open milestone with the lowest version above `$VERSION`, or, where there is none, a new one for the next minor version. A milestone whose issues cannot all be moved stays open and is named in a `WARNING`, so nothing is stranded in a closed milestone; move them by hand and close it.

```bash
if OPEN_MS="$(gh api --paginate 'repos/:owner/:repo/milestones?state=open&per_page=100' --jq '.[] | select(.title | test("^v[0-9]+[.][0-9]+[.][0-9]+$")) | "\(.number) \(.title)"')"; then
  SHIPPED="$(printf '%s\n' "$OPEN_MS" | awk -v ver="${VERSION#v}" 'function gt(x, y, a, b, i) { split(x, a, "."); split(y, b, "."); for (i = 1; i <= 3; i++) if (a[i] + 0 != b[i] + 0) return a[i] + 0 > b[i] + 0; return 0 } NF == 2 && $2 ~ /^v[0-9]+[.][0-9]+[.][0-9]+$/ { if (!gt(substr($2, 2), ver)) print $1 ":" $2 }')"
  NEXT_GOAL="$(printf '%s\n' "$OPEN_MS" | awk -v last="${VERSION#v}" 'function gt(x, y, a, b, i) { split(x, a, "."); split(y, b, "."); for (i = 1; i <= 3; i++) if (a[i] + 0 != b[i] + 0) return a[i] + 0 > b[i] + 0; return 0 } NF == 2 && $2 ~ /^v[0-9]+[.][0-9]+[.][0-9]+$/ { v = substr($2, 2); if (gt(v, last) && (best == "" || gt(best, v))) best = v } END { if (best != "") print "v" best }')"
  if [ -n "$SHIPPED" ] && [ -z "$NEXT_GOAL" ]; then
    NEXT_GOAL="$(printf '%s\n' "${VERSION#v}" | awk -F. '{print "v" $1 "." ($2 + 1) ".0"}')"
    gh api repos/:owner/:repo/milestones -f title="$NEXT_GOAL" -f state=open >/dev/null || { echo "WARNING: could not create the milestone $NEXT_GOAL"; NEXT_GOAL=""; }
  fi
  CLOSED=""
  for pair in $(printf '%s\n' "$SHIPPED"); do
    title="${pair#*:}"
    left="it still had open issues after 20 rounds of 100"
    for round in $(seq 1 21); do
      if [ -z "$NEXT_GOAL" ]; then left="there is no next goal to take its open issues or the work after it"; break; fi
      NUMS="$(gh issue list --milestone "$title" --state open --limit 100 --json number --jq '.[].number')" || { left="its open issues could not be listed"; break; }
      if [ -z "$NUMS" ]; then left=""; break; fi
      [ "$round" -le 20 ] || break
      moved=1
      for n in $(printf '%s\n' "$NUMS"); do
        gh issue edit "$n" --milestone "$NEXT_GOAL" >/dev/null || { moved=0; left="#$n could not be moved to $NEXT_GOAL"; }
      done
      [ "$moved" = 1 ] || break
    done
    if [ -n "$left" ]; then echo "WARNING: $title left open: $left"; continue; fi
    if gh api --method PATCH "repos/:owner/:repo/milestones/${pair%%:*}" -f state=closed >/dev/null; then CLOSED="$CLOSED $title"; else echo "WARNING: $title could not be closed"; fi
  done
  echo "milestones closed:${CLOSED:- none} — next goal: ${NEXT_GOAL:-none}"
else
  echo "WARNING: could not read the milestones; none were closed"
fi
```

Skip this entirely on a `--dry-run`.

## When to use which bump

- `patch` (default) — bug fixes, doc tweaks, internal refactors. No operator-visible behavior change.
- `minor` — new subcommand, new env var, new report surface. Backward compatible.
- `major` — a breaking change: a removed/renamed env var, changed report schema, or anything that forces the operator to reconfigure.

## Dry runs

```
/release --dry-run minor
```

Runs preflight, computes the version, runs the goal gate (a blocked release stops here too), writes the CHANGELOG section and the version bumps, then **stops** — nothing is committed, tagged, pushed, or released. Inspect `git diff`, then `git checkout -- .` to discard, or re-run without `--dry-run` to ship.

## Failure surface

- **"not on main" / "working tree not clean" / "main diverges"** — fix the git state; never `--no-verify` past it.
- **"CI on HEAD is not success"** — do not release a red (or un-tested) commit. Fix the run and re-merge first. `"missing"` means HEAD predates a CI run — push a trivial commit or wait for CI, don't skip the check.
- **"tag already exists"** — that version already shipped; pick the next bump.
- **Release-goal gate prints blockers** — finish them, drop the `release-blocker` label, or move them out of the goal's milestone before cutting (or get explicit owner "release anyway").
- **Publish workflow fails mid-build** — do **not** delete the tag (that rewrites history and orphans the GitHub Release). Investigate the run, fix forward, cut the next patch.
- **`gh run watch` unavailable** — fall back to the printed run URL.
