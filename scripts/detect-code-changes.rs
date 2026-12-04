#!/usr/bin/env rust-script
//! Detect code changes for CI/CD pipeline
//!
//! This script detects what types of files have changed in the latest commit
//! and outputs the results for use in GitHub Actions workflow conditions.
//!
//! Key behavior:
//! - For PRs: compares the entire synthetic merge unless the latest run for
//!   the previous head and base actually passed all code jobs.
//! - For pushes: compares against a verified ancestor, or checks the full
//!   tree when no validated revision is available.
//! - Outside Actions: compares against the first parent
//! - Excludes certain folders and file types from "code changes" detection
//!
//! Excluded from code changes (don't require changelog fragments):
//! - Markdown files (*.md) in any folder
//! - changelog.d/ folder (changelog fragments)
//! - dev/log/ folder (development logs)
//! - docs/ folder (documentation, including case studies)
//! - experiments/ folder (experimental scripts)
//! - examples/ folder (example scripts)
//!
//! Paths are matched relative to the Rust package root, which is detected with
//! scripts/rust-paths.rs. `git diff --name-only` prints repository-root-relative
//! paths, so in a multi-language repository (`rust/Cargo.toml`) the `rust/`
//! prefix is stripped before matching and files of other languages
//! (for example `python/pyproject.toml`) are not treated as Rust changes.
//!
//! Usage: rust-script scripts/detect-code-changes.rs
//!
//! Environment variables (set by GitHub Actions):
//!   - GITHUB_EVENT_NAME: 'pull_request' or 'push'
//!
//! Outputs (written to GITHUB_OUTPUT):
//!   - rs-changed: 'true' if any .rs files changed
//!   - toml-changed: 'true' if any .toml files changed
//!   - workflow-changed: 'true' if any .github/workflows/ files changed
//!   - any-code-changed: 'true' if any code files changed (excludes docs, changelog.d, experiments, examples)
//!   - docs-changed: 'true' if any markdown file or docs/ file changed
//!
//! ```cargo
//! [dependencies]
//! regex = "1.13.1"
//! serde_json = "1.0.154"
//! ```

use regex::Regex;
use serde_json::Value;
use std::path::Path;
use std::process::Command;
use std::{env, fs};

#[path = "rust-paths.rs"]
mod rust_paths;

fn exec_in(command: &str, args: &[&str], current_dir: Option<&Path>) -> std::io::Result<String> {
    let mut process = Command::new(command);
    process.args(args);
    if let Some(current_dir) = current_dir {
        process.current_dir(current_dir);
    }
    let output = process.output().map_err(|error| {
        std::io::Error::new(
            error.kind(),
            format!("Failed to execute {command} {args:?}: {error}"),
        )
    })?;
    if !output.status.success() {
        return Err(std::io::Error::new(
            std::io::ErrorKind::Other,
            format!(
                "Error executing {command} {args:?} ({}): {}",
                output.status,
                String::from_utf8_lossy(&output.stderr).trim()
            ),
        ));
    }
    String::from_utf8(output.stdout)
        .map_err(|error| std::io::Error::new(std::io::ErrorKind::InvalidData, error))
}

#[path = "github-output.rs"]
mod github_output;

fn set_output(name: &str, value: &str) -> std::io::Result<()> {
    github_output::write_output(name, value)?;
    println!("{name}={value}");
    Ok(())
}

fn commit_parents(repo_path: &Path, revision: &str) -> std::io::Result<Vec<String>> {
    // Inspect the commit's headers independently of its diff. Even a shallow
    // commit records its parent, so unavailable history fails rather than being
    // mistaken for an initial commit. Ignore parent-like lines in the message.
    let output = exec_in("git", &["cat-file", "-p", revision], Some(repo_path))?;
    Ok(output
        .lines()
        .take_while(|line| !line.is_empty())
        .filter_map(|line| line.strip_prefix("parent ").map(String::from))
        .collect())
}

fn valid_sha(value: &str) -> bool {
    value.len() == 40
        && value.bytes().all(|byte| byte.is_ascii_hexdigit())
        && value.bytes().any(|byte| byte != b'0')
}

fn is_ancestor(repo: &Path, ancestor: &str, head: &str) -> bool {
    valid_sha(ancestor)
        && exec_in(
            "git",
            &["merge-base", "--is-ancestor", ancestor, head],
            Some(repo),
        )
        .is_ok()
}

