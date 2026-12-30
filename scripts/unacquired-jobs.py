#!/usr/bin/env python3
"""Find and rerun jobs that GitHub never handed to a hosted runner (issue #226).

When hosted capacity runs out (macOS arm64 is the usual case) GitHub gives up
on a queued job with the check-run annotation "The job was not acquired by
Runner of type hosted even after multiple attempts". The job ends `cancelled`
(sometimes `failure`) with no steps and an empty `runner_name`: no code ran.

A job counts as unacquired only when all three hold:
  * its conclusion is `cancelled` or `failure`;
  * it has no steps and no runner;
  * one of its check-run annotations carries the "not acquired" message.
The annotation is required so that a queued job cancelled by a supersede, which
also has no runner and no steps, is never mistaken for a capacity failure.

Subcommands:
  list   print the unacquired jobs of one run attempt (used by
         check-pipeline-status.sh to name the cause; never fails the caller)
  rerun  rerun the failed jobs of a completed run when, and only when, its
         failure includes an unacquired job, the run is still the newest run of
         its workflow for that branch and event, and fewer than --max-attempts
         attempts were made (used by rerun-infrastructure-failures.yml)

Set UNACQUIRED_JOBS_VERBOSE=1 for a trace on stderr. GH_BIN overrides the gh
executable (the offline tests use a fake).
"""
import argparse
import json
import os
import re
import sys

from github_cli_retry import run_gh

NOT_ACQUIRED = 'The job was not acquired by Runner of type hosted even after multiple attempts'
TIMEOUT = re.compile(r'The job has exceeded the maximum execution time of (?:[0-9]+h)?[0-9]+m[0-9]+s')
MAX_ATTEMPTS = 3


def trace(message):
    if os.environ.get('UNACQUIRED_JOBS_VERBOSE') == '1':
        print(f'[unacquired-jobs] {message}', file=sys.stderr)


def gh(*args, before_retry=None):
    result = run_gh(*args, trace=trace, before_retry=before_retry)
    if result.returncode:
        raise RuntimeError(f"gh {' '.join(args[:2])} failed: {result.stderr.strip()}")
    return result.stdout


def gh_json(*args):
    return json.loads(gh(*args) or 'null')


def never_started(job):
    """Structural signal: a finished job with no runner and no steps."""
    return (job.get('conclusion') in ('cancelled', 'failure')
            and (job.get('runner_id') is None or
                 (type(job['runner_id']) is int and job['runner_id'] == 0))
            and job['runner_name'] in ('', None)
            and job['steps'] == [])


def assigned_without_steps(job):
    return (job.get('conclusion') in ('cancelled', 'failure', 'timed_out')
            and job.get('steps') == [] and job.get('runner_group_name') == 'GitHub Actions'
            and type(job.get('runner_id')) is int and job['runner_id'] > 0
            and job.get('runner_name') == f"GitHub Actions {job['runner_id']}")


def only_aggregate_failed(job):
    failed = [step.get('name') for step in job['steps'] if step.get('conclusion') == 'failure']
    return (failed == ['Check aggregate pipeline status']
            and all(step.get('conclusion') in ('success', 'skipped', 'failure') for step in job['steps']))


def unacquired(jobs, annotations, *, report_only=False):
    """Keep all confirmed names for reporting, but refuse a mixed retry."""
    missing = [job for job in jobs if never_started(job)
               and NOT_ACQUIRED in annotations.get(job['id'], [])]
    names = [job['name'] for job in missing]
    if report_only or not names:
        return names

    # --failed retries the whole attempt. Only the gate's own diagnostic
    # naming all missing runners explains an otherwise failed status job.
    diagnostic = ', '.join(names) + '. GitHub could not provide a runner'
    for job in jobs:
        if job in missing or job['conclusion'] in ('success', 'skipped'):
            continue
        if (job['name'] == 'Pipeline Status' and job['conclusion'] == 'failure'
                and only_aggregate_failed(job)
                and any(message.startswith(diagnostic) for message in annotations.get(job['id'], []))):
            continue
        trace(f"Blocking mixed retry because of {job['name']}")
        return None
    return names


def decide(names, attempt, newest, max_attempts=MAX_ATTEMPTS):
    """Return 'nothing', 'superseded', 'give-up' or 'rerun'."""
    if not names:
        return 'nothing'
    if not newest:
        return 'superseded'
    return 'rerun' if attempt < max_attempts else 'give-up'


def page_items(pages, field=None):
    if not isinstance(pages, list) or not pages:
        raise ValueError(f"Missing {field or 'annotation'} pages")
    for page in pages:
        if field:
            if not isinstance(page, dict) or field not in page:
                raise ValueError(f"Missing {field} field")
            page = page[field]
        if not isinstance(page, list) or not all(isinstance(item, dict) for item in page):
            raise ValueError(f"Invalid {field or 'annotation'} page")
        yield from page


