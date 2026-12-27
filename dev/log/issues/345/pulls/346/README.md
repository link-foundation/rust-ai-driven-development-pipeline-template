# Dependency refresh for issue 345 and PR 346

The 2026-12-26 review covered the issue, its single CI comment and PR 346.
There were no sub-issues, reviews, inline comments or PR discussion at intake.
The base was 8ce9939. The branch initially added only task metadata.

## Requirements and verification plan

1. Diagnose merged updates #276, #278, #304, #305, #307, #317, #324, #325,
   #326, #331 and #332. Preserve the updates. Compare the main job failures
   below with the same Rust and JavaScript assertions after synchronizing pins.
2. Resolve #333 by compiling uv 0.14.0 against main's pip 26.3.1 input.
   Rebuild the entire universal hash lock and audit it. Avoid merging stale hashes.
3. Compare each manifest, inline Rust script and tracked lock with the registry.
   See [the package table](versions.md). Use Cargo's resolver after editing
   requirements across compatibility boundaries. Regenerate the independent
   example lock too. Its dependency-free contents remain identical.
4. Check Python tools, npm latest tags, all reusable and composite actions,
   Docker, shell installers and hook revisions. Regenerate both npm locks
   and check clean installs. The adapter and native example declare no external
   npm dependencies. The root Rust project has no native JS counterpart.
5. Preserve weekly Dependabot coverage and cooldowns. Detect independently
   locked Cargo workspaces even without dependencies. The new policy fixture
   failed before the change and passed after it. Empty standalone manifests
   without locks still need no entry. The offline checker finds 21 surfaces.
6. Run native tests, parity and regeneration first. Follow with Rust build,
   Clippy, tests, Python and shell lint, npm tests, workflow checks and audits.
   Require hosted matrix, script, container and security jobs on the candidate.
   Keep release, merge and default branch verification separate.
7. Check migrations, remove superseded workarounds, report upstream limits,
   and retain compatibility where required. Use a patch changelog fragment
   for release automation. No Terraform, Helm, Poetry or submodule input exists.

## Reproduction on main