fn workflow_runs(repo: &Path, event: &str, filter: &str) -> Option<Vec<Value>> {
    let repository = env::var("GITHUB_REPOSITORY").ok()?;
    let reference = env::var("GITHUB_WORKFLOW_REF").ok()?;
    let path = reference
        .strip_prefix(&repository)?
        .strip_prefix("/.github/workflows/")?;
    let (workflow, _) = path.split_once('@')?;
    if !workflow.ends_with(".yml") && !workflow.ends_with(".yaml") {
        return None;
    }
    let script = Path::new(file!()).parent()?.join("workflow_receipts.py");
    let response = exec_in(
        "python3",
        &[
            script.to_str()?,
            "runs",
            &repository,
            workflow,
            event,
            filter,
        ],
        Some(repo),
    );
    match response {
        Ok(body) => serde_json::from_str(&body).ok(),
        Err(error) => {
            eprintln!("Could not verify prior CI results: {error}");
            None
        }
    }
}

fn code_receipt(repo: &Path, run: &Value, event: &str) -> bool {
    let Some((id, attempt)) = run["id"].as_u64().zip(run["run_attempt"].as_u64()) else {
        return false;
    };
    let Ok(repository) = env::var("GITHUB_REPOSITORY") else {
        return false;
    };
    let script = Path::new(file!()).with_file_name("workflow_receipts.py");
    let Some(script) = script.to_str() else {
        return false;
    };
    // These are the rendered names from release.yml, including every test
    // matrix member. A renamed or missing job forces the wider comparison.
    let id = id.to_string();
    let attempt = attempt.to_string();
    let mut args = vec![
        script,
        "jobs",
        &repository,
        &id,
        &attempt,
        "javascript-first / javascript-first",
        "Detect Changes",
        "Cargo.lock Guard",
        "Lint and Format Check",
        "Release Script Tests",
        "Test (ubuntu-24.04, Rust 1.100.0)",
        "Test (ubuntu-24.04, Rust 1.85.0)",
        "Test (macos-26, Rust 1.100.0)",
        "Test (windows-2025, Rust 1.100.0)",
        "Code Coverage",
        "Docker Image Build Check",
        "Build Package",
        "Pipeline Status",
    ];
    if event == "pull_request" {
        args.extend(["Changelog Fragment Check", "Fresh Merge Simulation"]);
    }
    exec_in("python3", &args, Some(repo)).is_ok()
}

fn completed_successfully(run: &Value) -> bool {
    run["status"] == "completed" && run["conclusion"] == "success"
}

fn green_pr_base(
    repo: &Path,
    event: &Value,
    parents: &[String],
    runs: impl FnOnce(&str, &str) -> Option<Vec<Value>>,
    receipt: impl FnOnce(&Value, &str) -> bool,
) -> Option<String> {
    let [base, head] = parents else { return None };
    let before = event["before"].as_str()?;
    let number = event["number"].as_u64()?;
    let pr = &event["pull_request"];
    let head_ref = pr["head"]["ref"].as_str()?;
    let base_ref = pr["base"]["ref"].as_str()?;
    let head_repo = pr["head"]["repo"]["id"].as_u64()?;
    let base_repo = pr["base"]["repo"]["id"].as_u64()?;
    if event["action"] != "synchronize"
        || event["after"] != head.as_str()
        || pr["base"]["sha"] != base.as_str()
        || pr["head"]["sha"] != head.as_str()
        || before == head
        || !is_ancestor(repo, before, head)
    {
        return None;
    }
    let runs = runs("pull_request", &format!("head_sha={before}"))?;
    let run = runs.first()?;
    let [pr] = run["pull_requests"].as_array()?.as_slice() else {
        return None;
    };
    (run["event"] == "pull_request"
        && run["head_sha"] == before
        && run["head_branch"] == head_ref
        && completed_successfully(run)
        && pr["number"] == number
        && pr["base"]["sha"] == base.as_str()
        && pr["head"]["sha"] == before
        && pr["base"]["ref"] == base_ref
        && pr["head"]["ref"] == head_ref
        && pr["base"]["repo"]["id"] == base_repo
        && pr["head"]["repo"]["id"] == head_repo
        && receipt(run, "pull_request"))
    .then(|| before.to_string())
}

