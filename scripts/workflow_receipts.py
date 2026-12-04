#!/usr/bin/env python3
"""Read complete GitHub Actions evidence without filtering out failed runs."""

import json
import re
import sys
from datetime import datetime
from urllib.parse import quote, urlencode

from github_cli_retry import run_gh


class EvidenceError(Exception):
    """GitHub did not supply the evidence required to reuse a comparison base."""


def valid_sha(value):
    return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{40}", value) and value != "0" * 40


def positive_int(value):
    return type(value) is int and value > 0


def read_page(endpoint, array_key, **query):
    # A partial page can omit a later run or a duplicate job. Treat pagination
    # as uncertainty, including the REST search cap, and do the checks again.
    response = run_gh("api", f"{endpoint}?{urlencode({**query, 'per_page': 100})}")
    if response.returncode:
        raise EvidenceError(f"GitHub Actions evidence request failed ({response.returncode})")
    try:
        payload = json.loads(response.stdout)
        items = payload[array_key]
        total = payload["total_count"]
        if (type(total) is not int or not isinstance(items, list) or not 0 <= total < 100
                or total != len(items) or any(not isinstance(item, dict) for item in items)):
            raise ValueError("incomplete page")
    except (ValueError, KeyError, TypeError) as error:
        raise EvidenceError("Incomplete or unreadable GitHub Actions evidence") from error
    return items


def workflow_runs(repository, workflow, **query):
    runs = read_page(f"repos/{repository}/actions/workflows/{quote(workflow, safe='')}/runs",
                     "workflow_runs", **query)
    if any(not positive_int(run.get("id")) or not positive_int(run.get("run_attempt"))
           or not positive_int(run.get("run_number")) or not valid_sha(run.get("head_sha"))
           or not isinstance(run.get("head_branch"), str) or not run["head_branch"]
           for run in runs):
        raise EvidenceError("Malformed GitHub Actions run metadata")
    if any(len({run[key] for run in runs}) != len(runs) for key in ("id", "run_number")):
        raise EvidenceError("Duplicate GitHub Actions runs")
    ordered = sorted(runs, key=lambda run: run["run_number"], reverse=True)
    newest = {}
    for run in ordered:
        latest = newest.setdefault((run.get("head_branch"), run["head_sha"]), run)
        if latest is run or run["run_attempt"] == 1:
            continue
        # Reruns retain their old run number. When they may overlap a newer
        # run at the same head, creation order alone cannot prove a receipt.
        try:
            overlap = datetime.fromisoformat(run["updated_at"]) >= datetime.fromisoformat(latest["created_at"])
        except (KeyError, ValueError, TypeError) as error:
            raise EvidenceError("Could not order overlapping workflow attempts") from error
        if overlap:
            raise EvidenceError("An older run has a potentially newer attempt at the same head")
    return ordered


def attempt_jobs(repository, run_id, attempt):
    return read_page(f"repos/{repository}/actions/runs/{run_id}/attempts/{attempt}/jobs", "jobs")


def successful_jobs(jobs, run_id, attempt, names):
    for name in names:
        matches = [job for job in jobs if job.get("name") == name]
        if len(matches) != 1:
            return False
        job = matches[0]
        if (job.get("run_id") != run_id or job.get("run_attempt") != attempt
                or job.get("status") != "completed" or job.get("conclusion") != "success"):
            return False
    return True


def still_successful_attempt(repository, run_id, attempt):
    # A rerun may have started while this attempt's job list was being read.
    response = run_gh("api", f"repos/{repository}/actions/runs/{run_id}")
    if response.returncode:
        raise EvidenceError("Could not confirm the current workflow attempt")
    try:
        run = json.loads(response.stdout)
        return (run["id"] == run_id and run["run_attempt"] == attempt
                and run["status"] == "completed" and run["conclusion"] == "success")
    except (ValueError, KeyError, TypeError) as error:
        raise EvidenceError("Unreadable workflow attempt metadata") from error


def main(args):
    try:
        command, repository, *values = args
        if command == "runs":
            workflow, event, filter_value = values
            key, value = filter_value.split("=", 1)
            print(json.dumps(workflow_runs(repository, workflow, event=event, **{key: value})))
            return 0
        if command == "jobs":
            run, attempt, *names = values
            run_id, run_attempt = int(run), int(attempt)
            passed = successful_jobs(
                attempt_jobs(repository, run_id, run_attempt), run_id, run_attempt, names
            ) and still_successful_attempt(repository, run_id, run_attempt)
            return 0 if passed else 1
        raise EvidenceError("Unknown evidence request")
    except (EvidenceError, ValueError) as error:
        print(error, file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