[Run 51971694501](https://github.com/link-foundation/rust-ai-driven-development-pipeline-template/actions/runs/51971694501)
was still waiting for macOS on recheck. Downloaded job logs showed these failures.

| Job ID | Lines | Reproducer and correction |
|---|---|---|
| 160698976159 | 1010–1022 | Run cargo test --test unit. Align the matrix with rust-toolchain.toml, verify d915a31 against upstream master and match both scanner pins. |
| 160698976226 | 963–975 | Same assertions on Windows. |
| 160698976268 | 1012–1024 | Same assertions at the Rust 1.85 floor. |
| 160698976300 | 1012–1024 | Same assertions on Linux stable. |
| 160698976180 | 1724–1730 | Run node --test experiments/issue-252-workflows.test.mjs. Both scanner passes must use v0.9.2 and 1.33.1. |
| 160691520742 | 179–186 | crates.io returned HTTP 429 during the publish probe. This is independent of the dependency assertions. Keep the writer fail-closed until the service confirms access. |

ShellCheck 0.12 also reproduced SC2337 at line 42 of the issue 141 manifest
experiment. Bash pattern matching avoids early pipe closure under pipefail.
Run the experiment and ShellCheck together to verify literal matching.

## Tools and images

| Component | Before | Registry stable | Decision |
|---|---|---|---|
| Rust | 1.100.0 jobs, 1.100.1 local | 1.101.0 | Align compiler and job names. Keep edition 2024 and its tested 1.85 floor. |
| Python | 3.15.2 | 3.15.3 | Available in actions/python-versions. |
| Node | 26.13.1 | 26.15.1 | Exclude 27 alpha. |
| npm | 12.2.2 | 12.2.3 | Match packageManager, engines and CI. |
| pre-commit-hooks | 6.0.0 | 6.0.0 | Same as PyPI. |
| shellcheck-py | 0.11.0.1 | 0.12.0.1 | Both hook and CI. |
| actionlint | 1.7.12 | 1.7.12 | Keep digest. |
| lychee | action default | 0.24.2 | Current action default. |
| CodeQL bundle | action default | 2.27.7 | Action version and bundle have separate tags. |
| Buildx | action default | 0.39.1 | Upstream installer selects latest. |
| BuildKit | 0.35.0 | 0.35.2 | Update shared image input. |
| library/rust | 1.100.1-slim 391b75c3 | 1.100.1-slim ad7ede69 | Docker Hub returned 404 for 1.101.0-slim. Use the new published index digest. |

## Migration and upstream research

The [walkdir changelog](https://github.com/BurntSushi/walkdir/blob/master/CHANGELOG.md)
describes the v3 descriptor-relative traversal rewrite. Use it in the file-size
script as well as tests. Its existing filter_entry API still applies.
[lino-arguments 0.6](https://github.com/link-foundation/lino-arguments/releases/tag/rust_0.6.0)
allows disabling automatic loading. Keep the default to preserve CLI environment
handling. [uv 0.14](https://github.com/astral-sh/uv/releases/tag/0.14.0)
honors build policy variables in pip compile. The repository uses universal
hashes without custom binary exceptions. The new lock includes pip itself.

Cargo and npm resolve allowed transitives. The existing offline checker and
Dependabot cover this repository without a second updater such as Renovate.
The local debug adapter is still needed. Reports with reproductions cover
[Secretlint](https://github.com/secretlint/secretlint/issues/1907),
[Weald](https://github.com/achingbrain/weald/issues/18) and
[winapi-util](https://github.com/BurntSushi/winapi-util/issues/30#issuecomment-8098653620).
See also the [existing upstream reports](../../../247/pulls/248/research.md)
for the workflow adapters and retries.

## Follow-up on b4f9d5c

[Pre-commit job 160728165219](https://github.com/link-foundation/rust-ai-driven-development-pipeline-template/actions/runs/51984441237/job/160728165219)
failed at combined log lines 253–258. The publication commit 3b093bc added
a 576 KiB solve log and a 1912 KiB transcript. Both reproduced locally with
`pre-commit run check-added-large-files --all-files`. Pipeline Status propagated
that failure. The other five workflows passed. Keep the curated evidence here
and leave raw session directories untracked. The existing all-files hook still
enforces 500 KiB. A publisher using forced staging can override ignore rules,
as reported in [hive-mind #4448](https://github.com/link-assistant/hive-mind/issues/4448).

## Recurrence on 5867607

[Run 52020278207](https://github.com/link-foundation/rust-ai-driven-development-pipeline-template/actions/runs/52020278207)
shows that force-staging bypassed the ignore rule again after d810504 passed.
Combined lines 253–258 report 2049 KiB and 858 KiB. Lines 15422–15424 list
pre-commit as the sole failed prerequisite. The same hook failed locally with
both files present. Remove those files from the index and keep the evidence here.

Use the [pre-commit file filters](https://pre-commit.com/#filtering-files-with-types)
to apply the existing size hook twice with disjoint paths. Allow up to 5 MiB
per generated solve log or matching Codex transcript, enough for both observed
sessions with room for growth. All other files retain the 500 KiB limit.
Both checks enforce tracked files on every all-files run. The issue 252 workflow
suite checks the boundary between these sets. Both hooks passed against the
actual forced upload before removing it from the index.

## Registry and CI recheck on 2026-12-27

[Pipeline Status on fc83baa](https://github.com/link-foundation/rust-ai-driven-development-pipeline-template/actions/runs/52028082315/job/160881768851)
identified a missing macOS runner at lines 301–302. GitHub recorded a cancelled
job with no runner name. The [automatic retry](https://github.com/link-foundation/rust-ai-driven-development-pipeline-template/actions/runs/52028082315/attempts/2)
passed on the same SHA. All six workflows succeeded. No gate change was needed.

The [crates.io index](https://index.crates.io/pr/oc/proc-macro2) published
proc-macro2 1.0.112 at 17:43 UTC on December 26, after the first snapshot.
Cargo selected this patch at the existing Rust floor. The example still has
no external crates. A fresh universal uv compile reproduced every Python pin
and hash. npm outdated reported only the two documented weald constraints.
The action releases still match, including CodeQL action v4.39.7 and the
separately tagged bundle. Docker Hub's slim digest still matches the example.
