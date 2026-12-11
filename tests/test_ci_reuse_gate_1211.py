"""11 Dec (owner): CI checks only what is required, without losing quality.

A merge into dev whose code is byte-for-byte what its pull request already tested skips the suite and
the Postgres checks the second time. These tests pin the guard rails of that rule in deploy.yml."""
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
WF = yaml.safe_load((ROOT / '.github/workflows/deploy.yml').read_text(encoding='utf-8'))
JOBS = WF['jobs']
TRIGGERS = WF.get('on') or WF.get(True)   # PyYAML reads the bare key `on` as True


def test_reuse_always_runs_and_answers_true_only_for_a_push_to_dev():
    # A skipped job upstream skips every later job on implicit success() (actions/runner#491): a
    # job-level `if` here would silently skip the production deploys. The script gates instead.
    assert 'if' not in JOBS['reuse']
    text = (ROOT / '.github/scripts/pr_already_tested.sh').read_text(encoding='utf-8')
    assert '[ "${GITHUB_EVENT_NAME:-}" = "push" ] && [ "${GITHUB_REF:-}" = "refs/heads/dev" ]' in text


def test_no_job_before_the_production_deploys_can_be_skipped_on_main():
    for job in ('test', 'postgres-concurrency', 'lint', 'infra-validate', 'secret-scan', 'arm64-image', 'reuse'):
        cond = JOBS[job].get('if', '')
        assert 'refs/heads/dev' not in cond and "event_name == 'push'" not in cond, job


@pytest.mark.parametrize('job', ['deploy', 'deploy-railway'])
def test_production_always_needs_the_full_suite(job):
    # No reuse for production: the jobs need the suite and the Postgres checks, and their condition
    # is the plain one (implicit success of every need), so a skipped suite blocks the deploy.
    assert {'test', 'postgres-concurrency'} <= set(JOBS[job]['needs'])
    assert 'reuse' not in JOBS[job]['needs']
    cond = JOBS[job]['if']
    assert "refs/heads/main" in cond
    assert 'always()' not in cond and 'cancelled()' not in cond and 'reuse' not in cond


def test_qa_deploys_only_after_every_check_or_a_proven_reuse():
    cond = ' '.join(JOBS['deploy-qa']['if'].split())
    for need in ('lint', 'infra-validate', 'secret-scan', 'arm64-image'):
        assert f"needs.{need}.result == 'success'" in cond
    assert "needs.test.result == 'success' && needs.postgres-concurrency.result == 'success'" in cond
    assert "needs.reuse.outputs.tested == 'true'" in cond


@pytest.mark.parametrize('job', ['test', 'postgres-concurrency'])
def test_the_suite_skips_only_on_a_proven_reuse(job):
    assert JOBS[job]['needs'] == ['reuse']
    assert JOBS[job]['if'] == "${{ !cancelled() && needs.reuse.outputs.tested != 'true' }}"


def test_pull_requests_into_dev_still_run_everything():
    assert 'dev' in TRIGGERS['pull_request']['branches']
    assert 'main' in TRIGGERS['push']['branches'] and 'dev' in TRIGGERS['push']['branches']


def test_the_reuse_script_checks_tree_and_both_jobs():
    script = ROOT / '.github/scripts/pr_already_tested.sh'
    text = script.read_text(encoding='utf-8')
    assert '^{tree}' in text and 'merge-base --is-ancestor' in text
    assert 'set -e' not in text  # an API or git error falls back to the full suite, never a red job
    assert 'validate / test suite' in text and 'validate / postgres concurrency' in text
    assert '[ "$ok" = "2" ]' in text