fn green_push_base(
    repo: &Path,
    event: &Value,
    head: &str,
    runs: impl Fn(&str, &str) -> Option<Vec<Value>>,
    receipt: impl Fn(&Value, &str) -> bool,
) -> Option<String> {
    let branch = event["ref"].as_str()?.strip_prefix("refs/heads/")?;
    if event["after"] != head {
        return None;
    }
    let in_branch = |run: &Value| run["event"] == "push" && run["head_branch"] == branch;
    let is_green = |run: &Value| completed_successfully(run) && receipt(run, "push");
    let before = event["before"].as_str()?;
    if before != head && is_ancestor(repo, before, head) {
        if runs("push", &format!("head_sha={before}")).is_some_and(|items| {
            items
                .first()
                .is_some_and(|run| run["head_sha"] == before && in_branch(run) && is_green(run))
        }) {
            return Some(before.to_string());
        }
    }
    let mut seen = std::collections::HashSet::new();
    // Only the latest run per head can supply a receipt. A rejected head
    // remains inside the cumulative range if an older ancestor is verified.
    let items = runs("push", &format!("branch={branch}"))?;
    items
        .iter()
        .filter(|run| in_branch(run))
        .filter_map(|run| Some((run, run["head_sha"].as_str()?)))
        .filter(|(_, sha)| {
            seen.insert(*sha) && *sha != head && *sha != before && is_ancestor(repo, sha, head)
        })
        .take(5)
        .find_map(|(run, sha)| is_green(run).then(|| sha.to_string()))
}

fn get_changed_files_in_repo(
    repo: &Path,
    event_name: &str,
    event: Option<&Value>,
) -> std::io::Result<(Vec<String>, Option<String>)> {
    let head = exec_in(
        "git",
        &["rev-parse", "--verify", "HEAD^{commit}"],
        Some(repo),
    )?;
    let parents = commit_parents(repo, "HEAD")?;
    let (base, end) = match (event_name, event) {
        ("pull_request", Some(payload)) => {
            match green_pr_base(
                repo,
                payload,
                &parents,
                |kind, filter| workflow_runs(repo, kind, filter),
                |run, event| code_receipt(repo, run, event),
            ) {
                Some(base) => (Some(base), parents[1].as_str()),
                None if parents.len() == 2 => (parents.first().cloned(), head.trim()),
                None => (None, head.trim()),
            }
        }
        ("push", Some(payload)) => (
            green_push_base(
                repo,
                payload,
                head.trim(),
                |kind, filter| workflow_runs(repo, kind, filter),
                |run, event| code_receipt(repo, run, event),
            ),
            head.trim(),
        ),
        _ => (parents.first().cloned(), head.trim()),
    };
    // Report deletions even when code moved to an excluded folder.
    let output = if let Some(base) = &base {
        println!("Comparing {base} to {end}");
        exec_in(
            "git",
            &["diff", "--name-only", "--no-renames", "-z", base, end],
            Some(repo),
        )?
    } else {
        println!("No validated comparison base; checking the full tree");
        exec_in(
            "git",
            &["ls-tree", "--name-only", "-r", "-z", end],
            Some(repo),
        )?
    };
    Ok((
        output.split_terminator('\0').map(String::from).collect(),
        base,
    ))
}

/// Package path prefix relative to the repository root.
///
/// `git diff --name-only` always prints repository-root-relative paths, while
/// the exclusion list below is expressed relative to the Rust package root.
/// In a multi-language repository (`rust/Cargo.toml`) this returns `"rust/"`;
/// in a single-package one it returns `""`.
fn path_prefix() -> String {
    match rust_paths::get_rust_root(None, false) {
        Ok(root) if root != "." && !root.is_empty() => {
            format!("{}/", root.trim_end_matches('/'))
        }
        _ => String::new(),
    }
}

/// Shared folders that belong to no single language and therefore stay in scope
/// even in a multi-language repository.
const SHARED_TOP_LEVEL_FOLDERS: [&str; 2] = [".github/", "scripts/"];

