# Changelog

All notable changes to Salvagarr, called `unraid-cache-cleaner` up to `v1.2.0`, are documented here. This project
follows [Semantic Versioning](https://semver.org/); the first tagged release
will be `v1.0.0`. Releases are cut with the `/release` skill
(`.claude/skills/release/`), which prepends each version's section below.

<!-- release sections are inserted below this line, newest first -->

## [2.0.0] - 2026-12-26

### Highlights

`unraid-cache-cleaner` is called **Salvagarr** now. A container that is already installed goes on running, but this release and every later one reach it only when you change its image, once:

- Go through "Before you update" below. Then stop the container and back up `/config`.
- Change the image to `ghcr.io/bwbama85/salvagarr:latest`, or to `ghcr.io/bwbama85/salvagarr:v2.0.0` to stay on that release. On Unraid, that is the **Repository** field under **Edit**. If the web UI runs in a second container, change that one too.
- Keep everything else, above all the folder or named volume at `/config`. Your settings and the container's name stay as they are.
- Do not add a container from the new template beside it: two cleaners must never share a `/config` folder.

The README has [the steps](https://github.com/BWBama85/salvagarr#move-an-installed-container). An update that is still offered under the old name is a build from right before the rename, not this release.

New in this release: the container shows whether cleanup still runs, the web UI opens on a dashboard, and finished torrents can be removed once they have met their tracker's seeding rule (off by default).

**Before you update, see whether one of these is yours:**

- **You open the duplicate report by its address, or a script reads that page.** It moved from `/` to `/duplicates`, because `/` is the dashboard now (#169, #170). `/index.html` redirects to the report, and `/api/report` is unchanged.
- **The web UI runs in a second container, or a schedule of your own runs `scan` instead of `service`.** The new health check calls a container unhealthy when the last cycle is older than three times that container's own `POLL_INTERVAL_SECONDS` (#167). Set the cleaner's value there, or the time between two scans. A second container also needs the cleaner's `ORPHAN_GRACE_SECONDS`, `MIN_FILE_AGE_SECONDS`, `EXTRACT_ENABLED` and `EXTRACT_PROTECT_SECONDS`. Where no cleaner runs any more, move `last-run.json` out of `/config`, or the container stays unhealthy.
- **A schedule runs `docker run`, something filters the log by `unraid_cache_cleaner`, or you have a copy of the diagnostic scripts.** Change the image there, the filter and the copy as well: "Renamed to Salvagarr" below has the details.
- **You made the certificate of one of your services yourself, and its `*_VERIFY_TLS` is not `false`.** The image's Python 3.15 checks more of it than 3.12 did, and can refuse it with `CERTIFICATE_VERIFY_FAILED` (#206). The README's [Common problems](https://github.com/BWBama85/salvagarr#common-problems) says how to make it again.
- **Your log repeats `File name too long`.** One torrent with such a name stopped every cycle. It no longer does (#239), and a live cleaner starts to delete at once. Set `DRY_RUN=true` before you update, and keep it for one grace period (six hours by default): until then the report only counts the files that still wait.
- **You run it from source.** It needs Python 3.11 or newer (#207), and after the pull it has to be installed again under its new name: the README has [the steps](https://github.com/BWBama85/salvagarr#move-an-installed-container). On Python 3.14 or newer, do that soon. There, `v1.2.0` could delete a seeding torrent's files when the lookup of its folder failed in a live cycle without a grace period (#239, #240). The image of `v1.2.0` runs 3.12 and is not affected.

**The container shows whether cleanup still runs** (#119). Until now, one whose cycles had failed for days looked like a healthy one.

- Docker runs the new check about once a minute. It fails when the last completed cycle is more than three `POLL_INTERVAL_SECONDS` old or when seeding retention had to stop in it, and in a few rarer cases that the README names. After three failures in a row, `docker ps` and Unraid's Docker page show the container as unhealthy. Right after a start, failures do not count yet, for ten minutes at most.
- `docker exec <container> salvagarr healthcheck` gives the reason in one line. The README's [Health check](https://github.com/BWBama85/salvagarr#health-check) says what it means and how to switch the check off.
- It judges whether cycles finish, not what they did. Files that could not be deleted and archives that could not be extracted leave it healthy: `last-run.json` names them. So does a cleaner that has never completed a cycle: read the log once after installing.
- A cycle that takes longer than two intervals (ten minutes by default), such as a large extraction, can show as unhealthy until it has finished. A tool that restarts unhealthy containers would cut it off, so exclude this container from it. Traefik sends no visitors to an unhealthy container, nor to one in the first minute after its start.
- With the web UI on, `GET /api/health` serves the verdict as JSON. The HTTP status is `200` also when the verdict is bad, so a monitor has to read `status` at the top level. The address needs no credential, also where the other views do. It holds states, times and counts, never a path.

**A dashboard at `/`** (#120), where the web UI is on (`WEB_ENABLED=true`): whether cleanup still runs, whether its last cycle was a dry run, whether reclaims from the browser delete for real, how much space the duplicates could give back, how much cleanup can delete now and how much still waits, and the ten newest actions of cleanup, extraction and reclaims. `GET /api/dashboard` serves the same as JSON. The lists of recent actions, there, on the Cleanup page and in `/api/cleanup`, now leave out the archives that a cycle skipped because they are extracted already: a few of those crowded out everything else (#237).

**Seeding retention, off by default** (#113). With `RETENTION_ENABLED=true` and one rule per tracker in `RETENTION_RULES`, each cleanup cycle also removes finished torrents from qBittorrent, together with their data, once each has met its tracker's rule: it has seeded for the rule's days plus four hours (`RETENTION_SEED_BUFFER_SECONDS`) and plus the time that its download took, or its ratio has reached the rule's minimum. Read the README's [Seeding Retention](https://github.com/BWBama85/salvagarr#seeding-retention) before you turn it on. Above all:

- **Preview it first** with the README's command, and read what that prints: the dashboard does not show what retention removes or would remove. The preview changes no setting of the running service: a live one goes on deleting with its next cycle, although the dashboard reads "Dry run" until then. `DRY_RUN` is one switch for cleanup, extraction and retention. Where the service has it at `false`, the first cycle with retention on removes every torrent that qualifies, with no grace period and no way back. `WATCH_PATHS` and `EXCLUDED_GLOBS` do not hold it back.
- **No tracker is built in.** Check each rule against the tracker's current terms, because one that asks for less is a hit-and-run. A torrent that announces to a host in no rule stays.
- **A torrent can be removed too early.** Retention goes by qBittorrent's figures, and can count less than they show (#219, #268). But the tracker can have credited even less, for example after a crash during the download. The README names the cases.
- **What it cannot judge stays,** and the log and `last-run.json` say why: a torrent of which not all files were selected, for example, or a cross-seed at the same path as another torrent.
- **It does not notice every cross-seed.** One whose folder holds symbolic links to another torrent's files loses them when that torrent is removed. Leave retention off if you cross-seed that way. The README names a few rarer cases.
- **It does not wait for Radarr or Sonarr** to import a download, nor for an archive to be unpacked. What else lies in a removed torrent's folder loses the torrent's protection. In a watched folder, cleanup later deletes it as an orphan, unless it is excluded or protected in another way.
- **One torrent can hold up all the others.** While qBittorrent moves a torrent, or lists one with missing files, no torrent is removed, the preview names none, and the container can show as unhealthy. Orphan cleanup goes on.
- **On Unraid,** an installed container does not get the new fields by itself. Add the three `RETENTION_` variables under **Edit**.

**Fixed and changed:**

- A web reclaim could delete a file outside the media folder when a link that leads out of the folder could not be looked up at that moment. It is refused now (#256).
- When a file that an extraction has just written cannot be looked up, the archive's files keep their protection from cleanup in that cycle (#241).
- With `HASH_MODE` on, a run fails when the media folder is a link that cannot be looked up, and the last duplicate report stays. Before, the new report could offer a film for reclaiming again whose copies had proved different (#242).
- An answer that is not UTF-8, from a proxy for example, is one clear error. From Radarr or Sonarr it no longer costs the whole duplicate report (#162).
- `QBITTORRENT_URL` must be the address that answers. A login that is redirected is refused now, and the log says so (#162). Only a qBittorrent before 4.4.4 could work behind such an address.

### Renamed to Salvagarr

What the new name changes (#121):

- **Going back:** use `ghcr.io/bwbama85/unraid-cache-cleaner:v1.2.0` with the same `/config`. `latest` under the old name is not `v1.2.0`, but a later build from right before the rename.
- **Image:** new images appear only at `ghcr.io/bwbama85/salvagarr`. The releases up to `v1.2.0` stay at `ghcr.io/bwbama85/unraid-cache-cleaner` and exist only there. The signatures of `v1.1.0` and `v1.2.0` are verified under the old name. A `docker run` on a schedule names the image itself: change it there too, or it goes on with the old version.
- **Command:** `salvagarr`. The old one, `unraid-cache-cleaner`, still works as an alias, and `v3.0.0` removes it. The Python package has only its new name: `python3 -m unraid_cache_cleaner` does not work any more.
- **Log names:** the loggers are called `salvagarr.*` instead of `unraid_cache_cleaner.*`, in the log and on the Logs page. Adjust whatever filters by them.
- **Diagnostic scripts:** update your copy with the image. `fresh-check.sh`, `disk-space-audit.sh` and `why-not-eligible.sh` of `v1.2.0` do not run against the new image, while the new ones also take the image of `v1.2.0`. All five still look for a container called `unraid-cache-cleaner` unless you name yours.
- **Unraid template:** it is `contrib/salvagarr.xml` now, for new installs only.
- **On the network:** qBittorrent, Plex, Radarr and Sonarr see the User-Agent `salvagarr/<version>`, and the web interface answers as `salvagarr-web`.
- **Unchanged:** every environment variable, the files in `/config`, the `.uncc-reclaim` suffix of staged files, and the `ucc_session` cookie.
- **Contributors:** the package is `salvagarr`, in `src/salvagarr/`. To build the image yourself, use Docker Engine 25 or newer.

### Changes

- docs: what the documents say about v2.0.0 is true for v2.0.0 (#288) (#291) (12dd87f)
- build(image): a health check does not compile Python's library anew (#287) (#290) (4f88574)
- fix(state): an index that cannot be built does not stop the start (#286) (#289) (ad4c491)
- docs: the documents say Salvagarr, and how to move an installed container (#177) (#284) (fe979d5)
- feat!: the image and the Unraid template are called salvagarr (#176) (#283) (e7b73ef)
- feat: the product calls itself Salvagarr (#175) (#279) (3448ced)
- refactor!: the package and the command are called salvagarr (#174) (#277) (8ed52d8)
- feat(scripts): the diagnostic scripts find the cleaner under its old and its new package name (#173) (#276) (415517d)
- feat(web): recent activity shows what the cycles did, not the archives they skipped (#237) (#272) (1c9827a)
- feat(retention): a ratio that rests on lost download counters does not count as met (#268) (#270) (588bc99)
- feat(qbittorrent): a torrent record carries how many bytes were uploaded (#267) (#269) (cb70ae7)
- chore(agent): refresh the baseline setup to 4 (#201) (#266) (71893ff)
- build!: Python 3.9 and 3.10 are no longer supported (#207) (#251) (a8dcabf)
- build(image): the container runs Python 3.15, and CI tests it (#206) (#250) (e7c0bdf)
- fix(log): the reason of a failure is logged when the image's disk has failed too (#262) (#264) (b316921)
- fix(web): a reclaim refuses a file behind a link that it cannot follow (#256) (#260) (60d490b)
- fix(web): a request line without an HTTP version is answered on every Python (#243) (#249) (d79e1cd)
- fix(hash): a failing media mount does not replace a hash-checked report (#242) (#248) (6a8f596)
- fix(extract): an archive whose output cannot be looked up is extracted again (#241) (#247) (87786f1)
- fix(cleanup): a watch root, link or orphan that cannot be looked up is not missing (#240) (#245) (741ce73)
- fix(cleanup): a torrent's folder that cannot be looked up stops the cycle (#239) (#244) (d41f8d6)
- feat(web): `/` is a dashboard: health, three figures, the space ledger and recent activity (#170) (#238) (33e0bf7)
- feat(web): the duplicate report moves from `/` to `/duplicates` (#169) (#235) (e929d51)
- feat(web): `GET /api/dashboard` serves one overview of what the pages show (#168) (#234) (8a53120)
- feat(health): the image's HEALTHCHECK runs the healthcheck subcommand (#167) (#233) (f3fad5b)
- feat(health): `GET /api/health` serves the health verdict as JSON (#166) (#231) (f4310aa)
- feat(health): a verdict from what is on disk, and a healthcheck subcommand (#165) (#230) (16d82fa)
- feat(agent): Pi runs the deletion guard on its bash calls and protects the guard's files (#172) (#228) (479dd18)
- chore(agent): the deletion and server-disruption rules reach Pi, from AGENTS.md (#171) (#226) (b01dfa1)
- feat(retention): the cleanup cycle runs the retention pass, records it and documents it (#164) (#224) (03cf544)
- feat(retention): remove what has met its tracker's obligation, and say why the rest stays (#220) (#223) (c4c8267)
- feat(retention): which of qBittorrent's figures about a torrent can be relied on (#219) (#222) (efefa9c)
- feat(retention): which torrents share their data, and when that cannot be told (#218) (#221) (03c8cdb)
- feat(qbittorrent): seeding facts, the full announce list and torrent removal (#162) (#213) (09ba062)
- feat(retention): rules and the opt-in switch from the environment (#161) (#211) (cab13a4)
- feat(retention): per-tracker seeding verdict for one torrent (#160) (#210) (7014995)

## [1.2.0] - 2026-12-22

### Highlights

This release grows the web GUI from a duplicates viewer into the start of one interface for
everything the cleaner does. It also adds read-only diagnostic scripts for the questions
operators ask most: why nothing is being deleted, and where the pool's space went. Nothing is
reconfigured: the new pages are read-only, no new script deletes anything, and existing
settings keep their meaning.

**Web GUI: a navigation shell and three new pages.**
- **A new shell** (#115): the old single-file web module is now a package with a persistent
  sidebar (a top bar on phones), a dark-first palette with a light mode, and at most three
  headline tiles per page. Byte figures adapt their unit (`50.0 MiB` rather than `0.0 GiB`).
- **Three read-only pages** (#141):
  - **`/cleanup`**: the last run, every candidate with its grace timer, and recent
    deletions (#116).
  - **`/extraction`**: the extraction ledger and each archive's latest outcome (#117).
  - **`/logs`**: a filterable snapshot of the running process's recent log records,
    held in an in-memory buffer sized by the new `WEB_LOG_BUFFER_LINES` (default 2000),
    with configured secrets and URL credentials redacted. The page doesn't refresh by
    itself; reload it to see newer lines (#118).
- **Each page has a JSON twin** under `/api/`. The existing routes, `/api/report` included,
  are unchanged.
- **Database:** the state database gains an `observed_size` column on its actions, added
  automatically on upgrade.
- **Hardening found in review:** HTTP errors show only the scheme and host, malformed
  redirects are refused and closed, and filenames that are not valid UTF-8 are escaped
  visibly.

**Diagnostic scripts for the Unraid host.** Each runs against the cleaner's own container and
deletes nothing. The first two are read-only. The third runs a dry-run scan, which updates the
candidate database as any scan does, but doesn't write the last-run report:
- **`scripts/why-not-eligible.sh`**: shows which eligibility check holds each candidate
  back (#152, #153).
- **`scripts/disk-space-audit.sh`**: reports the cleanup settings, the state-database
  totals, and the saved last-run report. It also measures free space under the watch roots
  that report records, so a root added since the last service run isn't measured until the
  service has run again (#155, #156).
- **`scripts/fresh-check.sh`**: refuses to run unless `DRY_RUN` is effectively on, then
  previews what a scan would do from its own scan. It reports watch roots the scan skipped,
  and fails on them (#158, #159).

By default, all three show no stored or configured path, and they never print a configured
credential. A URL once pasted into `WATCH_PATHS` can leave a credential fragment saved as a
watch root, so set `SHOW_PATHS=1` only after checking that none was (see the README). The
in-container analysis of the two read-only reports stops, as a best effort, after five
minutes on a stuck mount. `fresh-check.sh`'s scan has no such deadline. A package mismatch is
reported by its error class only (#208).

**Operations and docs.**
- `scripts/announce-disruption.sh` posts planned Unraid disruptions to Discord and raises
  an Unraid notification.
- The README is rewritten against the code (#126).
- The release procedure now finds its release goal from the milestone named for the next
  version, and fails closed when it can't read it (#209).

### Changes

- fix(release): read the release goal from the version-named milestone (#209) (02828d0)
- fix(diag): the read-only reports name a package mismatch by its class only (#208) (de43019)
- chore(agent): record that the project's issues are planned (#204) (2a2c95e)
- chore(agent): refresh the baseline setup to 3 (#203) (ff20c0d)
- feat(diag): fresh-check reports and fails on watch roots its scan skipped (#159) (ab6ad41)
- feat(diag): fresh-check.sh judges DRY_RUN as the service does and previews from its own scan (#158) (f4305a3)
- feat(diag): the audit reads the last-run report and measures free space under its roots (#156) (e6dad71)
- feat(diag): disk-space-audit.sh reports cleanup settings and state-database totals (#155) (b7a70aa)
- test(diag): the guarantees every read-only report makes, run against why-not-eligible.sh (#153) (ef883ca)
- feat(diag): why-not-eligible.sh shows which check holds each candidate back (#152) (e9f99d5)
- test(web): redaction tests use a token no checkout path contains (#150) (d1ea457)
- chore(agent): retire baseline v3 (#142) (5972056)
- feat(web): cleanup, extraction and logs pages; guard ignores URL schemes (#116, #117, #118, #131) (#141) (e7c3af8)
- docs: rewrite the README (#126) (0b1d600)
- chore(agent): adopt the baseline v4 workflow (#132) (4ab5e48)
- fix(web): keep Regeneration current on a rejected rescan POST (#115) (ec64f91)
- fix(web): nav can never cost a response; rescan POST unlocks to the report (#115) (97b9412)
- fix(web): rescan unlock returns to status, safe 500 nav, honest hash line (#115) (7d64273)
- fix(web): keep nav on POST refusals, server-context nav predicates (#115) (6201a9c)
- fix(web): route-owned nav, active locked pages, tap-expandable paths (#115) (e6bff2b)
- refactor(web): split web.py into a package with a nav shell and design tokens (#115) (aaa4344)
- fix(ci): run the Python 3.9 job on ubuntu-24.04 (934c802)
- feat(ops): announce planned Unraid disruptions to Discord and Unraid notify (949bca7)
- docs: point the deletion guard's limits at #125 (#123) (0bb617f)
- chore: record review-finding classes from PR #124 round five (8e1ff7f)
- fix(agent): close the fifth round of guard bypasses (#123) (6f1deaf)
- chore: record review-finding classes from PR #124 round four (9364beb)
- fix(agent): close the fourth round of guard bypasses (#123) (20ebd89)
- test(web): bind an ephemeral port in the loopback allow-list test (e677b07)
- chore: record review-finding classes from PR #124 round three (e29db96)
- fix(agent): close the third round of guard bypasses (#123) (6588141)
- chore: record review-finding classes from PR #124 round two (8c2a24c)
- fix(agent): close the second round of guard bypasses (#123) (761725c)
- chore: record review-finding classes from PR #124 (b61f1da)
- fix(agent): make the deletion guard fail closed (#123) (1ba581b)
- fix(agent): trust symlinked baseline scripts; read heredoc data as data (#123) (dbf61bf)
- feat(agent): enforce the deletion rule with a PreToolUse guard (#123) (cc7488d)

## [1.1.0] - 2026-07-21

### Highlights

The first feature release after v1.0.0 turns the read-only Plex report into a
safe, browser-driven way to *reclaim* duplicates, adds an opt-in RAR-extraction
stage to the cleanup cycle, and hardens the HTTP/state plumbing underneath —
still stdlib-only, still fail-closed by default.

**Opt-in RAR extraction.** A new extraction stage can unpack RAR archives found
in the download path as part of the normal cleanup cycle, so completed archives
are expanded and their leftovers reclaimed in one pass. It is deletion-safe by
construction: extracted media is protected from the orphan sweep until its
replacement is fully in place, output detection is precise — it lists real
archive members rather than guessing, including nested members (#39, #43, #54) —
and an extraction ledger tracks identity and ownership through a bounded crash
window so a mid-run failure never leaves media unprotected (#41, #105). Built up
across #31, #35, #36, #37, #38.

**Plex duplicate web GUI + reclaim action layer.** The `plex-duplicates` report
gains a web viewer (#34) and then a fail-closed action layer that can actually
reclaim the duplicates you choose (#34 Phase 2) — with a two-step confirmation,
a browser unlock session, and CSRF-hardened forms (#62, #63, #68). Reclaims are
made atomic even when copies are stacked across parts (#64), orphaned staging
siblings are reconciled (#72, #73), and a rescan can be triggered from the
browser (#74, #77). The surface is hardened for real-network exposure: a
DNS-rebinding Host allow-list, opt-in auth for the report and action-history
views, and a nonce'd inline script (#67, #79, #80, #82, #83, #85).

**Content-hash duplicate confirmation.** An optional content-hash pass confirms
that flagged duplicates are byte-identical before you trust a reclaim (#9),
backed by a persistent hash cache and a web-viewer hash badge (#92, #94) and
extended to confirm same-size buckets inside upgrade groups (#93).

***arr-aware reclaims.** Radarr/Sonarr file ids are serialized for O(1),
drift-safe reclaims, stacked multi-part copies are represented faithfully in the
report, and *arr error rows carry the part id (#17, #25, #56, #61, #72, #73).

**Reliability & infrastructure.** The shared JSON-HTTP base gained transport
retry/backoff and a non-dict JSON guard, and state moved to a WAL-mode SQLite
store (#20, #24, #45, #50). Report generation is cheaper and now surfaces
stacked reclaim parts (#19, #48).

**Release & dev flow.** `/release` gained an auto-changelog helper and cosign
image signing, and its consequential writes are now enforced by tracked
`permissions.ask` rules so the release checkpoint can't be silently bypassed
(#29, #30, #33, #51).

### Changes

#### Features

- **hasher:** confirm same-size buckets inside upgrade groups (#93) (85e8045)
- **web:** abort a hung rescan poll and surface a degrade hint (#100, #99) (70c9066)
- **web:** bound the rescan live-poll's failure retries with a terminal navigation (#96) (3e61d23)
- **web:** opt-in JS live-poll of the rescan status surface (#90) (ab76879)
- **plex:** persistent hash cache + web viewer hash badge (#92, #94) (2b72464)
- **plex:** optional content-hash pass to confirm byte-identical duplicates (#9) (fda6e06)
- **web:** browser rescan + audit-disambiguated staging sweep (#77, #74) (9dd1a1b)
- **web:** opt-in report-surface auth + optional nonce'd inline script (#85, #80) (8c1b7bc)
- **web:** opt-in auth for the action-history views + document replay-until-expiry session (#82, #83) (e804413)
- **web:** DNS-rebinding Host allow-list + session robustness (#67, #79) (8868030)
- **web:** two-step reclaim confirmation + browser unlock session (#62, #68) (bddd803)
- **web_actions:** reconcile orphaned staging siblings + part_id in *arr error row (#72, #73) (002b8af)
- **web_actions:** make stacked filesystem reclaims atomic (#64) (cfef7b1)
- **arr:** serialize *arr file id for O(1) drift-safe reclaims + untracked stacked table rows (#61, #56) (ad62313)
- **web:** CSRF-harden reclaim form + read-only action-history viewer (#62, #63) (e5685b9)
- **web:** fail-closed action layer to reclaim Plex duplicates (#34 Phase 2) (3a15a81)
- **web:** read-only Plex duplicate report web viewer (#34) (926e498)
- **http,state:** transport retry/backoff, non-dict JSON guard, WAL state store (#50, #45) (27c8097)
- **extractor:** precise output detection via archive member list (#43, #39) (752b8cc)
- **release:** auto-changelog helper, image signing, checkpoint caveat (#29, #30, #33) (37f8c31)
- **plex-report:** represent stacked multi-part copies faithfully (#17, #25) (e2db6c1)
- **extractor:** fold RAR extraction into the cleanup cycle with deletion-safe protection (#35, #36, #37, #38) (9fd8592)
- **extractor:** add opt-in RAR extraction foundation (#31) (095fab4)

#### Bug Fixes

- **extractor:** snapshot unconditionally so outputs stay honest (#105) (47b19dd)
- **web:** embed poll-script constants as escaped JS literals (#100, #99) (a4930ca)
- **plex,web:** guard nested MediaContainer shape (#57) + round-trip-safe copy anchor (#87) (5783fe1)
- **web:** failed unlock reflects can_unlock verdict (codex + agy review, #85) (10dc7d0)
- **web_actions:** refuse a non-ASCII session cookie instead of crashing (#68) (e7c572e)
- **extractor:** mirror -no-recursion when listing members (#43) (feca124)
- **extractor:** harden extraction ledger — identity, ownership token, bounded crash window (#41) (2ad8322)

#### Performance

- **plex-report:** cut report-generation cost + surface stacked reclaim parts (#19, #48) (bb17c5b)

#### Refactors

- **web_actions:** extract shared delete-and-audit loop (#70) (781b454)
- **http:** share a JSON-HTTP base; harden diagnose script redirect (#20, #24) (7377565)
- **plex-report:** derive keeper parts from the ranked pair (#17) (02ac9cc)

#### Tests

- **extractor:** prove nested members are precisely detected (#54) (84c464a)
- **cli:** cover the web-startup staging-reconciliation wiring (#72) (37c6e25)
- **extractor:** gate real lsar test on lsar presence (#43) (baa7a1e)

#### Chores

- **release:** enforce the /release checkpoint with tracked permissions.ask rules (#51) (0a64d1c)

## [1.0.0] - 2026-07-07

### Highlights

First stable release of `unraid-cache-cleaner` — a small, stdlib-only companion
service for Unraid that reclaims disk space two ways, always defaulting to the
safe mode.

**qBittorrent cache cleanup.** The core service polls the qBittorrent WebUI API,
walks a mounted download path, and safely deletes leftover orphan files after a
grace window. It ships fail-closed: `DRY_RUN=true` by default, missing
credentials or mounts stop with a clear message rather than guessing, and
symlinks and excluded globs are skipped. `EXCLUDED_GLOBS` is configurable and
merges with a set of built-in defaults (#3), and the qBittorrent auth-bypass
login response is handled for LAN setups (#1). Ships as a `python:3.12-slim`
Docker image with an Unraid Community Applications template.

**Plex duplicate reporting (read-only).** A new `plex-duplicates` subcommand
surfaces duplicate copies across your Plex libraries so you can reclaim space,
built up in layers: a stdlib `urllib` Plex API client and duplicate models
(#5), a duplicate-analysis engine with ranking, classification, and reclaimable
math (#6), a subcommand with both JSON and human-readable report output (#7),
Radarr/Sonarr-tracked-copy flagging so you know which duplicate the *arr layer
manages (#8), and a dedupe fix that surfaces intra-stack mismatches instead of
silently dropping them (#14). The entire Plex surface is read-only.

**Security hardening.** All HTTP clients now refuse cross-host and
TLS-downgrade redirects so credentials and the `X-Plex-Token` never leave the
box (#12, #22).

**Infrastructure & developer flow.** CI runs the `unittest` suite and publishes
the container image on tag push (GHCR), on Node 24 actions. The repo carries a
Claude Code dev-flow — `/implement-issue` and `/resolve-pr-threads` skills with
Stop-hook quality gates (#11) — plus this `/release` skill that single-sources
the version across `pyproject.toml` and `__init__.py` (#10), and a read-only
release-inspection command allow-list (#28).

### Changes

- chore(perms): allow-list read-only release-inspection commands (#28) (c3ef49d)
- feat(release): add /release skill and single-source the version (#10) (e2c17df)
- fix(dedupe): surface intra-stack mismatches instead of dropping them (#14) (0ed63ff)
- fix(clients): refuse cross-host/TLS-downgrade redirects so credentials stay on-box (#22) (1a7057c)
- fix(plex): refuse cross-host/TLS-downgrade redirects so X-Plex-Token stays on-box (#12) (e76e880)
- feat(plex): flag Radarr/Sonarr-tracked duplicate copies in the report (#8) (467dbd0)
- feat(plex): add plex-duplicates subcommand with JSON + human report (#7) (7a48c97)
- feat(plex): add duplicate analysis engine (ranking, classification, reclaimable) (#6) (dde29ad)
- feat(plex): add Plex API client, config, and duplicate models (#5) (c29917d)
- chore: add Claude Code dev-flow (implement-issue + resolve-pr-threads, gates, CLAUDE.md) (22e5775)
- feat: merge EXCLUDED_GLOBS with built-in defaults (#3) (3ffa300)
- docs: add read-only diagnostic scripts and troubleshooting guide (#2) (1d3a5e1)
- fix: accept qBittorrent auth-bypass login response (#1) (f44a207)
- feat: document and template EXCLUDED_GLOBS (de26bc0)
- fix: make container subcommands runnable (eb1d507)
- feat: streamline unraid installation (5d23cd1)
- ci: move workflows to node 24 actions (449eee1)
- ci: automate tests and container publishing (c0f2802)
- feat: initial unraid cache cleaner (6a77d54)