def fetch_unacquired(repository, run_id, attempt, *, recovery=False):
    pages = gh_json('api', '--paginate', '--slurp',
                    f'repos/{repository}/actions/runs/{run_id}/attempts/{attempt}/jobs?per_page=100')
    jobs = list(page_items(pages, 'jobs'))
    if (any(page.get('total_count') != len(jobs) for page in pages)
            or len({job['id'] for job in jobs}) != len(jobs)
            or any(job.get('run_attempt', attempt) != attempt or job.get('run_id', run_id) != run_id
                   for job in jobs)):
        raise ValueError('Incomplete job pages')
    annotations = {}
    for job in jobs:
        assigned = assigned_without_steps(job)
        if assigned or never_started(job) or (recovery and job['name'] == 'Pipeline Status'
                                  and job['conclusion'] == 'failure'):
            annotation_pages = gh_json(
                'api', '--paginate', '--slurp',
                f"repos/{repository}/check-runs/{job['id']}/annotations?per_page=100",
            )
            messages = []
            for item in page_items(annotation_pages):
                if not isinstance(item.get('message'), str):
                    raise ValueError('Missing annotation message')
                # A missing step history after assignment cannot prove no code ran.
                # Keep this job blocking, including in a mixed acquisition failure.
                if assigned and item.get('annotation_level') == 'failure' and TIMEOUT.fullmatch(item['message']):
                    print(f"::error title=Assigned hosted runner timeout::{job['name']} on "
                          f"{job['runner_name']} timed out with no recorded steps. Inspect attempt {attempt} "
                          "before retrying manually.", file=sys.stderr)
                if (recovery and never_started(job) and item.get('annotation_level') == 'failure'
                        and item['message'] != NOT_ACQUIRED):
                    trace(f"Independent failure on {job['name']}")
                    return None
                if never_started(job) or item.get('title') == 'Hosted runner not acquired':
                    messages.append(item['message'])
            annotations[job['id']] = messages
            trace(f"{job['name']}: {messages}")
    return unacquired(jobs, annotations, report_only=not recovery)


def is_newest_run(repository, run_id, attempt, head_sha):
    """True when no later run of the same workflow exists for its branch and event.

    Rerunning an older run on main could release a commit that a newer push
    has already replaced, so a superseded run is left alone.
    """
    run = gh_json('api', f'repos/{repository}/actions/runs/{run_id}')
    latest = gh_json('api', '-X', 'GET', f"repos/{repository}/actions/workflows/{run['workflow_id']}/runs",
                     '-f', f"branch={run['head_branch']}", '-f', f"event={run['event']}",
                     '-f', 'per_page=1')
    runs = (latest or {}).get('workflow_runs') or []
    trace(f"newest run for {run['head_branch']}/{run['event']}: {runs[0]['id'] if runs else None}")
    if not runs or runs[0]['id'] != run_id:
        return False
    # A manual rerun keeps the same ID. Re-read the mutable attempt last.
    current = gh_json('api', f'repos/{repository}/actions/runs/{run_id}')
    return all(record.get('id') == run_id and record.get('head_sha') == head_sha
               and record.get('status') == 'completed' and record.get('conclusion') == 'failure'
               and record.get('run_attempt') == attempt for record in (run, runs[0], current))


def command_list(options):
    try:
        names = fetch_unacquired(options.repository, options.run_id, options.attempt)
    except (RuntimeError, ValueError, KeyError, TypeError) as error:
        # Reporting is best effort: the gate already fails on the job result.
        print(f'Could not inspect jobs for runner acquisition: {error}', file=sys.stderr)
        return 0
    for name in names:
        print(name)
    return 0


def command_rerun(options):
    names = fetch_unacquired(options.repository, options.run_id, options.attempt, recovery=True)
    if names is None:
        print("Unrelated or unexplained failure in this attempt; leaving the run as it is.")
        return 0
    if names and not options.head_sha:
        raise ValueError('Missing triggering head SHA')

    def still_current():
        return is_newest_run(options.repository, options.run_id, options.attempt, options.head_sha)

    def revalidate():
        if not still_current():
            raise RuntimeError('Run changed after an ambiguous rerun response. Stopping recovery.')

    newest = bool(names) and still_current()
    verdict = decide(names, options.attempt, newest, options.max_attempts)
    listed = ', '.join(names)
    manual = f'gh run rerun {options.run_id} --failed --repo {options.repository}'
    if verdict == 'nothing':
        print(f'Attempt {options.attempt}: no hosted runner acquisition failure was confirmed; '
              'leaving the run as it is.')
    elif verdict == 'superseded':
        print(f'::notice title=Hosted runner not acquired::{listed} (attempt {options.attempt}); '
              'a newer run of this workflow exists or the failed attempt is stale. Skipping rerun.')
    elif verdict == 'give-up':
        print(f'::error title=Hosted runner not acquired::{listed} found no hosted runner in '
              f'{options.attempt} attempts. GitHub runner capacity is outside this repository; '
              f'rerun it later with `{manual}`.')
        return 1
    else:
        print(f'::warning title=Hosted runner not acquired::{listed} (attempt {options.attempt}); '
              'rerunning the failed jobs and the jobs that depend on them.')
        if options.dry_run:
            print(f'Dry run: would execute `{manual}`.')
        else:
            gh('run', 'rerun', str(options.run_id), '--failed', '--repo', options.repository,
               before_retry=revalidate)
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument('command', choices=['list', 'rerun'])
    parser.add_argument('--repository', required=True)
    parser.add_argument('--run-id', required=True, type=int)
    parser.add_argument('--attempt', required=True, type=int)
    parser.add_argument('--head-sha')
    parser.add_argument('--max-attempts', type=int, default=MAX_ATTEMPTS)
    parser.add_argument('--dry-run', action='store_true')
    options = parser.parse_args(argv)
    if options.command == 'list':
        return command_list(options)
    try:
        return command_rerun(options)
    except (RuntimeError, ValueError, KeyError, TypeError) as error:
        print(f'Could not decide or rerun hosted-runner jobs: {error}', file=sys.stderr)
        return 1


if __name__ == '__main__':
    sys.exit(main())