/// Map a repository-root-relative path to a Rust-package-relative one.
///
/// Returns `None` when the file belongs to another language of a
/// multi-language repository (for example `python/pyproject.toml`), so that
/// such a change is not reported as a Rust change.
fn package_relative_path<'a>(prefix: &str, file_path: &'a str) -> Option<&'a str> {
    if prefix.is_empty() {
        return Some(file_path);
    }

    if let Some(relative) = file_path.strip_prefix(prefix) {
        return Some(relative);
    }

    if SHARED_TOP_LEVEL_FOLDERS
        .iter()
        .any(|folder| file_path.starts_with(folder))
    {
        return Some(file_path);
    }

    // Repository-root files (no directory component) stay in scope.
    if !file_path.contains('/') {
        return Some(file_path);
    }

    None
}

fn is_excluded_from_code_changes(prefix: &str, file_path: &str) -> bool {
    // Exclude markdown files in any folder
    if file_path.ends_with(".md") || file_path.rsplit('/').next() == Some(".gitkeep") {
        return true;
    }

    // Files of another language in a multi-language repository are not
    // Rust changes.
    let Some(relative) = package_relative_path(prefix, file_path) else {
        return true;
    };

    // Exclude specific folders from code changes
    let excluded_folders = [
        "changelog.d/",
        "dev/log/",
        "docs/",
        "experiments/",
        "examples/",
    ];

    excluded_folders
        .iter()
        .any(|folder| relative.starts_with(folder))
}

fn is_manifest_or_lockfile_change(file_path: &str) -> bool {
    file_path.ends_with(".toml") || file_path.ends_with("Cargo.lock")
}

/// The docs-validation gate keys on exactly what the code-change filters
/// deliberately exclude: markdown anywhere and the docs folder. Computed from
/// the full changed-file list, because `included_changed_files` drops both.
fn is_docs_change(file_path: &str) -> bool {
    file_path.ends_with(".md") || file_path.starts_with("docs/")
}

fn code_change_pattern() -> Regex {
    Regex::new(r"(\.(rs|toml|mjs|js|sh|py|json|yml|yaml)$|(^|/)Cargo\.lock$|^\.github/(workflows|actions)/)").unwrap()
}

fn included_changed_files<'a>(prefix: &str, changed_files: &'a [String]) -> Vec<&'a String> {
    changed_files
        .iter()
        .filter(|file| !is_excluded_from_code_changes(prefix, file))
        .collect()
}

