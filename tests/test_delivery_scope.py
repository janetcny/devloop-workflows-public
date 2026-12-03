"""Handoff preserves content-bound approvals across replans and operator repairs."""

import copy
import json
from pathlib import Path

import pytest
from test_delivery import prepared

from architech_pipeline.delivery import export_handoff, handoff_scope
from architech_pipeline.evidence import capture_snapshot


def historical_task(tmp_path, *, tamper=None):
    source, target, run, store = prepared(tmp_path)
    historical = copy.deepcopy(run)
    task = historical['tasks'][0]
    task['evidence'] = [{
        'candidate_id': historical['candidate']['id'],
        'checks': copy.deepcopy(historical['verification_results']),
        'reviews': copy.deepcopy(historical['reviews']),
    }]
    evidence = task['evidence'][0]
    if tamper == 'approval':
        historical['approval']['source'] = 'agent'
    elif tamper == 'digest':
        historical['approval']['plan_digest'] = 'different'
    elif tamper in {'root', 'run_id'}:
        historical[tamper] = 'different'
    elif tamper == 'initial':
        historical['initial_candidate'] = {'id': 'different', 'files': {}}
    elif tamper == 'pending':
        task['status'] = 'pending'
    elif tamper == 'missing_checks':
        evidence['checks'] = []
    elif tamper == 'failed_check':
        evidence['checks'][0]['outcome'] = 'failed'
    elif tamper == 'stale_check':
        evidence['checks'][0]['candidate_id'] = 'stale'
    elif tamper == 'failed_review':
        evidence['reviews'][0]['passed'] = False
    elif tamper == 'stale_review':
        evidence['reviews'][0]['candidate_id'] = 'stale'
    elif tamper == 'missing_review':
        evidence['reviews'].pop()
    elif tamper == 'path':
        task['allowed_paths'].remove('app.py')
    # Append an authentic historical checkpoint without changing active identity.
    with store._connect() as db:
        db.execute("INSERT INTO events(kind,payload) VALUES ('checkpoint',?)", (json.dumps(historical),))
    run['tasks'][0]['allowed_paths'].remove('app.py')
    run['plan_digest'] = 'replanned'
    run['approval']['plan_digest'] = 'replanned'
    if tamper == 'postimage':
        (source / 'app.py').write_text('later unapproved content\n')
        run['candidate'] = capture_snapshot(source)
        for row in run['verification_results'] + run['reviews']:
            row['candidate_id'] = run['candidate']['id']
    return source, target, run, store


def test_replanned_handoff_retains_completed_content_and_records_provenance(tmp_path):
    source, target, run, store = historical_task(tmp_path)
    before = copy.deepcopy(run)
    target_before = capture_snapshot(target)
    package = export_handoff(source, run, store)
    manifest = json.loads((Path(package['directory']) / 'manifest.json').read_text())
    proof = manifest['path_authorizations']['app.py']
    assert proof['kind'] == 'completed_task'
    assert proof['plan_digest'] == 'approved'
    assert proof['task_id'] == 'T1'
    assert manifest['path_authorizations']['new.py']['kind'] == 'current_plan'
    assert (Path(package['directory']) / 'files/app.py').read_text() == 'new\n'
    assert export_handoff(source, run, store) == package
    assert run == before
    assert capture_snapshot(target) == target_before


@pytest.mark.parametrize('tamper', [
    'approval', 'digest', 'root', 'run_id', 'initial', 'pending', 'missing_checks',
    'failed_check', 'stale_check', 'failed_review', 'stale_review',
    'missing_review', 'path', 'postimage',
])
def test_historical_permission_cannot_authorize_unverified_or_changed_content(tmp_path, tamper):
    source, _, run, store = historical_task(tmp_path, tamper=tamper)
    with pytest.raises(ValueError, match='outside approved paths'):
        export_handoff(source, run, store)
    assert not (store.directory / 'delivery').exists()


def operator_repair(tmp_path, *, tamper=None):
    _source, _, run, store = prepared(tmp_path)
    authorization = {
        'source': 'operator_cli', 'manifest_sha256': 'a' * 64,
        'new_candidate_id': run['candidate']['id'],
        'workspace_updates': {'app.py': {
            'before': run['initial_candidate']['files']['app.py'],
            'after': run['candidate']['files']['app.py'],
        }},
    }
    historical = copy.deepcopy(run)
    historical['operator_authorizations'] = [copy.deepcopy(authorization)]
    if tamper == 'postimage':
        historical['operator_authorizations'][0]['workspace_updates']['app.py']['after'] = None
        authorization = copy.deepcopy(historical['operator_authorizations'][0])
    elif tamper == 'candidate':
        historical['operator_authorizations'][0]['new_candidate_id'] = 'wrong'
        authorization = copy.deepcopy(historical['operator_authorizations'][0])
    elif tamper == 'source':
        historical['operator_authorizations'][0]['source'] = 'agent'
        authorization = copy.deepcopy(historical['operator_authorizations'][0])
    elif tamper == 'manifest':
        del historical['operator_authorizations'][0]['manifest_sha256']
        authorization = copy.deepcopy(historical['operator_authorizations'][0])
    if tamper != 'unrecorded':
        store.save(historical)
    run['operator_authorizations'] = [] if tamper == 'removed' else [authorization]
    run['tasks'][0]['allowed_paths'].remove('app.py')
    return run, store


def test_handoff_retains_exact_recorded_operator_repair(tmp_path):
    run, store = operator_repair(tmp_path)
    proof = handoff_scope(run, store, ['app.py'])['app.py']
    assert proof['kind'] == 'operator_authorization'
    assert proof['manifest_sha256'] == 'a' * 64


@pytest.mark.parametrize('tamper', ['postimage', 'candidate', 'source', 'manifest', 'unrecorded', 'removed'])
def test_operator_claim_needs_recorded_authorization_and_exact_postimage(tmp_path, tamper):
    run, store = operator_repair(tmp_path, tamper=tamper)
    with pytest.raises(ValueError, match='outside approved paths'):
        handoff_scope(run, store, ['app.py'])
