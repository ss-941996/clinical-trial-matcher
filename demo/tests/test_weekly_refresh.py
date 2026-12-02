from pathlib import Path
import pytest

from src import cloud_refresh_checkpoint as checkpoint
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


def test_cloud_checkpoint_roundtrip(tmp_path, monkeypatch):
    source = tmp_path / 'source'
    staging = tmp_path / 'staging'
    restored = tmp_path / 'restored'
    run = source / 'data/current/example'
    digest = make_bundle(run, b'checkpoint database', '2026-12-01T10:00:04')
    weekly.record_version(source, run)
    version_path = Path('reports/database-versions') / (digest + '.json')
    source_version = source / version_path
    version_bytes = source_version.read_bytes().replace(b'\r\n', b'\n')
    source_version.write_bytes(version_bytes.replace(b'\n', b'\r\n'))
    data.save(source / 'data/current/active-local-database.json', {'database_sha256': digest})
    for name in checkpoint.RUN_FILES:
        path = run / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('{"previous_run":"/home/example/previous-runs/verified"}')
    for encoder in ('article', 'query'):
        model = source / 'models/medcpt-retrieval' / encoder
        model.mkdir(parents=True)
        for name in checkpoint.MODEL_FILES:
            (model / name).write_bytes(b'model fixture')

    monkeypatch.setattr(checkpoint, 'ROOT', source)
    checkpoint.pack(staging)
    assert (staging / 'Dockerfile').read_text().splitlines()[0] == 'FROM scratch'
    assert data.read(staging / 'data/current/example/refresh-report.json') == {'previous_run_name': 'verified'}

    version_file = restored / version_path
    version_file.parent.mkdir(parents=True)
    version_file.write_bytes(version_bytes)
    monkeypatch.setattr(checkpoint, 'ROOT', restored)
    assert checkpoint.unpack(staging)['database_sha256'] == digest
    pointer = restored / 'data/current/active-local-database.json'
    assert weekly.get_active(restored, pointer)['database_sha256'] == digest
    assert (restored / 'data/current/example/vectors.sqlite').is_file()


@pytest.mark.parametrize(('relative_path', 'checkout_bytes', 'checkpoint_bytes'), [
    ('reports/database-versions/report.json', b'{"records": 2}\n', b'{"records": 3}\r\n'),
    ('data/current/bm25.sqlite', b'payload\n', b'payload\r\n'),
])
def test_checkpoint_rejects_conflicting_files(tmp_path, monkeypatch, relative_path,
                                             checkout_bytes, checkpoint_bytes):
    monkeypatch.setattr(checkpoint, 'ROOT', tmp_path)
    destination = tmp_path / relative_path
    destination.parent.mkdir(parents=True)
    destination.write_bytes(checkout_bytes)
    source = tmp_path / 'staged'
    source.write_bytes(checkpoint_bytes)

    with pytest.raises(ValueError, match='Checkpoint conflicts with checkout file'):
        checkpoint.link_checkpoint_file(source, destination)

    assert destination.read_bytes() == checkout_bytes
