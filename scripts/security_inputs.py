#!/usr/bin/env python3
"""Select the Security scans affected by the tested tree."""

import json
import os
from pathlib import Path, PurePosixPath
import re
import subprocess
from datetime import datetime, timedelta, timezone

from workflow_receipts import (
    EvidenceError, attempt_jobs, still_successful_attempt, successful_jobs, valid_sha, workflow_runs,
)


AUDITS = {
    "cargo": "dependency-audit / Cargo audit",
    "npm": "dependency-audit / npm audit",
    "pip": "dependency-audit / pip audit",
}
CODEQL = {language: f"CodeQL ({language})" for language in ("rust", "actions")}
SCANNERS = {**AUDITS, **CODEQL, "graph": "Dependency Graph Availability"}
REQUIRED_STEP = {
    "rust": "Reject incomplete CodeQL analysis",
    "actions": "Reject incomplete CodeQL analysis",
    "graph": "Verify dependency graph",
}
SHARED_INPUTS = {
    ".github/workflows/security.yml",
    ".github/workflows/javascript-first-gate.yml",
    "scripts/security_inputs.py",
    "scripts/workflow_receipts.py",
    "scripts/github_cli_retry.py",
    "scripts/check-pipeline-status.sh",
    "scripts/read-job-cancel-in-progress.sh",
    "scripts/run-with-budget-warning.sh",
    "scripts/detect-javascript.mjs",
    "scripts/run-javascript-first-auto.mjs",
    "scripts/run-javascript-first.sh",
    "scripts/verify-javascript-provenance.mjs",
}


def affected(paths):
    scanners = set()
    for path in paths:
        parts = PurePosixPath(path)
        name = parts.name
        if name == ".gitkeep":
            continue
        if path in SHARED_INPUTS:
            return set(SCANNERS)
        if path.startswith((".github/actions/", ".github/workflows/")):
            scanners.add("actions")
        if path.startswith((".github/codeql/", "scripts/check-codeql-results.")):
            scanners.update(CODEQL)
        if (path.endswith(".rs") and not path.startswith("experiments/")
                or name in {"Cargo.toml", "Cargo.lock", "rust-toolchain.toml", "rust-toolchain"}
                or ".cargo" in parts.parts[:-1]):
            scanners.add("rust")
        if path == "scripts/audit-script-dependencies.py" or (path.startswith("scripts/") and path.endswith(".rs")):
            scanners.add("cargo")
        if name in {"Cargo.toml", "Cargo.lock", "rust-toolchain.toml", "rust-toolchain"} or ".cargo" in parts.parts[:-1]:
            scanners.add("cargo")
        if name in {"package.json", "package-lock.json", "npm-shrinkwrap.json", ".npmrc"}:
            scanners.add("npm")
        if (name in {"pyproject.toml", "poetry.lock", "Pipfile", "Pipfile.lock", "uv.lock", ".python-version"}
                or re.fullmatch(r"requirements.*\.(txt|in)", name)
                or path.startswith(".github/actions/setup-python/")):
            scanners.add("pip")
        if path in {".github/workflows/dependency-audit.yml", ".github/dependabot.yml",
                    "scripts/prepare-audit-source.sh"}:
            scanners.update(AUDITS)
        if (name in {"Cargo.toml", "Cargo.lock", "package.json", "package-lock.json", "npm-shrinkwrap.json",
                     "pyproject.toml", "poetry.lock", "Pipfile", "Pipfile.lock", "uv.lock"}
                or re.fullmatch(r"requirements.*\.(txt|in)", name)
                or path == "scripts/check-dependency-graph.sh"):
            scanners.add("graph")
    return scanners


def git(*args):
    result = subprocess.run(["git", *args], stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            check=True, timeout=30)
    return os.fsdecode(result.stdout)


def scanners_between(base, head):
    # Keep both ends of a rename so a deleted or relocated input counts.
    return affected(git("diff", "--name-only", "--no-renames", "-z", base, head).split("\0"))


def is_ancestor(base, head):
    try:
        git("merge-base", "--is-ancestor", base, head)
        return True
    except subprocess.CalledProcessError:
        return False


