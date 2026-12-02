from pathlib import Path
import pytest

from src import current_data as data, refresh_dashboard as dash, weekly_refresh as weekly


def make_bundle(directory, database, timestamp):
    bundle = directory / 'serving-bundle'
    bundle.mkdir(parents=True)
    (bundle / 'bm25.sqlite').write_bytes(database)
    digest = data.sha(bundle / 'bm25.sqlite')
    data.save(bundle / 'manifest.json', {
        'index_sha256': digest, 'records': 2, 'collection': {
            'source_sha256': 'c' * 64, 'snapshot': '2026-12-01', 'data_timestamp': timestamp}})
    return digest


def test_version_history_rollback_on_failure_and_skip(tmp_path, monkeypatch):
    root = tmp_path
    baseline = root / weekly.BASELINE
    old_hash = make_bundle(baseline, b'previous database', None)
    timestamp = '2026-12-01T10:00:04'
    registry = {'dataTimestamp': timestamp}
    monkeypatch.setattr(data, 'request', lambda endpoint: registry)
    receipt = {'source': str(tmp_path / 'test.json'), 'sha256': 'c' * 64, 'downloaded_on': '2026-12-01'}
    monkeypatch.setattr(weekly.local_refresh, 'download', lambda *args, **kwargs: receipt)
    builds = []

    def rehearse(args):
        builds.append(args.run_dir)
        live = dash.dashboard_state(root)
        assert live['job']['status'] == 'running' and live['job']['stage'] == 'local_search'
        args.run_dir.mkdir(parents=True)
        data.save(args.run_dir / 'progress.json', {'completed': 1, 'total': 2})
        assert dash.dashboard_state(root)['progress']['completed'] == 1
        make_bundle(args.run_dir, b'next database', timestamp)
        data.save(args.run_dir / 'refresh-plan.json', {'previous_run': str(args.previous_run)})
        data.save(args.run_dir / 'refresh-report.json', {'reused': 1, 'encoded': 1})
        data.save(args.run_dir / 'local-verification.json', {
            'status': 'passed', 'search': {'records': 2, 'candidate_count': 2, 'result_count': 2},
            'changes': {'added': 1}, 'source_sha256': receipt['sha256'],
            'bundle_sha256': data.sha(args.run_dir / 'serving-bundle/manifest.json')})
    monkeypatch.setattr(weekly.local_refresh, 'rehearse', rehearse)

    def image_failure(*args, **kwargs):
        raise RuntimeError('image build failed')
    monkeypatch.setattr(weekly.subprocess, 'run', image_failure)
    with pytest.raises(RuntimeError, match='image build failed'):
        weekly.refresh(root)
    assert not (root / 'data/current/active-local-database.json').exists()
    assert data.read(root / 'data/current/weekly-refresh-result.json')['stage'] == 'local_image'

    def image_ok(args, **kwargs):
        run = Path(args[-1])
        data.save(run / 'local-image.json', {
            'stage': 'local_image_verified', 'local_image_id': 'sha256:' + 'f' * 64, 'source_sha256': receipt['sha256'],
            'indexed_trials': 2, 'bundle_sha256':
            data.sha(run / 'serving-bundle/manifest.json')})
    monkeypatch.setattr(weekly.subprocess, 'run', image_ok)
    outcome = weekly.refresh(root)
    assert outcome['status'] == 'passed' and len(builds) == 1
    assert outcome['previous_database_sha256'] == old_hash
    path = root / 'reports/database-versions' / (outcome['database_sha256'] + '.json')
    assert data.read(path)['previous_database_sha256'] == old_hash
    assert (root / data.read(path)['archive']).read_bytes() == b'next database'
    assert (root / 'data/current/by-sha256' / (old_hash + '.sqlite')).read_bytes() == b'previous database'
    assert weekly.refresh(root)['status'] == 'skipped'
    assert dash.dashboard_state(root)['active']['database_sha256'] == outcome['database_sha256']
    assert dash.dashboard_state(root)['progress']['completed'] == 1
    history = root / 'data/current/refresh-history'
    recorded = {data.read(path)['status']: data.read(path) for path in history.glob('*.json')}
    assert set(recorded) == {'failed', 'passed', 'skipped'}
    assert recorded['failed']['stage'] == 'local_image'
    assert recorded['passed']['vectors_reused'] == 1
    assert recorded['passed']['vectors_encoded'] == 1
    assert recorded['passed']['duration_seconds'] >= 0
    assert recorded['skipped']['reason'] == 'registry_release_unchanged'
    (builds[0] / 'serving-bundle/bm25.sqlite').write_bytes(b'corrupted')
    with pytest.raises(ValueError, match='SHA-256'):
        weekly.refresh(root)
