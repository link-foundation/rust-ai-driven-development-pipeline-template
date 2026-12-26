#!/usr/bin/env python3
"""Offline Git and GitHub coverage for incremental Security routing."""

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import security_inputs as security
import workflow_receipts as receipts


def job(name, *, run_id=4, attempt=2, conclusion="success", step=None):
    return {"name": name, "run_id": run_id, "run_attempt": attempt, "status": "completed",
            "conclusion": conclusion, "steps": [{"name": step, "conclusion": "success"}]}


def api_response(items, key, total=None):
    return subprocess.CompletedProcess("gh", 0, json.dumps({
        key: items, "total_count": len(items) if total is None else total,
    }), "")


class WorkflowReceipts(unittest.TestCase):
    def test_runs_include_pending_and_failed_and_select_latest_first(self):
        older = {"id": 3, "run_number": 5, "run_attempt": 1, "head_sha": "a" * 40,
                 "head_branch": "main", "status": "completed", "conclusion": "success"}
        latest = {**older, "id": 4, "run_number": 7, "run_attempt": 2, "status": "queued", "conclusion": None}
        with patch.object(receipts, "run_gh", return_value=api_response([older, latest], "workflow_runs")) as api:
            self.assertEqual(receipts.workflow_runs("owner/repo", "release.yml", event="push"), [latest, older])
        endpoint = api.call_args.args[1]
        self.assertIn("event=push", endpoint)
        self.assertNotIn("status=", endpoint)

    def test_potentially_newer_rerun_at_same_head_invalidates_receipt(self):
        older = {"id": 3, "run_number": 5, "run_attempt": 2, "head_sha": "a" * 40,
                 "head_branch": "main", "status": "queued", "conclusion": None}
        latest = {**older, "id": 4, "run_number": 7, "run_attempt": 1, "status": "completed",
                  "conclusion": "success", "created_at": "2026-12-04T20:00:00Z"}
        for updated in ("2026-12-04T20:01:00Z", None):
            old_attempt = {**older, "updated_at": updated}
            with (self.subTest(updated=updated),
                  patch.object(receipts, "run_gh", return_value=api_response([latest, old_attempt], "workflow_runs"))):
                with self.assertRaises(receipts.EvidenceError):
                    receipts.workflow_runs("owner/repo", "release.yml", event="push")
        earlier = {**older, "updated_at": "2026-12-04T19:58:00Z"}
        with patch.object(receipts, "run_gh", return_value=api_response([latest, earlier], "workflow_runs")):
            self.assertEqual(receipts.workflow_runs("owner/repo", "release.yml"), [latest, earlier])

    def test_attempt_jobs_require_unique_completed_success_in_current_attempt(self):
        exact = job("Rust check")
        for jobs in [[job("Rust check", conclusion="skipped")], [job("Rust check", attempt=1)],
                     [job("Rust check", run_id=3)], [], [exact, exact], [exact, job("Test matrix", conclusion="failure")]]:
            with self.subTest(jobs=jobs):
                self.assertFalse(receipts.successful_jobs(jobs, 4, 2, ["Rust check", "Test matrix"]))
        with patch.object(receipts, "run_gh", return_value=api_response([exact], "jobs")) as api:
            self.assertTrue(receipts.successful_jobs(receipts.attempt_jobs("owner/repo", 4, 2), 4, 2, ["Rust check"]))
        self.assertIn("/runs/4/attempts/2/jobs?", api.call_args.args[1])
        rerun = {"id": 4, "run_attempt": 3, "status": "queued", "conclusion": None}
        with patch.object(receipts, "run_gh", return_value=subprocess.CompletedProcess("gh", 0, json.dumps(rerun), "")):
            self.assertFalse(receipts.still_successful_attempt("owner/repo", 4, 2))

    def test_unavailable_malformed_and_paginated_evidence_is_rejected(self):
        for response in [api_response([], "jobs", total=101), api_response([{}] * 100, "jobs"),
                         subprocess.CompletedProcess("gh", 0, "{invalid", ""),
                         subprocess.CompletedProcess("gh", 1, "", "HTTP 503")]:
            with self.subTest(response=response), patch.object(receipts, "run_gh", return_value=response):
                with self.assertRaises(receipts.EvidenceError):
                    receipts.attempt_jobs("owner/repo", 4, 2)