def verified_scans(jobs, run):
    run_id, attempt = run["id"], run["run_attempt"]
    if not successful_jobs(jobs, run_id, attempt, ["Pipeline Status"]):
        return set()
    verified = set()
    for scanner, job_name in SCANNERS.items():
        if not successful_jobs(jobs, run_id, attempt, [job_name]):
            continue
        if scanner in REQUIRED_STEP:
            job = next(job for job in jobs if job["name"] == job_name)
            if not any(step.get("name") == REQUIRED_STEP[scanner] and step.get("conclusion") == "success"
                       for step in (job.get("steps") or []) if isinstance(step, dict)):
                continue
        verified.add(scanner)
    return verified


def push_scanners(repository, branch, before, head):
    # A weekly full scan supplies fresh receipts even for rarely changed lanes.
    # The bounded history is an optimization. Missing/partial evidence reruns
    # the affected checks from scratch.
    if not valid_sha(before) or not is_ancestor(before, head):
        return set(SCANNERS)
    since = (datetime.now(timezone.utc) - timedelta(days=30)).isoformat(timespec="seconds")
    runs = workflow_runs(repository, "security.yml", branch=branch, created=f">={since}")
    unverified = set(SCANNERS)
    selected = set()
    lookups = 0
    for run in runs:
        if run.get("head_branch") != branch or run.get("event") not in {"push", "schedule", "workflow_dispatch"}:
            continue
        base = run["head_sha"]
        # A newer run at the same SHA can skip a lane that previously failed.
        # Follow the history for each lane until it has a successful receipt.
        if base == head or not is_ancestor(base, before):
            continue
        lookups += 1
        jobs = attempt_jobs(repository, run["id"], run["run_attempt"])
        if run.get("status") == "completed" and run.get("conclusion") == "success":
            scanned = unverified & verified_scans(jobs, run)
            if scanned and still_successful_attempt(repository, run["id"], run["run_attempt"]):
                selected.update(scanned & scanners_between(base, head))
                unverified.difference_update(scanned)
        else:
            # A failing scan can have an unchanged input tree, for example
            # when a scheduled audit discovers a newly published advisory.
            for scanner in unverified:
                if any(job.get("name") == SCANNERS[scanner] and job.get("conclusion") not in {"success", "skipped"}
                       for job in jobs):
                    selected.add(scanner)
        if not unverified or lookups == 8:
            break
    return selected | unverified


def select(event, payload, head, repository):
    if not valid_sha(head) or git("rev-parse", "HEAD").strip() != head:
        return set(SCANNERS)
    if event == "pull_request":
        pr = payload.get("pull_request", {})
        base, tip = pr.get("base", {}).get("sha"), pr.get("head", {}).get("sha")
        if valid_sha(base) and valid_sha(tip) and git("show", "-s", "--format=%P", head).split() == [base, tip]:
            return scanners_between(base, head)
    if event == "push" and payload.get("after") == head:
        ref = payload.get("ref", "")
        if ref.startswith("refs/heads/"):
            return push_scanners(repository, ref.removeprefix("refs/heads/"), payload.get("before"), head)
    return set(SCANNERS)


def outputs(scanners):
    return {
        **{audit: "true" if audit in scanners else "false" for audit in AUDITS},
        "audit": "true" if scanners & AUDITS.keys() else "false",
        "codeql": json.dumps([language for language in CODEQL if language in scanners]),
        "graph": "true" if "graph" in scanners else "false",
    }


def main():
    try:
        payload = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text())
        scanners = select(os.environ["GITHUB_EVENT_NAME"], payload, os.environ["GITHUB_SHA"],
                          os.environ["GITHUB_REPOSITORY"])
    except (EvidenceError, KeyError, ValueError, OSError, AttributeError, subprocess.SubprocessError):
        print("Security could not verify the comparison range. Running all scans.")
        scanners = set(SCANNERS)
    print("Selected Security scans:", ", ".join(sorted(scanners)) or "none")
    with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as output:
        for key, value in outputs(scanners).items():
            print(f"{key}={value}", file=output)


if __name__ == "__main__":
    main()