fn main() -> std::io::Result<()> {
    println!("Detecting file changes for CI/CD...\n");

    let event_name = env::var("GITHUB_EVENT_NAME").unwrap_or_default();
    let event = env::var_os("GITHUB_EVENT_PATH")
        .and_then(|path| fs::read(path).ok())
        .and_then(|bytes| serde_json::from_slice(&bytes).ok());
    // An unreadable Actions payload is unverified. Outside Actions retain the
    // local first-parent comparison used by offline callers.
    let unknown = Value::Null;
    let event = event
        .as_ref()
        .or_else(|| env::var_os("GITHUB_ACTIONS").map(|_| &unknown));
    let (changed_files, base) = get_changed_files_in_repo(Path::new("."), &event_name, event)?;
    set_output("compare-base", base.as_deref().unwrap_or_default())?;

    println!("Changed files:");
    if changed_files.is_empty() {
        println!("  (none)");
    } else {
        for file in &changed_files {
            println!("  {}", file.escape_debug());
        }
    }
    println!();

    // Apply the ignore policy once, before computing any job-gating output.
    let prefix = path_prefix();
    if !prefix.is_empty() {
        println!("Multi-language layout detected, Rust package prefix: {prefix}\n");
    }
    let included_files = included_changed_files(&prefix, &changed_files);

    // Detect .rs file changes (Rust source)
    let rs_changed = included_files.iter().any(|f| f.ends_with(".rs"));
    set_output("rs-changed", if rs_changed { "true" } else { "false" })?;

    // Detect manifest/lockfile changes (Cargo.toml, Cargo.lock, etc.)
    let toml_changed = included_files
        .iter()
        .any(|f| is_manifest_or_lockfile_change(f));
    set_output("toml-changed", if toml_changed { "true" } else { "false" })?;

    // Detect workflow changes
    let workflow_changed = included_files
        .iter()
        .any(|f| f.starts_with(".github/workflows/"));
    set_output(
        "workflow-changed",
        if workflow_changed { "true" } else { "false" },
    )?;

    // Detect documentation changes. Deliberately computed from every changed
    // file: the code filters below exclude docs, which is exactly the set the
    // validate-docs job cares about (issue #161).
    let docs_changed = changed_files.iter().any(|f| is_docs_change(f));
    set_output("docs-changed", if docs_changed { "true" } else { "false" })?;

    // Detect code changes (excluding docs, changelog.d, experiments, examples folders, and markdown files)
    println!("\nFiles considered as code changes:");
    if included_files.is_empty() {
        println!("  (none)");
    } else {
        for file in &included_files {
            println!("  {}", file.escape_debug());
        }
    }
    println!();

    // Check if any code files changed (.rs, .toml, Cargo.lock, .mjs, .yml, .yaml, or workflow files)
    let code_pattern = code_change_pattern();
    let code_changed = included_files.iter().any(|f| code_pattern.is_match(f));
    set_output(
        "any-code-changed",
        if code_changed { "true" } else { "false" },
    )?;

    println!("\nChange detection completed.");
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::path::PathBuf;
    use std::time::{SystemTime, UNIX_EPOCH};

    fn local_changes(repo: &Path, event_name: &str) -> Vec<String> {
        get_changed_files_in_repo(repo, event_name, None).unwrap().0
    }

    fn temp_dir(name: &str) -> PathBuf {
        let nanos = SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .unwrap()
            .as_nanos();
        let path = env::temp_dir().join(format!("detect-code-changes-{name}-{nanos}"));
        fs::create_dir_all(&path).unwrap();
        path
    }

    fn run_git(repo_path: &Path, args: &[&str]) {
        let output = Command::new("git")
            .args(args)
            .current_dir(repo_path)
            .output()
            .unwrap_or_else(|error| panic!("failed to run git {args:?}: {error}"));
        assert!(
            output.status.success(),
            "git {args:?} failed\nstdout:\n{}\nstderr:\n{}",
            String::from_utf8_lossy(&output.stdout),
            String::from_utf8_lossy(&output.stderr)
        );
    }

    fn create_merge_repo() -> PathBuf {
        let parent = temp_dir("merge-repo");
        run_git(&parent, &["init", "-b", "main", "repo"]);

        let repo = parent.join("repo");
        run_git(&repo, &["config", "user.email", "test@example.com"]);
        run_git(&repo, &["config", "user.name", "Test User"]);

        fs::create_dir_all(repo.join("src")).unwrap();
        fs::write(repo.join("src/lib.rs"), "pub fn value() -> i32 { 1 }\n").unwrap();
        fs::write(repo.join("Cargo.toml"), "[package]\nname = \"example\"\n").unwrap();
        run_git(&repo, &["add", "."]);
        run_git(&repo, &["commit", "-m", "Initial commit"]);

        run_git(&repo, &["checkout", "-b", "feature"]);

        fs::write(repo.join("src/lib.rs"), "pub fn value() -> i32 { 2 }\n").unwrap();
        run_git(&repo, &["add", "src/lib.rs"]);
        run_git(&repo, &["commit", "-m", "Change Rust source"]);

        fs::create_dir_all(repo.join("docs")).unwrap();
        fs::write(repo.join("docs/notes.md"), "# Notes\n").unwrap();
        run_git(&repo, &["add", "docs/notes.md"]);
        run_git(&repo, &["commit", "-m", "Add docs notes"]);

        run_git(&repo, &["checkout", "main"]);
        run_git(
            &repo,
            &["merge", "--no-ff", "feature", "-m", "Merge feature"],
        );

        repo
    }

    fn create_single_change_merge_repo(file_path: &str) -> PathBuf {
        let parent = temp_dir("excluded-event-matrix");
        run_git(&parent, &["init", "-b", "main", "repo"]);

        let repo = parent.join("repo");
        run_git(&repo, &["config", "user.email", "test@example.com"]);
        run_git(&repo, &["config", "user.name", "Test User"]);
        fs::write(repo.join("README.md"), "# Test\n").unwrap();
        run_git(&repo, &["add", "."]);
        run_git(&repo, &["commit", "-m", "Initial commit"]);
        run_git(&repo, &["checkout", "-b", "feature"]);

        let changed_path = repo.join(file_path);
        fs::create_dir_all(changed_path.parent().unwrap()).unwrap();
        fs::write(&changed_path, "reproduction\n").unwrap();
        run_git(&repo, &["add", file_path]);
        run_git(&repo, &["commit", "-m", "Add excluded reproduction"]);
        run_git(&repo, &["checkout", "main"]);
        run_git(
            &repo,
            &["merge", "--no-ff", "feature", "-m", "Merge feature"],
        );

        repo
    }

    #[test]
    fn successful_empty_commits_do_not_fall_back_to_listing_all_files() {
        let repo = create_merge_repo();
        run_git(&repo, &["checkout", "feature"]);
        run_git(&repo, &["commit", "--allow-empty", "-m", "Empty commit"]);
        assert!(local_changes(&repo, "push").is_empty());
        run_git(&repo, &["checkout", "main"]);
        run_git(
            &repo,
            &["merge", "--no-ff", "feature", "-m", "Merge empty commit"],
        );
        assert!(local_changes(&repo, "pull_request").is_empty());
    }

    #[test]
    fn shell_scripts_and_composite_action_files_are_code() {
        let pattern = code_change_pattern();
        for path in [
            "scripts/simulate-fresh-merge.sh",
            "scripts/test.py",
            ".github/actions/tool/data.txt",
        ] {
            assert!(pattern.is_match(path), "{path}");
            assert!(!is_excluded_from_code_changes("", path));
        }
        for path in [
            "docs/example.sh",
            "changelog.d/example.sh",
            "dev/log/example.sh",
        ] {
            assert!(is_excluded_from_code_changes("", path), "{path}");
        }
    }

    #[test]
    fn cargo_lock_changes_count_as_manifest_and_code_changes() {
        let code_pattern = code_change_pattern();

        for path in ["Cargo.lock", "rust/Cargo.lock"] {
            assert!(is_manifest_or_lockfile_change(path));
            assert!(code_pattern.is_match(path));
            assert!(!is_excluded_from_code_changes("", path));
        }
    }

    /// Docs changes are exactly what the code-change filters exclude, so the
    /// validate-docs gate sees the files no other job would (issue #161).
    #[test]
    fn docs_changes_are_the_complement_of_the_code_filters() {
        for path in [
            "README.md",
            "CONTRIBUTING.md",
            "docs/guide.md",
            "docs/case-studies/issue-109/repro.md",
            "changelog.d/20260908_fix.md",
            "docs/style.css",
        ] {
            assert!(is_docs_change(path), "{path} should be a docs change");
        }

        for path in [
            "src/lib.rs",
            "Cargo.toml",
            ".github/workflows/release.yml",
            "src/data.json",
        ] {
            assert!(!is_docs_change(path), "{path} is not a docs change");
        }
    }

    #[test]
    fn excluded_paths_do_not_activate_any_job_gating_output() {
        let excluded_files = [
            "experiments/repro.rs",
            "experiments/repro.mjs",
            "experiments/repro.md",
            "dev/log/trace.rs",
            "dev/log/trace.mjs",
            "dev/log/trace.md",
            "docs/case-studies/issue-109/repro.rs",
            "docs/case-studies/issue-109/repro.mjs",
            "docs/case-studies/issue-109/repro.md",
        ];

        for file in excluded_files {
            assert!(
                is_excluded_from_code_changes("", file),
                "{file} should be excluded before outputs are computed"
            );
        }
    }

    #[test]
    fn excluded_only_event_matrix_has_no_included_changes() {
        for event_name in ["pull_request", "push"] {
            for file_path in [
                "experiments/repro.mjs",
                "dev/log/repro.rs",
                "docs/case-studies/issue-109/repro.md",
            ] {
                let repo = create_single_change_merge_repo(file_path);
                let changed_files = local_changes(&repo, event_name);

                assert_eq!(changed_files, [file_path]);
                assert!(
                    included_changed_files("", &changed_files).is_empty(),
                    "{event_name} with only {file_path} must not activate job outputs"
                );
            }
        }
    }

    #[test]
    fn multi_language_layout_excludes_prefixed_folders() {
        // Repository-root-relative paths in the rust/Cargo.toml layout.
        for file in [
            "rust/examples/demo.rs",
            "rust/changelog.d/20260101_fix.md",
            "rust/docs/guide.rs",
            "rust/experiments/repro.rs",
            "rust/dev/log/trace.rs",
        ] {
            assert!(
                is_excluded_from_code_changes("rust/", file),
                "{file} should be excluded in the multi-language layout"
            );
        }

        for file in ["rust/src/lib.rs", "rust/Cargo.toml", "rust/Cargo.lock"] {
            assert!(
                !is_excluded_from_code_changes("rust/", file),
                "{file} is a Rust source change and must not be excluded"
            );
        }
    }

    #[test]
    fn multi_language_layout_keeps_shared_and_root_paths_in_scope() {
        for file in [
            ".github/workflows/release.yml",
            "scripts/detect-code-changes.rs",
            "Makefile",
        ] {
            assert_eq!(package_relative_path("rust/", file), Some(file));
            assert!(!is_excluded_from_code_changes("rust/", file));
        }
    }

    #[test]
    fn multi_language_layout_ignores_other_language_changes() {
        for file in [
            "python/pyproject.toml",
            "csharp/src/App.csproj",
            "js/index.js",
        ] {
            assert_eq!(package_relative_path("rust/", file), None);
            assert!(
                is_excluded_from_code_changes("rust/", file),
                "{file} belongs to another language and is not a Rust change"
            );
        }
    }

    #[test]
    fn examples_only_pull_request_activates_no_output_in_multi_language_layout() {
        let repo = create_single_change_merge_repo("rust/examples/demo.rs");
        let changed_files = local_changes(&repo, "pull_request");

        assert_eq!(changed_files, ["rust/examples/demo.rs"]);
        assert!(
            included_changed_files("rust/", &changed_files).is_empty(),
            "an examples-only pull request must not set any-code-changed"
        );
        // Without the prefix (single-package layout) the same path is code.
        assert!(!included_changed_files("", &changed_files).is_empty());
    }

    #[test]
    fn path_prefix_is_empty_in_a_single_package_checkout() {
        // The template itself is a single-package repository (Cargo.toml in root).
        assert_eq!(path_prefix(), "");
    }

    #[test]
    fn push_merge_commit_detects_full_first_parent_merge_diff() {
        let repo = create_merge_repo();

        let changed_files = local_changes(&repo, "push");

        assert!(
            changed_files.iter().any(|file| file == "src/lib.rs"),
            "push merge diff should include the earlier Rust source commit: {changed_files:?}"
        );
        assert!(
            changed_files.iter().any(|file| file == "docs/notes.md"),
            "push merge diff should include the final docs commit: {changed_files:?}"
        );
        assert!(changed_files.iter().any(|file| file.ends_with(".rs")));

        let code_pattern = code_change_pattern();
        let code_changed = changed_files
            .iter()
            .filter(|file| !is_excluded_from_code_changes("", file))
            .any(|file| code_pattern.is_match(file));
        assert!(
            code_changed,
            "real merge pushes that introduce Rust source changes should set any-code-changed"
        );
    }

    #[test]
    fn synchronize_narrows_only_with_a_successful_run_on_the_same_pr_base() {
        let repo = create_merge_repo();
        let parents = commit_parents(&repo, "HEAD").unwrap();
        let [base, after] = parents.as_slice() else {
            panic!("expected two merge parents");
        };
        let before = exec_in("git", &["rev-parse", "feature^"], Some(&repo))
            .unwrap()
            .trim()
            .to_string();
        let event = serde_json::json!({
            "action": "synchronize", "number": 17, "before": before, "after": after,
            "pull_request": {
                "base": {"sha": base, "ref": "main", "repo": {"id": 1}},
                "head": {"sha": after, "ref": "feature", "repo": {"id": 1}}
            }
        });
        let receipt = serde_json::json!({
            "head_sha": before, "head_branch": "feature", "event": "pull_request",
            "status": "completed", "conclusion": "success", "id": 4, "run_attempt": 2,
            "pull_requests": [
                {"number": 17, "base": {"sha": base, "ref": "main", "repo": {"id": 1}},
                 "head": {"sha": before, "ref": "feature", "repo": {"id": 1}}}
            ]
        });
        let verified = green_pr_base(
            &repo,
            &event,
            &parents,
            |kind, filter| {
                assert_eq!(kind, "pull_request");
                assert_eq!(filter, format!("head_sha={before}"));
                Some(vec![receipt.clone()])
            },
            |run, _| run["run_attempt"] == 2,
        );
        assert_eq!(verified.as_deref(), Some(before.as_str()));
        let files = exec_in("git", &["diff", "--name-only", &before, after], Some(&repo)).unwrap();
        assert_eq!(files.trim(), "docs/notes.md");
        assert!(is_excluded_from_code_changes("", "src/nested/.gitkeep"));

        for results in [
            None,
            Some(vec![]),
            Some(vec![serde_json::json!({"head_sha": before})]),
        ] {
            assert_eq!(
                green_pr_base(&repo, &event, &parents, |_, _| results, |_, _| true),
                None
            );
        }
        let mut wrong_base = receipt.clone();
        wrong_base["pull_requests"][0]["base"]["sha"] = serde_json::json!(after);
        assert_eq!(
            green_pr_base(
                &repo,
                &event,
                &parents,
                |_, _| Some(vec![wrong_base]),
                |_, _| true
            ),
            None
        );
        for (field, invalid) in [
            ("status", "queued"),
            ("conclusion", "failure"),
            ("head_branch", "wrong"),
        ] {
            let mut latest = receipt.clone();
            latest[field] = serde_json::json!(invalid);
            assert_eq!(
                green_pr_base(
                    &repo,
                    &event,
                    &parents,
                    |_, _| Some(vec![latest, receipt.clone()]),
                    |_, _| true
                ),
                None
            );
        }
        assert_eq!(
            green_pr_base(
                &repo,
                &event,
                &parents,
                |_, _| Some(vec![receipt]),
                |_, _| false
            ),
            None
        );
        for (field, invalid) in [
            ("after", base.as_str()),
            ("before", "0000000000000000000000000000000000000000"),
            ("before", after.as_str()),
            ("action", "opened"),
        ] {
            let mut invalid_event = event.clone();
            invalid_event[field] = serde_json::json!(invalid);
            let (files, anchor) =
                get_changed_files_in_repo(&repo, "pull_request", Some(&invalid_event)).unwrap();
            assert_eq!(anchor.as_deref(), Some(base.as_str()));
            assert_eq!(files, ["docs/notes.md", "src/lib.rs"]);
        }
        fs::remove_dir_all(repo.parent().unwrap()).unwrap();
    }

    #[test]
    fn push_uses_a_green_ancestor_and_checks_everything_without_a_receipt() {
        let repo = create_merge_repo();
        let head = exec_in("git", &["rev-parse", "HEAD"], Some(&repo)).unwrap();
        let head = head.trim();
        let parents = commit_parents(&repo, "HEAD").unwrap();
        let event =
            serde_json::json!({"ref": "refs/heads/main", "before": parents[1], "after": head});
        let calls = std::cell::RefCell::new(Vec::new());
        let anchor = green_push_base(
            &repo,
            &event,
            head,
            |kind, filter| {
                assert_eq!(kind, "push");
                calls.borrow_mut().push(filter.to_string());
                Some(if filter == "branch=main" {
                    vec![
                        serde_json::json!({"event": "push", "head_branch": "main", "head_sha": head}),
                        serde_json::json!({"event": "push", "head_branch": "other", "head_sha": parents[1]}),
                        serde_json::json!({"event": "push", "head_branch": "main", "head_sha": parents[0], "status": "completed", "conclusion": "success"}),
                    ]
                } else {
                    vec![]
                })
            },
            |_, _| true,
        );
        assert_eq!(
            *calls.borrow(),
            [
                format!("head_sha={}", parents[1]),
                "branch=main".to_string()
            ]
        );
        assert_eq!(anchor.as_deref(), Some(parents[0].as_str()));
        let (files, anchor) = get_changed_files_in_repo(&repo, "push", Some(&Value::Null)).unwrap();
        assert_eq!(anchor, None);
        assert_eq!(files, ["Cargo.toml", "docs/notes.md", "src/lib.rs"]);
        fs::remove_dir_all(repo.parent().unwrap()).unwrap();
    }

    #[test]
    fn pull_request_synthetic_merge_checks_code_before_docs_only_followup() {
        let repo = create_merge_repo();

        let changed_files = local_changes(&repo, "pull_request");

        assert_eq!(
            changed_files,
            vec!["docs/notes.md", "src/lib.rs"],
            "the whole PR must remain covered when earlier code runs are cancelled"
        );
    }
}