class SecurityRouting(unittest.TestCase):
    def setUp(self):
        fixture = tempfile.TemporaryDirectory(prefix="security-routing-")
        self.addCleanup(fixture.cleanup)
        old_cwd = Path.cwd()
        os.chdir(fixture.name)
        self.addCleanup(os.chdir, old_cwd)
        security.git("init", "-q", "-b", "main")
        security.git("config", "user.name", "Security test")
        security.git("config", "user.email", "test@example.invalid")
        self.green = self.commit("README.md", "Project")

    def commit(self, path, text):
        file = Path(path)
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(text)
        security.git("add", path)
        security.git("commit", "-qm", path)
        return security.git("rev-parse", "HEAD").strip()

    def run_record(self, head, *, run_id=4, status="completed", conclusion="success", event="push"):
        return {"head_sha": head, "head_branch": "main", "event": event, "id": run_id,
                "run_attempt": 2, "status": status, "conclusion": conclusion}

    def full_receipt(self):
        return [job("Pipeline Status"), *(job(name, step=security.REQUIRED_STEP.get(scanner))
                                         for scanner, name in security.SCANNERS.items())]

    def test_scanner_inputs_and_archive_placeholders(self):
        cases = {
            "dev/log/repro/.gitkeep": set(), "docs/file.md": set(), "experiments/probe.rs": set(),
            "src/lib.rs": {"rust"}, "examples/package/Cargo.lock": {"cargo", "rust", "graph"},
            "scripts/collect-changelog.rs": {"rust", "cargo"}, "scripts/audit-script-dependencies.py": {"cargo"},
            ".github/workflows/links.yml": {"actions"}, ".github/actions/thing/action.yml": {"actions"},
            ".github/codeql/codeql-config.yml": {"actions", "rust"},
            ".github/dependency-policy/package-lock.json": {"npm", "graph"},
            ".github/actions/setup-python/action.yml": {"actions", "pip"},
            "requirements-dev.txt": {"pip", "graph"}, "scripts/check-dependency-graph.sh": {"graph"},
            ".github/workflows/security.yml": set(security.SCANNERS),
        }
        for path, expected in cases.items():
            with self.subTest(path=path):
                self.assertEqual(security.affected([path]), expected)

    def test_pr_uses_synthetic_merge_and_counts_deleted_scan_inputs(self):
        base = self.commit("some/package-lock.json", "{}")
        security.git("checkout", "-qb", "feature")
        self.commit("dev/log/repro/.gitkeep", "")
        security.git("rm", "some/package-lock.json")
        security.git("commit", "-qm", "Remove a scan input")
        tip = security.git("rev-parse", "HEAD").strip()
        security.git("checkout", "main")
        security.git("merge", "--no-ff", "-qm", "Create synthetic merge", "feature")
        head = security.git("rev-parse", "HEAD").strip()
        event = {"pull_request": {"base": {"sha": base}, "head": {"sha": tip}}}
        self.assertEqual(security.select("pull_request", event, head, "owner/repo"), {"npm", "graph"})

    def test_push_carries_failed_paths_into_an_unrelated_followup(self):
        failed = self.commit("src/lib.rs", "// new Rust")
        head = self.commit("some/package-lock.json", "{}")
        runs = [self.run_record(failed, run_id=6, conclusion="failure"),
                self.run_record(self.green, event="schedule")]
        failed_jobs = [job("CodeQL (rust)", run_id=6, conclusion="failure")]
        with (patch.object(security, "workflow_runs", return_value=runs),
              patch.object(security, "attempt_jobs", side_effect=[failed_jobs, self.full_receipt()]) as jobs,
              patch.object(security, "still_successful_attempt", return_value=True)):
            self.assertEqual(security.push_scanners("owner/repo", "main", failed, head), {"rust", "npm", "graph"})
        self.assertEqual([call.args[1] for call in jobs.call_args_list], [6, 4])

    def test_push_checks_unresolved_weekly_failure_with_identical_inputs(self):
        before = self.commit("docs/a.md", "docs")
        head = self.commit(".github/workflows/links.yml", "name: docs")
        runs = [self.run_record(before, run_id=6, conclusion="failure", event="schedule"),
                self.run_record(self.green)]
        failed_jobs = [job(security.AUDITS["cargo"], run_id=6, conclusion="failure")]
        with (patch.object(security, "workflow_runs", return_value=runs),
              patch.object(security, "attempt_jobs", side_effect=[failed_jobs, self.full_receipt()]),
              patch.object(security, "still_successful_attempt", return_value=True)):
            self.assertEqual(security.push_scanners("owner/repo", "main", before, head), {"actions", "cargo"})

    def test_old_sarif_only_success_has_no_codeql_receipt(self):
        old = [job("Pipeline Status"), job("CodeQL (actions)", step="Reject unresolved CodeQL findings")]
        self.assertEqual(security.verified_scans(old, self.run_record(self.green)), set())

    def test_scoped_success_at_same_head_keeps_a_failed_unscanned_lane(self):
        before = self.commit("docs/a.md", "docs")
        head = self.commit(".github/workflows/links.yml", "name: docs")
        runs = [self.run_record(before, run_id=7),
                self.run_record(before, run_id=6, conclusion="failure", event="schedule"),
                self.run_record(self.green)]
        scoped = [job("Pipeline Status", run_id=7), job(security.AUDITS["npm"], run_id=7)]
        failed = [job(security.AUDITS["cargo"], run_id=6, conclusion="failure")]
        with (patch.object(security, "workflow_runs", return_value=runs),
              patch.object(security, "attempt_jobs", side_effect=[scoped, failed, self.full_receipt()]),
              patch.object(security, "still_successful_attempt", return_value=True)):
            self.assertEqual(security.push_scanners("owner/repo", "main", before, head), {"actions", "cargo"})

    def test_no_history_runs_full_checks(self):
        head = self.commit("dev/log/repro/.gitkeep", "")
        with patch.object(security, "workflow_runs", return_value=[]):
            self.assertEqual(security.push_scanners("owner/repo", "main", self.green, head), set(security.SCANNERS))


if __name__ == "__main__":
    unittest.main()
